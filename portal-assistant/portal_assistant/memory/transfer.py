"""Moving the memory in and out: `python -m portal_assistant.memory.transfer import|export`.

The lock of the database lets no second process in, so the running service does the work. The command
leaves a request file in the data volume and waits for the response file next to it.

The journal is a Markdown file: sections `##` are documents, dated headings `###` in any section are notes.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import tarfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import IO, Any

from ..storage.db import Database
from .service import DIGEST, IMPORT, Memory, tidy

logger = logging.getLogger(__name__)

DIRECTORY = "transfer"
POLL_SECONDS = 1.0
WAIT_SECONDS = 60
# The command that left the file has given up long ago.
STALE_SECONDS = 600
MAX_BYTES = 5 * 1024 * 1024
# Headers and padding of the archive.
_MAX_OVERHEAD = 1024 * 1024

JOURNAL_PATH = "docs/superpowers/assistant/journal.md"
CONTEXT_PATH = "CLAUDE.md"
CAUSES_PATH = "docs/superpowers/specs/2026-12-14-reconciliation-agent-findings.md"
_DIGEST_RE = re.compile(r"docs/superpowers/assistant/digests/(\d{4}-\d{2}-\d{2})\.md")
_DIRECTORIES = {
    "docs",
    "docs/superpowers",
    "docs/superpowers/assistant",
    "docs/superpowers/assistant/digests",
    "docs/superpowers/specs",
}

_NOTES_TITLE = "Заметки"
_TITLES = {
    "open_items": "Открытые пункты",
    "knowledge": "Что знаю о портале и владельце",
    "directions": "Направления, которые стоит держать в голове",
    "missing_tools": "Не хватает инструментов",
    "compressed_past": "Сжатое прошлое",
}
_NAMES = {title.casefold(): name for name, title in _TITLES.items()}

_SECTION_RE = re.compile(r"^##[ \t]+(.+?)[ \t]*$")
_DATED_RE = re.compile(r"^###[ \t]+(\d{4}-\d{2}-\d{2})(?!\d)[ \t]*(?:[—–-][ \t]*)?(.*)$")
# A line of a text that would be read as a heading of the file gets a backslash.
_HEADING_RE = re.compile(r"^(\\*)(?:##[ \t]|###[ \t]+\d{4}-\d{2}-\d{2})")
# An export must not turn a doubtful note into a trusted one on its way back.
_UNTRUSTED = "<!-- не подтверждено владельцем -->"
# Only these words are the owner's, not the text of the note. A JSON string, so that it is always one line.
_WORDS = "<!-- слова владельца: {} -->"
_WORDS_START = _WORDS.split("{", 1)[0].rstrip()
_WORDS_RE = re.compile(_WORDS.replace("{}", '(".*")'))


class TransferError(Exception):
    """The transfer failed; the text is for the owner."""


# -- Journal --


# Day, text, trusted, words of the owner (None: the whole text or nothing, see Memory.add_note).
Note = tuple[str, str, bool, str | None]


@dataclass
class Journal:
    documents: dict[str, str] = field(default_factory=dict)
    notes: list[Note] = field(default_factory=list)
    # Titles of sections that have no document of their own: they are added to `knowledge`.
    unknown: list[str] = field(default_factory=list)


def _day_of(text: str) -> str | None:
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _escaped(line: str) -> str:
    return f"\\{line}" if _HEADING_RE.match(line) else line


def _unescaped(line: str) -> str:
    match = _HEADING_RE.match(line)
    return line[1:] if match and match[1] else line


def _mark_of(day: str, line: str) -> tuple[bool, bool, str | None]:
    """The line after the heading of a note: whether it is a mark, trusted, words of the owner."""
    if line == _UNTRUSTED:
        return True, False, None
    if not line.startswith(_WORDS_START):
        return False, True, None
    match = _WORDS_RE.fullmatch(line)
    try:
        if match:
            return True, True, json.loads(match[1])
    except ValueError:
        pass
    # Without its mark the whole note would become the words of the owner.
    raise TransferError(f"В журнале испорчена строка «слова владельца» у заметки за {day}. Ничего не перенесено.")


def parse_journal(text: str) -> Journal:
    journal = Journal()
    others: list[str] = []
    title: str | None = None
    lines: list[str] = []
    # The dated entry being read; None: the text of the section itself.
    day: str | None = None
    entry: list[str] = []

    def close_entry() -> None:
        nonlocal day
        if day is not None:
            is_marked, is_trusted, words = _mark_of(day, entry[1] if len(entry) > 1 else "")
            note = tidy("\n".join([entry[0], *entry[2:]] if is_marked else entry))
            if note:
                journal.notes.append((day, note, is_trusted, words))
        day = None
        entry.clear()

    def close_section() -> None:
        close_entry()
        if title is None:
            return
        body = tidy("\n".join(lines))
        name = _NAMES.get(" ".join(title.split()).casefold())
        if name:
            journal.documents[name] = tidy(f"{journal.documents.get(name, '')}\n\n{body}")
        elif body:
            others.append(f"## {title}\n{body}")
            journal.unknown.append(title)
        lines.clear()

    # Not splitlines(): it also cuts at characters that are a part of the text.
    for line in text.replace("\r\n", "\n").split("\n"):
        if section := _SECTION_RE.match(line):
            close_section()
            title = section[1]
        elif title is None:
            continue
        elif (dated := _DATED_RE.match(line)) and _day_of(dated[1]):
            close_entry()
            day = dated[1]
            entry.append(dated[2])
        else:
            (lines if day is None else entry).append(_unescaped(line))
    close_section()
    if others:
        journal.documents["knowledge"] = "\n\n".join(filter(None, [journal.documents.get("knowledge", ""), *others]))
    return journal


def render_journal(documents: dict[str, str], notes: list[Note]) -> str:
    """The opposite of parse_journal()."""

    def section(title: str, text: str) -> str:
        return f"## {title}\n\n{text}".rstrip()

    def body(name: str) -> str:
        return "\n".join(_escaped(line) for line in documents.get(name, "").split("\n"))

    entries = []
    for day, text, is_trusted, words in notes:
        first, *rest = text.split("\n")
        marks = [] if is_trusted else [_UNTRUSTED]
        if words is not None:
            marks = [_WORDS.format(json.dumps(words, ensure_ascii=False))]
        entries.append("\n".join([f"### {day} — {first}", *marks, *(_escaped(line) for line in rest)]))
    parts = [
        "# Журнал помощника",
        *(section(_TITLES[name], body(name)) for name in ("open_items", "knowledge", "directions")),
        section(_NOTES_TITLE, "\n\n".join(entries)),
        section(_TITLES["missing_tools"], body("missing_tools")),
    ]
    if documents.get("compressed_past"):
        parts.append(section(_TITLES["compressed_past"], body("compressed_past")))
    return "\n\n".join(parts) + "\n"


# -- Archives --


class _Limited:
    """The archive is not longer than its files may be."""

    def __init__(self, stream: IO[bytes]) -> None:
        self._stream = stream
        self._left = MAX_BYTES + _MAX_OVERHEAD

    def read(self, size: int = -1) -> bytes:
        data = self._stream.read(size)
        self._left -= len(data)
        if self._left < 0:
            raise TransferError(_TOO_LARGE)
        return data


_TOO_LARGE = f"Архив слишком большой: допустимо {MAX_BYTES // 1024 // 1024} МБ."


def _read_files(stream: IO[bytes]) -> dict[str, str]:
    files: dict[str, str] = {}
    size = 0
    try:
        with tarfile.open(fileobj=_Limited(stream), mode="r|") as archive:  # type: ignore[arg-type]
            for member in archive:
                if member.isdir() and member.name in _DIRECTORIES:
                    continue
                if not member.isreg() or not _is_expected(member.name) or member.name in files:
                    raise TransferError(f"В архиве посторонний файл {member.name!r}. Ничего не перенесено.")
                size += member.size
                if size > MAX_BYTES:
                    raise TransferError(_TOO_LARGE)
                content = archive.extractfile(member)
                assert content is not None
                try:
                    files[member.name] = content.read().decode("utf-8-sig")
                except UnicodeDecodeError:
                    raise TransferError(f"Файл {member.name} не в кодировке UTF-8. Ничего не перенесено.") from None
    except tarfile.TarError:
        raise TransferError("Архив повреждён или пуст. Ничего не перенесено.") from None
    return files


def _is_expected(path: str) -> bool:
    digest = _DIGEST_RE.fullmatch(path)
    return path in (JOURNAL_PATH, CONTEXT_PATH, CAUSES_PATH) or bool(digest and _day_of(digest[1]))


def read_archive(stream: IO[bytes]) -> dict[str, Any]:
    """A checked archive as the request of an import."""
    files = _read_files(stream)
    for path in (JOURNAL_PATH, CONTEXT_PATH):
        if not files.get(path, "").strip():
            raise TransferError(f"В архиве нет файла {path} или он пуст. Ничего не перенесено.")
    journal = parse_journal(files[JOURNAL_PATH])
    if not journal.documents and not journal.notes:
        raise TransferError(f"В файле {JOURNAL_PATH} нет ни одного раздела. Ничего не перенесено.")
    documents = {**journal.documents, "portal_context": files[CONTEXT_PATH]}
    if CAUSES_PATH in files:
        documents["reconciliation_causes"] = files[CAUSES_PATH]
    digests = [(match[1], text) for path, text in sorted(files.items()) if (match := _DIGEST_RE.fullmatch(path))]
    return {
        "kind": "import",
        "documents": documents,
        "notes": journal.notes,
        "digests": [(day, text) for day, text in digests if text.strip()],
        "unknown": journal.unknown,
    }


def write_archive(files: dict[str, str], stream: IO[bytes]) -> None:
    with tarfile.open(fileobj=stream, mode="w|", format=tarfile.USTAR_FORMAT) as archive:
        for name, text in files.items():
            data = text.encode()
            member = tarfile.TarInfo(name)
            member.size = len(data)
            member.mtime = int(time.time())
            member.mode = 0o600
            archive.addfile(member, BytesIO(data))


# -- Service --


class Transfers:
    """Requests of the command, applied by the process that owns the database."""

    def __init__(self, db: Database, memory: Memory, data_dir: Path) -> None:
        self._db = db
        self._memory = memory
        self._directory = data_dir / DIRECTORY

    async def run(self) -> None:
        while True:
            self.process()
            await asyncio.sleep(POLL_SECONDS)

    def process(self) -> None:
        if not self._directory.is_dir():
            return
        for path in sorted(self._directory.iterdir()):
            try:
                age = time.time() - path.stat().st_mtime
            except FileNotFoundError:
                continue
            if age > STALE_SECONDS:
                path.unlink(missing_ok=True)
            elif path.suffix == ".request":
                self._answer(path)

    def _answer(self, path: Path) -> None:
        try:
            response = self._apply(json.loads(path.read_text("utf-8")))
        except FileNotFoundError:
            return
        except Exception:
            logger.exception("transfer failed")
            response = {"error": "Помощник не смог выполнить перенос, память не изменилась. Подробности: make assistant-logs."}
        # A restart in between repeats the request, and a repeated import adds nothing.
        _write(path.with_suffix(".response"), response)
        path.unlink(missing_ok=True)

    def _apply(self, request: dict[str, Any]) -> dict[str, Any]:
        if request["kind"] == "export":
            return {"files": self._export()}
        with self._db.transaction():
            documents = sum(self._memory.import_document(name, text) for name, text in request["documents"].items())
            notes = [
                self._memory.import_note(day, text, source=IMPORT, trusted=trusted, owner_words=words)
                for day, text, trusted, words in request["notes"]
            ]
            digests = [
                self._memory.import_note(day, text, source=DIGEST, trusted=False) for day, text in request["digests"]
            ]
        logger.info("memory imported: %s documents, %s notes, %s digests", documents, sum(notes), sum(digests))
        return {
            "documents": documents,
            "notes": [sum(notes), len(notes) - sum(notes)],
            "digests": [sum(digests), len(digests) - sum(digests)],
            "unknown": request["unknown"],
        }

    def _export(self) -> dict[str, str]:
        documents = {name: self._memory.document(name) for name in _TITLES}
        notes = [
            (row["note_date"], row["text"], bool(row["trusted"]), row["owner_words"]) for row in self._memory.notes()
        ]
        digests = {f"digests/{row['note_date']}.md": f"{row['text']}\n" for row in reversed(self._memory.digests())}
        return {"journal.md": render_journal(documents, notes), **digests}


def _write(path: Path, data: dict[str, Any]) -> None:
    """The other side never sees a half of a file."""
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    temporary.chmod(0o600)
    temporary.replace(path)


# -- Command --


def exchange(
    data_dir: Path, request: dict[str, Any], *, wait: float, sleep: Callable[[float], None] = time.sleep
) -> dict[str, Any]:
    """Hand the request to the service and wait for its response. Leaves no files behind."""
    directory = data_dir / DIRECTORY
    path = directory / f"{uuid.uuid4().hex}.request"
    response = path.with_suffix(".response")
    give_up_at = time.monotonic() + wait
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        _write(path, request)
        while not response.exists():
            if time.monotonic() >= give_up_at:
                raise TransferError(
                    "Помощник не запущен или не ответил вовремя. Проверьте make assistant-status и повторите команду: "
                    "уже перенесённое второй раз не добавится."
                )
            sleep(0.2)
        result = json.loads(response.read_text("utf-8"))
    except OSError as error:
        raise TransferError(f"Нет доступа к папке данных помощника: {type(error).__name__}.") from None
    finally:
        for file in (path, response, path.with_name(f"{path.name}.tmp")):
            file.unlink(missing_ok=True)
    if "error" in result:
        raise TransferError(result["error"])
    return result


def report(result: dict[str, Any]) -> str:
    notes, digests, unknown = result["notes"], result["digests"], result["unknown"]
    lines = [
        "✅  Память перенесена.",
        f"Документов обновлено: {result['documents']}",
        f"Заметок добавлено: {notes[0]}, пропущено (уже есть): {notes[1]}",
        f"Сводок добавлено: {digests[0]}, пропущено (уже есть): {digests[1]}",
    ]
    if unknown:
        lines.append(f"Незнакомых разделов: {len(unknown)}, они дописаны в «{_TITLES['knowledge']}»: {'; '.join(unknown)}")
    return "\n".join(lines)


def main(arguments: list[str]) -> int:
    data_dir = Path(os.environ.get("PORTAL_ASSISTANT_DATA_DIR", "").strip() or "/data")
    try:
        if arguments == ["import"]:
            print(report(exchange(data_dir, read_archive(sys.stdin.buffer), wait=WAIT_SECONDS)))
        elif arguments == ["export"]:
            result = exchange(data_dir, {"kind": "export"}, wait=WAIT_SECONDS)
            write_archive(result["files"], sys.stdout.buffer)
            print("✅  Память выгружена.", file=sys.stderr)
        else:
            print("Команды: import < архив.tar, export > архив.tar", file=sys.stderr)
            return 2
    except TransferError as error:
        print(f"❌  {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
