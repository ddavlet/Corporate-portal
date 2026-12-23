"""Memory of the assistant: documents with versions and dated notes.

Nothing is changed in place or deleted: an edit of a document is a new version, the last one counts.
What the owner said is taken from his message here, not from the text of the model. Notes are read from the view
`current_notes`: words of a transcription the owner has rejected are not his there.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from ..agent.prompts import remembered_digest, remembered_document, remembered_note, unescape
from ..config import TIMEZONE
from ..log_redaction import strip_secrets
from ..storage.db import Database, to_iso
from ..storage.stemming import fts_query, stem_text

# Kept by the assistant.
JOURNAL = ("open_items", "knowledge", "directions", "missing_tools", "compressed_past")
# Read only: files of the owner.
REFERENCE = ("portal_context", "reconciliation_causes")
DOCUMENTS = JOURNAL + REFERENCE

ASSISTANT, DIGEST, IMPORT = "assistant", "digest", "import"

DOCUMENT_LIMIT = 20_000
NOTE_LIMIT = 8_000
SEARCH_LIMIT = 20

CONTEXT_CHARS = 40_000
CONTEXT_DAYS = 3
CONTEXT_DIGESTS = 3
_CONTEXT_DOCUMENTS = ("open_items", "knowledge", "directions", "compressed_past")
_ON_REQUEST = {
    "missing_tools": "what the owner needed and no tool could do",
    "portal_context": "how the portal is built: modules, terms, integrations",
    "reconciliation_causes": "known causes of requests without expenses and expenses without requests",
}
# Room for the tags of the block, the names of the other documents and the line about what is not shown.
_CONTEXT_FRAME = 1_000

_QUOTE_PERIOD = timedelta(days=3)
_QUOTE_MIN = 5
# Not inside a word.
_EDGE = r"(?:(?<!\w)|(?!\w))"


class MemoryRefused(Exception):
    """The call was not executed; the text tells the model why."""


def tidy(text: str) -> str:
    return text.replace("\r\n", "\n").strip()


def _plain(text: str) -> str:
    return " ".join(text.split()).casefold()


def _cleaned(owner_words: str | None) -> str | None:
    return None if owner_words is None else tidy(strip_secrets(owner_words))


def _day(name: str, value: str) -> date | None:
    if not value.strip():
        return None
    try:
        day = date.fromisoformat(value.strip())
    except ValueError:
        day = None
    if day is None or not 2000 <= day.year <= 2100:
        raise MemoryRefused(f"{name} is not a date: use YYYY-MM-DD.")
    return day


class Memory:
    def __init__(self, db: Database) -> None:
        self._db = db
        self._zone = ZoneInfo(TIMEZONE)

    def today(self) -> date:
        return self._db.now().astimezone(self._zone).date()

    # -- Documents --

    def document(self, name: str) -> str:
        """The last version; empty if there is none yet."""
        if name not in DOCUMENTS:
            raise MemoryRefused(f"There is no document {name!r}. Documents: {', '.join(DOCUMENTS)}.")
        row = self._db.one("SELECT content FROM memory_docs WHERE name = ? ORDER BY version DESC LIMIT 1", (name,))
        return row["content"] if row else ""

    def edit_document(self, name: str, old_text: str, new_text: str, *, key: str) -> sqlite3.Row:
        """Replace a fragment, or add to the end if `old_text` is empty. Returns the new version."""
        saved = self._db.one("SELECT * FROM memory_docs WHERE call_key = ?", (key,))
        if saved is not None:
            return saved
        content = self.document(name)
        if name in REFERENCE:
            raise MemoryRefused(f"{name} is read-only. Your own documents: {', '.join(JOURNAL)}.")
        if old_text:
            changed = self._replaced(name, content, old_text, new_text)
        elif new_text.strip():
            changed = f"{content}\n{new_text}"
        else:
            raise MemoryRefused("Nothing to change: both texts are empty.")
        changed = tidy(strip_secrets(changed))
        # An imported document may be longer than the limit: making it shorter is always possible.
        if len(changed) > DOCUMENT_LIMIT and len(changed) >= len(content):
            raise MemoryRefused(
                f"The document would have {len(changed)} characters, the limit is {DOCUMENT_LIMIT}. "
                "Nothing was changed: compress or remove what is outdated first."
            )
        version_id = self._write(name, changed, call_key=key)
        row = self._db.one("SELECT * FROM memory_docs WHERE id = ?", (version_id,))
        assert row is not None
        return row

    @staticmethod
    def _replaced(name: str, content: str, old_text: str, new_text: str) -> str:
        count = content.count(old_text)
        if not count and unescape(old_text) != old_text:
            # Copied from the beginning of the conversation, where & and < are escaped.
            old_text, new_text = unescape(old_text), unescape(new_text)
            count = content.count(old_text)
        if count != 1:
            problem = f"is found {count} times, make it longer" if count else "is not found, read the document first"
            raise MemoryRefused(f"Nothing was changed in {name}: old_text {problem}.")
        return content.replace(old_text, new_text)

    def import_document(self, name: str, content: str) -> bool:
        """A new version, unless the last import had the same content."""
        content = tidy(content)
        digest = hashlib.sha256(content.encode()).hexdigest()
        previous = self._db.one(
            "SELECT import_hash FROM memory_docs WHERE name = ? AND import_hash IS NOT NULL ORDER BY version DESC LIMIT 1",
            (name,),
        )
        if previous["import_hash"] == digest if previous else not content:
            return False
        self._write(name, strip_secrets(content), import_hash=digest)
        return True

    def _write(self, name: str, content: str, *, call_key: str | None = None, import_hash: str | None = None) -> int:
        if name not in DOCUMENTS:
            raise MemoryRefused(f"There is no document {name!r}.")
        return self._db.insert(
            "INSERT INTO memory_docs (name, kind, version, content, call_key, import_hash, created_at) VALUES "
            "(?, ?, (SELECT COALESCE(MAX(version), 0) + 1 FROM memory_docs WHERE name = ?), ?, ?, ?, ?)",
            (
                name,
                "reference" if name in REFERENCE else "journal",
                name,
                content,
                call_key,
                import_hash,
                self._db.now_iso(),
            ),
        )

    # -- Notes --

    def add_note(
        self,
        text: str,
        *,
        day: str,
        source: str,
        trusted: bool = False,
        owner_words: str | None = None,
        owner_message_id: int | None = None,
        key: str | None = None,
    ) -> int:
        """`trusted` without `owner_words`: the whole text is the owner's."""
        text = tidy(strip_secrets(text))
        words = _cleaned(owner_words)
        stems = stem_text(f"{text}\n{words or ''}")
        return self._db.insert(
            "INSERT INTO memory_notes (note_date, text, text_stem, source, trusted, owner_words, owner_message_id, "
            "call_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (day, text, stems, source, int(trusted), words, owner_message_id, key, self._db.now_iso()),
        )

    def note(self, note_id: int) -> sqlite3.Row:
        row = self._db.one("SELECT * FROM current_notes WHERE id = ?", (note_id,))
        if row is None:
            raise MemoryRefused(f"There is no note {note_id}. search_journal shows the ids.")
        return row

    def save_note(self, text: str, owner_quote: str, *, turn_id: int, key: str) -> str | None:
        """A note of the model. Returns why the quote is not confirmed, None if the owner did say it."""
        saved = self._db.one("SELECT trusted FROM current_notes WHERE call_key = ?", (key,))
        said, problem = self._owner_message(owner_quote, turn_id)
        if saved is not None:
            return None if saved["trusted"] else problem or "it was saved without a confirmed quote"
        text = tidy(text)
        if not text:
            raise MemoryRefused("Nothing was saved: the note is empty.")
        if len(text) > NOTE_LIMIT:
            raise MemoryRefused(
                f"Nothing was saved: the note has {len(text)} characters, the limit is {NOTE_LIMIT}. Make it shorter."
            )
        self.add_note(
            text,
            day=self.today().isoformat(),
            source=ASSISTANT,
            trusted=said is not None,
            owner_words=said["text"] if said else None,
            owner_message_id=said["id"] if said else None,
            key=key,
        )
        return problem

    def _owner_message(self, quote: str, turn_id: int) -> tuple[sqlite3.Row | None, str | None]:
        """The whole message with the quote, or why there is none: a fragment could have lost its "not"."""
        wanted = _plain(strip_secrets(quote))
        if not wanted:
            return None, "there is no quote of the owner"
        if len(wanted) < _QUOTE_MIN:
            return None, "the quote is too short"
        messages = self._db.all(
            "SELECT m.id, m.text, m.is_forwarded FROM messages m LEFT JOIN turns t ON t.message_id = m.id "
            "WHERE m.direction = 'in' AND m.is_replaced = 0 AND (m.created_at >= ? OR t.epoch_id = (SELECT epoch_id FROM turns WHERE id = ?)) "
            "ORDER BY m.id DESC",
            (to_iso(self._db.now() - _QUOTE_PERIOD), turn_id),
        )
        pattern = re.compile(f"{_EDGE}{re.escape(wanted)}{_EDGE}")
        found = [row for row in messages if pattern.search(_plain(row["text"]))]
        if not found:
            return None, "these words are not in the recent messages of the owner"
        own = next((row for row in found if not row["is_forwarded"]), None)
        if own is None:
            return None, "these words are from a message the owner forwarded, they are not his"
        return own, None

    def move_words(self, message_id: int, copy_id: int) -> None:
        """The copy takes the place of a rejected message: the words are the owner's again."""
        self._db.execute(
            "UPDATE memory_notes SET owner_message_id = ? WHERE owner_message_id = ?", (copy_id, message_id)
        )

    def notes_of_turn(self, turn_id: int) -> list[str]:
        """What the model saved during a turn."""
        rows = self._db.all(
            "SELECT n.text FROM memory_notes n JOIN tool_calls c ON c.tool_use_id = n.call_key "
            "WHERE c.turn_id = ? ORDER BY n.id",
            (turn_id,),
        )
        return [row["text"] for row in rows]

    def import_note(
        self, day: str, text: str, *, source: str, trusted: bool, owner_words: str | None = None
    ) -> bool:
        """False if there is already the same text of that day with the same words of the owner."""
        text = tidy(strip_secrets(text))
        same = "source = 'digest'" if source == DIGEST else "source <> 'digest'"
        if self._db.one(
            f"SELECT 1 FROM current_notes WHERE note_date = ? AND text = ? AND owner_words IS ? AND {same}",
            (day, text, _cleaned(owner_words)),
        ):
            return False
        self.add_note(text, day=day, source=source, trusted=trusted, owner_words=owner_words)
        return True

    def notes(self) -> list[sqlite3.Row]:
        return self._db.all("SELECT * FROM current_notes WHERE source <> 'digest' ORDER BY note_date, id")

    def digests(self, limit: int = -1) -> list[sqlite3.Row]:
        """The last digest of each day, the newest day first."""
        return self._db.all(
            "SELECT * FROM memory_notes WHERE id IN (SELECT MAX(id) FROM memory_notes WHERE source = 'digest' "
            "GROUP BY note_date) ORDER BY note_date DESC LIMIT ?",
            (limit,),
        )

    # -- Search: one row over the limit tells that there is more --

    def search_notes(self, query: str, since: str = "", until: str = "") -> list[sqlite3.Row]:
        match, first, last = self._conditions(query, since, until)
        source = "current_notes n"
        if match:
            source = "memory_notes_fts f JOIN current_notes n ON n.id = f.rowid"
        return self._db.all(
            f"SELECT n.* FROM {source} WHERE {'memory_notes_fts MATCH ? AND ' if match else ''}"
            "n.note_date >= ? AND n.note_date <= ? ORDER BY n.note_date DESC, n.id DESC LIMIT ?",
            (
                *([match] if match else []),
                first.isoformat() if first else "",
                last.isoformat() if last else "9999",
                SEARCH_LIMIT + 1,
            ),
        )

    def search_messages(self, query: str, since: str = "", until: str = "") -> list[sqlite3.Row]:
        match, first, last = self._conditions(query, since, until)
        source = "messages m"
        if match:
            source = "messages_fts f JOIN messages m ON m.id = f.rowid"
        return self._db.all(
            f"SELECT m.direction, m.kind, m.text, m.is_forwarded, m.created_at, t.title FROM {source} "
            f"LEFT JOIN topics t ON t.id = m.topic_id WHERE {'messages_fts MATCH ? AND ' if match else ''}"
            "m.text <> '' AND m.is_replaced = 0 AND m.created_at >= ? AND m.created_at < ? "
            # What the model refused once would be refused again.
            "AND NOT EXISTS (SELECT 1 FROM turns r JOIN steps s ON s.turn_id = r.id "
            "WHERE r.message_id = m.id AND s.stop_reason = 'refusal') "
            "ORDER BY m.created_at DESC, m.id DESC LIMIT ?",
            (
                *([match] if match else []),
                self._start_of(first) if first else "",
                self._start_of(last + timedelta(days=1)) if last else "9999",
                SEARCH_LIMIT + 1,
            ),
        )

    @staticmethod
    def _conditions(query: str, since: str, until: str) -> tuple[str, date | None, date | None]:
        first, last = _day("since", since), _day("until", until)
        if first and last and first > last:
            raise MemoryRefused("since is later than until.")
        match = fts_query(query)
        if not match and (query.strip() or not (first or last)):
            raise MemoryRefused("Give at least one word to look for, or a period with an empty query.")
        return match, first, last

    def _start_of(self, day: date) -> str:
        return to_iso(datetime.combine(day, time.min, self._zone))

    # -- Context of a new epoch --

    def context(self, *, with_digests: bool = False) -> str:
        blocks = [self._memory_block()]
        if with_digests:
            digests = [remembered_digest(row["note_date"], row["text"]) for row in self.digests(CONTEXT_DIGESTS)]
            if digests:
                blocks.append("\n".join(["<past_digests>", *reversed(digests), "</past_digests>"]))
        return "\n".join(block for block in blocks if block)

    def _memory_block(self) -> str:
        room = CONTEXT_CHARS - _CONTEXT_FRAME
        documents: list[str] = []
        notes: list[str] = []
        hidden: list[str] = []
        for name in _CONTEXT_DOCUMENTS:
            content = self.document(name)
            if not content:
                continue
            block = remembered_document(name, content)
            if len(block) + 1 > room:
                hidden.append(f"document {name}: read_memory_doc")
                continue
            room -= len(block) + 1
            documents.append(block)
        rows = self._db.all(
            "SELECT * FROM current_notes WHERE source <> 'digest' AND note_date >= ? ORDER BY note_date DESC, id DESC",
            ((self.today() - timedelta(days=CONTEXT_DAYS)).isoformat(),),
        )
        for row in rows:
            block = remembered_note(
                row["text"],
                note_id=row["id"],
                day=row["note_date"],
                source=row["source"],
                trusted=bool(row["trusted"]),
                owner_words=row["owner_words"],
            )
            if len(block) + 1 > room:
                continue
            room -= len(block) + 1
            notes.append(block)
        if len(notes) < len(rows):
            hidden.append(f"{len(rows) - len(notes)} recent notes: search_journal")
        others = [f"{name}: {purpose}" for name, purpose in _ON_REQUEST.items() if self.document(name)]
        lines = [*documents, *reversed(notes)]
        if others:
            lines.append(f"<other_documents>read_memory_doc shows them. {'; '.join(others)}</other_documents>")
        if hidden:
            lines.append(f"<not_shown>No room here. {'; '.join(hidden)}</not_shown>")
        return "\n".join(["<memory>", *lines, "</memory>"]) if lines else ""
