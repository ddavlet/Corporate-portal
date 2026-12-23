"""SQLite storage: one connection, one writer, migrations at start.

All access happens in the event loop thread and transactions contain no awaits, so they never
interleave. A lock file keeps a second process away: two of them would also fight for getUpdates.
"""
from __future__ import annotations

import fcntl
import logging
import re
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
_MIGRATION_RE = re.compile(r"^(\d{4})_\w+\.sql$")


class StorageError(Exception):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(moment: datetime) -> str:
    """Fixed width, so that strings compare like times."""
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def from_iso(text: str) -> datetime:
    return datetime.fromisoformat(text)


class Database:
    def __init__(self, path: Path, *, now: Callable[[], datetime] = utcnow) -> None:
        self.now = now
        self._in_transaction = False
        self._lock = self._acquire_lock(path)
        self._conn = sqlite3.connect(path, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        # An update is confirmed to Telegram right after the commit: it must survive a power loss.
        self._conn.execute("PRAGMA synchronous = FULL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._migrate()

    @staticmethod
    def _acquire_lock(path: Path) -> IO[str]:
        lock = open(path.with_name(path.name + ".lock"), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            lock.close()
            raise StorageError("База уже открыта другим процессом помощника") from error
        return lock

    def close(self) -> None:
        self._conn.close()
        self._lock.close()

    def _migrate(self) -> None:
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        applied = {row["version"] for row in self._conn.execute("SELECT version FROM schema_migrations")}
        known = set()
        for file in sorted(MIGRATIONS_DIR.glob("*.sql")):
            match = _MIGRATION_RE.match(file.name)
            if not match:
                raise StorageError(f"Неверное имя миграции: {file.name}")
            version = int(match.group(1))
            known.add(version)
            if version in applied:
                continue
            record = f"INSERT INTO schema_migrations VALUES ({version}, '{file.stem}', '{self.now_iso()}');"
            try:
                self._conn.executescript(f"BEGIN IMMEDIATE;\n{file.read_text('utf-8')}\n{record}\nCOMMIT;")
            except sqlite3.Error:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            logger.info("migration applied: %s", file.stem)
        if applied - known:
            # Rollback to an older image: migrations only add, so the old code keeps working.
            logger.warning("database is newer than the code: %s", sorted(applied - known))

    def now_iso(self) -> str:
        return to_iso(self.now())

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Commit everything or nothing. A nested call joins the outer transaction. No awaits inside."""
        if self._in_transaction:
            yield
            return
        self._conn.execute("BEGIN IMMEDIATE")
        self._in_transaction = True
        try:
            yield
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")
        finally:
            self._in_transaction = False

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        return self._conn.execute(sql, params)

    def insert(self, sql: str, params: Sequence[Any] = ()) -> int:
        row_id = self._conn.execute(sql, params).lastrowid
        if row_id is None:
            raise StorageError("INSERT не вернул id")
        return row_id

    def one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        return self._conn.execute(sql, params).fetchone()

    def all(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        return self._conn.execute(sql, params).fetchall()

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM settings WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, value, self.now_iso()),
        )
