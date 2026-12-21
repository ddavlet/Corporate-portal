"""Reconcile job of the TelegramDelivery journal: repeat by key, bind late cards, backoff, limits."""

from __future__ import annotations

from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import requests
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone
from urllib3.exceptions import MaxRetryError, NewConnectionError

from apps.modules.requests.models import Approval, Request
from apps.modules.telegram_approvals import binders
from apps.modules.telegram_approvals.delivery_reconcile import (
    MAX_ERROR_ATTEMPTS,
    _claim_next,
    backoff_delay,
    reconcile_deliveries,
)
from apps.modules.telegram_approvals.models import TelegramDelivery, TelegramMessage
from apps.modules.telegram_approvals.services import dispatch_pending_approvals
from apps.modules.telegram_approvals.tests_dispatch_on_commit import (
    BOT_TOKEN,
    GATEWAY_URL,
    ApprovalCardFixtureMixin,
    failed_permanent_response,
    queued_response,
    sent_response,
)


def _refused() -> requests.exceptions.ConnectionError:
    reason = NewConnectionError(None, "Failed to establish a new connection: [Errno 111] Connection refused")
    return requests.exceptions.ConnectionError(MaxRetryError(None, "/v1/messaging/send", reason=reason))


@override_settings(MESSAGING_GATEWAY_SEND_URL=GATEWAY_URL)
class ReconcileDeliveriesTests(ApprovalCardFixtureMixin, TestCase):
    def _queued_card(self, *, recipient="5001", step_type=Approval.STEP_TYPE_SERIAL, request_obj=None, user=None):
        """An approval whose card the gateway queued (202): journal row due right now."""
        req = request_obj or self.make_request()
        approval = self.add_approval(req, user=user, recipient=recipient, step_type=step_type)
        self.gateway.send_responses.append(queued_response())
        dispatch_pending_approvals(request_obj=req)
        row = TelegramDelivery.objects.get(idempotency_key=self.card_key(approval))
        TelegramDelivery.objects.filter(pk=row.pk).update(next_check_at=timezone.now() - timedelta(seconds=1))
        row.refresh_from_db()
        return req, approval, row

    def _reconcile(self, **kwargs):
        with self.captureOnCommitCallbacks(execute=True):
            return reconcile_deliveries(**kwargs)

    def test_queued_then_200_binds_once_and_marks_delivered(self):
        _req, approval, row = self._queued_card()
        self.assertNotIn("bot_token", row.payload)
        self.gateway.send_responses = [sent_response(8801, duplicate=True)]

        stats = self._reconcile()

        self.assertEqual((stats.checked, stats.delivered, stats.errors), (1, 1, 0))
        repeat = self.gateway.sends[-1]
        self.assertEqual(repeat["idempotency_key"], row.idempotency_key)
        self.assertEqual(repeat["bot_token"], BOT_TOKEN)
        self.assertEqual(repeat["text"], row.payload["text"])
        row.refresh_from_db()
        approval.refresh_from_db()
        self.assertEqual(row.status, TelegramDelivery.STATUS_DELIVERED)
        self.assertEqual(row.payload, {})
        self.assertIsNone(row.next_check_at)
        self.assertEqual(approval.telegram_message_id, row.telegram_message_id)
        self.assertEqual(approval.telegram_message.message_id, 8801)
        self.assertEqual(TelegramMessage.objects.count(), 1)

    def test_second_run_after_delivered_makes_no_http(self):
        self._queued_card()
        self.gateway.send_responses = [sent_response(8802)]
        self._reconcile()
        calls = self.mock_post.call_count

        stats = self._reconcile()

        self.assertEqual(stats.checked, 0)
        self.assertEqual(self.mock_post.call_count, calls)

    def test_queued_notification_is_approved_and_next_step_goes_out(self):
        req = self.make_request()
        serial = self.add_approval(req, user=self.second_approver, step=2, recipient="5002")
        _req, notification, _row = self._queued_card(request_obj=req, step_type=Approval.STEP_TYPE_NOTIFICATION)
        self.assertEqual(len(self.gateway.sends), 1)
        self.gateway.send_responses = [sent_response(8803, duplicate=True)]

        self._reconcile()

        notification.refresh_from_db()
        serial.refresh_from_db()
        req.refresh_from_db()
        self.assertEqual(notification.decision, Approval.DECISION_APPROVED)
        self.assertEqual(req.status, Request.STATUS_PROGRESS_2)
        self.assertIsNotNone(serial.telegram_message_id)
        self.assertEqual(self.gateway.sends[-1]["recipient_id"], "5002")
        self.assertTrue(self.gateway.sends[-1]["buttons"])

    def test_202_moves_the_check_five_minutes_ahead(self):
        _req, _approval, row = self._queued_card()
        self.gateway.send_responses = [queued_response()]
        before = timezone.now()

        stats = self._reconcile()

        self.assertEqual(stats.queued, 1)
        row.refresh_from_db()
        self.assertEqual(row.status, TelegramDelivery.STATUS_QUEUED)
        self.assertEqual(row.attempts, 2)
        self.assertGreaterEqual(row.next_check_at, before + timedelta(minutes=5))
        self.assertLess(row.next_check_at, before + timedelta(minutes=6))

    def test_502_permanent_failure(self):
        _req, approval, row = self._queued_card()
        self.gateway.send_responses = [failed_permanent_response()]

        stats = self._reconcile()

        self.assertEqual(stats.failed_permanent, 1)
        row.refresh_from_db()
        self.assertEqual(row.status, TelegramDelivery.STATUS_FAILED_PERMANENT)
        self.assertEqual(row.error_code, 403)
        self.assertIn("blocked", row.last_error)
        self.assertIsNone(row.next_check_at)
        approval.refresh_from_db()
        self.assertIsNone(approval.telegram_message_id)

    def test_502_ambiguous_failure_keeps_the_marker(self):
        _req, _approval, row = self._queued_card()
        self.gateway.send_responses = [
            failed_permanent_response(detail="Telegram error: ambiguous: ReadTimeout x5", code=None)
        ]

        self._reconcile()

        row.refresh_from_db()
        self.assertEqual(row.status, TelegramDelivery.STATUS_FAILED_PERMANENT)
        self.assertTrue(row.last_error.startswith("ambiguous:"), row.last_error)

    def test_connection_error_backs_off(self):
        _req, _approval, row = self._queued_card()
        TelegramDelivery.objects.filter(pk=row.pk).update(attempts=3)
        self.gateway.send_responses = [_refused(), _refused()]
        before = timezone.now()

        stats = self._reconcile()

        self.assertEqual(stats.errors, 1)
        row.refresh_from_db()
        self.assertEqual(row.status, TelegramDelivery.STATUS_FAILED_TEMPORARY)
        self.assertEqual(row.attempts, 4)
        self.assertGreaterEqual(row.next_check_at, before + timedelta(minutes=20))
        self.assertLess(row.next_check_at, before + timedelta(minutes=21))

    def test_backoff_doubles_up_to_one_hour(self):
        self.assertEqual(backoff_delay(1), timedelta(minutes=5))
        self.assertEqual(backoff_delay(2), timedelta(minutes=10))
        self.assertEqual(backoff_delay(4), timedelta(minutes=40))
        self.assertEqual(backoff_delay(10), timedelta(hours=1))

    def test_binder_error_on_one_row_does_not_stop_the_others(self):
        _req1, broken, broken_row = self._queued_card(recipient="5001")
        _req2, healthy, healthy_row = self._queued_card(recipient="5002", user=self.second_approver)
        self.gateway.send_responses = [sent_response(8811, duplicate=True), sent_response(8812, duplicate=True)]
        real_bind = binders.bind_approval_card

        def flaky(approval, message):
            if approval.pk == broken.pk:
                raise RuntimeError("binder failed")
            return real_bind(approval, message)

        before = timezone.now()
        with patch.object(binders, "bind_approval_card", side_effect=flaky):
            with self.assertLogs("apps.modules.telegram_approvals.delivery_reconcile", level="ERROR") as logs:
                stats = self._reconcile()

        self.assertEqual((stats.checked, stats.delivered, stats.errors), (2, 1, 1))
        self.assertIn(broken_row.idempotency_key, "\n".join(logs.output))
        healthy_row.refresh_from_db()
        healthy.refresh_from_db()
        self.assertEqual(healthy_row.status, TelegramDelivery.STATUS_DELIVERED)
        self.assertIsNotNone(healthy.telegram_message_id)
        broken_row.refresh_from_db()
        self.assertEqual(broken_row.status, TelegramDelivery.STATUS_QUEUED)
        self.assertGreaterEqual(broken_row.next_check_at, before + timedelta(minutes=5))

    def test_row_with_a_failing_binder_is_given_up_after_max_attempts(self):
        _req, approval, row = self._queued_card()
        self.gateway.send_responses = [sent_response(8813, duplicate=True), sent_response(8813, duplicate=True)]

        with patch.object(binders, "bind_approval_card", side_effect=RuntimeError("binder failed")):
            with self.assertLogs("apps.modules.telegram_approvals.delivery_reconcile", level="ERROR"):
                self._reconcile()
            row.refresh_from_db()
            self.assertEqual((row.status, row.attempts), (TelegramDelivery.STATUS_QUEUED, 2))

            TelegramDelivery.objects.filter(pk=row.pk).update(
                attempts=MAX_ERROR_ATTEMPTS - 1, next_check_at=timezone.now() - timedelta(seconds=1)
            )
            with self.assertLogs("apps.modules.telegram_approvals.delivery_reconcile", level="ERROR"):
                self._reconcile()

        row.refresh_from_db()
        self.assertEqual(row.status, TelegramDelivery.STATUS_FAILED_PERMANENT)
        self.assertEqual(row.attempts, MAX_ERROR_ATTEMPTS)
        self.assertTrue(row.last_error.startswith("ambiguous: binder: RuntimeError"), row.last_error)
        self.assertIsNone(row.next_check_at)
        sends = len(self.gateway.sends)
        self._reconcile()
        self.assertEqual(len(self.gateway.sends), sends)
        approval.refresh_from_db()
        self.assertIsNone(approval.telegram_message_id)

    def test_claimed_row_comes_with_its_tenant(self):
        self._queued_card()

        row = _claim_next(exclude_ids=set())

        with self.assertNumQueries(0):
            self.assertEqual(row.tenant.pk, self.tenant.pk)

    def test_row_limit(self):
        for index in range(3):
            self._queued_card(recipient=f"50{index}1")
        sends_before = len(self.gateway.sends)

        stats = self._reconcile(limit=2)

        self.assertEqual(stats.checked, 2)
        self.assertEqual(len(self.gateway.sends), sends_before + 2)
        self.assertEqual(
            TelegramDelivery.objects.filter(
                status=TelegramDelivery.STATUS_QUEUED, next_check_at__lte=timezone.now()
            ).count(),
            1,
        )

    def test_late_card_of_decided_approval_is_deactivated_not_bound(self):
        _req, approval, row = self._queued_card()
        Approval.objects.filter(pk=approval.pk).update(decision=Approval.DECISION_APPROVED, decided_at=timezone.now())
        self.gateway.send_responses = [sent_response(8821, duplicate=True)]

        self._reconcile()

        row.refresh_from_db()
        approval.refresh_from_db()
        self.assertEqual(row.status, TelegramDelivery.STATUS_DELIVERED)
        self.assertIsNone(approval.telegram_message_id)
        self.assertEqual([(edit["message_id"], edit["buttons"]) for edit in self.gateway.edits], [(8821, [])])

    def test_command_prints_summary_and_rejects_bad_arguments(self):
        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("reconcile_telegram_deliveries", stdout=out)
        self.assertRegex(
            out.getvalue(),
            r"reconcile_deliveries checked=0 delivered=0 queued=0 failed_permanent=0 errors=0 seconds=[\d.]+",
        )
        with self.assertRaises(CommandError):
            call_command("reconcile_telegram_deliveries", "--limit", "0", stdout=StringIO())
