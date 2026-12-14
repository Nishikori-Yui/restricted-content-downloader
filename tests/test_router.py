from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from telethon.tl import types

from tg_downloader.router import HELP_TEXT, BotRouter


def test_help_explains_link_lists_and_id_ranges_separately():
    help_text = HELP_TEXT.format(max_batch=500)

    assert "/dl <URL ...>" in help_text
    assert "in link order" in help_text
    assert "/bdl <first URL> <last URL>" in help_text
    assert "up to 500 posts" in help_text
    assert "/cancel stops transfers in this chat" in help_text
    assert "/killall stops transfers across all chats" in help_text


def test_help_command_entities_cover_commands_without_usage_placeholders():
    text = "🌙 " + HELP_TEXT.format(max_batch=500)
    entities = BotRouter._help_command_entities(text)
    commands = [
        text.encode("utf-16-le")[entity.offset * 2:(entity.offset + entity.length) * 2]
        .decode("utf-16-le")
        for entity in entities
    ]

    assert all(isinstance(entity, types.MessageEntityBotCommand) for entity in entities)
    assert commands[:3] == ["/dl", "/dl", "/bdl"]
    assert all("<" not in command and " " not in command for command in commands)


@pytest.mark.asyncio
async def test_help_reply_marks_only_command_names_as_clickable():
    replies = []

    class Event:
        is_private = True
        sender_id = 123
        raw_text = "/help"
        chat_id = 123

        async def reply(self, text, **kwargs):
            replies.append((text, kwargs))

    router = BotRouter(Mock(), Mock(), {123}, max_batch=500)

    await router.handle(Event())

    text, kwargs = replies[0]
    assert kwargs["parse_mode"] is None
    assert all(isinstance(entity, types.MessageEntityBotCommand) for entity in kwargs[
        "formatting_entities"
    ])
    dl_command = next(
        entity
        for entity in kwargs["formatting_entities"]
        if text[entity.offset:entity.offset + entity.length] == "/dl"
    )
    assert text[dl_command.offset + dl_command.length:][:10] == " <URL ...>"


def test_format_id_list_compresses_consecutive_ranges():
    assert BotRouter._format_id_list([13, 11, 12, 18, 20, 19]) == "11–13, 18–20"


def test_readable_bytes_uses_binary_units():
    assert BotRouter._readable_bytes(1024 * 1024) == "1.0 MB"


@pytest.mark.asyncio
async def test_dl_schedules_each_link_separately():
    router = BotRouter(Mock(), Mock(), {123}, max_batch=500)
    scheduled = []

    def capture_scheduled_task(_event, task):
        scheduled.append(task)
        task.close()

    router._schedule = capture_scheduled_task
    event = SimpleNamespace(
        raw_text="/dl https://t.me/channel/10 https://t.me/channel/20",
        message=SimpleNamespace(entities=None),
    )

    await router._start_single(
        event, "https://t.me/channel/10 https://t.me/channel/20"
    )

    assert len(scheduled) == 2


@pytest.mark.asyncio
async def test_bare_message_schedules_each_link_separately():
    router = BotRouter(Mock(), Mock(), {123}, max_batch=500)
    router._schedule_links = Mock()
    event = SimpleNamespace(
        is_private=True,
        sender_id=123,
        raw_text="https://t.me/channel/10 https://t.me/channel/20",
        message=SimpleNamespace(entities=None),
    )

    await router.handle(event)

    router._schedule_links.assert_called_once_with(
        event, ["https://t.me/channel/10", "https://t.me/channel/20"]
    )


@pytest.mark.asyncio
async def test_progress_includes_source_link_and_visual_progress():
    edits = []

    async def edit(text, **kwargs):
        edits.append((text, kwargs))

    status = SimpleNamespace(edit=edit)
    report = BotRouter._progress_reporter(
        status, prefix="https://t.me/example_source/100"
    )

    await report("Downloading file 2/3", 50, 100)

    assert len(edits) == 1
    text, kwargs = edits[0]
    assert "https://t.me/example_source/100" in text
    assert "Downloading file 2/3" in text
    assert "[█████░░░░░] 50%" in text
    blockquote, url = kwargs["formatting_entities"]
    assert isinstance(blockquote, types.MessageEntityBlockquote)
    assert blockquote.length == len(text.encode("utf-16-le")) // 2
    assert isinstance(url, types.MessageEntityUrl)
    assert text.encode("utf-16-le")[url.offset * 2:(url.offset + url.length) * 2].decode(
        "utf-16-le"
    ) == "https://t.me/example_source/100"


@pytest.mark.asyncio
async def test_successful_transfer_deletes_status_and_keeps_it_quoted_during_work():
    class Copier:
        async def fetch(self, _link):
            return object(), object()

        async def copy(
            self,
            _source,
            _peer,
            _destination,
            _reply_to,
            *,
            progress,
            source_url,
            before_send,
        ):
            assert source_url == "https://t.me/example_source/100"
            await progress("Downloading file 1/1", 50, 100)
            return SimpleNamespace(posts=1, files=1, cache_hit=False)

    class Status:
        def __init__(self):
            self.edits = []
            self.deleted = False

        async def edit(self, text, **kwargs):
            self.edits.append((text, kwargs))

        async def delete(self):
            self.deleted = True

    class Event:
        chat_id = 123
        id = 456

        def __init__(self):
            self.status = Status()

        async def reply(self, *_args, **_kwargs):
            return self.status

    router = BotRouter(SimpleNamespace(), Copier(), {123}, max_batch=500)
    event = Event()

    await router._copy_one(event, "https://t.me/example_source/100")

    assert event.status.deleted
    assert event.status.edits
    assert all(
        isinstance(kwargs["formatting_entities"][0], types.MessageEntityBlockquote)
        for _, kwargs in event.status.edits
    )
    assert not any("Completed:" in text for text, _ in event.status.edits)


@pytest.mark.asyncio
async def test_status_cleanup_failure_does_not_fail_completed_transfer():
    class Status:
        async def delete(self):
            raise RuntimeError("status cleanup unavailable")

    await BotRouter._delete_status(Status())
