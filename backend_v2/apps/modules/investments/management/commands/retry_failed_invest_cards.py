"""Send again the approval cards of payouts / project investments whose delivery failed permanently.

The investment counterpart of ``redispatch_unsent_approval_cards --retry-failed``. Needed above all
for notification steps: they have no resend button, so a refused card stops the chain for good.
Dry-run by default. Confirmed and rejected records and approvers who left the company are skipped.

A card with "ambiguous:" may already be in the chat: the command warns that a duplicate is
possible. A card that was sent but could not be linked is not sent again, the reconcile job links it.

Examples:
    python manage.py retry_failed_invest_cards --tenant=3
    python manage.py retry_failed_invest_cards --invest-return-id=176,185 --apply
    python manage.py retry_failed_invest_cards --project-investment-id=204 --apply
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from apps.modules.investments.approval_card_flow import INVEST_RETURN_FLOW, PROJECT_INVESTMENT_FLOW
from apps.modules.investments.approval_redispatch import FailedCard, find_failed_cards, retry_failed_card


def _parse_ids(values: list[str] | None, *, option: str) -> list[int]:
    parts = [part.strip() for value in (values or []) for part in value.split(",") if part.strip()]
    try:
        return [int(part) for part in parts]
    except ValueError:
        raise CommandError(f"{option}: expected integers, got {parts}.")


class Command(BaseCommand):
    help = "Re-send investment approval cards whose Telegram delivery failed permanently. Dry-run by default."

    def add_arguments(self, parser):
        for option in ("--tenant", "--invest-return-id", "--project-investment-id"):
            parser.add_argument(option, action="append", help="Id. Repeatable or comma-separated.")
        parser.add_argument("--apply", action="store_true", help="Send the cards. Without it only a report is printed.")

    def handle(self, *args, **options):
        tenant_ids = _parse_ids(options["tenant"], option="--tenant")
        return_ids = _parse_ids(options["invest_return_id"], option="--invest-return-id")
        project_ids = _parse_ids(options["project_investment_id"], option="--project-investment-id")
        if not (tenant_ids or return_ids or project_ids):
            raise CommandError("A filter is required: --tenant, --invest-return-id or --project-investment-id.")

        cards: list[FailedCard] = []
        only_ids = bool(return_ids or project_ids)
        for flow, record_ids in ((INVEST_RETURN_FLOW, return_ids), (PROJECT_INVESTMENT_FLOW, project_ids)):
            if record_ids or not only_ids:
                cards += find_failed_cards(flow=flow, tenant_ids=tenant_ids, record_ids=record_ids)
        if not cards:
            self.stdout.write(self.style.SUCCESS("No failed investment cards found."))
            return

        not_delivered = []
        for card in cards:
            label = self._label(card)
            self.stdout.write(f"  + {label}: {card.delivery.last_error or 'no error text'}")
            if card.may_be_delivered and not card.only_binding_failed:
                self.stdout.write(self.style.WARNING("    сообщение могло дойти, возможен дубль"))
            if not options["apply"]:
                continue
            if retry_failed_card(card):
                self.stdout.write("    sent")
            elif card.only_binding_failed:
                self.stdout.write("    already in the chat, the reconcile job will link it within 5 minutes")
            else:
                not_delivered.append(label)
                self.stdout.write(self.style.WARNING("    not delivered yet, see the delivery journal"))

        if not options["apply"]:
            self.stdout.write(self.style.WARNING("Dry run complete, no cards sent. Re-run with --apply to send."))
        elif not_delivered:
            raise CommandError(f"{len(not_delivered)} card(s) not delivered yet: {', '.join(not_delivered)}")

    @staticmethod
    def _label(card: FailedCard) -> str:
        return (
            f"{card.flow.parent_attr} {card.parent.pk} [tenant {card.parent.tenant_id}, step {card.approval.step}, "
            f"approver {card.approval.approver_user.username}]"
        )
