"""Telegram Bot API client. Outcomes are classified like tg-gateway/delivery.py does.

  permanent  - Telegram refused the call, repeating it will not help;
  temporary  - the call did not take effect and may be repeated (429, 5xx, no connection);
  ambiguous  - the request may have reached Telegram (read timeout, broken response).
"""
from __future__ import annotations

import json
from typing import Any, Literal
from urllib.parse import quote

import httpx2

from ..config import TELEGRAM_HOST
from ..log_redaction import redact

Outcome = Literal["permanent", "temporary", "ambiguous"]

POLL_SECONDS = 50
_TIMEOUT = httpx2.Timeout(20.0, connect=10.0)
_FILE_TIMEOUT = httpx2.Timeout(30.0, connect=10.0)
_UPLOAD_TIMEOUT = httpx2.Timeout(120.0, connect=10.0)
_POLL_TIMEOUT = httpx2.Timeout(20.0, connect=10.0, read=POLL_SECONDS + 15.0)

# A refused call of the background upkeep: repeated rarely, the reason may go away.
_REFUSED_SECONDS = 3600

# The connection was never established, so the request did not leave the service.
_CONNECT_ERRORS = (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout)


class FileTooLarge(Exception):
    """The file does not fit into the limit, whatever size was declared."""


class TelegramError(Exception):
    """A failed call. The text never contains the token."""

    def __init__(self, outcome: Outcome, description: str, *, code: int | None = None, retry_after: int | None = None):
        super().__init__(f"{outcome}: {description}")
        self.outcome = outcome
        self.description = description
        self.code = code
        self.retry_after = retry_after

    def says(self, *phrases: str) -> bool:
        text = self.description.lower()
        return any(phrase in text for phrase in phrases)

    @property
    def upkeep_delay(self) -> int:
        """Seconds before the background upkeep may repeat the call; 0: at its next pass."""
        if self.code in (401, 404):
            # The token is wrong or revoked: nothing to wait for once the owner has replaced it.
            return 0
        return _REFUSED_SECONDS if self.outcome == "permanent" else self.retry_after or 0

    @property
    def thread_not_found(self) -> bool:
        return self.outcome == "permanent" and self.says("message thread not found", "topic_deleted")

    @property
    def message_not_found(self) -> bool:
        return self.outcome == "permanent" and self.says("message to edit not found", "message can't be edited")

    @property
    def not_modified(self) -> bool:
        return self.outcome == "permanent" and self.says("message is not modified")


def _error_from_response(status: int, data: dict[str, Any]) -> TelegramError:
    code = data.get("error_code")
    if not isinstance(code, int):
        code = status
    description = redact(str(data.get("description") or f"HTTP {status}"))
    if code == 429:
        parameters = data.get("parameters")
        retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
        return TelegramError(
            "temporary", description, code=code, retry_after=retry_after if isinstance(retry_after, int) else None
        )
    if code >= 500:
        return TelegramError("temporary", description, code=code)
    if code < 400:
        # Not an answer of the Bot API (a page of a proxy, a redirect): the call may have been executed.
        return TelegramError("ambiguous", description, code=code)
    return TelegramError("permanent", description, code=code)


class TelegramApi:
    def __init__(self, token: str, http: httpx2.AsyncClient) -> None:
        self._base = f"https://{TELEGRAM_HOST}/bot{token}"
        self._files = f"https://{TELEGRAM_HOST}/file/bot{token}"
        # The public part of the token.
        self.bot_id = token.split(":", 1)[0]
        self._http = http

    async def call(self, method: str, *, _timeout: httpx2.Timeout = _TIMEOUT, **params: Any) -> Any:
        body = {key: value for key, value in params.items() if value is not None}
        return await self._post(method, json=body, timeout=_timeout)

    async def send_document(self, name: str, content: bytes, **params: Any) -> Any:
        """A new file goes as a form, where every value is a text."""
        fields = {
            key: value if isinstance(value, str) else json.dumps(value) for key, value in params.items() if value is not None
        }
        files = {"document": (name, content, "application/octet-stream")}
        return await self._post("sendDocument", data=fields, files=files, timeout=_UPLOAD_TIMEOUT)

    async def _post(self, method: str, **request: Any) -> Any:
        try:
            response = await self._http.post(f"{self._base}/{method}", **request)
        except httpx2.RequestError as error:
            outcome: Outcome = "temporary" if isinstance(error, _CONNECT_ERRORS) else "ambiguous"
            # `from None`: the original exception holds the request URL with the token.
            raise TelegramError(outcome, redact(f"{type(error).__name__}: {error}")) from None
        try:
            data = response.json()
        except ValueError:
            data = {}
        if isinstance(data, dict) and data.get("ok"):
            return data.get("result")
        raise _error_from_response(response.status_code, data if isinstance(data, dict) else {})

    async def download(self, file_id: str, limit: int) -> bytes:
        """A file in memory, at most `limit` bytes. Its address holds the token and does not leave this method."""
        try:
            file = await self.call("getFile", file_id=file_id)
        except TelegramError as error:
            if error.says("file is too big"):
                raise FileTooLarge from None
            raise
        path = file.get("file_path") if isinstance(file, dict) else None
        if not path:
            raise TelegramError("temporary", "getFile gave no path")
        content = bytearray()
        try:
            async with self._http.stream("GET", f"{self._files}/{quote(str(path))}", timeout=_FILE_TIMEOUT) as response:
                if response.status_code != 200:
                    raise _error_from_response(response.status_code, {})
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > limit:
                        raise FileTooLarge
                    content += chunk
        except httpx2.RequestError as error:
            raise TelegramError("temporary", redact(f"{type(error).__name__}: {error}")) from None
        return bytes(content)

    async def get_updates(self, offset: int | None) -> list[dict[str, Any]]:
        return await self.call(
            "getUpdates",
            _timeout=_POLL_TIMEOUT,
            offset=offset,
            timeout=POLL_SECONDS,
            allowed_updates=["message", "callback_query", "stopped_message_generation"],
        )
