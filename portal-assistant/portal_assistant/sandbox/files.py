"""Files on their way to the owner: temporary copies of the service in /data.

The name on the disk is made here, the name for the owner is in the table `files`. `source` is also the
key of the message in the outbox: while it waits there, its file stays. Older ones make room for new
files, their rows remain.
"""
from __future__ import annotations

import os
import shutil
import unicodedata
import uuid
from hashlib import sha256
from pathlib import Path, PurePosixPath

from ..storage.db import Database

QUOTA = 200 * 1024 * 1024
# Left for the database.
MIN_FREE = 500 * 1024 * 1024
_NAME_CHARS = 100
_FORBIDDEN = set('/\\:*?"<>|')


class FilesError(Exception):
    """The file is not kept; the text is for the model."""


class Files:
    def __init__(self, db: Database, directory: Path) -> None:
        self._db = db
        self._directory = directory
        directory.mkdir(mode=0o700, exist_ok=True)

    def save(self, name: str, data: bytes, source: str) -> str:
        """Returns the name on the disk. Call in the transaction that puts the message into the outbox."""
        self._make_room(len(data))
        stored_as = uuid.uuid4().hex
        path = self._directory / stored_as
        try:
            with open(path, "xb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
        except OSError as error:
            path.unlink(missing_ok=True)
            raise FilesError(f"The file cannot be kept for sending: {error.strerror}.") from None
        self._db.execute(
            "INSERT INTO files (stored_as, name, size, sha256, source, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (stored_as, name, len(data), sha256(data).hexdigest(), source, self._db.now_iso()),
        )
        return stored_as

    def read(self, stored_as: str) -> bytes:
        return (self._directory / stored_as).read_bytes()

    def _make_room(self, size: int) -> None:
        sizes = {path.name: path.stat().st_size for path in self._directory.iterdir()}
        rows = self._db.all(
            "SELECT f.stored_as, o.state FROM files f LEFT JOIN outbox o ON o.dedupe_key = f.source ORDER BY f.id"
        )
        # A crash between the disk and the database leaves a file without a row.
        known = {row["stored_as"] for row in rows}
        removable = [name for name in sizes if name not in known]
        removable += [row["stored_as"] for row in rows if row["stored_as"] in sizes and row["state"] not in ("queued", "sending")]
        while sum(sizes.values()) + size > QUOTA or shutil.disk_usage(self._directory).free < size + MIN_FREE:
            if not removable:
                raise FilesError("There is no room for the file now. Try a smaller one, or later.")
            oldest = removable.pop(0)
            (self._directory / oldest).unlink()
            del sizes[oldest]


def clean_name(path: str) -> str:
    """Name of a file for the chat: without folders, control characters and marks that turn the text around."""
    name = "".join(
        char for char in PurePosixPath(path).name if char not in _FORBIDDEN and not unicodedata.category(char).startswith("C")
    ).strip(" .")
    suffix = PurePosixPath(name).suffix[:20]
    return f"{name.removesuffix(suffix)[: _NAME_CHARS - len(suffix)]}{suffix}" or "file"
