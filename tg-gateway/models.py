from __future__ import annotations
import re
from typing import Any
from pydantic import BaseModel, Field, field_validator

SEND_ACTIONS   = {"send", "send_interactive", "send_portal_feedback"}
EDIT_ACTIONS   = {"edit", "edit_interactive"}
DELETE_ACTIONS = {"delete"}
CHAT_ACTIONS   = {"typing"}
ALL_ACTIONS    = SEND_ACTIONS | EDIT_ACTIONS | DELETE_ACTIONS | CHAT_ACTIONS

_IDEMPOTENCY_KEY_RE = re.compile(r"[A-Za-z0-9:._-]{1,200}")

# Universal format → Telegram parse_mode
_FORMAT_TO_TG: dict[str, str | None] = {
    "html":     "HTML",
    "markdown": "Markdown",
    "plain":    None,
}


class Button(BaseModel):
    label: str
    value: str = ""
    url: str | None = None


class DispatchRequest(BaseModel):
    action:       str
    bot_token:    str
    tenant_id:    str | None = None
    recipient_id: str                           # platform-agnostic chat/channel/user ID
    text:         str | None = None
    format:       str = "html"                  # html | markdown | plain
    message_id:   int | None = None
    reply_to_message_id: int | None = None      # send actions: reply to this message
    buttons:      list[list[Button]] = []       # [[{label, value}, ...], ...]
    request_id:   int | None = None
    approval_id:  str | None = None
    # Send actions only: the same key never produces a second Telegram message.
    idempotency_key: str | None = None

    @field_validator("idempotency_key")
    @classmethod
    def _validate_idempotency_key(cls, v: str | None) -> str | None:
        if v is not None and not _IDEMPOTENCY_KEY_RE.fullmatch(v):
            raise ValueError("idempotency_key must match [A-Za-z0-9:._-]{1,200}")
        return v

    @field_validator("action")
    @classmethod
    def _validate_action(cls, v: str) -> str:
        if v not in ALL_ACTIONS:
            raise ValueError(f"Unknown action '{v}'. Known: {sorted(ALL_ACTIONS)}")
        return v

    def tg_recipient(self) -> int:
        """Convert universal recipient_id (str) to Telegram chat_id (int)."""
        return int(self.recipient_id)

    def tg_parse_mode(self) -> str | None:
        """Convert universal format to Telegram parse_mode."""
        return _FORMAT_TO_TG.get(self.format.lower(), "HTML")

    def tg_keyboard(self) -> list[list[dict[str, Any]]]:
        """Convert universal buttons to Telegram inline_keyboard format."""
        result = []
        for row in self.buttons:
            tg_row = []
            for btn in row:
                if btn.url:
                    tg_row.append({"text": btn.label, "url": btn.url})
                else:
                    tg_row.append({"text": btn.label, "callback_data": btn.value})
            result.append(tg_row)
        return result


class WebhookSetRequest(BaseModel):
    bot_token: str
    webhook_url: str | None = None
    allowed_updates: list[str] | None = None


class WebhookDeleteRequest(BaseModel):
    bot_token: str
    drop_pending_updates: bool = True


class BotCommandItem(BaseModel):
    command: str
    description: str


class CommandsSetRequest(BaseModel):
    bot_token: str
    commands: list[BotCommandItem]


class DescriptionSetRequest(BaseModel):
    bot_token: str
    description: str = Field(max_length=512)
    short_description: str = Field(max_length=120)


class MenuButtonSetRequest(BaseModel):
    bot_token: str
    text: str = Field(min_length=1, max_length=64)
    url: str

    @field_validator("url")
    @classmethod
    def _https_only(cls, v: str) -> str:
        v = v.strip()
        if not v.startswith("https://") or len(v) <= len("https://"):
            raise ValueError("url must be an https:// URL")
        return v
