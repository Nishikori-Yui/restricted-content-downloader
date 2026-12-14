from __future__ import annotations

import asyncio
import copy
import json
import logging
import mimetypes
import re
import shutil
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from weakref import WeakValueDictionary

from telethon import functions, utils
from telethon.tl import types
from telethon.utils import get_peer_id

from .links import PostLink

LOGGER = logging.getLogger(__name__)
MANIFEST_NAME = "manifest.json"
SAFE_NAME = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]+')
MIME_EXTENSIONS = {
    "audio/aac": ".aac",
    "audio/flac": ".flac",
    "audio/m4a": ".m4a",
    "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/wav": ".wav",
    "audio/wave": ".wav",
    "audio/x-flac": ".flac",
    "audio/x-m4a": ".m4a",
    "audio/x-wav": ".wav",
    "application/gzip": ".gz",
    "application/json": ".json",
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": (
        ".pptx"
    ),
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": (
        ".docx"
    ),
    "application/zip": ".zip",
    "application/x-7z-compressed": ".7z",
    "application/x-rar-compressed": ".rar",
    "application/x-tar": ".tar",
    "image/gif": ".gif",
    "image/avif": ".avif",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/svg+xml": ".svg",
    "image/webp": ".webp",
    "text/csv": ".csv",
    "text/plain": ".txt",
    "text/xml": ".xml",
    "video/3gpp": ".3gp",
    "video/avi": ".avi",
    "video/mp4": ".mp4",
    "video/mpeg": ".mpeg",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
}


class TransferError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class CopyResult:
    posts: int
    files: int = 0
    cache_hit: bool = False


class PostCopier:
    """Fetch posts with the owner account and deliver them with the bot account."""

    def __init__(
        self,
        reader,
        sender,
        *,
        max_file_bytes: int,
        media_dir: Path = Path("downloads"),
        concurrency: int = 2,
    ):
        self.reader = reader
        self.sender = sender
        self.max_file_bytes = max_file_bytes
        self.media_dir = Path(media_dir)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.media_dir.chmod(0o700)
        except OSError:
            LOGGER.debug(
                "Could not restrict media directory permissions", exc_info=True
            )
        self._staging_dir = self.media_dir / ".staging"
        self._staging_dir.mkdir(exist_ok=True)
        try:
            self._staging_dir.chmod(0o700)
        except OSError:
            LOGGER.debug(
                "Could not restrict staging directory permissions", exc_info=True
            )
        self._slots = asyncio.Semaphore(concurrency)
        self._upload_slots = asyncio.Semaphore(concurrency)
        self._cache_locks = WeakValueDictionary()
        self._entities = {}
        self._active_cache_dirs: set[Path] = set()

    async def _entity(self, peer_reference):
        if peer_reference not in self._entities:
            self._entities[peer_reference] = await self.reader.get_entity(
                peer_reference
            )
        return self._entities[peer_reference]

    async def fetch(self, post_link: PostLink):
        peer = await self._entity(post_link.peer)
        post = await self.reader.get_messages(peer, ids=post_link.message_id)
        if isinstance(post, (list, tuple)):
            post = post[0] if post else None
        return peer, post

    async def fetch_many(self, peer_reference, message_ids: list[int]):
        peer = await self._entity(peer_reference)
        posts = await self.reader.get_messages(peer, ids=message_ids)
        if not isinstance(posts, (list, tuple)):
            posts = [posts] if posts else []
        return peer, {
            post.id: post
            for post in posts
            if post is not None and getattr(post, "id", None)
        }

    async def copy(
        self, post, peer, destination, reply_to: int, *, progress=None,
        source_url=None, before_send=None,
    ) -> CopyResult:
        if post is None or getattr(post, "empty", False):
            raise TransferError("The post is unavailable to the owner account.")
        if getattr(post, "grouped_id", None):
            sources = await self._album_members(peer, post)
        else:
            sources = [post]
        media_sources = [item for item in sources if getattr(item, "file", None)]
        if not media_sources:
            if before_send:
                await before_send()
            await self._copy_text(sources[0], destination, reply_to, source_url)
            return CopyResult(posts=1)
        files, cache_hit = await self._copy_media(
            sources, peer, destination, reply_to, progress,
            source_url=source_url, before_send=before_send,
        )
        return CopyResult(posts=1, files=files, cache_hit=cache_hit)

    async def _album_members(self, peer, post):
        start = max(1, post.id - 10)
        requested_ids = list(range(start, post.id + 11))
        candidates = await self.reader.get_messages(peer, ids=requested_ids)
        if not isinstance(candidates, (list, tuple)):
            candidates = [candidates] if candidates else []
        same_group = [
            candidate
            for candidate in candidates
            if candidate and getattr(candidate, "grouped_id", None) == post.grouped_id
        ]
        same_group.sort(key=lambda candidate: candidate.id)
        if not same_group:
            raise TransferError(
                "The media group could not be read from the source chat."
            )
        return same_group

    async def _copy_text(self, source, destination, reply_to, source_url=None):
        body = getattr(source, "message", None) or ""
        if not body:
            raise TransferError("This post has no text or downloadable media.")
        body, entities = self._append_metadata(
            body,
            list(getattr(source, "entities", None) or []),
            "Completed: copied 1 post(s).",
            source_url,
        )
        await self.sender.send_message(
            destination,
            body,
            formatting_entities=entities,
            link_preview=False,
            reply_to=reply_to,
            parse_mode=None,
        )

    @staticmethod
    def _append_metadata(body, entities, completion, source_url):
        metadata = [completion] if completion else []
        if source_url:
            metadata.append(f"Source: {source_url}")
        if not metadata:
            return body, entities or None

        separator = "\n\n" if body else ""
        footer = "\n".join(metadata)
        footer_offset = len((body + separator).encode("utf-16-le")) // 2
        footer_length = len(footer.encode("utf-16-le")) // 2
        result_entities = list(entities)
        result_entities.append(
            types.MessageEntityBlockquote(footer_offset, footer_length)
        )
        if source_url:
            url_prefix = "\n".join(metadata[:-1])
            if url_prefix:
                url_prefix += "\n"
            source_url_offset = footer_offset + len(
                (url_prefix + "Source: ").encode("utf-16-le")
            ) // 2
            result_entities.append(
                types.MessageEntityUrl(
                    source_url_offset, len(source_url.encode("utf-16-le")) // 2
                )
            )
        return body + separator + footer, result_entities

    async def _copy_media(
        self, sources, peer, destination, reply_to, progress, *,
        source_url=None, before_send=None,
    ):
        media_sources = [source for source in sources if getattr(source, "file", None)]
        cache_dir = self._cache_dir(peer, media_sources)
        lock = self._cache_locks.setdefault(str(cache_dir.resolve()), asyncio.Lock())
        async with lock, self._slots:
            files, cache_hit, uploaded = await self._transfer_media(
                media_sources, peer, destination, reply_to, progress
            )
        completion = f"Completed: copied 1 post(s) · {files} file(s)"
        if cache_hit:
            completion += " · used cache"
        completion += "."
        if before_send:
            if progress:
                await progress("Ready · waiting for earlier links to finish…", 0, 0)
            await before_send()
        await self._send_uploaded_media(
            uploaded,
            media_sources,
            destination,
            reply_to,
            progress,
            source_url,
            completion=completion,
        )
        return files, cache_hit

    async def _transfer_media(self, sources, peer, destination, reply_to, progress):
        sizes = [self._known_size(source) for source in sources]
        if any(size > self.max_file_bytes for size in sizes):
            raise TransferError(
                f"A file exceeds the configured limit of {self.max_file_bytes} bytes."
            )
        cache_dir = self._cache_dir(peer, sources)
        self._active_cache_dirs.add(cache_dir.resolve())
        staging = None
        try:
            cached = self._load_cached_files(cache_dir, sources)
            if cached is not None:
                _, uploaded = await self._prepare_media(
                    sources, cache_dir, destination, progress, paths=cached
                )
                return len(cached), True, uploaded

            staging = self._staging_dir / uuid.uuid4().hex
            staging.mkdir(parents=True)
            self._active_cache_dirs.add(staging.resolve())
            try:
                downloaded, uploaded = await self._prepare_media(
                    sources, staging, destination, progress
                )
                self._write_manifest(
                    staging / MANIFEST_NAME,
                    self._manifest(peer, sources, downloaded, complete=True),
                )
                if cache_dir.exists():
                    shutil.rmtree(cache_dir)
                cache_dir.parent.mkdir(parents=True, exist_ok=True)
                staging.rename(cache_dir)
            except (Exception, asyncio.CancelledError) as exc:
                if staging.exists():
                    self._write_manifest(
                        staging / MANIFEST_NAME,
                        self._manifest(
                            peer, sources, [], complete=False,
                            error=type(exc).__name__,
                        ),
                    )
                raise
            return len(downloaded), False, uploaded
        finally:
            self._active_cache_dirs.discard(cache_dir.resolve())
            if staging is not None:
                self._active_cache_dirs.discard(staging.resolve())

    async def _prepare_media(
        self, sources, staging, destination, progress, *, paths=None
    ):
        downloaded = [None] * len(sources)
        uploaded = [None] * len(sources)
        queue = asyncio.Queue(maxsize=2)
        sizes = [self._known_size(source) for source in sources]
        download_bytes = [0] * len(sources)
        upload_bytes = [0] * len(sources)
        download_index = None
        completed_uploads = set()
        active_uploads = set()
        download_done = paths is not None
        progress_lock = asyncio.Lock()
        worker_count = min(2, len(sources))

        async def report_progress():
            if not progress:
                return
            async with progress_lock:
                total = sum(sizes)
                download_label = (
                    "Download complete (cache)" if paths is not None
                    else "Download complete" if download_done
                    else f"Downloading file {download_index + 1}/{len(sources)}"
                    if download_index is not None else "Waiting to download"
                )
                upload_label = f"Uploading {len(completed_uploads)}/{len(sources)} files"
                if active_uploads:
                    numbers = ", ".join(str(index + 1) for index in sorted(active_uploads))
                    upload_label += f" (active {numbers})"
                await progress(
                    self._progress_line(download_label, sum(download_bytes), total)
                    + "\n" + self._progress_line(upload_label, sum(upload_bytes), total),
                    0, 0,
                )

        async def download_files():
            nonlocal download_index, download_done
            for index, source in enumerate(sources):
                download_index = index
                await report_progress()
                if paths is None:
                    async def report_download(current, total, *, index=index):
                        download_bytes[index] = current
                        sizes[index] = max(sizes[index], total or 0, current)
                        await report_progress()

                    try:
                        path = await self.reader.download_media(
                            source, file=str(staging),
                            progress_callback=report_download if progress else None,
                        )
                    except Exception as exc:
                        raise TransferError(
                            f"Download failed for file {index + 1}/{len(sources)} "
                            f"({type(exc).__name__})."
                        ) from exc
                    if not path:
                        raise TransferError(
                            f"Download returned no file for item {index + 1}/{len(sources)}."
                        )
                    local_path = Path(path)
                else:
                    local_path = Path(paths[index])
                file_size = local_path.stat().st_size
                if file_size > self.max_file_bytes:
                    raise TransferError(
                        f"File {index + 1}/{len(sources)} exceeds the configured size limit."
                    )
                sizes[index] = file_size
                download_bytes[index] = file_size
                if paths is None:
                    name = self._source_filename(source, local_path.name)
                    target = staging / f"{index + 1:03d}_{name}"
                    if target != local_path:
                        local_path.rename(target)
                else:
                    target = local_path
                downloaded[index] = target
                await queue.put((index, target))
                # Give upload workers a turn even when a cached download returns immediately.
                await asyncio.sleep(0)
            download_done = True
            download_index = None
            await report_progress()
            for _ in range(worker_count):
                await queue.put(None)

        async def upload_files():
            while True:
                item = await queue.get()
                if item is None:
                    return
                index, path = item
                async def report_upload(current, total, *, index=index):
                    upload_bytes[index] = current
                    await report_progress()

                try:
                    async with self._upload_slots:
                        active_uploads.add(index)
                        await report_progress()
                        handle = await self.sender.upload_file(
                            str(path), file_size=sizes[index],
                            file_name=self._source_filename(
                                sources[index], re.sub(r"^\d{3}_", "", path.name)
                            ),
                            progress_callback=report_upload if progress else None,
                        )
                        media = self._uploaded_input_media(handle, sources[index])
                        if len(sources) > 1:
                            registered = await self.sender(
                                functions.messages.UploadMediaRequest(
                                    destination, media=media,
                                )
                            )
                            if isinstance(media, types.InputMediaUploadedPhoto):
                                media = utils.get_input_media(registered.photo)
                            else:
                                media = utils.get_input_media(registered.document)
                        uploaded[index] = media
                        upload_bytes[index] = sizes[index]
                        completed_uploads.add(index)
                except Exception as exc:
                    raise TransferError(
                        f"Upload failed for file {index + 1}/{len(sources)} "
                        f"({type(exc).__name__})."
                    ) from exc
                finally:
                    active_uploads.discard(index)
                await report_progress()

        destination = await self.sender.get_input_entity(destination)
        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(download_files())
                for _ in range(worker_count):
                    group.create_task(upload_files())
        except ExceptionGroup as exc:
            error = exc.exceptions[0]
            raise error from exc
        return downloaded, uploaded

    @staticmethod
    def _progress_line(label, current, total):
        if total <= 0:
            return f"{label} [░░░░░░░░░░] size unknown"
        percent = min(100, max(0, int(current * 100 / total)))
        filled = percent // 10
        bar = "█" * filled + "░" * (10 - filled)
        return (
            f"{label}\n[{bar}] {percent}% "
            f"({current / 1024**2:.1f} / {total / 1024**2:.1f} MiB)"
        )

    async def _send_uploaded_media(
        self,
        media,
        sources,
        destination,
        reply_to,
        progress,
        source_url=None,
        *,
        completion=None,
    ):
        if progress:
            await progress("Sending prepared media group…", 0, 0)
        source_caption_index = next(
            (index for index, source in enumerate(sources) if getattr(source, "message", "")),
            0,
        )
        try:
            for group in self._album_groups(media, sources):
                indexes = [index for index, _ in group]
                files = [item for _, item in group]
                captions = [getattr(sources[index], "message", "") or "" for index in indexes]
                entities = [
                    list(getattr(sources[index], "entities", None) or [])
                    for index in indexes
                ]
                if (source_url or completion) and source_caption_index in indexes:
                    caption_index = indexes.index(source_caption_index)
                    captions[caption_index], entities[caption_index] = (
                        self._append_metadata(
                            captions[caption_index],
                            entities[caption_index],
                            completion,
                            source_url,
                        )
                    )
                await self.sender.send_file(
                    destination, files if len(files) > 1 else files[0],
                    caption=captions if len(files) > 1 else captions[0],
                    formatting_entities=entities if len(files) > 1 else entities[0],
                    reply_to=reply_to,
                    parse_mode=None,
                )
        except Exception as exc:
            raise TransferError(
                f"Sending prepared media failed ({type(exc).__name__}). "
                "Downloaded files remain cached for retry."
            ) from exc

    @staticmethod
    def _album_kind(source):
        attributes = getattr(getattr(source, "document", None), "attributes", []) or []
        mime_type = (
            getattr(getattr(source, "file", None), "mime_type", "") or ""
        ).split(";", 1)[0].casefold()
        if mime_type.startswith("audio/") or any(
            isinstance(attr, types.DocumentAttributeAudio) for attr in attributes
        ):
            return "audio"
        if (
            mime_type.startswith(("image/", "video/"))
            or getattr(source, "photo", None)
            or any(
                isinstance(attr, types.DocumentAttributeVideo)
                for attr in attributes
            )
        ):
            return "visual"
        return "document"

    @classmethod
    def _album_groups(cls, media, sources):
        groups = []
        kind = None
        for index, (item, source) in enumerate(zip(media, sources)):
            source_kind = cls._album_kind(source)
            if source_kind != kind or not groups or len(groups[-1]) == 10:
                groups.append([])
                kind = source_kind
            groups[-1].append((index, item))
        return groups

    @staticmethod
    def _uploaded_input_media(handle, source):
        if getattr(source, "photo", None):
            return types.InputMediaUploadedPhoto(handle)
        document = getattr(source, "document", None)
        attributes = [
            copy.copy(attr)
            for attr in (getattr(document, "attributes", []) or [])
            if not isinstance(attr, types.DocumentAttributeFilename)
        ]
        attributes.append(types.DocumentAttributeFilename(handle.name))
        mime_type = getattr(source.file, "mime_type", None) or (
            mimetypes.guess_type(handle.name)[0] or "application/octet-stream"
        )
        return types.InputMediaUploadedDocument(
            handle, mime_type=mime_type, attributes=attributes,
            nosound_video=any(
                isinstance(attr, types.DocumentAttributeVideo) for attr in attributes
            ) or None,
        )

    @staticmethod
    def _known_size(source):
        value = getattr(getattr(source, "file", None), "size", None)
        return int(value) if isinstance(value, (int, float)) and value >= 0 else 0

    @staticmethod
    def _safe_filename(name):
        cleaned = SAFE_NAME.sub("_", name or "media").strip(" ._")
        return cleaned.encode("utf-8")[:180].decode("utf-8", errors="ignore") or "media"

    @classmethod
    def _source_filename(cls, source, fallback):
        media_file = getattr(source, "file", None)
        title = getattr(media_file, "title", None)
        name = title or getattr(media_file, "name", None) or fallback
        return cls._media_filename(source, name)

    @classmethod
    def _media_filename(cls, source, name):
        """Return a safe filename with the source MIME extension."""
        filename = cls._safe_filename(name)
        media_file = getattr(source, "file", None)
        mime_type = (getattr(media_file, "mime_type", "") or "").split(";", 1)[
            0
        ].strip().casefold()
        if not mime_type or mime_type == "application/octet-stream":
            return filename

        extension = cls._mime_extension(mime_type)
        if not extension:
            return filename

        stem, current_extension = Path(filename).stem, Path(filename).suffix
        if current_extension.casefold() == extension.casefold():
            return filename
        if current_extension and (
            mimetypes.guess_type(filename, strict=False)[0] or ""
        ).casefold() == mime_type:
            return filename
        if not current_extension:
            marker_extensions = {
                extension,
                *(mimetypes.guess_all_extensions(mime_type, strict=False) or []),
            }
            for marker_extension in sorted(
                marker_extensions, key=len, reverse=True
            ):
                suffix_marker = f"_{marker_extension[1:]}".casefold()
                if len(stem) > len(suffix_marker) and stem.casefold().endswith(
                    suffix_marker
                ):
                    stem = stem[: -len(suffix_marker)]
                    break
        return f"{stem}{extension}"

    @staticmethod
    def _mime_extension(mime_type):
        extension = MIME_EXTENSIONS.get(mime_type)
        if extension:
            return extension
        return mimetypes.guess_extension(mime_type, strict=False)

    def _cache_dir(self, peer, sources):
        try:
            peer_id = get_peer_id(peer)
        except (TypeError, ValueError):
            peer_id = getattr(peer, "id", "unknown")
        first_id = min(int(source.id) for source in sources)
        return self.media_dir / str(peer_id) / f"{first_id:020d}"

    def _manifest(self, peer, sources, paths, *, complete, error=None):
        try:
            peer_id = get_peer_id(peer)
        except (TypeError, ValueError):
            peer_id = getattr(peer, "id", "unknown")
        files = []
        for source, path in zip(sources, paths):
            file_path = Path(path)
            files.append(
                {
                    "message_id": int(source.id),
                    "name": file_path.name,
                    "size": file_path.stat().st_size if file_path.exists() else 0,
                    "media_id": str(getattr(getattr(source, "file", None), "id", "")),
                }
            )
        result = {
            "version": 1,
            "complete": complete,
            "peer_id": str(peer_id),
            "message_ids": [int(source.id) for source in sources],
            "files": files,
            "downloaded_at": datetime.now(UTC).isoformat(),
        }
        if error:
            result["error"] = error[:500]
        return result

    @staticmethod
    def _write_manifest(path, manifest):
        path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def _load_cached_files(self, cache_dir, sources):
        manifest_path = cache_dir / MANIFEST_NAME
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not manifest.get("complete"):
                return None
            expected_ids = [int(source.id) for source in sources]
            if manifest.get("message_ids") != expected_ids:
                return None
            entries = manifest.get("files") or []
            if len(entries) != len(sources):
                return None
            paths = []
            for source, entry in zip(sources, entries):
                path = (cache_dir / str(entry["name"])).resolve()
                path.relative_to(cache_dir.resolve())
                if not path.is_file() or path.stat().st_size != int(entry["size"]):
                    return None
                known_size = self._known_size(source)
                if known_size and path.stat().st_size != known_size:
                    return None
                expected_media_id = str(
                    getattr(getattr(source, "file", None), "id", "")
                )
                if entry.get("media_id", "") != expected_media_id:
                    return None
                paths.append(path)

            migrated_paths = []
            for index, (source, path, entry) in enumerate(zip(sources, paths, entries), 1):
                fallback = re.sub(r"^\d{3}_", "", path.name)
                normalized_name = f"{index:03d}_{self._source_filename(source, fallback)}"
                if normalized_name == path.name:
                    migrated_paths.append(path)
                    continue
                migrated_path = cache_dir / normalized_name
                if migrated_path.exists():
                    return None
                migrated_paths.append(migrated_path)

            if migrated_paths != paths:
                for path, migrated_path, entry in zip(paths, migrated_paths, entries):
                    if path != migrated_path:
                        path.rename(migrated_path)
                        entry["name"] = migrated_path.name
                self._write_manifest(manifest_path, manifest)
            return migrated_paths
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None

    def cleanup_preview(self):
        items = []
        if not self.media_dir.exists():
            return {"items": [], "complete": 0, "incomplete": 0, "bytes": 0}
        candidates = []
        staging = self.media_dir / ".staging"
        if staging.is_dir():
            candidates.extend(path for path in staging.iterdir())
        for peer_dir in self.media_dir.iterdir():
            if peer_dir.name == ".staging" or not peer_dir.is_dir():
                continue
            for item in peer_dir.iterdir():
                if item.is_dir():
                    candidates.append(item)
                else:
                    candidates.append(item)
        for path in candidates:
            resolved = path.resolve()
            if self._is_active(resolved):
                continue
            size = self._tree_size(path)
            complete = path.parent != staging and self._manifest_is_complete(path)
            items.append(
                {
                    "path": str(path.relative_to(self.media_dir)),
                    "complete": complete,
                    "bytes": size,
                }
            )
        return {
            "items": items,
            "complete": sum(item["complete"] for item in items),
            "incomplete": sum(not item["complete"] for item in items),
            "bytes": sum(item["bytes"] for item in items),
        }

    def cleanup(self, relative_paths):
        removed = 0
        freed = 0
        root = self.media_dir.resolve()
        for relative in relative_paths:
            path = (self.media_dir / relative).resolve()
            try:
                path.relative_to(root)
            except ValueError:
                continue
            if self._is_active(path) or not path.exists():
                continue
            freed += self._tree_size(path)
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            removed += 1
        return {"removed": removed, "bytes": freed}

    def cache_stats(self):
        preview = self.cleanup_preview()
        return {
            "bytes": preview["bytes"],
            "items": len(preview["items"]),
            "complete": preview["complete"],
            "incomplete": preview["incomplete"],
        }

    def clear_entity_cache(self):
        count = len(self._entities)
        self._entities.clear()
        return count

    def _manifest_is_complete(self, path):
        try:
            return bool(
                json.loads((path / MANIFEST_NAME).read_text(encoding="utf-8")).get(
                    "complete"
                )
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return False

    def _is_active(self, path):
        return any(
            active == path or active in path.parents or path in active.parents
            for active in self._active_cache_dirs
        )

    @staticmethod
    def _tree_size(path):
        if path.is_file():
            try:
                return path.stat().st_size
            except OSError:
                return 0
        total = 0
        try:
            for child in path.rglob("*"):
                if child.is_file():
                    try:
                        total += child.stat().st_size
                    except OSError:
                        pass
        except OSError:
            pass
        return total
