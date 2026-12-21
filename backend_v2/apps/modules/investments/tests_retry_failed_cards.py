"""retry_failed_invest_cards: investment cards after a permanent delivery failure."""

from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from apps.modules.investments.models import InvestmentReturnApproval, InvestReturn
from apps.modules.investments.tests_delivery_keys import NOTIFICATION, InvestCardFixtureMixin
from apps.modules.telegram_approvals.fixtures import QUEUED, REFUSED, answers, run_reconcile, sent_keys
from apps.modules.telegram_approvals.models import TelegramDelivery
from apps.modules.telegram_approvals.tests_dispatch_on_commit import simulate_autocommit

HANDLERS = "apps.modules.investments.events.INVEST_RETURN_CONFIRMED_HANDLERS"


class RetryFailedInvestCardsTests(InvestCardFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        simulate_autocommit(self)
        self.invest_return = self.make_return()

    def _run(self, *args) -> str:
        out = StringIO()
        call_command("retry_failed_invest_cards", *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    def _refused_notification(self) -> InvestmentReturnApproval:
        approval = self.add_return_approval(self.invest_return, step_type=NOTIFICATION, recipient="-100777")
        self.gw.side_effect = answers(REFUSED, {"message_id": 91})
        self.route(self.invest_return)
        return approval

    def _apply(self) -> str:
        return self._run("--invest-return-id", str(self.invest_return.pk), "--apply")

    def test_refused_notification_is_sent_with_the_next_key_and_finishes_the_chain(self):
        approval = self._refused_notification()

        self._apply()

        self.assertEqual(
            sent_keys(self.gw), [self.return_key(approval), self.return_key(approval, generation=1)]
        )
        approval.refresh_from_db()
        self.invest_return.refresh_from_db()
        self.assertEqual(approval.decision, InvestmentReturnApproval.DECISION_APPROVED)
        self.assertTrue(self.invest_return.confirmed)

    def test_dry_run_sends_and_changes_nothing(self):
        self._refused_notification()

        output = self._run("--tenant", str(self.tenant.pk))

        self.assertIn(f"invest_return {self.invest_return.pk} ", output)
        self.assertEqual(len(sent_keys(self.gw)), 1)
        self.assertEqual(TelegramDelivery.objects.get().status, TelegramDelivery.STATUS_FAILED_PERMANENT)

    def test_card_that_only_failed_to_bind_keeps_its_key(self):
        approval = self.add_return_approval(self.invest_return, step_type=NOTIFICATION, recipient="-100777")
        self.gw.side_effect = answers(QUEUED, {"message_id": 92, "duplicate": True})
        self.route(self.invest_return)
        TelegramDelivery.objects.update(
            status=TelegramDelivery.STATUS_FAILED_PERMANENT,
            last_error="ambiguous: binder: RuntimeError",
            attempts=12,
            next_check_at=None,
            alerted_at=timezone.now(),
        )

        self._apply()
        self.assertEqual(len(sent_keys(self.gw)), 1)
        self.assertIsNone(TelegramDelivery.objects.get().alerted_at)
        run_reconcile()

        self.assertEqual(sent_keys(self.gw), [self.return_key(approval)] * 2)
        approval.refresh_from_db()
        self.assertEqual(approval.decision, InvestmentReturnApproval.DECISION_APPROVED)

    def test_confirmed_record_is_left_out(self):
        self._refused_notification()
        InvestReturn.objects.filter(pk=self.invest_return.pk).update(confirmed=True)

        self._apply()

        self.assertEqual(len(sent_keys(self.gw)), 1)

    def test_filter_is_required(self):
        with self.assertRaises(CommandError):
            self._run("--apply")


class ConfirmedEventFromCronTests(InvestCardFixtureMixin, TestCase):
    """The last notification step closed by a cron command announces the payout exactly once."""

    def setUp(self):
        super().setUp()
        simulate_autocommit(self)
        self.handler = Mock(__name__="test_handler")
        patcher = patch(HANDLERS, (self.handler,))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.invest_return = self.make_return()

    def _add_last_notification(self) -> InvestmentReturnApproval:
        return self.add_return_approval(self.invest_return, step_type=NOTIFICATION, recipient="-100777")

    def _assert_announced_once(self):
        self.handler.assert_called_once()
        self.assertEqual(self.handler.call_args.kwargs["invest_return"].pk, self.invest_return.pk)

    def test_reconcile_job(self):
        self._add_last_notification()
        self.gw.side_effect = answers(QUEUED, {"message_id": 93})
        self.route(self.invest_return)
        self.handler.assert_not_called()

        run_reconcile()
        run_reconcile()

        self._assert_announced_once()

    def test_auto_redispatch_job(self):
        approval = self._add_last_notification()
        InvestmentReturnApproval.objects.filter(pk=approval.pk).update(
            created_at=timezone.now() - timedelta(minutes=10)
        )

        for _ in range(2):
            call_command("auto_redispatch_approval_cards", stdout=StringIO())

        self._assert_announced_once()
