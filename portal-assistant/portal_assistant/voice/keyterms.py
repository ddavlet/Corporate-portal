"""Names speech recognition should know: companies, people and vendors of the portal.

The list is refreshed once a day and replaced only as a whole: if a source fails, the old one stays.
"""
from __future__ import annotations

import ast
import asyncio
import logging
import re
from collections.abc import Callable, Iterable, Sequence
from datetime import timedelta
from typing import Any

from ..portal.mcp_client import ToolResult
from ..portal.tool_registry import ToolRegistry
from ..storage.db import Database, from_iso, to_iso
from ..storage.stemming import stem_text

logger = logging.getLogger(__name__)

# With more the provider bills at least 20 seconds for every recording.
MAX_TERMS = 100
_MAX_CHARS = 50
_MAX_WORDS = 5
REFRESH_PERIOD = timedelta(days=1)
RETRY_PERIOD = timedelta(hours=1)
MENTION_PERIOD = timedelta(days=90)
TICK_SECONDS = 60
_REFRESHED_KEY = "keyterms_refreshed_at"

_SQL_TOOL = "portal_db__execute_sql"
# Fixed texts: nothing from the model or from the data gets into them.
PEOPLE_SQL = (
    "SELECT u.full_name AS name, count(a.id) AS uses FROM accounts_user u "
    "LEFT JOIN approvals a ON a.approver_user_id = u.id "
    "WHERE u.is_active AND u.full_name <> '' GROUP BY u.full_name ORDER BY uses DESC, name LIMIT 300"
)
EMPLOYEES_SQL = (
    "SELECT e.full_name AS name, count(l.id) AS uses FROM payroll_employees e "
    "JOIN tenants_tenant t ON t.id = e.tenant_id LEFT JOIN payroll_lines l ON l.employee_fk_id = e.id "
    "WHERE t.is_active AND e.full_name <> '' GROUP BY e.full_name ORDER BY uses DESC, name LIMIT 500"
)
VENDORS_SQL = (
    "SELECT v.name AS name, count(r.id) AS uses FROM vendors_directory v "
    "JOIN tenants_tenant t ON t.id = v.tenant_id JOIN requests r ON r.vendor_ref_id = v.id "
    "WHERE t.is_active AND v.name <> '' GROUP BY v.name ORDER BY uses DESC, name LIMIT 500"
)

_FORBIDDEN_RE = re.compile(r"[<>{}\[\]\\\"«»“”„]")
_LEGAL_FORM_RE = re.compile(
    r"(?<!\w)(?:ООО|ОАО|ЗАО|ПАО|АО|ИП|ЧП|СП|ТОО|МЧЖ|ХК|АЖ|ЯТТ|OOO|MCHJ|XK|AJ|QK|YATT|LLC|LTD|JSC)(?!\w)\.?", re.IGNORECASE
)
_EDGES = " .,;:-–—'`/|"
# Shorter words are too common to tell a mention.
_MIN_STEM = 4


class SourceFailed(Exception):
    """A source gave no list; the text has no data in it."""


def clean_term(name: str, *, is_organization: bool = False) -> str | None:
    """The name as the provider takes it, None if it does not fit its limits."""
    text = _FORBIDDEN_RE.sub(" ", name)
    if is_organization:
        text = _LEGAL_FORM_RE.sub(" ", text)
    text = " ".join("".join(char if char.isprintable() else " " for char in text).split()).strip(_EDGES)
    words = re.findall(r"\w+", text)
    if len(text) > _MAX_CHARS or not 0 < len(words) <= _MAX_WORDS:
        return None
    return text if sum(char.isalpha() for char in text) > 1 else None


def choose(companies: Sequence[str], people: Sequence[str], vendors: Sequence[str]) -> list[tuple[str, str]]:
    """(term, source) in the order of importance. People may not push out all the vendors: past the
    companies they get half of the room, and more only if there are few vendors."""
    seen: set[str] = set()

    def unique(names: Iterable[str]) -> list[str]:
        fresh = []
        for name in names:
            if name.casefold() not in seen:
                seen.add(name.casefold())
                fresh.append(name)
        return fresh

    first = unique(companies)[:MAX_TERMS]
    second, third = unique(people), unique(vendors)
    room = MAX_TERMS - len(first)
    second = second[: max(room - room // 2, room - len(third))]
    third = third[: room - len(second)]
    groups = (("company", first), ("person", second), ("vendor", third))
    return [(name, source) for source, names in groups for name in names]


class Keyterms:
    def __init__(self, db: Database, registry: ToolRegistry, *, is_ready: Callable[[], bool]) -> None:
        """`is_ready`: the owner is logged in to the portal."""
        self._db = db
        self._registry = registry
        self._is_ready = is_ready

    def current(self) -> list[str]:
        rows = self._db.all("SELECT term FROM keyterms WHERE position IS NOT NULL ORDER BY position LIMIT ?", (MAX_TERMS,))
        return [row["term"] for row in rows]

    async def run(self) -> None:
        while True:
            await asyncio.sleep(RETRY_PERIOD.total_seconds() if await self.refresh_if_due() is False else TICK_SECONDS)

    async def refresh_if_due(self) -> bool | None:
        """None: it is not time yet, False: a source has failed."""
        saved = self._db.get_setting(_REFRESHED_KEY)
        if not self._is_ready() or (saved and self._db.now() - from_iso(saved) < REFRESH_PERIOD):
            return None
        try:
            await self.refresh()
        except SourceFailed as error:
            logger.warning("the hints for speech recognition are not refreshed: %s", error)
            return False
        except Exception:
            logger.exception("the hints for speech recognition are not refreshed")
            return False
        return True

    async def refresh(self) -> None:
        companies = _names(await self._read("list_my_companies", {}), is_organization=True)
        if not companies:
            raise SourceFailed("no companies")
        people = _names(await self._select(PEOPLE_SQL)) + _names(await self._select(EMPLOYEES_SQL))
        vendors = _names(await self._select(VENDORS_SQL), is_organization=True)
        mentions = self._mentions()
        # The sort is stable: with equal mentions the order of the portal stays.
        terms = choose(
            _by_mentions(companies, mentions, all_words=True),
            # People are mostly called by one of their names.
            _by_mentions(people, mentions, all_words=False),
            _by_mentions(vendors, mentions, all_words=True),
        )
        now = self._db.now_iso()
        with self._db.transaction():
            self._db.execute("UPDATE keyterms SET position = NULL WHERE position IS NOT NULL")
            for position, (term, source) in enumerate(terms):
                self._db.execute(
                    "INSERT INTO keyterms (term, source, updated_at, position) VALUES (?, ?, ?, ?) ON CONFLICT (term) "
                    "DO UPDATE SET source = excluded.source, updated_at = excluded.updated_at, position = excluded.position",
                    (term, source, now, position),
                )
            self._db.set_setting(_REFRESHED_KEY, now)
        logger.info("hints for speech recognition: %s", len(terms))

    async def _select(self, sql: str) -> list[dict[str, Any]]:
        return await self._read(_SQL_TOOL, {"sql": sql})

    async def _read(self, tool: str, arguments: dict[str, Any]) -> list[dict[str, Any]]:
        result = await self._registry.call(tool, arguments)
        rows = None if result.error is not None else _rows(result)
        if rows is None:
            raise SourceFailed(f"{tool} gave no list")
        return rows

    def _mentions(self) -> dict[str, set[int]]:
        """Word -> messages of the owner with it."""
        rows = self._db.all(
            "SELECT id, text_stem FROM messages WHERE direction = 'in' AND is_forwarded = 0 AND is_replaced = 0 "
            "AND text_stem <> '' AND created_at >= ?",
            (to_iso(self._db.now() - MENTION_PERIOD),),
        )
        found: dict[str, set[int]] = {}
        for row in rows:
            for stem in row["text_stem"].split():
                found.setdefault(stem, set()).add(row["id"])
        return found


def _rows(result: ToolResult) -> list[dict[str, Any]] | None:
    """The portal answers in JSON, postgres-mcp in the text form of a Python list. None: neither."""
    text = (result.full_text or result.text).strip()
    if text == "No results":
        return []
    rows: Any = result.values
    if not rows and text != "[]":
        try:
            rows = ast.literal_eval(text)
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            return None
    return rows if isinstance(rows, list) and all(isinstance(row, dict) for row in rows) else None


def _names(rows: list[dict[str, Any]], *, is_organization: bool = False) -> list[str]:
    cleaned = (clean_term(str(row.get("name") or ""), is_organization=is_organization) for row in rows)
    return [name for name in cleaned if name]


def _by_mentions(names: list[str], mentions: dict[str, set[int]], *, all_words: bool) -> list[str]:
    def count(name: str) -> int:
        stems = set(stem_text(name).split())
        if all_words:
            found = [mentions.get(stem, set()) for stem in stems]
            return len(set.intersection(*found)) if found else 0
        return len(set().union(*(mentions.get(stem, ()) for stem in stems if len(stem) >= _MIN_STEM)))

    return sorted(names, key=count, reverse=True)
