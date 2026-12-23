"""When the digest comes by itself: settings of the owner and the clock.

A day has one automatic run, its row in `digest_runs` is unique. An evening missed by up to three hours is
made up for, a later one is only reported.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from ..agent.queue import DIGEST_NOW, TurnQueue
from ..config import TIMEZONE
from ..storage.db import Database, from_iso
from ..telegram.outbox import Outbox
from ..telegram.render import note
from ..telegram.topics import DIGESTS, Topics
from .format import day_title
from .runner import AUTO, Digests

logger = logging.getLogger(__name__)

HOURS = (18, 19, 20, 21, 22, 23)
DEFAULT_HOUR = 21
CATCH_UP = timedelta(hours=3)
TICK_SECONDS = 20

_HOUR_KEY = "digest_hour"
_HOUR_CHANGED_KEY = "digest_hour_changed_at"
# First day of automatic digests; empty: only on request.
_AUTO_FROM_KEY = "digest_auto_from"
_REVISION_KEY = "digest_settings_revision"


class DigestSettings:
    """A button carries the value it sets and the revision it was made for: an old one changes nothing."""

    def __init__(self, db: Database) -> None:
        self._db = db
        self._zone = ZoneInfo(TIMEZONE)

    @property
    def hour(self) -> int:
        return int(self._db.get_setting(_HOUR_KEY) or DEFAULT_HOUR)

    @property
    def auto_from(self) -> date | None:
        saved = self._db.get_setting(_AUTO_FROM_KEY)
        return date.fromisoformat(saved) if saved else None

    @property
    def revision(self) -> int:
        return int(self._db.get_setting(_REVISION_KEY) or 0)

    @property
    def hour_changed_at(self) -> datetime | None:
        saved = self._db.get_setting(_HOUR_CHANGED_KEY)
        return from_iso(saved) if saved else None

    def set_hour(self, hour: int, revision: int) -> bool:
        if hour not in HOURS or not self._take(revision):
            return False
        self._db.set_setting(_HOUR_KEY, str(hour))
        self._db.set_setting(_HOUR_CHANGED_KEY, self._db.now_iso())
        return True

    def set_auto(self, is_on: bool, revision: int) -> bool:
        """On: always from tomorrow, today's digest may have come from somewhere else."""
        if not self._take(revision):
            return False
        tomorrow = self._db.now().astimezone(self._zone).date() + timedelta(days=1)
        self._db.set_setting(_AUTO_FROM_KEY, tomorrow.isoformat() if is_on else "")
        return True

    def describe(self) -> str:
        first = self.auto_from
        if first is None:
            return "по запросу"
        text = f"каждый день в {self.hour}:00, автоматически"
        return f"{text} с {day_title(first)}" if first > self._db.now().astimezone(self._zone).date() else text

    def _take(self, revision: int) -> bool:
        """Call inside a transaction with the change itself."""
        if revision != self.revision:
            return False
        self._db.set_setting(_REVISION_KEY, str(revision + 1))
        return True


class Scheduler:
    def __init__(
        self, db: Database, settings: DigestSettings, digests: Digests, queue: TurnQueue, outbox: Outbox, topics: Topics
    ) -> None:
        self._db = db
        self._settings = settings
        self._digests = digests
        self._queue = queue
        self._outbox = outbox
        self._topics = topics
        self._zone = ZoneInfo(TIMEZONE)

    async def run(self) -> None:
        while True:
            self.tick()
            await asyncio.sleep(TICK_SECONDS)

    def tick(self) -> None:
        for turn_id, is_due, is_over in self._digests.paused():
            if is_over:
                self._queue.give_up(turn_id)
            elif is_due:
                self._queue.resume(turn_id)
        with self._db.transaction():
            self._start_due()

    def _start_due(self) -> None:
        first = self._settings.auto_from
        if first is None:
            return
        now = self._db.now().astimezone(self._zone)
        moment = datetime.combine(now.date(), time(self._settings.hour), self._zone)
        if now < moment:
            moment -= timedelta(days=1)
        day = moment.date()
        if day < first or self._digests.has_auto(day):
            return
        if now - moment <= CATCH_UP:
            logger.info("digest of %s starts", day)
            self._queue.add_digest(day, AUTO)
            return
        changed_at = self._settings.hour_changed_at
        if changed_at is not None and moment < changed_at:
            # The owner has just moved the time to an hour that is over: nothing was missed.
            return
        self._digests.skip(day)
        self._outbox.put(
            f"digest-skipped:{day}",
            note(f"Вечером я не работал, сводки за {day_title(day)} не было.", [[DIGEST_NOW]]),
            topic_id=self._topics.id_of(DIGESTS),
        )
