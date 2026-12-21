"""Idempotency keys of request approval cards: recipient, generation, journal blocks, manual resends."""

from __future__ import annotations

from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.modules.requests.models import Approval
from apps.modules.telegram_approvals.delivery_keys import approval_card_key, approval_resend_key
from apps.modules.telegram_approvals.models import TelegramDelivery, TelegramMessage, TelegramMessageHistory
from apps.modules.telegram_approvals.services import (
    RESEND_MAX,
    approval_card_delivery_key,
    dispatch_pending_approvals,
    resend_approval_card,
)
from apps.modules.telegram_approvals.tests_dispatch_on_commit import (
    GATEWAY_URL,
    ApprovalCardFixtureMixin,
    failed_permanent_response,
    gateway_response,
    queued_response,
)


@override_settings(MESSAGING_GATEWAY_SEND_URL=GATEWAY_URL)
class ApprovalCardKeyTests(ApprovalCardFixtureMixin, TestCase):
    def test_key_formats(self):
        self.assertEqual(approval_card_key(7, 15, "4242", 0), "t7:req-approval:15:to:4242:g0")
        self.assertEqual(approval_resend_key(7, 15, 99, 2), "t7:req-approval:15:tm:99:resend:2")

    def test_dispatch_uses_generation_zero_key(self):
        req = self.make_request()
        approval = self.add_approval(req)

        dispatch_pending_approvals(request_obj=req)

        self.assertEqual(self.gateway.sends[0]["idempotency_key"], self.card_key(approval))

    def test_new_recipient_gets_new_key_and_is_sent(self):
        req = self.make_request()
        approval = self.add_approval(req, recipient="5001")
        self.gateway.send_responses = [failed_permanent_response()]
        dispatch_pending_approvals(request_obj=req)
        self.assertEqual(
            TelegramDelivery.objects.get(idempotency_key=self.card_key(approval)).status,
            TelegramDelivery.STATUS_FAILED_PERMANENT,
        )

        Approval.objects.filter(pk=approval.pk).update(approver_recipient_id="6001", approver_external_user_id=6001)
        approval.refresh_from_db()
        sent = dispatch_pending_approvals(request_obj=req)

        self.assertEqual(sent, 1)
        self.assertEqual(len(self.gateway.sends), 2)
        self.assertEqual(self.gateway.sends[1]["idempotency_key"], self.card_key(approval, recipient="6001"))
        self.assertEqual(self.gateway.sends[1]["recipient_id"], "6001")

    def test_failed_permanent_blocks_http_until_resolved_then_next_generation(self):
        req = self.make_request()
        approval = self.add_approval(req)
        self.gateway.send_responses = [failed_permanent_response()]
        dispatch_pending_approvals(request_obj=req)

        for _ in range(3):
            self.assertEqual(dispatch_pending_approvals(request_obj=req), 0)
        self.assertEqual(len(self.gateway.sends), 1)

        TelegramDelivery.objects.filter(idempotency_key=self.card_key(approval)).update(
            status=TelegramDelivery.STATUS_RESOLVED
        )
        self.assertEqual(approval_card_delivery_key(approval, tenant_id=self.tenant.pk), self.card_key(approval, generation=1))
        sent = dispatch_pending_approvals(request_obj=req)

        self.assertEqual(sent, 1)
        self.assertEqual(self.gateway.sends[1]["idempotency_key"], self.card_key(approval, generation=1))
        approval.refresh_from_db()
        self.assertIsNotNone(approval.telegram_message_id)

    def test_queued_card_is_repeated_with_the_same_key_once_its_check_is_due(self):
        req = self.make_request()
        approval = self.add_approval(req)
        self.gateway.send_responses = [queued_response()]
        dispatch_pending_approvals(request_obj=req)
        self.assertEqual(dispatch_pending_approvals(request_obj=req), 0)
        self.assertEqual(len(self.gateway.sends), 1)

        TelegramDelivery.objects.update(next_check_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(dispatch_pending_approvals(request_obj=req), 1)

        self.assertEqual(self.gateway.sends[1]["idempotency_key"], self.gateway.sends[0]["idempotency_key"])
        self.assertEqual(
            TelegramDelivery.objects.get(idempotency_key=self.card_key(approval)).status,
            TelegramDelivery.STATUS_DELIVERED,
        )


@override_settings(MESSAGING_GATEWAY_SEND_URL=GATEWAY_URL)
class ManualResendKeyTests(ApprovalCardFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.request_row = self.make_request()
        self.approval = self.add_approval(self.request_row)
        self.first_card = TelegramMessage.objects.create(
            tenant=self.tenant, recipient_id="5001", external_user_id=5001, message_id=4321, sent_at=timezone.now()
        )
        Approval.objects.filter(pk=self.approval.pk).update(telegram_message=self.first_card)

    def _cool_down(self):
        TelegramMessage.objects.update(last_resend_at=timezone.now() - timedelta(minutes=1))

    def _current_card(self) -> TelegramMessage:
        return Approval.objects.select_related("telegram_message").get(pk=self.approval.pk).telegram_message

    def test_two_resends_in_a_row_are_both_sent_with_different_keys(self):
        first = resend_approval_card(approval_pk=self.approval.pk, actor_user=self.requester)
        self._cool_down()
        second = resend_approval_card(approval_pk=self.approval.pk, actor_user=self.requester)

        keys = [payload["idempotency_key"] for payload in self.gateway.sends]
        self.assertEqual(
            keys,
            [
                approval_resend_key(self.tenant.pk, self.approval.pk, self.first_card.pk, 1),
                approval_resend_key(self.tenant.pk, self.approval.pk, first.pk, 1),
            ],
        )
        self.assertNotEqual(first.message_id, second.message_id)
        self.assertEqual(self._current_card().pk, second.pk)
        self.assertEqual(second.resend_count, 2)
        # Old cards lose their buttons before the new one goes out.
        self.assertEqual([edit["message_id"] for edit in self.gateway.edits], [4321, first.message_id])

    def test_failed_resend_then_retry_uses_a_new_key(self):
        self.gateway.send_responses = [gateway_response(500, {"detail": "boom"})]
        self.assertIsNone(resend_approval_card(approval_pk=self.approval.pk, actor_user=self.requester))
        self.assertEqual(self._current_card().pk, self.first_card.pk)
        self.assertTrue(
            TelegramMessageHistory.objects.filter(
                telegram_message=self.first_card, action=TelegramMessageHistory.ACTION_RESEND_NEW, success=False
            ).exists()
        )
        self._cool_down()

        retried = resend_approval_card(approval_pk=self.approval.pk, actor_user=self.requester)

        keys = [payload["idempotency_key"] for payload in self.gateway.sends]
        self.assertEqual(
            keys,
            [
                approval_resend_key(self.tenant.pk, self.approval.pk, self.first_card.pk, 1),
                approval_resend_key(self.tenant.pk, self.approval.pk, self.first_card.pk, 2),
            ],
        )
        self.assertEqual(self._current_card().pk, retried.pk)
        self.assertEqual(retried.resend_count, 1)

    def test_cooldown_starts_with_the_attempt(self):
        from rest_framework.exceptions import Throttled

        self.gateway.send_responses = [gateway_response(500, {"detail": "boom"})]
        resend_approval_card(approval_pk=self.approval.pk, actor_user=self.requester)

        with self.assertRaises(Throttled):
            resend_approval_card(approval_pk=self.approval.pk, actor_user=self.requester)
        self.assertEqual(len(self.gateway.sends), 1)

    def test_queued_resends_count_towards_the_limit(self):
        self.gateway.send_responses = [queued_response() for _ in range(RESEND_MAX + 1)]
        for _ in range(RESEND_MAX):
            self.assertEqual(
                resend_approval_card(approval_pk=self.approval.pk, actor_user=self.requester).pk, self.first_card.pk
            )
            self._cool_down()

        with self.assertRaises(ValidationError):
            resend_approval_card(approval_pk=self.approval.pk, actor_user=self.requester)

        self.assertEqual(len(self.gateway.sends), RESEND_MAX)
        self.assertEqual(TelegramDelivery.objects.count(), RESEND_MAX)

    def test_attempts_on_the_current_card_add_to_its_resend_count(self):
        TelegramMessage.objects.filter(pk=self.first_card.pk).update(resend_count=RESEND_MAX - 1)
        self.gateway.send_responses = [queued_response()]
        resend_approval_card(approval_pk=self.approval.pk, actor_user=self.requester)
        self._cool_down()

        with self.assertRaises(ValidationError):
            resend_approval_card(approval_pk=self.approval.pk, actor_user=self.requester)
        self.assertEqual(len(self.gateway.sends), 1)

    def test_queued_resend_keeps_the_current_card_and_is_bound_by_reconcile(self):
        from apps.modules.telegram_approvals.delivery_reconcile import reconcile_deliveries
        from apps.modules.telegram_approvals.tests_dispatch_on_commit import sent_response

        self.gateway.send_responses = [queued_response()]
        result = resend_approval_card(approval_pk=self.approval.pk, actor_user=self.requester)
        self.assertEqual(result.pk, self.first_card.pk)
        row = TelegramDelivery.objects.get()
        self.assertEqual(row.binder, "apps.modules.telegram_approvals.binders.bind_resend_card")

        TelegramDelivery.objects.update(next_check_at=timezone.now() - timedelta(seconds=1))
        self.gateway.send_responses = [sent_response(9555, duplicate=True)]
        with self.captureOnCommitCallbacks(execute=True):
            reconcile_deliveries()

        card = self._current_card()
        self.assertEqual(card.message_id, 9555)
        self.assertEqual(card.resend_count, 1)
        row.refresh_from_db()
        self.assertEqual(row.status, TelegramDelivery.STATUS_DELIVERED)
