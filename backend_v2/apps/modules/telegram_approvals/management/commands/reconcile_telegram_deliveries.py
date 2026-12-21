"""Repeat due rows of the Telegram delivery journal and bind cards the gateway delivered later.

Runs from backend_cron every 5 minutes under flock. Rows in queued / failed_temporary whose
next_check_at has come are repeated with the same idempotency key (see delivery_reconcile.py).
Exit code is 0 unless the arguments are invalid; the summary line goes to the log.

Examples:
    python manage.py reconcile_telegram_deliveries
    python manage.py reconcile_telegram_deliveries --limit 50 --max-seconds 60
"""

from __future__ import annotations

import logging

from django.core.management.base import BaseCommand, CommandError

from apps.modules.telegram_approvals.delivery_reconcile import (
    DEFAULT_LIMIT,
    DEFAULT_MAX_SECONDS,
    reconcile_deliveries,
)

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Repeat queued / temporarily failed Telegram deliveries and bind the delivered cards."

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit", type=int, default=DEFAULT_LIMIT, help=f"Rows per run (default {DEFAULT_LIMIT})."
        )
        parser.add_argument(
            "--max-seconds",
            type=float,
            default=DEFAULT_MAX_SECONDS,
            help=f"Stop taking new rows after this many seconds (default {DEFAULT_MAX_SECONDS}).",
        )

    def handle(self, *args, **options):
        limit = options["limit"]
        max_seconds = options["max_seconds"]
        if limit <= 0:
            raise CommandError("--limit must be a positive integer.")
        if max_seconds <= 0:
            raise CommandError("--max-seconds must be positive.")
        stats = reconcile_deliveries(limit=limit, max_seconds=max_seconds)
        summary = stats.summary()
        logger.info(summary)
        self.stdout.write(summary)
