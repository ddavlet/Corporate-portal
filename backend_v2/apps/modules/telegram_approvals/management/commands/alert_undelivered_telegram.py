"""Tell the owners in Telegram about messages that were not delivered, once per message.

Runs from backend_cron every hour under flock (see delivery_alerts.py). Recipients come from
TG_GATEWAY_OWNER_TELEGRAM_IDS, which only backend_cron has: in another container the command finds no
recipients, writes to the log and marks the messages as reported. Exit code is 0.

Examples:
    python manage.py alert_undelivered_telegram
    python manage.py alert_undelivered_telegram --dry-run
"""

from __future__ import annotations

import logging

from django.core.management.base import BaseCommand

from apps.modules.telegram_approvals.delivery_alerts import alert_undelivered

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Send the owners one Telegram message per company about undelivered messages."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true", help="Print the messages; nothing is sent or written."
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        stats = alert_undelivered(dry_run=dry_run)
        for text in stats.texts:
            self.stdout.write(f"{text}\n")
        summary = stats.summary()
        if dry_run:
            summary = f"{summary} dry_run=1"
        logger.info(summary)
        self.stdout.write(summary)
