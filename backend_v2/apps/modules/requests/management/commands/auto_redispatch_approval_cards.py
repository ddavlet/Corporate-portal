"""
Automatic re-send of approval cards that never reached the approver (cron, every 5 minutes).

Wraps the manual `redispatch_unsent_approval_cards` logic: the same request search
(`iter_requests_with_unsent_approvals`, lazy) and the same routing per request (`redispatch_request`,
which leaves a system comment for every card that went out). Card keys are deterministic, so a
repeat of the same key generation never produces a second message (the gateway answers duplicate
or queued).

Payouts and project investments (`investments.approval_redispatch`) are handled by the same run.
The groups take turns, one record each, so --limit and --max-seconds are shared and a long queue in
one group does not hold up the others. When the investments module cannot be loaded, the command
logs a warning and still sends the request cards.

Must run without an open transaction (cron, autocommit): cards go out after commit.

Skipped without any HTTP:
  * requests whose last activity (submission or a decision) is younger than --min-age-seconds:
    their cards are being sent right now by the regular path;
  * requests submitted more than --max-age-days ago;
  * requests where every unsent card waits in the delivery journal: failed_permanent (only an
    admin re-sends it with `redispatch_unsent_approval_cards --retry-failed`) or queued /
    failed_temporary before its next_check_at (the reconcile job handles it).

Exit code is 0; errors of single requests are logged and do not stop the others.

Examples:
    python manage.py auto_redispatch_approval_cards
    python manage.py auto_redispatch_approval_cards --limit 20 --max-seconds 60
    python manage.py auto_redispatch_approval_cards --kinds invest_returns,project_investments
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from importlib import import_module
from time import monotonic
from typing import Callable, Iterator

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.modules.requests.approval_redispatch import iter_requests_with_unsent_approvals, redispatch_request
from apps.modules.telegram_approvals.services import approval_card_dispatch_blocked

logger = logging.getLogger(__name__)

INVEST_MODULE = "apps.modules.investments.approval_redispatch"
GROUP_REQUESTS = "requests"
GROUPS = (GROUP_REQUESTS, "invest_returns", "project_investments")


@dataclass
class _Group:
    """One kind of records whose cards are re-sent, with its counters."""

    name: str
    # (record, unsent approvals of its current step), oldest first, lazy.
    found: Iterator
    is_blocked: Callable[[object, object], bool]
    # (record, cards to send) -> (cards sent, routing failed)
    redispatch: Callable[[object, list], tuple[int, bool]]
    attempted: int = 0
    sent: int = 0


def _requests_group(*, oldest: datetime, youngest: datetime, now: datetime) -> _Group:
    def redispatch(request_obj, ready):
        outcome = redispatch_request(request_obj, ready)
        return len(outcome.sent_approval_ids), bool(outcome.error)

    return _Group(
        name=GROUP_REQUESTS,
        # Fresh and too old requests are cut off in SQL; the exact check runs per request on demand.
        found=iter_requests_with_unsent_approvals(submitted_after=oldest, quiet_since=youngest),
        is_blocked=lambda request_obj, approval: approval_card_dispatch_blocked(
            approval, tenant_id=request_obj.tenant_id, now=now
        ),
        redispatch=redispatch,
    )


def _investment_group(name: str, *, oldest: datetime, youngest: datetime, now: datetime) -> _Group | None:
    try:
        invest = import_module(INVEST_MODULE)
    except Exception:
        logger.warning("auto_redispatch: investments module is not available, %s skipped", name, exc_info=True)
        return None

    flow = invest.FLOW_BY_GROUP[name]
    return _Group(
        name=name,
        found=invest.iter_records_with_unsent_cards(flow=flow, created_after=oldest, quiet_since=youngest),
        is_blocked=lambda parent, approval: invest.is_blocked(flow=flow, parent=parent, approval=approval, now=now),
        redispatch=lambda parent, _ready: (invest.redispatch_record(flow=flow, parent=parent), False),
    )


def _parse_kinds(value: str) -> list[str]:
    kinds = [part.strip() for part in value.split(",") if part.strip()]
    unknown = sorted(set(kinds) - set(GROUPS))
    if unknown or not kinds:
        raise CommandError(f"--kinds: unknown or empty {unknown}. Allowed: {', '.join(GROUPS)}.")
    return [name for name in GROUPS if name in kinds]


class Command(BaseCommand):
    help = "Re-send approval cards that were never delivered (automatic, for cron)."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=50, help="Records re-sent per run (default 50).")
        parser.add_argument(
            "--max-seconds", type=float, default=240, help="Stop starting new requests after this many seconds."
        )
        parser.add_argument(
            "--min-age-seconds",
            type=int,
            default=120,
            help="Skip requests with a submission or decision younger than this (default 120).",
        )
        parser.add_argument(
            "--max-age-days", type=int, default=30, help="Skip requests submitted earlier than this (default 30)."
        )
        parser.add_argument(
            "--kinds", default=",".join(GROUPS), help=f"Comma-separated groups (default all): {', '.join(GROUPS)}."
        )

    def handle(self, *args, **options):
        limit = options["limit"]
        max_seconds = options["max_seconds"]
        min_age = options["min_age_seconds"]
        max_age_days = options["max_age_days"]
        if limit <= 0 or max_seconds <= 0 or max_age_days <= 0 or min_age < 0:
            raise CommandError(
                "--limit, --max-seconds and --max-age-days must be positive, --min-age-seconds not negative."
            )

        kinds = _parse_kinds(options["kinds"])

        started = monotonic()
        now = timezone.now()
        oldest = now - timedelta(days=max_age_days)
        youngest = now - timedelta(seconds=min_age)
        skipped = errors = 0

        window = {"oldest": oldest, "youngest": youngest, "now": now}
        groups = [
            _requests_group(**window) if name == GROUP_REQUESTS else _investment_group(name, **window)
            for name in kinds
        ]
        groups = [group for group in groups if group is not None]
        active = list(groups)
        while active:
            # The groups take turns: the first one goes to the end of the line after its record.
            group = active.pop(0)
            try:
                item = next(group.found, None)
            except Exception:
                errors += 1
                logger.exception("auto_redispatch: search failed kind=%s", group.name)
                continue
            if item is None:
                continue
            if sum(g.attempted for g in groups) >= limit:
                logger.warning("auto_redispatch: --limit %s reached, the rest waits for the next run", limit)
                break
            if monotonic() - started >= max_seconds:
                logger.warning("auto_redispatch: --max-seconds %s reached, the rest waits for the next run", max_seconds)
                break
            active.append(group)
            record, unsent = item
            try:
                ready = [approval for approval in unsent if not group.is_blocked(record, approval)]
                if not ready:
                    skipped += 1
                    continue
                group.attempted += 1
                sent, failed = group.redispatch(record, ready)
            except Exception:
                errors += 1
                logger.exception("auto_redispatch: record failed kind=%s id=%s", group.name, record.pk)
                continue
            group.sent += sent
            errors += int(failed)

        attempted_by = {group.name: group.attempted for group in groups}
        sent_by = {group.name: group.sent for group in groups}
        # requests= counts requests only; sent, skipped and errors are totals of all groups.
        by_group = " ".join(
            f"{name}={attempted_by.get(name, 0)} {name}_sent={sent_by.get(name, 0)}"
            for name in GROUPS
            if name != GROUP_REQUESTS
        )
        summary = (
            f"auto_redispatch requests={attempted_by.get(GROUP_REQUESTS, 0)} sent={sum(sent_by.values())} "
            f"skipped={skipped} errors={errors} seconds={monotonic() - started:.2f} "
            f"requests_sent={sent_by.get(GROUP_REQUESTS, 0)} {by_group}"
        )
        logger.info(summary)
        self.stdout.write(summary)
