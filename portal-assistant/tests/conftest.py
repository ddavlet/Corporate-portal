from datetime import datetime, timedelta, timezone

import pytest

from assistant import Assistant
from portal_actions import Desk
from portal_assistant.sandbox.files import Files
from portal_assistant.storage.db import Database


class Clock:
    """Time that moves only when a test says so. 12 March 2026, 15:00 in Tashkent."""

    def __init__(self):
        self.value = datetime(2026, 3, 12, 10, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.value

    def advance(self, **delta):
        self.value += timedelta(**delta)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def db(tmp_path, clock):
    database = Database(tmp_path / "assistant.db", now=clock)
    yield database
    database.close()


@pytest.fixture
def files(db, tmp_path):
    return Files(db, tmp_path / "files")


@pytest.fixture
def assistant(db, clock, tmp_path):
    return Assistant(db, clock, tmp_path)


@pytest.fixture
def desk(db, clock, tmp_path):
    return Desk(db, clock, tmp_path)
