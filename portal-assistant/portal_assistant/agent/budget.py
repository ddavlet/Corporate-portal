"""Daily spending: usage of every call, the limit, the reserve of the evening digest, one-time raises."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from ..config import TIMEZONE
from ..storage.db import Database
from .pricing import MICROS, Tokens, cost_micros

Kind = Literal["dialog", "digest"]

DAILY_LIMIT = 12 * MICROS
DIGEST_RESERVE = 2 * MICROS
DIGEST_MAX = 3 * MICROS
DIALOG_WARNING = 8 * MICROS
RAISE_STEP = 3 * MICROS


@dataclass(frozen=True)
class Spending:
    day: str
    limit: int
    reserve: int
    extra: int
    raises: int
    dialog: int
    digest: int

    @property
    def total(self) -> int:
        return self.dialog + self.digest

    @property
    def dialog_left(self) -> int:
        """The dialog never touches the reserve; a digest that took more leaves less for the dialog."""
        ceiling = self.limit + self.extra
        return min(ceiling - self.reserve - self.dialog, ceiling - self.total)

    @property
    def digest_left(self) -> int:
        return self.digest_left_after(self.digest)

    def digest_left_after(self, spent: int) -> int:
        """`spent`: what counts against the ceiling of the digest. The reserve is always there, even if the
        last dialog call went over its share."""
        available = max(self.limit + self.extra - self.total, self.reserve - self.digest)
        return min(available, DIGEST_MAX - spent)


def dollars(micros: int) -> str:
    return f"{Decimal(micros) / MICROS:.2f}".replace(".", ",")


class Budget:
    def __init__(self, db: Database) -> None:
        self._db = db
        self._zone = ZoneInfo(TIMEZONE)

    def today(self) -> str:
        return self._db.now().astimezone(self._zone).date().isoformat()

    def spending(self) -> Spending:
        day = self.today()
        self._db.execute(
            "INSERT OR IGNORE INTO budget_days (day, limit_micros, reserve_micros) VALUES (?, ?, ?)",
            (day, DAILY_LIMIT, DIGEST_RESERVE),
        )
        row = self._db.one("SELECT * FROM budget_days WHERE day = ?", (day,))
        assert row is not None
        spent = {
            item["kind"]: item["total"]
            for item in self._db.all("SELECT kind, SUM(cost_micros) AS total FROM usage WHERE day = ? GROUP BY kind", (day,))
        }
        return Spending(
            day=day,
            limit=row["limit_micros"],
            reserve=row["reserve_micros"],
            extra=row["extra_micros"],
            raises=row["raises"],
            dialog=spent.get("dialog", 0),
            digest=spent.get("digest", 0),
        )

    def allows(self, kind: Kind) -> bool:
        """Checked before every call. One call may go over: its cost is known only afterwards."""
        spending = self.spending()
        return (spending.digest_left if kind == "digest" else spending.dialog_left) > 0

    def record(self, *, kind: Kind, model: str, tokens: Tokens, turn_id: int | None, epoch_id: int | None) -> int:
        cost = cost_micros(model, tokens)
        self._db.execute(
            "INSERT INTO usage (day, kind, turn_id, epoch_id, model, input_tokens, output_tokens, cache_read_tokens, "
            "cache_write_5m_tokens, cache_write_1h_tokens, web_searches, cost_micros, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self.today(),
                kind,
                turn_id,
                epoch_id,
                model,
                tokens.input,
                tokens.output,
                tokens.cache_read,
                tokens.cache_write_5m,
                tokens.cache_write_1h,
                tokens.web_searches,
                cost,
                self._db.now_iso(),
            ),
        )
        return cost

    def raise_once(self, day: str, number: int) -> bool:
        """The button "add 3 dollars". `number` is the count of raises when it was shown, so a double
        click or an old button raises nothing."""
        self.spending()
        return (
            self._db.execute(
                "UPDATE budget_days SET extra_micros = extra_micros + ?, raises = raises + 1 "
                "WHERE day = ? AND day = ? AND raises = ?",
                (RAISE_STEP, day, self.today(), number),
            ).rowcount
            == 1
        )
