"""Client of the shell container. The protocol is described in shell/server.py.

A command can take over the server, so every answer is untrusted: sizes, fields and types are checked,
and whatever is wrong ends as ShellError with a text for the model.
"""
from __future__ import annotations

import asyncio
import json
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SOCKET = Path("/run/portal-assistant-shell/shell.sock")

JSON_LIMIT = 1024 * 1024
FILE_LIMIT = 20 * 1024 * 1024
OUTPUT_LIMIT = 100 * 1024
MAX_SECONDS = 120

# The mark in the middle of a cut output.
_MARK_CHARS = 200
_ERROR_CHARS = 500
_IO_SECONDS = 30

_BROKEN = "The shell gave a broken answer: the result is unknown."


class ShellError(Exception):
    """The operation did not succeed; the text is for the model."""


class ShellUnavailable(ShellError):
    def __init__(self) -> None:
        super().__init__("The shell is not available now. Go on without it, or try again later.")


@dataclass(frozen=True)
class CommandResult:
    output: str
    # None: the time was over and the command was stopped.
    exit_code: int | None


class ShellClient:
    def __init__(self, path: Path = SOCKET) -> None:
        self._path = path
        # In the order of the calls: a file that is taken after a command is the one the command has written.
        # The wait for a neighbour does not count as time of the operation.
        self._one_at_a_time = asyncio.Lock()

    async def run(self, command: str, seconds: int = MAX_SECONDS) -> CommandResult:
        """A cancelled call closes the connection, and the server stops the command."""
        request = {"op": "run", "command": command, "timeout": seconds}
        async with self._one_at_a_time:
            answer, _ = await self._exchange(
                request, {"output": (str,), "exit_code": (int, type(None))}, seconds=seconds + _IO_SECONDS
            )
        if len(answer["output"]) > OUTPUT_LIMIT + _MARK_CHARS:
            raise ShellError(_BROKEN)
        return CommandResult(_clean(answer["output"]), answer["exit_code"])

    async def put_file(self, name: str, data: bytes) -> None:
        if len(data) > FILE_LIMIT:
            raise ShellError(f"The file is larger than {FILE_LIMIT // 1024 // 1024} MB.")
        async with self._one_at_a_time:
            await self._exchange({"op": "put_file", "name": name}, {}, data=data)

    async def get_file(self, path: str) -> bytes:
        async with self._one_at_a_time:
            _, data = await self._exchange({"op": "get_file", "path": path}, {}, gives_data=True)
        return data

    async def _exchange(
        self,
        request: dict[str, Any],
        fields: dict[str, tuple[type, ...]],
        *,
        data: bytes | None = None,
        gives_data: bool = False,
        seconds: int = _IO_SECONDS,
    ) -> tuple[dict[str, Any], bytes]:
        body = json.dumps(request).encode()
        if len(body) > JSON_LIMIT:
            raise ShellError("The text is too long: write large data with write_file.")
        try:
            async with asyncio.timeout(seconds):
                reader, writer = await self._connect()
                try:
                    for frame in (body,) if data is None else (body, data):
                        writer.write(len(frame).to_bytes(4) + frame)
                        await writer.drain()
                    answer = _checked(await _read_frame(reader, JSON_LIMIT), fields)
                    return answer, await _read_frame(reader, FILE_LIMIT) if gives_data else b""
                finally:
                    # Not close(): it would first send what is left.
                    writer.transport.abort()
        except TimeoutError:
            raise ShellError("The shell did not answer in time: the result is unknown.") from None
        except (OSError, asyncio.IncompleteReadError):
            raise ShellError("The connection to the shell was lost: the result is unknown.") from None

    async def _connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            # lstat: the volume belongs to the shell, and a link in it could lead anywhere.
            if not stat.S_ISSOCK(self._path.lstat().st_mode):
                raise ShellUnavailable
            return await asyncio.open_unix_connection(self._path)
        except OSError:
            raise ShellUnavailable from None


async def _read_frame(reader: asyncio.StreamReader, limit: int) -> bytes:
    size = int.from_bytes(await reader.readexactly(4))
    if size > limit:
        raise ShellError(_BROKEN)
    return await reader.readexactly(size)


def _checked(frame: bytes, fields: dict[str, tuple[type, ...]]) -> dict[str, Any]:
    try:
        answer = json.loads(frame)
    except (ValueError, RecursionError):
        raise ShellError(_BROKEN) from None
    if not isinstance(answer, dict):
        raise ShellError(_BROKEN)
    if set(answer) == {"ok", "error"} and answer["ok"] is False and isinstance(answer["error"], str):
        raise ShellError(f"The shell refused: {_clean(answer['error'][:_ERROR_CHARS])}")
    if set(answer) != {"ok", *fields} or answer["ok"] is not True:
        raise ShellError(_BROKEN)
    # Not isinstance(): True is an int as well.
    if any(type(answer[name]) not in kinds for name, kinds in fields.items()):
        raise ShellError(_BROKEN)
    return answer


def _clean(text: str) -> str:
    """Halves of surrogate pairs and zero characters do not go into the database or to the model."""
    return text.encode("utf-8", "replace").decode("utf-8").replace("\0", "\ufffd")
