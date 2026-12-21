"""
Automatic re-send of approval cards that never reached the approver (cron, every 5 minutes).

Wraps the manual `redispatch_unsent_approval_cards` logic: the same request search
(`iter_requests_with_unsent_approvals`, lazy) and the same routing per request (`redispatch_request`,
which leaves a system comment for every card that went out). Card keys are deterministic, so a
repeat of the same key generation never produces a second message (the gateway answers duplicate
or queued).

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
"""

from __future__ import annotations

import logging
from datetime import timedelta
from time import monotonic

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.modules.requests.approval_redispatch import iter_requests_with_unsent_approvals, redispatch_request
from apps.modules.telegram_approvals.services import approval_card_dispatch_blocked

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Re-send approval cards that were never delivered (automatic, for cron)."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=50, help="Requests re-sent per run (default 50).")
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

    def handle(self, *args, **options):
        limit = options["limit"]
        max_seconds = options["max_seconds"]
        min_age = options["min_age_seconds"]
        max_age_days = options["max_age_days"]
        if limit <= 0 or max_seconds <= 0 or max_age_days <= 0 or min_age < 0:
            raise CommandError(
                "--limit, --max-seconds and --max-age-days must be positive, --min-age-seconds not negative."
            )

        started = monotonic()
        now = timezone.now()
        oldest = now - timedelta(days=max_age_days)
        youngest = now - timedelta(seconds=min_age)
        attempted = sent = skipped = errors = 0

        # Fresh and too old requests are cut off in SQL; the exact check runs per request on demand.
        found = iter_requests_with_unsent_approvals(submitted_after=oldest, quiet_since=youngest)
        for request_obj, unsent in found:
            if attempted >= limit:
                logger.warning("auto_redispatch: --limit %s reached, the rest waits for the next run", limit)
                break
            if monotonic() - started >= max_seconds:
                logger.warning("auto_redispatch: --max-seconds %s reached, the rest waits for the next run", max_seconds)
                break
            try:
                ready = [
                    approval
                    for approval in unsent
                    if not approval_card_dispatch_blocked(approval, tenant_id=request_obj.tenant_id, now=now)
                ]
                if not ready:
                    skipped += 1
                    continue
                attempted += 1
                outcome = redispatch_request(request_obj, ready)
            except Exception:
                errors += 1
                logger.exception("auto_redispatch: request failed request_id=%s", request_obj.pk)
                continue
            sent += len(outcome.sent_approval_ids)
            if outcome.error:
                errors += 1

        summary = (
            f"auto_redispatch requests={attempted} sent={sent} skipped={skipped} errors={errors} "
            f"seconds={monotonic() - started:.2f}"
        )
        logger.info(summary)
        self.stdout.write(summary)
