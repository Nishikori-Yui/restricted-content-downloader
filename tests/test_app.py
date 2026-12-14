from pathlib import Path
from types import SimpleNamespace

import pytest

from tg_downloader import app


@pytest.mark.asyncio
async def test_clients_sleep_through_flood_waits_up_to_configured_threshold(
    tmp_path, monkeypatch
):
    created_clients = []
    requests = []

    class FakeClient:
        def __init__(self, _session, _api_id, _api_hash, **kwargs):
            self.options = kwargs
            self.is_bot = kwargs["device_model"].endswith("Bot")
            self.connected = False
            created_clients.append(self)

        async def connect(self):
            self.connected = True

        async def is_user_authorized(self):
            return True

        async def get_me(self):
            return SimpleNamespace(bot=self.is_bot, username="example_bot")

        async def start(self, *, bot_token):
            self.connected = True

        async def run_until_disconnected(self):
            pass

        def add_event_handler(self, *_args):
            pass

        def is_connected(self):
            return self.connected

        async def disconnect(self):
            self.connected = False

        async def __call__(self, request):
            requests.append(request)

    monkeypatch.setattr(app, "TelegramClient", FakeClient)
    monkeypatch.setattr(app, "StringSession", lambda value=None: value or "bot-session")
    settings = SimpleNamespace(
        user_session="user-session",
        api_id=1,
        api_hash="hash",
        bot_token="token",
        proxy={"proxy_type": "socks5", "addr": "127.0.0.1", "port": 7897},
        max_file_bytes=1024,
        media_dir=Path(tmp_path / "media"),
        allowed_user_ids=frozenset({1}),
        max_batch=10,
    )

    await app.run(settings)

    assert len(created_clients) == 2
    command_request = next(
        request
        for request in requests
        if isinstance(request, app.functions.bots.SetBotCommandsRequest)
    )
    assert [command.command for command in command_request.commands] == [
        "start", "help", "dl", "bdl", "status", "cancel", "killall",
        "stats", "logs", "cleanup",
    ]
    assert all(
        client.options["proxy"] == settings.proxy for client in created_clients
    )
    assert all(
        client.options["flood_sleep_threshold"]
        == app.FLOOD_SLEEP_THRESHOLD_SECONDS
        for client in created_clients
    )
