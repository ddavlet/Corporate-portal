"""Service configuration from environment variables. Values of secrets never appear in repr or errors."""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

TIMEZONE = "Asia/Tashkent"
EFFORTS = ("low", "medium", "high", "xhigh", "max")

DEFAULT_MODEL = "claude-opus-5-6"
DEFAULT_EFFORT = "medium"

PORTAL_MCP_URL = "https://app.kolberg.uz/mcp"
# Tool prefix -> read-only SQL server (postgres-mcp behind Basic Auth).
SQL_MCP_URLS = {
    "portal_db": "https://postgres-mcp.kolberg.uz/sse",
    "telegram_db": "https://postgres-mcp-tg.kolberg.uz/sse",
    "invest_db": "https://postgres-mcp-invest.kolberg.uz/sse",
}

TELEGRAM_HOST = "api.telegram.org"
ANTHROPIC_HOST = "api.anthropic.com"
# Not in ALLOWED_HOSTS: only the client of speech recognition may talk to it.
ELEVENLABS_HOST = "api.elevenlabs.io"

ELEVENLABS_KEY = "PORTAL_ASSISTANT_ELEVENLABS_API_KEY"

# The only hosts the brain may talk to.
ALLOWED_HOSTS = frozenset(
    {TELEGRAM_HOST, ANTHROPIC_HOST, str(urlsplit(PORTAL_MCP_URL).hostname)}
    | {str(urlsplit(url).hostname) for url in SQL_MCP_URLS.values()}
)


class ConfigError(Exception):
    """Configuration is incomplete or invalid; the message names variables, never values."""


@dataclass(frozen=True)
class Config:
    telegram_token: str = field(repr=False)
    owner_id: int = field(repr=False)
    anthropic_api_key: str = field(repr=False)
    sql_user: str = field(repr=False)
    sql_password: str = field(repr=False)
    # Optional: without it the service works and voice messages are refused.
    elevenlabs_api_key: str = field(default="", repr=False)
    model: str = DEFAULT_MODEL
    effort: str = DEFAULT_EFFORT
    data_dir: Path = Path("/data")
    auth_dir: Path = Path("/auth")

    @property
    def secrets(self) -> tuple[str, ...]:
        return (self.telegram_token, self.anthropic_api_key, self.sql_password, self.elevenlabs_api_key)


def load_config(env: Mapping[str, str] | None = None) -> Config:
    source = os.environ if env is None else env

    def read(name: str) -> str:
        return (source.get(name) or "").strip()

    required = {
        "telegram_token": "PORTAL_ASSISTANT_TELEGRAM_BOT_TOKEN",
        "owner_id": "PORTAL_ASSISTANT_OWNER_TELEGRAM_ID",
        "anthropic_api_key": "PORTAL_ASSISTANT_ANTHROPIC_API_KEY",
        "sql_user": "PORTAL_ASSISTANT_POSTGRES_MCP_USER",
        "sql_password": "PORTAL_ASSISTANT_POSTGRES_MCP_PASSWORD",
    }
    missing = [name for name in required.values() if not read(name)]
    if missing:
        raise ConfigError("Не заданы переменные: " + ", ".join(missing))

    owner = read(required["owner_id"])
    if not owner.isascii() or not owner.isdigit() or int(owner) <= 0:
        # A group id is negative: the assistant serves one private chat only.
        raise ConfigError(f"{required['owner_id']}: нужен числовой Telegram ID владельца")

    effort = read("PORTAL_ASSISTANT_EFFORT") or DEFAULT_EFFORT
    if effort not in EFFORTS:
        raise ConfigError("PORTAL_ASSISTANT_EFFORT: допустимо " + ", ".join(EFFORTS))

    return Config(
        telegram_token=read(required["telegram_token"]),
        owner_id=int(owner),
        anthropic_api_key=read(required["anthropic_api_key"]),
        sql_user=read(required["sql_user"]),
        sql_password=read(required["sql_password"]),
        elevenlabs_api_key=read(ELEVENLABS_KEY),
        model=read("PORTAL_ASSISTANT_MODEL") or DEFAULT_MODEL,
        effort=effort,
        data_dir=Path(read("PORTAL_ASSISTANT_DATA_DIR") or "/data"),
        auth_dir=Path(read("PORTAL_ASSISTANT_AUTH_DIR") or "/auth"),
    )
