"""Tools of the shell: calculations, the copy of the portal code and files for the owner.

They are always offered, whatever the shell is doing: a change of the tools would drop the cache of the
epoch. Without the shell a call is an error the model can explain.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from ..portal.mcp_client import RESULT_LIMIT, ToolResult
from ..storage.db import Database
from ..telegram.outbox import Outbox
from ..telegram.render import document
from .files import Files, FilesError, clean_name
from .shell_client import FILE_LIMIT, MAX_SECONDS, ShellClient, ShellError

logger = logging.getLogger(__name__)

_LIMIT_MB = FILE_LIMIT // 1024 // 1024


def _tool(name: str, description: str, required: list[str], /, **properties: str) -> dict[str, Any]:
    fields = {field: {"type": "string", "description": text} for field, text in properties.items()}
    schema = {"type": "object", "properties": fields, "required": required, "additionalProperties": False}
    return {"name": name, "description": description, "input_schema": schema}


_OFFERS = [
    _tool(
        "run_shell",
        f"Run a bash command in an isolated container, in the folder /work, for at most {MAX_SECONDS} seconds. It has "
        "Python 3.12 with openpyxl, ripgrep and a read-only copy of the portal code in /code; no network and no access to the portal. "
        "Returns the exit code and the output, of a long one the beginning and the end. Nothing keeps running after the command, "
        "and its temporary files are removed.",
        ["command"],
        command="Text for bash -c",
    ),
    _tool(
        "write_file",
        f"Write a text file into /work, up to {_LIMIT_MB} MB, in place of a file with the same name. Use it for data and "
        "scripts instead of quoting them in a command.",
        ["name", "content"],
        name="File name without folders",
        content="The whole text of the file",
    ),
    _tool(
        "send_file",
        f"Send a file from /work to the owner as a document in this chat, up to {_LIMIT_MB} MB. Only when he asked for a file "
        "or agreed to get one.",
        ["path"],
        path="Path inside /work; the name of the file is what the owner sees",
        caption="Short text under the file, in Russian",
    ),
]


class _WrongCall(Exception):
    pass


class SandboxTools:
    offers = _OFFERS

    def __init__(self, db: Database, shell: ShellClient, files: Files, outbox: Outbox) -> None:
        self._db = db
        self._shell = shell
        self._files = files
        self._outbox = outbox

    async def call(self, name: str, arguments: dict[str, Any], *, key: str, turn_id: int) -> ToolResult:
        try:
            values = _checked(name, arguments)
            match name:
                case "run_shell":
                    return await self._run(**values)
                case "write_file":
                    return await self._write(**values)
                case _:
                    return await self._send(**values, key=key, turn_id=turn_id)
        except (_WrongCall, ShellError, FilesError) as error:
            return ToolResult(str(error), True)

    async def keep_whole(self, result: ToolResult, call_id: int) -> ToolResult:
        """A result that is cut for the model goes to /work as a whole, if the shell can take it."""
        if result.is_error or len(result.full_text) <= RESULT_LIMIT:
            return result
        name = f"result_{call_id}.txt"
        try:
            await self._shell.put_file(name, result.full_text.encode("utf-8", "replace"))
        except ShellError as error:
            logger.info("the whole result is not kept: %s", error)
            return result
        return replace(result, text=f"{result.text}\n[the whole result is in /work/{name}, read it with run_shell]")

    async def _run(self, command: str) -> ToolResult:
        result = await self._shell.run(command)
        output = _without_middle(result.output)
        if result.exit_code is None:
            return ToolResult(f"Stopped: the command took more than {MAX_SECONDS} seconds.\n{output}", True)
        return ToolResult(f"exit code: {result.exit_code}\n{output}")

    async def _write(self, name: str, content: str) -> ToolResult:
        await self._shell.put_file(name, content.encode("utf-8", "replace"))
        return ToolResult(f"Saved: /work/{name}")

    async def _send(self, path: str, caption: str = "", *, key: str, turn_id: int) -> ToolResult:
        """`key` is the id of the call: the same call after a restart sends nothing new."""
        source = f"send_file:{key}"
        name = clean_name(path)
        if self._db.one("SELECT 1 FROM outbox WHERE dedupe_key = ?", (source,)) is None:
            data = await self._shell.get_file(path)
            if not data:
                raise _WrongCall("The file is empty, Telegram does not take such files.")
            turn = self._db.one("SELECT topic_id FROM turns WHERE id = ?", (turn_id,))
            with self._db.transaction():
                stored_as = self._files.save(name, data, source)
                self._outbox.put(source, document(stored_as, name, caption), topic_id=turn["topic_id"] if turn else None)
        return ToolResult(f"«{name}» is on its way to the owner.")


def _without_middle(text: str) -> str:
    """Unlike cut(), keeps the end: the error of a command is there."""
    skipped = len(text) - RESULT_LIMIT
    if skipped <= 0:
        return text
    half = RESULT_LIMIT // 2
    # «At least»: the shell could have left out a part of the middle already.
    return f"{text[:half]}\n[... at least {skipped} characters are left out here ...]\n{text[-half:]}"


def _checked(tool: str, arguments: dict[str, Any]) -> dict[str, str]:
    schema = next((offer["input_schema"] for offer in _OFFERS if offer["name"] == tool), None)
    if schema is None:
        raise _WrongCall("There is no such tool.")
    values = {name: value for name, value in arguments.items() if value is not None}
    wrong = [name for name, value in values.items() if name not in schema["properties"] or not isinstance(value, str)]
    missing = [name for name in schema["required"] if name not in values]
    if wrong or missing:
        raise _WrongCall(
            f"The call was not executed: check {', '.join(wrong + missing)}. "
            f"Parameters, all of them strings: {', '.join(schema['properties'])}; required: {', '.join(schema['required'])}."
        )
    return values
