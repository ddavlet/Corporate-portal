"""Automatic re-send of undelivered approval cards (cron) and the admin --retry-failed."""

from __future__ import annotations

from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.modules.requests import payment_step_guards
from apps.modules.requests.approval_redispatch import redispatch_request, unsent_active_approvals
from apps.modules.requests.models import Approval, Request, RequestComment
from apps.modules.telegram_approvals.models import TelegramDelivery
from apps.modules.telegram_approvals.tests_dispatch_on_commit import (
    GATEWAY_URL,
    ApprovalCardFixtureMixin,
    failed_permanent_response,
    queued_response,
    simulate_autocommit,
)

User = get_user_model()

AUTO = "auto_redispatch_approval_cards"
MANUAL = "redispatch_unsent_approval_cards"
AUTO_MODULE = "apps.modules.requests.management.commands.auto_redispatch_approval_cards"


@override_settings(MESSAGING_GATEWAY_SEND_URL=GATEWAY_URL)
class AutoRedispatchApprovalCardsTests(ApprovalCardFixtureMixin, TestCase):
    """Cron runs in autocommit: the cards go out after the routing transaction commits, before the
    command counts them. TestCase keeps an outer atomic, so ``simulate_autocommit`` runs the on_commit
    hooks at once."""

    def setUp(self):
        super().setUp()
        simulate_autocommit(self)
        # The system account must be pk=1 (see approval_redispatch._leave_system_comment).
        if not User.objects.filter(pk=1).exists():
            User.objects.create(pk=1, username="system-auto-redispatch", full_name="Система")

    def _stuck(self, *, minutes_ago=10, recipient="5001", user=None):
        """A request whose first card never reached the approver."""
        req = self.make_request(submitted_at=timezone.now() - timedelta(minutes=minutes_ago))
        approval = self.add_approval(req, user=user, recipient=recipient)
        return req, approval

    def _run(self, *args, command=AUTO):
        out = StringIO()
        call_command(command, *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    def test_sends_the_card_and_leaves_a_system_comment(self):
        req, approval = self._stuck()

        output = self._run()

        approval.refresh_from_db()
        self.assertIsNotNone(approval.telegram_message_id)
        self.assertEqual(self.gateway.sends[0]["idempotency_key"], self.card_key(approval))
        comment = RequestComment.objects.get(request=req)
        self.assertEqual(comment.created_by_id, 1)
        self.assertIn("cards-approver", comment.body)
        self.assertRegex(output, r"auto_redispatch requests=1 sent=1 skipped=0 errors=0 seconds=[\d.]+")

    def test_second_run_after_200_makes_no_http(self):
        self._stuck()
        self._run()

        self._run()

        self.assertEqual(len(self.gateway.sends), 1)
        self.assertEqual(RequestComment.objects.count(), 1)

    def test_second_run_after_202_waits_for_the_journal_check(self):
        _req, approval = self._stuck()
        self.gateway.send_responses = [queued_response()]
        self._run()

        output = self._run()

        self.assertEqual(len(self.gateway.sends), 1)
        row = TelegramDelivery.objects.get(idempotency_key=self.card_key(approval))
        self.assertEqual(row.status, TelegramDelivery.STATUS_QUEUED)
        self.assertGreater(row.next_check_at, timezone.now())
        self.assertIn("skipped=1", output)
        self.assertFalse(RequestComment.objects.exists())

    def test_permanent_failure_is_skipped_on_every_run(self):
        _req, approval = self._stuck()
        self.gateway.send_responses = [failed_permanent_response()]
        self._run()

        for _ in range(3):
            output = self._run()
            self.assertIn("requests=0 sent=0 skipped=1", output)

        self.assertEqual(len(self.gateway.sends), 1)
        approval.refresh_from_db()
        self.assertIsNone(approval.telegram_message_id)

    def test_retry_failed_sends_the_next_generation(self):
        req, approval = self._stuck()
        self.gateway.send_responses = [failed_permanent_response()]
        self._run()

        output = self._run("--request-id", str(req.pk), "--apply", "--retry-failed", command=MANUAL)

        self.assertEqual(len(self.gateway.sends), 2)
        self.assertEqual(self.gateway.sends[1]["idempotency_key"], self.card_key(approval, generation=1))
        self.assertEqual(
            TelegramDelivery.objects.get(idempotency_key=self.card_key(approval)).status,
            TelegramDelivery.STATUS_RESOLVED,
        )
        approval.refresh_from_db()
        self.assertIsNotNone(approval.telegram_message_id)
        self.assertIn("resolved", output)

    def test_retry_failed_warns_about_a_possible_duplicate(self):
        req, approval = self._stuck()
        self.gateway.send_responses = [failed_permanent_response(detail="Telegram error: ambiguous: ReadTimeout")]
        self._run()
        self.assertIn("ambiguous", TelegramDelivery.objects.get(idempotency_key=self.card_key(approval)).last_error)

        output = self._run("--tenant", str(self.tenant.pk), "--apply", "--retry-failed", command=MANUAL)

        self.assertIn("сообщение могло дойти", output)
        self.assertEqual(len(self.gateway.sends), 2)

    def test_retry_failed_needs_apply_and_a_filter(self):
        req, _approval = self._stuck()
        with self.assertRaises(CommandError):
            self._run("--request-id", str(req.pk), "--retry-failed", command=MANUAL)
        with self.assertRaises(CommandError):
            self._run("--apply", "--retry-failed", command=MANUAL)
        self.mock_post.assert_not_called()

    def test_fresh_and_too_old_requests_are_skipped(self):
        _fresh_req, fresh = self._stuck(minutes_ago=0)
        _old_req, old = self._stuck(minutes_ago=31 * 24 * 60, recipient="5002", user=self.second_approver)

        output = self._run()

        self.mock_post.assert_not_called()
        self.assertIn("requests=0", output)
        for approval in (fresh, old):
            approval.refresh_from_db()
            self.assertIsNone(approval.telegram_message_id)

    def test_recent_decision_counts_as_fresh_activity(self):
        req, _approval = self._stuck()
        self.add_approval(
            req,
            user=self.second_approver,
            recipient="5002",
            step=1,
            decision=Approval.DECISION_APPROVED,
        )
        Approval.objects.filter(request=req, decision=Approval.DECISION_APPROVED).update(decided_at=timezone.now())

        self._run()

        self.mock_post.assert_not_called()

    def test_error_of_one_request_does_not_stop_the_others(self):
        broken_req, _broken = self._stuck(minutes_ago=20)
        _healthy_req, healthy = self._stuck(minutes_ago=10, recipient="5002", user=self.second_approver)

        def flaky(request_obj, unsent):
            if request_obj.pk == broken_req.pk:
                raise RuntimeError("boom")
            return redispatch_request(request_obj, unsent)

        with patch(f"{AUTO_MODULE}.redispatch_request", side_effect=flaky):
            with self.assertLogs(AUTO_MODULE, level="ERROR"):
                output = self._run()

        healthy.refresh_from_db()
        self.assertIsNotNone(healthy.telegram_message_id)
        self.assertIn("errors=1", output)

    def test_request_limit(self):
        stuck = [
            self._stuck(minutes_ago=30 - index, recipient=f"50{index}1")[1]
            for index in range(3)
        ]

        output = self._run("--limit", "2")

        self.assertIn("requests=2 sent=2", output)
        self.assertEqual(len(self.gateway.sends), 2)
        sent = []
        for approval in stuck:
            approval.refresh_from_db()
            sent.append(approval.telegram_message_id is not None)
        self.assertEqual(sent, [True, True, False])

    def test_suppressed_payroll_payment_step_is_not_picked(self):
        req = self.make_request(status=Request.STATUS_APPROVED, submitted_at=timezone.now() - timedelta(minutes=10))
        payment = self.add_approval(req, step=2, step_type=Approval.STEP_TYPE_PAYMENT)

        def suppressor(*, request_obj):
            return "payroll portal payout"

        with patch.object(payment_step_guards, "PAYMENT_STEP_SUPPRESSORS", (suppressor,)):
            self.assertEqual(unsent_active_approvals(req), [])
            with patch(f"{AUTO_MODULE}.redispatch_request") as mocked_redispatch:
                output = self._run()

        mocked_redispatch.assert_not_called()
        self.mock_post.assert_not_called()
        self.assertIn("requests=0 sent=0 skipped=0", output)
        payment.refresh_from_db()
        self.assertIsNone(payment.telegram_message_id)

    def test_bad_arguments_are_refused(self):
        with self.assertRaises(CommandError):
            self._run("--limit", "0")


@override_settings(MESSAGING_GATEWAY_SEND_URL=GATEWAY_URL)
class RedispatchRequestTransactionContractTests(ApprovalCardFixtureMixin, TestCase):
    def test_refuses_to_run_inside_a_transaction(self):
        req = self.make_request(submitted_at=timezone.now() - timedelta(minutes=10))
        approval = self.add_approval(req)

        # TestCase wraps every test in transaction.atomic(): the cards would go out only after it.
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            with self.assertRaises(RuntimeError):
                redispatch_request(req, [approval])

        self.assertEqual(callbacks, [])

        self.mock_post.assert_not_called()
        self.assertFalse(RequestComment.objects.exists())
