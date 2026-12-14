import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.tl import types

from tg_downloader.router import BotRouter
from tg_downloader.transfers import PostCopier


class Reader:
    def __init__(self):
        self.downloads = 0

    async def download_media(self, source, *, file, progress_callback=None):
        self.downloads += 1
        path = Path(file) / (source.file.name or source.file.title or "media")
        path.write_bytes(b"media-data")
        if progress_callback:
            await progress_callback(len(b"media-data"), len(b"media-data"))
        return str(path)


class Sender:
    def __init__(self):
        self.sends = 0
        self.calls = []
        self.uploads = []
        self.messages = []

    async def send_file(self, *args, **kwargs):
        self.sends += 1
        self.calls.append((args, kwargs))

    async def send_message(self, *args, **kwargs):
        self.messages.append((args, kwargs))

    async def upload_file(
        self, file, *, file_size, file_name, progress_callback=None
    ):
        self.uploads.append(file_name)
        if progress_callback:
            await progress_callback(file_size, file_size)
        return SimpleNamespace(name=file_name)

    async def get_input_entity(self, entity):
        return entity

    async def __call__(self, _request):
        return SimpleNamespace(document=types.Document(
            id=1, access_hash=2, file_reference=b"fixture", date=None,
            mime_type="application/octet-stream", size=10, dc_id=1,
            attributes=[],
        ))


@pytest.mark.asyncio
async def test_media_cache_is_reused_on_repeat_copy(tmp_path):
    reader = Reader()
    sender = Sender()
    copier = PostCopier(reader, sender, max_file_bytes=1024, media_dir=tmp_path)
    source = SimpleNamespace(
        id=42,
        grouped_id=None,
        message="caption",
        entities=None,
        file=SimpleNamespace(size=10, id=99, name="sample.jpg"),
    )

    async def progress(*_):
        pass


    first = await copier.copy(
        source, SimpleNamespace(id=123), 1000, 1, progress=progress
    )
    second = await copier.copy(
        source, SimpleNamespace(id=123), 1000, 2, progress=progress
    )

    assert first.files == 1
    assert first.cache_hit is False
    assert second.cache_hit is True
    assert reader.downloads == 1
    assert sender.sends == 2
    assert "Completed: copied 1 post(s) · 1 file(s)." in sender.calls[0][1]["caption"]
    assert "Completed: copied 1 post(s) · 1 file(s) · used cache." in (
        sender.calls[1][1]["caption"]
    )
    assert (tmp_path / "123" / f"{42:020d}" / "manifest.json").is_file()


@pytest.mark.parametrize(
    ("mime_type", "filename", "expected"),
    [
        ("audio/mpeg", "song_mp3", "song.mp3"),
        ("audio/mp4", "song_m4a", "song.m4a"),
        ("audio/aac", "song_aac", "song.aac"),
        ("audio/ogg", "song_ogg", "song.ogg"),
        ("audio/opus", "song_opus", "song.opus"),
        ("audio/flac", "song_flac", "song.flac"),
        ("audio/wav", "song_wav", "song.wav"),
        ("video/mp4", "clip_mp4", "clip.mp4"),
        ("video/x-matroska", "clip_mkv", "clip.mkv"),
        ("application/pdf", "report_pdf", "report.pdf"),
        ("application/zip", "archive_zip", "archive.zip"),
        ("image/jpeg", "photo_jpeg", "photo.jpg"),
    ],
)
def test_media_filename_uses_mime_extension(mime_type, filename, expected):
    source = SimpleNamespace(file=SimpleNamespace(mime_type=mime_type))

    assert PostCopier._media_filename(source, filename) == expected


def test_media_filename_preserves_unknown_mime_and_octet_stream_names():
    for mime_type in ("application/octet-stream", "application/x-unknown"):
        source = SimpleNamespace(file=SimpleNamespace(mime_type=mime_type))

        assert PostCopier._media_filename(source, "downloaded_file") == (
            "downloaded_file"
        )


@pytest.mark.asyncio
async def test_media_cache_uses_mime_extension_instead_of_filename_suffix(tmp_path):
    reader = Reader()
    sender = Sender()
    copier = PostCopier(reader, sender, max_file_bytes=1024, media_dir=tmp_path)
    source = SimpleNamespace(
        id=42,
        grouped_id=None,
        message="caption",
        entities=None,
        file=SimpleNamespace(
            size=10, id=99, name="song_mp3", mime_type="audio/mpeg"
        ),
    )


    await copier.copy(source, SimpleNamespace(id=123), 1000, 1)

    assert sender.calls[0][0][1].file.name == "song.mp3"
    assert (tmp_path / "123" / f"{42:020d}" / "001_song.mp3").is_file()


@pytest.mark.asyncio
async def test_audio_title_is_uploaded_with_extension_and_source_caption(tmp_path):
    reader = Reader()
    sender = Sender()
    copier = PostCopier(reader, sender, max_file_bytes=1024, media_dir=tmp_path)
    source = SimpleNamespace(
        id=42,
        grouped_id=None,
        message="Audio caption",
        entities=None,
        file=SimpleNamespace(
            size=10,
            id=99,
            name=None,
            title="A descriptive recording",
            mime_type="audio/mpeg",
        ),
    )
    source_url = "https://t.me/example_source/100"

    await copier.copy(
        source,
        SimpleNamespace(id=123),
        1000,
        1,
        source_url=source_url,
    )

    assert sender.uploads == ["A descriptive recording.mp3"]
    assert sender.calls[0][1]["caption"] == (
        "Audio caption\n\nCompleted: copied 1 post(s) · 1 file(s).\n"
        f"Source: {source_url}"
    )
    metadata_entities = sender.calls[0][1]["formatting_entities"]
    assert isinstance(metadata_entities[0], types.MessageEntityBlockquote)
    assert isinstance(metadata_entities[1], types.MessageEntityUrl)
    assert (tmp_path / "123" / f"{42:020d}" / "001_A descriptive recording.mp3").is_file()


@pytest.mark.asyncio
async def test_text_post_footer_is_quoted_and_source_link_remains_clickable(tmp_path):
    sender = Sender()
    copier = PostCopier(Reader(), sender, max_file_bytes=1024, media_dir=tmp_path)
    original_entity = types.MessageEntityBold(offset=3, length=6)
    source = SimpleNamespace(message="🌙 Sample", entities=[original_entity])
    source_url = "https://t.me/example_source/100"

    await copier._copy_text(source, 123, 456, source_url)

    text = sender.messages[0][0][1]
    entities = sender.messages[0][1]["formatting_entities"]
    assert text == (
        "🌙 Sample\n\nCompleted: copied 1 post(s).\n"
        f"Source: {source_url}"
    )
    assert entities[0] is original_entity
    footer = next(
        entity for entity in entities if isinstance(entity, types.MessageEntityBlockquote)
    )
    assert footer.offset == len("🌙 Sample\n\n".encode("utf-16-le")) // 2
    url = next(entity for entity in entities if isinstance(entity, types.MessageEntityUrl))
    assert url.length == len(source_url.encode("utf-16-le")) // 2


@pytest.mark.asyncio
@pytest.mark.parametrize("caption_index", [0, 2, None])
async def test_album_adds_source_once_and_preserves_each_original_caption(
    tmp_path, caption_index
):
    sender = Sender()
    copier = PostCopier(Reader(), sender, max_file_bytes=1024, media_dir=tmp_path)
    caption = "🌙 Original caption\nwith formatting"
    entities = [types.MessageEntityBold(offset=3, length=8)]
    sources = [
        SimpleNamespace(
            message=caption if index == caption_index else "",
            entities=entities if index == caption_index else None,
            file=SimpleNamespace(mime_type=mime_type),
        )
        for index, mime_type in enumerate(
            ["audio/mpeg", "audio/mpeg", "application/pdf"]
        )
    ]
    source_url = "https://t.me/example_source/100"
    completion = "Completed: copied 1 post(s) · 3 file(s) · used cache."

    await copier._send_uploaded_media(
        [object(), object(), object()],
        sources,
        123,
        1,
        None,
        source_url,
        completion=completion,
    )

    captions = []
    sent_entities = []
    for _, kwargs in sender.calls:
        captions.extend(
            kwargs["caption"] if isinstance(kwargs["caption"], list)
            else [kwargs["caption"]]
        )
        sent_entities.extend(
            kwargs["formatting_entities"] if isinstance(kwargs["caption"], list)
            else [kwargs["formatting_entities"]]
        )
    expected = [source.message for source in sources]
    target = caption_index if caption_index is not None else 0
    separator = "\n\n" if expected[target] else ""
    expected[target] += (
        separator + f"{completion}\nSource: {source_url}"
    )
    assert captions == expected
    assert sum(caption.count("Source:") for caption in captions) == 1
    assert sum(caption.count("Completed:") for caption in captions) == 1
    if caption_index is not None:
        target_entities = sent_entities[caption_index]
        assert target_entities[0] is entities[0]
        blockquote = next(
            entity for entity in target_entities
            if isinstance(entity, types.MessageEntityBlockquote)
        )
        assert blockquote.offset == len(
            (caption + separator).encode("utf-16-le")
        ) // 2
        url_entity = next(
            entity for entity in target_entities
            if isinstance(entity, types.MessageEntityUrl)
        )
        assert url_entity.length == len(source_url.encode("utf-16-le")) // 2


@pytest.mark.asyncio
async def test_cached_media_with_legacy_suffix_is_migrated(tmp_path):
    reader = Reader()
    sender = Sender()
    copier = PostCopier(reader, sender, max_file_bytes=1024, media_dir=tmp_path)
    cache_dir = tmp_path / "123" / f"{42:020d}"
    cache_dir.mkdir(parents=True)
    legacy_path = cache_dir / "001_song_mp3"
    legacy_path.write_bytes(b"media-data")
    (cache_dir / "manifest.json").write_text(
        '{"complete": true, "message_ids": [42], '
        '"files": [{"name": "001_song_mp3", "size": 10, "media_id": "99"}]}',
        encoding="utf-8",
    )
    source = SimpleNamespace(
        id=42,
        grouped_id=None,
        message="caption",
        entities=None,
        file=SimpleNamespace(
            size=10, id=99, name="song_mp3", mime_type="audio/mpeg"
        ),
    )


    result = await copier.copy(source, SimpleNamespace(id=123), 1000, 1)

    assert result.cache_hit is True
    assert (cache_dir / "001_song.mp3").is_file()
    assert not legacy_path.exists()
    assert reader.downloads == 0


@pytest.mark.asyncio
async def test_next_file_download_overlaps_previous_file_upload(tmp_path):
    upload_started = asyncio.Event()
    second_download_started = asyncio.Event()

    class OverlappingReader(Reader):
        async def download_media(self, source, *, file, progress_callback=None):
            if source.id == 2:
                second_download_started.set()
                assert upload_started.is_set()
            return await super().download_media(
                source, file=file, progress_callback=progress_callback
            )

    class OverlappingSender(Sender):
        async def upload_file(
            self, file, *, file_size, file_name, progress_callback=None
        ):
            upload_started.set()
            await second_download_started.wait()
            if progress_callback:
                await progress_callback(file_size, file_size)
            return SimpleNamespace(name=file_name)

    reader = OverlappingReader()
    sender = OverlappingSender()
    copier = PostCopier(reader, sender, max_file_bytes=1024, media_dir=tmp_path)
    sources = [
        SimpleNamespace(
            id=index,
            grouped_id=999,
            message="",
            entities=None,
            file=SimpleNamespace(
                size=10, id=100 + index, name=f"part{index}.jpg", mime_type="image/jpeg"
            ),
        )
        for index in (1, 2)
    ]
    messages = []

    async def report(stage, *_):
        messages.append(stage)

    files, cached = await copier._copy_media(
        sources, SimpleNamespace(id=123), 456, 1, report
    )

    assert files == 2
    assert cached is False
    assert upload_started.is_set()
    assert second_download_started.is_set()
    assert sender.sends == 1
    assert any("Downloading" in message for message in messages)
    assert any("Uploading" in message for message in messages)
    sent_files = sender.calls[0][0][1]
    assert isinstance(sent_files, list)
    assert len(sent_files) == 2


@pytest.mark.asyncio
async def test_link_send_waits_for_previous_link_without_blocking_preparation(tmp_path):
    first_prepared = asyncio.Event()
    allow_first_send = asyncio.Event()
    second_prepared = asyncio.Event()
    sent = []

    class OrderedCopier(PostCopier):
        async def fetch(self, _link):
            return SimpleNamespace(id=123), SimpleNamespace(
                id=10,
                grouped_id=None,
                message="caption",
                entities=None,
                file=SimpleNamespace(size=10, id=99, name="sample.jpg"),
            )

        async def copy(
            self,
            post,
            peer,
            destination,
            reply_to,
            *,
            source_url=None,
            before_send=None,
            **_kwargs,
        ):
            first_link = source_url.endswith("/10")
            if first_link:
                first_prepared.set()
            else:
                await first_prepared.wait()
                second_prepared.set()
            if before_send:
                if first_link:
                    await allow_first_send.wait()
                await before_send()
            sent.append(source_url)
            return SimpleNamespace(posts=1, files=1, cache_hit=False)

    copier = OrderedCopier(Reader(), Sender(), max_file_bytes=1024, media_dir=tmp_path)
    router = BotRouter(SimpleNamespace(), copier, {123}, max_batch=500)

    class Status:
        async def edit(self, *_args, **_kwargs):
            pass

    class Event:
        chat_id = 123
        id = 1

        async def reply(self, *_args, **_kwargs):
            return Status()

    event = Event()
    router._schedule_links(
        event,
        ["https://t.me/example_source/10", "https://t.me/example_source/20"],
    )
    await asyncio.wait_for(second_prepared.wait(), timeout=1)
    assert sent == ["https://t.me/example_source/10"]

    allow_first_send.set()
    while len(sent) < 2:
        await asyncio.sleep(0)

    assert sent == [
        "https://t.me/example_source/10",
        "https://t.me/example_source/20",
    ]


def test_album_groups_keep_compatible_media_together():
    handles = [SimpleNamespace(name=f"part-{index}") for index in range(4)]
    sources = [
        SimpleNamespace(file=SimpleNamespace(mime_type=mime_type))
        for mime_type in (
            "image/jpeg",
            "video/mp4",
            "application/pdf",
            "application/zip",
        )
    ]

    groups = PostCopier._album_groups(handles, sources)

    assert [[index for index, _ in group] for group in groups] == [[0, 1], [2, 3]]


def test_progress_line_has_visual_progress_bar():
    assert PostCopier._progress_line("Uploading", 50, 100) == (
        "Uploading\n[█████░░░░░] 50% (0.0 / 0.0 MiB)"
    )


def test_cleanup_preview_and_confirmed_cleanup(tmp_path):
    copier = PostCopier(Reader(), Sender(), max_file_bytes=1024, media_dir=tmp_path)
    item = tmp_path / "123" / "00000000000000000042"
    item.mkdir(parents=True)
    (item / "sample.jpg").write_bytes(b"12345")
    (item / "manifest.json").write_text('{"complete": true}', encoding="utf-8")

    preview = copier.cleanup_preview()

    assert preview["complete"] == 1
    assert preview["bytes"] == len(b"12345") + len('{"complete": true}')
    assert item.exists()

    result = copier.cleanup([preview["items"][0]["path"]])

    assert result["removed"] == 1
    assert result["bytes"] == preview["bytes"]
    assert not item.exists()
