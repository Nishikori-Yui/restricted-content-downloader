from pathlib import Path
from types import SimpleNamespace

import pytest

from tg_downloader.transfers import PostCopier


class Reader:
    def __init__(self):
        self.downloads = 0

    async def download_media(self, source, *, file, progress_callback=None):
        self.downloads += 1
        path = Path(file) / source.file.name
        path.write_bytes(b"media-data")
        if progress_callback:
            await progress_callback(len(b"media-data"), len(b"media-data"))
        return str(path)


class Sender:
    def __init__(self):
        self.sends = 0
        self.calls = []

    async def send_file(self, *args, **kwargs):
        self.sends += 1
        self.calls.append((args, kwargs))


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

    sent_path = Path(sender.calls[0][0][1])
    assert sent_path.name == "001_song.mp3"
    assert sent_path.is_file()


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
