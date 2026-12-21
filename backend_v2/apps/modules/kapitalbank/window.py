"""Exchange window with Kapitalbank: Monday to Friday, 07:00–20:00 Tashkent (settings.TIME_ZONE).

Scheduled runs (statement import daytime/nightly, payroll card hourly/nightly) send nothing to the
bank outside it, whatever started them; no exchange at weekends (if the balance differs on Monday, the
last runner.RECHECK_DAYS_BACK = 5 days are re-fetched, Friday to Sunday included). Manual runs are
allowed with an explicit warning.
"""

from __future__ import annotations

from datetime import datetime, time

from django.utils import timezone

WINDOW_START = time(7, 0)
WINDOW_END = time(20, 0)  # exclusive: a run started at 20:00 or later does not go to the bank
WINDOW_LABEL = "пн–пт 07:00–20:00 по Ташкенту"


def in_exchange_window(now: datetime) -> bool:
    local = timezone.localtime(now)
    return local.weekday() < 5 and WINDOW_START <= local.time() < WINDOW_END


def outside_window_warning(now: datetime) -> str:
    return (
        f"ВНИМАНИЕ: сейчас {timezone.localtime(now):%d.%m.%Y %H:%M}, вне окна обмена с Капиталбанком ({WINDOW_LABEL}). "
        "Ручной запуск всё равно пойдёт в банк."
    )
