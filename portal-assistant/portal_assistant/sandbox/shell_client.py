"""Client of the shell container. The protocol is described in shell/server.py.

A command can take over the server, so every answer is untrusted, see frames.py.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from .frames import FILE_LIMIT, JSON_LIMIT, FrameClient, clean

SOCKET = Path("/run/portal-assistant-shell/shell.sock")

OUTPUT_LIMIT = 100 * 1024
MAX_SECONDS = 120

# The mark in the middle of a cut output.
_MARK_CHARS = 200
_IO_SECONDS = 30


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
        self._frames = FrameClient(path, "shell", error=ShellError, unavailable=ShellUnavailable)
        # In the order of the calls: a file that is taken after a command is the one the command has written.
        # The wait for a neighbour does not count as time of the operation.
        self._one_at_a_time = asyncio.Lock()

    async def run(self, command: str, seconds: int = MAX_SECONDS) -> CommandResult:
        """A cancelled call closes the connection, and the server stops the command."""
        if len(command) >= JSON_LIMIT:
            raise ShellError("The text is too long: write large data with write_file.")
        request = {"op": "run", "command": command, "timeout": seconds}
        async with self._one_at_a_time:
            answer, _ = await self._frames.exchange(
                request, {"output": (str,), "exit_code": (int, type(None))}, seconds=seconds + _IO_SECONDS
            )
        if len(answer["output"]) > OUTPUT_LIMIT + _MARK_CHARS:
            raise self._frames.broken
        return CommandResult(clean(answer["output"]), answer["exit_code"])

    async def put_file(self, name: str, data: bytes) -> None:
        if len(data) > FILE_LIMIT:
            raise ShellError(f"The file is larger than {FILE_LIMIT // 1024 // 1024} MB.")
        async with self._one_at_a_time:
            await self._frames.exchange({"op": "put_file", "name": name}, {}, data=data, seconds=_IO_SECONDS)

    async def get_file(self, path: str) -> bytes:
        async with self._one_at_a_time:
            _, data = await self._frames.exchange(
                {"op": "get_file", "path": path}, {}, gives_data=True, seconds=_IO_SECONDS
            )
        return data
