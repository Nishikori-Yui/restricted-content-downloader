from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tg_downloader.router import BotRouter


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

    async def edit(text, **_kwargs):
        edits.append(text)

    status = SimpleNamespace(edit=edit)
    report = BotRouter._progress_reporter(
        status, prefix="https://t.me/example_source/100"
    )

    await report("Downloading file 2/3", 50, 100)

    assert len(edits) == 1
    assert "https://t.me/example_source/100" in edits[0]
    assert "Downloading file 2/3" in edits[0]
    assert "[█████░░░░░] 50%" in edits[0]
