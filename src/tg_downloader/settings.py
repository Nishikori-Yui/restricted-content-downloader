from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from dotenv import load_dotenv


class ConfigurationError(ValueError):
    """Raised when a required setting is missing or malformed."""


@dataclass(frozen=True, slots=True)
class Settings:
    api_id: int
    api_hash: str
    bot_token: str
    user_session: str
    allowed_user_ids: frozenset[int]
    max_batch: int = 500
    max_file_bytes: int = 2 * 1024 * 1024 * 1024
    media_dir: Path = Path("downloads")
    proxy: dict[str, str | int | bool] | None = None

    @classmethod
    def from_environment(cls, env_file: Path | None = None) -> Settings:
        if env_file is None:
            env_file = Path.cwd() / ".env"
        load_dotenv(env_file, override=False)

        api_id = _positive_int("TG_API_ID")
        api_hash = _required("TG_API_HASH")
        bot_token = _required("TG_BOT_TOKEN")
        user_session = _required("TG_USER_SESSION")
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", bot_token):
            raise ConfigurationError("TG_BOT_TOKEN is not in Telegram bot-token format")

        raw_user_ids = _required("TG_ALLOWED_USER_IDS")
        try:
            allowed_user_ids = frozenset(
                int(part.strip()) for part in raw_user_ids.split(",") if part.strip()
            )
        except ValueError as exc:
            raise ConfigurationError(
                "TG_ALLOWED_USER_IDS must be comma-separated integers"
            ) from exc
        if not allowed_user_ids or any(user_id <= 0 for user_id in allowed_user_ids):
            raise ConfigurationError(
                "TG_ALLOWED_USER_IDS must contain positive Telegram user IDs"
            )

        max_batch = _optional_positive_int("TG_MAX_BATCH", 500)
        max_file_bytes = _optional_positive_int(
            "TG_MAX_FILE_BYTES", 2 * 1024 * 1024 * 1024
        )
        media_dir = Path(
            os.getenv("TG_MEDIA_DIR", "downloads").strip() or "downloads"
        ).expanduser()
        if media_dir.name in {"", ".", ".."}:
            raise ConfigurationError("TG_MEDIA_DIR must name a directory")
        proxy = parse_proxy_url(os.getenv("TG_PROXY_URL", ""))
        return cls(
            api_id=api_id,
            api_hash=api_hash,
            bot_token=bot_token,
            user_session=user_session,
            allowed_user_ids=allowed_user_ids,
            max_batch=max_batch,
            max_file_bytes=max_file_bytes,
            media_dir=media_dir,
            proxy=proxy,
        )


def parse_proxy_url(value: str) -> dict[str, str | int | bool] | None:
    value = value.strip()
    if not value:
        return None

    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme.casefold()
        if scheme == "socks5h":
            scheme = "socks5"
        if scheme not in {"socks5", "socks4", "http"}:
            raise ValueError
        if not parsed.hostname or parsed.port is None or parsed.port == 0:
            raise ValueError
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise ValueError
    except ValueError as exc:
        raise ConfigurationError(
            "TG_PROXY_URL must use socks5://, socks5h://, socks4://, or "
            "http:// with a hostname and port"
        ) from exc

    proxy: dict[str, str | int | bool] = {
        "proxy_type": scheme,
        "addr": parsed.hostname,
        "port": parsed.port,
        "rdns": True,
    }
    if parsed.username is not None:
        proxy["username"] = unquote(parsed.username)
    if parsed.password is not None:
        proxy["password"] = unquote(parsed.password)
    return proxy


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigurationError(f"Missing required setting: {name}")
    return value


def _positive_int(name: str) -> int:
    value = _required(name)
    try:
        number = int(value)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer") from exc
    if number <= 0:
        raise ConfigurationError(f"{name} must be positive")
    return number


def _optional_positive_int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    if not value:
        return default
    try:
        number = int(value)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer") from exc
    if number <= 0:
        raise ConfigurationError(f"{name} must be positive")
    return number
