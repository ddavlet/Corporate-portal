"""Portal MCP over https with the owner's token. A connection is opened per request.

Nothing here raises to the model loop except ToolsUnavailable from list_tools(): a failed call is
a result with an error, the conversation goes on.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx2
from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client
from mcp.types import INVALID_PARAMS, METHOD_NOT_FOUND

from ..http_client import build_http_client
from ..log_redaction import redact
from .oauth import LoginRequired, PortalAuth, PortalUnreachable

logger = logging.getLogger(__name__)

# A report tool may count for a long time.
_TIMEOUT = httpx2.Timeout(30.0, connect=10.0, read=300.0)
# Whole time of a request with its connection: keep-alive events of a stream reset the read timeout,
# and a lost answer would hold the queue of questions.
CALL_SECONDS = 300
LIST_SECONDS = 30
_LIST_PAGES = 50
RESULT_LIMIT = 40_000

# The server has not run the tool: no such tool or bad arguments. The other codes are also used by the
# client library for a broken answer, after which the call may have been executed.
_REFUSAL_CODES = (METHOD_NOT_FOUND, INVALID_PARAMS)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any] = field(default_factory=dict)
    read_only: bool = False


@dataclass(frozen=True)
class ToolResult:
    text: str
    is_error: bool = False
    # The server gave no answer: the same call may work later.
    is_outage: bool = False
    # There is no answer, but the request may have reached the server.
    is_unknown: bool = False
    # The answer of the tool before the cut for the model.
    full_text: str = field(default="", repr=False)

    @property
    def values(self) -> list[Any]:
        """JSON values of the answer: a tool that returns a list sends every item as a separate one."""
        text = (self.full_text or self.text).strip()
        decoder = json.JSONDecoder()
        found: list[Any] = []
        position = 0
        while position < len(text):
            try:
                value, position = decoder.raw_decode(text, position)
            except ValueError:
                return []
            found.append(value)
            while position < len(text) and text[position].isspace():
                position += 1
        if len(found) == 1 and isinstance(found[0], dict) and set(found[0]) == {"result"}:
            found = [found[0]["result"]]
        return found[0] if len(found) == 1 and isinstance(found[0], list) else found

    @property
    def error(self) -> str | None:
        """Text of a refusal. The portal returns its own as an ordinary answer {"error": text}."""
        if self.is_error:
            return self.text
        values = self.values
        if len(values) == 1 and isinstance(values[0], dict) and set(values[0]) == {"error"}:
            return str(values[0]["error"])
        return None


class ToolsUnavailable(Exception):
    """The server cannot list its tools now; the text names the reason without secrets."""


class ToolClient(Protocol):
    async def list_tools(self) -> list[ToolSpec]: ...

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolResult: ...


def reason_of(error: BaseException) -> str:
    """Short cause of a failure; transports wrap the real error into exception groups."""
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    if isinstance(error, httpx2.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    if isinstance(error, MCPError):
        return redact(error.message)
    return type(error).__name__


def _is_refusal(error: BaseException) -> bool:
    """Whether a failure after sending still proves that the tool did not run."""
    if isinstance(error, BaseExceptionGroup):
        return all(_is_refusal(inner) for inner in error.exceptions)
    if isinstance(error, httpx2.HTTPStatusError):
        return error.response.status_code in (400, 401, 403, 404)
    return isinstance(error, MCPError) and error.code in _REFUSAL_CODES


def _result_text(result: Any) -> str:
    parts = [block.text for block in result.content or [] if getattr(block, "type", None) == "text"]
    if parts:
        text = "\n".join(parts)
    elif result.structured_content is not None:
        text = json.dumps(result.structured_content, ensure_ascii=False, default=str)
    else:
        text = ""
    return text or "(empty result)"


def cut(text: str) -> str:
    """What the model gets of a long text."""
    if len(text) <= RESULT_LIMIT:
        return text
    return f"{text[:RESULT_LIMIT]}\n[truncated: {len(text)} characters in total, narrow the request]"


class RemoteTools:
    """ToolClient over any MCP connection."""

    def __init__(self, name: str, connect: Callable[[], AbstractAsyncContextManager[Client]]) -> None:
        self._name = name
        self._connect = connect

    async def list_tools(self) -> list[ToolSpec]:
        specs = []
        try:
            async with asyncio.timeout(LIST_SECONDS), self._connect() as client:
                cursor = None
                for _ in range(_LIST_PAGES):
                    page = await client.list_tools(cursor=cursor)
                    specs.extend(_spec(tool) for tool in page.tools)
                    cursor = page.next_cursor
                    if not cursor:
                        break
        except LoginRequired:
            raise ToolsUnavailable("login required") from None
        except Exception as error:
            reason = reason_of(error)
            logger.warning("%s: tools are unavailable: %s", self._name, reason)
            raise ToolsUnavailable(reason) from None
        return specs

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        answer: ToolResult | None = None
        is_sent = False
        try:
            async with asyncio.timeout(CALL_SECONDS), self._connect() as client:
                is_sent = True
                result = await client.call_tool(name, arguments)
                text = _result_text(result)
                answer = ToolResult(cut(text), bool(result.is_error), full_text=text)
            return answer
        except LoginRequired:
            return ToolResult("The portal login has expired. The owner has to log in with /login.", True, is_outage=True)
        except PortalUnreachable:
            return ToolResult("The portal is unreachable now.", True, is_outage=True)
        except Exception as error:
            reason = reason_of(error)
            if answer is not None:
                logger.info("%s: closing the connection failed: %s", self._name, reason)
                return answer
            logger.warning("%s: call of %s failed: %s", self._name, name, reason)
            is_refused = is_sent and _is_refusal(error)
            return ToolResult(
                f"The call failed: {reason}", True, is_outage=not is_refused, is_unknown=is_sent and not is_refused
            )


def _spec(tool: Any) -> ToolSpec:
    """Without read_only_hint=True a tool counts as a writing one."""
    return ToolSpec(
        name=tool.name,
        description=tool.description or "",
        input_schema=dict(tool.input_schema or {"type": "object"}),
        read_only=tool.annotations is not None and tool.annotations.read_only_hint is True,
    )


def portal_tools(url: str, auth: PortalAuth, hosts: frozenset[str]) -> RemoteTools:
    @asynccontextmanager
    async def connect() -> AsyncIterator[Client]:
        token = await auth.access_token()
        http = build_http_client(hosts, headers={"Authorization": f"Bearer {token}"}, timeout=_TIMEOUT)
        async with http:
            # Results are shown to the model as text: no need to list tools again to check their schema.
            async with Client(streamable_http_client(url, http_client=http), validate_tool_results=False) as client:
                yield client

    return RemoteTools("portal", connect)
