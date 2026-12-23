"""Tools offered to the model and the decision whether a call may run.

Reading tools run at once. Writing tools of the portal are offered only from the table in
actions/catalog.py, and their calls go to actions/service.py, which prepares a card for the owner.
A name the model was not offered, or a tool that has become a writing one since, is refused by code
whatever the prompt says.

Local tools, the memory and the sandbox, belong to the service itself: always offered and run at once.
The web search is offered with them, but Anthropic runs it: a call of it never comes here.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Collection, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from ..actions.catalog import CARD_NOTE, CATALOG, model_schema
from ..storage.db import Database
from .mcp_client import ToolClient, ToolResult, ToolSpec, ToolsUnavailable

logger = logging.getLogger(__name__)

# postgres-mcp gives no read_only_hint: the reading tools are listed by name.
SQL_READ_TOOLS = frozenset({"execute_sql", "list_schemas", "list_objects", "get_object_details"})
# Writes to the owner's Telegram through a company bot; the service has its own chat.
HIDDEN_PORTAL_TOOLS = frozenset({"notify_me"})
# Local tools not for a digest, which works alone: they write to the owner or reach the internet.
DIALOG_TOOLS = frozenset({"send_file", "open_page", "web_search"})
# Local tools a restart must not repeat; the others find or replace what the same call has made.
RUN_ONCE_TOOLS = frozenset({"run_shell"})
_SEPARATOR = "__"

REFUSED = "This tool is not available: it changes data or was not offered. Nothing was executed."


@dataclass(frozen=True)
class Snapshot:
    """Tools in the form of the Messages API, sorted by name, pinned for the whole epoch."""

    tools: list[dict[str, Any]]
    missing: tuple[str, ...] = ()


class LocalTools(Protocol):
    @property
    def offers(self) -> Sequence[dict[str, Any]]: ...

    def call(
        self, name: str, arguments: dict[str, Any], *, key: str, turn_id: int
    ) -> ToolResult | Awaitable[ToolResult]: ...


class ToolRegistry:
    """`sql` tools get a prefix, so the same tool of three databases has three names."""

    def __init__(self, db: Database, portal: ToolClient, sql: dict[str, ToolClient], *local: LocalTools) -> None:
        self._db = db
        self._portal = portal
        self._sql = sql
        # A tool of the API has a type of its own instead of a schema.
        self._local = {offer["name"]: tools for tools in local for offer in tools.offers if "type" not in offer}
        self._local_offers = {offer["name"]: offer for tools in local for offer in tools.offers}
        self._live: dict[str, ToolSpec] = {}

    async def snapshot(self, *, with_actions: bool = True) -> Snapshot:
        """Current tools for the model. An unreachable server keeps its last known list."""
        sources: dict[str, ToolClient] = {"portal": self._portal, **self._sql}
        lists = await asyncio.gather(*(self._specs(name, client) for name, client in sources.items()))
        missing = tuple(name for name, specs in zip(sources, lists, strict=True) if specs is None)
        self._live = {spec.name: spec for specs in lists for spec in specs or []}
        offers = {
            spec.name: _offer(spec)
            for spec in self._live.values()
            if (with_actions if spec.name in CATALOG else spec.read_only)
        }
        # A tool of a server cannot take the name of a local one.
        offers |= {
            name: offer for name, offer in self._local_offers.items() if with_actions or name not in DIALOG_TOOLS
        }
        return Snapshot([offers[name] for name in sorted(offers)], missing)

    async def _specs(self, source: str, client: ToolClient) -> list[ToolSpec] | None:
        cache_key = f"tools:{source}"
        try:
            specs = [self._classify(source, spec) for spec in await client.list_tools()]
        except ToolsUnavailable:
            cached = self._db.get_setting(cache_key)
            return [ToolSpec(**item) for item in json.loads(cached)] if cached else None
        specs = [spec for spec in specs if spec is not None]
        self._db.set_setting(cache_key, json.dumps([vars(spec) for spec in specs], ensure_ascii=False))
        return specs

    @staticmethod
    def _classify(source: str, spec: ToolSpec) -> ToolSpec | None:
        if source == "portal":
            return None if spec.name in HIDDEN_PORTAL_TOOLS else spec
        return ToolSpec(
            name=f"{source}{_SEPARATOR}{spec.name}",
            description=spec.description,
            input_schema=spec.input_schema,
            read_only=spec.name in SQL_READ_TOOLS,
        )

    def is_local(self, name: str, offered: Collection[str]) -> bool:
        return name in offered and name in self._local

    @staticmethod
    def is_repeatable(name: str) -> bool:
        """Whether a local call interrupted by a restart may run again."""
        return name not in RUN_ONCE_TOOLS

    def is_allowed(self, name: str, offered: Collection[str]) -> bool:
        """Whether the call may go to its server at once. `offered`: names from the snapshot of the epoch."""
        if name in self._local_offers:
            return False
        spec = self._known(name)
        return name in offered and name not in CATALOG and spec is not None and spec.read_only

    @staticmethod
    def is_action(name: str, offered: Collection[str]) -> bool:
        """Whether the call only prepares a card."""
        return name in offered and name in CATALOG

    def required(self, name: str) -> list[str]:
        """Parameters the portal demands. A preview the service builds would not notice a missing one."""
        spec = self._known(name)
        return list(spec.input_schema.get("required") or []) if spec else []

    def _known(self, name: str) -> ToolSpec | None:
        """After a restart the lists are not read yet: the saved ones tell what an old epoch was offered."""
        if name in self._live:
            return self._live[name]
        for source in ("portal", *self._sql):
            for item in json.loads(self._db.get_setting(f"tools:{source}") or "[]"):
                if item["name"] == name:
                    return ToolSpec(**item)
        return None

    async def call_local(self, name: str, arguments: dict[str, Any], *, key: str, turn_id: int) -> ToolResult:
        result = self._local[name].call(name, arguments, key=key, turn_id=turn_id)
        return result if isinstance(result, ToolResult) else await result

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        """Send a call to its server. The model gets here through is_allowed() or is_action() only."""
        source, separator, tool = name.partition(_SEPARATOR)
        if separator and source in self._sql:
            return await self._sql[source].call_tool(tool, arguments)
        return await self._portal.call_tool(name, arguments)


def _offer(spec: ToolSpec) -> dict[str, Any]:
    action = CATALOG.get(spec.name)
    if action is None:
        return {"name": spec.name, "description": spec.description, "input_schema": spec.input_schema}
    return {
        "name": spec.name,
        "description": f"{spec.description.rstrip()}\n\n{CARD_NOTE}",
        "input_schema": model_schema(action, spec.input_schema),
    }
