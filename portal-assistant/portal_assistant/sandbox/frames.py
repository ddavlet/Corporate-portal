"""Client side of the frames the containers of the sandbox speak. The protocol is described in shell/server.py.

The other side is not trusted: sizes, fields and types of its answers are checked, and whatever is wrong
ends as `error` with a text for the model.
"""
from __future__ import annotations

import asyncio
import json
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

JSON_LIMIT = 1024 * 1024
FILE_LIMIT = 20 * 1024 * 1024

_ERROR_CHARS = 500


class FrameClient:
    """One connection per operation. `name` is how the texts call the container."""

    def __init__(
        self, path: Path, name: str, *, error: Callable[[str], Exception], unavailable: Callable[[], Exception]
    ) -> None:
        self._path = path
        self._name = name
        self._error = error
        self._unavailable = unavailable

    @property
    def broken(self) -> Exception:
        return self._error(f"The {self._name} gave a broken answer: the result is unknown.")

    async def exchange(
        self,
        request: dict[str, Any],
        fields: dict[str, tuple[type, ...]],
        *,
        seconds: float,
        data: bytes | None = None,
        gives_data: bool = False,
    ) -> tuple[dict[str, Any], bytes]:
        body = json.dumps(request).encode()
        if len(body) > JSON_LIMIT:
            raise self._error("The request is too long.")
        try:
            async with asyncio.timeout(seconds):
                reader, writer = await self._connect()
                try:
                    for frame in (body,) if data is None else (body, data):
                        writer.write(len(frame).to_bytes(4) + frame)
                        await writer.drain()
                    answer = self._checked(await self._read_frame(reader, JSON_LIMIT), fields)
                    return answer, await self._read_frame(reader, FILE_LIMIT) if gives_data else b""
                finally:
                    # Not close(): it would first send what is left.
                    writer.transport.abort()
        except TimeoutError:
            raise self._error(f"The {self._name} did not answer in time: the result is unknown.") from None
        except (OSError, asyncio.IncompleteReadError):
            raise self._error(f"The connection to the {self._name} was lost: the result is unknown.") from None

    async def _connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            # lstat: the volume belongs to the other container, and a link in it could lead anywhere.
            if not stat.S_ISSOCK(self._path.lstat().st_mode):
                raise self._unavailable()
            return await asyncio.open_unix_connection(self._path)
        except OSError:
            raise self._unavailable() from None

    async def _read_frame(self, reader: asyncio.StreamReader, limit: int) -> bytes:
        size = int.from_bytes(await reader.readexactly(4))
        if size > limit:
            raise self.broken
        return await reader.readexactly(size)

    def _checked(self, frame: bytes, fields: dict[str, tuple[type, ...]]) -> dict[str, Any]:
        try:
            answer = json.loads(frame)
        except (ValueError, RecursionError):
            raise self.broken from None
        if not isinstance(answer, dict):
            raise self.broken
        if set(answer) == {"ok", "error"} and answer["ok"] is False and isinstance(answer["error"], str):
            raise self._error(f"The {self._name} refused: {clean(answer['error'][:_ERROR_CHARS])}")
        if set(answer) != {"ok", *fields} or answer["ok"] is not True:
            raise self.broken
        # Not isinstance(): True is an int as well.
        if any(type(answer[name]) not in kinds for name, kinds in fields.items()):
            raise self.broken
        return answer


def clean(text: str) -> str:
    """Halves of surrogate pairs and zero characters do not go into the database or to the model."""
    return text.encode("utf-8", "replace").decode("utf-8").replace("\0", "\ufffd")
