"""TelegramDelivery journal written by TelegramDispatcher.deliver()."""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

import requests
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from apps.modules.requests.models import Approval, Request
from apps.modules.telegram_approvals.admin import TelegramDeliveryAdmin
from apps.modules.telegram_approvals.models import TelegramDelivery, TelegramMessage, TelegramMessageHistory
from apps.modules.telegram_approvals.services import (
    OUTCOME_FAILED_PERMANENT,
    OUTCOME_FAILED_TEMPORARY,
    OUTCOME_QUEUED,
    OUTCOME_SENT,
    OUTCOME_SKIPPED,
    OUTCOME_UNKNOWN,
    TelegramDispatcher,
)
from apps.tenants.models import Tenant

User = get_user_model()

GATEWAY_URL = "https://example.com/v1/messaging/send"
BOT_TOKEN = "222:BBBLEDGERTOKEN"
SERVICES = "apps.modules.telegram_approvals.services"


def _resp(status: int, body=None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.content = json.dumps(body).encode() if body is not None else b""
    resp.json.return_value = body
    resp.text = json.dumps(body) if body is not None else ""
    return resp


QUEUED = {"ok": True, "queued": True, "outbox_id": 3, "status": "pending"}


@override_settings(MESSAGING_GATEWAY_SEND_URL=GATEWAY_URL)
@patch(f"{SERVICES}.time.sleep")
@patch(f"{SERVICES}.requests.post")
class TelegramDeliveryLedgerTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="LedgerCo", subdomain="ledgerco", is_active=True)
        self.tenant.set_telegram_bot_token(BOT_TOKEN)
        self.tenant.save(update_fields=["telegram_bot_token_enc"])
        self.user = User.objects.create_user(username="ledger-user", password="x")
        self.request_row = Request.objects.create(
            tenant=self.tenant,
            created_by=self.user,
            requester=self.user,
            title="Ledger test",
            status=Request.STATUS_PROGRESS_1,
            billing_date=timezone.now().date(),
            payment_type="Наличные",
        )
        self.approval = Approval.objects.create(
            request=self.request_row,
            approver_user=self.user,
            approver_recipient_id="424242",
            approver_external_user_id=424242,
            step=1,
            decision=Approval.DECISION_PENDING,
        )
        self.key = f"t{self.tenant.pk}:req-approval:{self.approval.pk}:to:424242:g1"

    def _deliver(self, **kwargs):
        params = {
            "action": "send_interactive",
            "recipient_id": 424242,
            "text": "Approve?",
            "idempotency_key": self.key,
            "kind": "req-approval",
            "link": self.approval,
            "binder": "apps.modules.telegram_approvals.binders.bind_approval_card",
            "external_user_id": 424242,
            "approval_id": self.approval.pk,
            "request_id": self.request_row.pk,
        }
        params.update(kwargs)
        return TelegramDispatcher(self.tenant).deliver(**params)

    def test_queued_is_written(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(202, QUEUED)
        before = timezone.now()
        outcome = self._deliver()
        self.assertEqual(outcome.outcome, OUTCOME_QUEUED)
        row = TelegramDelivery.objects.get(idempotency_key=self.key)
        self.assertEqual(row.status, TelegramDelivery.STATUS_QUEUED)
        self.assertEqual(row.tenant_id, self.tenant.pk)
        self.assertEqual(row.key_base, f"t{self.tenant.pk}:req-approval:{self.approval.pk}:to:424242")
        self.assertEqual(row.kind, "req-approval")
        self.assertEqual(row.action, "send_interactive")
        self.assertEqual(row.recipient_id, "424242")
        self.assertEqual(row.external_user_id, 424242)
        self.assertEqual(row.attempts, 1)
        self.assertEqual(row.link, self.approval)
        self.assertEqual(row.binder, "apps.modules.telegram_approvals.binders.bind_approval_card")
        self.assertIsNotNone(row.next_check_at)
        self.assertGreaterEqual(row.next_check_at, before + timedelta(minutes=5))
        self.assertIsNone(row.telegram_message_id)

    def test_failed_permanent_is_written_with_error_code(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(
            502, {"detail": "Telegram error: Forbidden", "status": "failed_permanent", "error_code": 403}
        )
        outcome = self._deliver()
        self.assertEqual(outcome.outcome, OUTCOME_FAILED_PERMANENT)
        row = TelegramDelivery.objects.get(idempotency_key=self.key)
        self.assertEqual(row.status, TelegramDelivery.STATUS_FAILED_PERMANENT)
        self.assertEqual(row.error_code, 403)
        self.assertIn("Forbidden", row.last_error)
        self.assertIsNone(row.next_check_at)

    def test_failed_temporary_is_written(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(500, {"detail": "boom"})
        outcome = self._deliver()
        self.assertEqual(outcome.outcome, OUTCOME_FAILED_TEMPORARY)
        row = TelegramDelivery.objects.get(idempotency_key=self.key)
        self.assertEqual(row.status, TelegramDelivery.STATUS_FAILED_TEMPORARY)
        self.assertIsNotNone(row.next_check_at)

    def test_unknown_is_written_as_failed_temporary(self, mocked_post, _sleep):
        mocked_post.side_effect = requests.exceptions.ReadTimeout("read timeout")
        outcome = self._deliver()
        self.assertEqual(outcome.outcome, OUTCOME_UNKNOWN)
        row = TelegramDelivery.objects.get(idempotency_key=self.key)
        self.assertEqual(row.status, TelegramDelivery.STATUS_FAILED_TEMPORARY)

    def test_sent_writes_no_row(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(200, {"ok": True, "message_id": 501, "outbox_id": 1})
        outcome = self._deliver()
        self.assertEqual(outcome.outcome, OUTCOME_SENT)
        self.assertFalse(TelegramDelivery.objects.exists())

    def test_repeat_of_same_key_updates_row(self, mocked_post, _sleep):
        mocked_post.side_effect = [_resp(500, {"detail": "boom"}), _resp(202, QUEUED)]
        self._deliver()
        self._deliver()
        self.assertEqual(TelegramDelivery.objects.count(), 1)
        row = TelegramDelivery.objects.get(idempotency_key=self.key)
        self.assertEqual(row.attempts, 2)
        self.assertEqual(row.status, TelegramDelivery.STATUS_QUEUED)

    def test_later_sent_marks_row_delivered_and_links_message(self, mocked_post, _sleep):
        mocked_post.side_effect = [_resp(202, QUEUED), _resp(200, {"ok": True, "message_id": 777, "duplicate": True})]
        self._deliver()
        outcome = self._deliver()
        self.assertEqual(outcome.outcome, OUTCOME_SENT)
        row = TelegramDelivery.objects.get(idempotency_key=self.key)
        self.assertEqual(row.status, TelegramDelivery.STATUS_DELIVERED)
        self.assertEqual(row.telegram_message_id, outcome.telegram_message.pk)
        self.assertEqual(TelegramMessage.objects.get(pk=row.telegram_message_id).message_id, 777)
        self.assertIsNone(row.next_check_at)
        self.assertEqual(row.payload, {})

    def test_repeat_after_sent_reuses_message(self, mocked_post, _sleep):
        mocked_post.side_effect = [
            _resp(200, {"ok": True, "message_id": 777, "outbox_id": 1}),
            _resp(200, {"ok": True, "message_id": 777, "outbox_id": 1, "duplicate": True}),
        ]
        first = self._deliver()
        second = self._deliver()
        self.assertEqual(TelegramMessage.objects.count(), 1)
        self.assertEqual(second.telegram_message.pk, first.telegram_message.pk)
        self.assertEqual(
            TelegramMessageHistory.objects.filter(action=TelegramMessageHistory.ACTION_SEND).count(), 1
        )
        # With a binder deliver() does not wire the link itself: the caller runs the binder.
        self.approval.refresh_from_db()
        self.assertIsNone(self.approval.telegram_message_id)
        self.assertFalse(TelegramDelivery.objects.exists())

    def test_repeat_after_delivered_row_reuses_message(self, mocked_post, _sleep):
        duplicate = {"ok": True, "message_id": 777, "duplicate": True}
        mocked_post.side_effect = [_resp(202, QUEUED), _resp(200, duplicate), _resp(200, duplicate)]
        self._deliver()
        delivered = self._deliver()
        again = self._deliver()
        self.assertEqual(TelegramMessage.objects.count(), 1)
        self.assertEqual(again.telegram_message.pk, delivered.telegram_message.pk)
        row = TelegramDelivery.objects.get(idempotency_key=self.key)
        self.assertEqual(row.status, TelegramDelivery.STATUS_DELIVERED)
        self.assertEqual(row.telegram_message_id, delivered.telegram_message.pk)

    def test_failed_repeat_does_not_reopen_delivered_row(self, mocked_post, _sleep):
        mocked_post.side_effect = [
            _resp(202, QUEUED),
            _resp(200, {"ok": True, "message_id": 777, "duplicate": True}),
            requests.exceptions.ReadTimeout("read timeout"),
        ]
        self._deliver()
        delivered = self._deliver()
        outcome = self._deliver()
        self.assertEqual(outcome.outcome, OUTCOME_UNKNOWN)
        row = TelegramDelivery.objects.get(idempotency_key=self.key)
        self.assertEqual(row.status, TelegramDelivery.STATUS_DELIVERED)
        self.assertEqual(row.telegram_message_id, delivered.telegram_message.pk)
        self.assertIsNone(row.next_check_at)
        self.assertEqual(row.attempts, 2)
        self.assertIn("ReadTimeout", row.last_error)

    def test_queued_repeat_does_not_reopen_delivered_row(self, mocked_post, _sleep):
        mocked_post.side_effect = [
            _resp(202, QUEUED),
            _resp(200, {"ok": True, "message_id": 777, "duplicate": True}),
            _resp(202, QUEUED),
        ]
        self._deliver()
        self._deliver()
        self._deliver()
        row = TelegramDelivery.objects.get(idempotency_key=self.key)
        self.assertEqual(row.status, TelegramDelivery.STATUS_DELIVERED)
        self.assertIsNone(row.next_check_at)

    def test_failed_repeat_does_not_reopen_resolved_row(self, mocked_post, _sleep):
        TelegramDelivery.objects.create(
            tenant=self.tenant,
            idempotency_key=self.key,
            key_base=self.key,
            status=TelegramDelivery.STATUS_RESOLVED,
            action="send_interactive",
            recipient_id="424242",
            attempts=1,
        )
        mocked_post.return_value = _resp(500, {"detail": "boom"})
        self._deliver()
        row = TelegramDelivery.objects.get(idempotency_key=self.key)
        self.assertEqual(row.status, TelegramDelivery.STATUS_RESOLVED)
        self.assertEqual(row.attempts, 2)
        self.assertIsNone(row.next_check_at)

    def test_row_of_another_tenant_is_not_touched(self, mocked_post, _sleep):
        other = Tenant.objects.create(name="OtherCo", subdomain="otherco", is_active=True)
        foreign = TelegramDelivery.objects.create(
            tenant=other,
            idempotency_key=self.key,
            key_base=self.key,
            status=TelegramDelivery.STATUS_QUEUED,
            action="send_interactive",
            recipient_id="1",
            payload={"text": "other"},
        )
        mocked_post.side_effect = [_resp(500, {"detail": "boom"}), _resp(200, {"ok": True, "message_id": 9})]
        with self.assertLogs(SERVICES, level="ERROR"):
            self._deliver()
        self._deliver()
        foreign.refresh_from_db()
        self.assertEqual(foreign.tenant_id, other.pk)
        self.assertEqual(foreign.status, TelegramDelivery.STATUS_QUEUED)
        self.assertEqual(foreign.attempts, 0)
        self.assertIsNone(foreign.telegram_message_id)
        self.assertEqual(foreign.payload, {"text": "other"})

    def test_sent_without_message_id_keeps_row_open(self, mocked_post, _sleep):
        mocked_post.side_effect = [_resp(202, QUEUED), _resp(200, {"ok": True})]
        self._deliver()
        outcome = self._deliver()
        self.assertEqual(outcome.outcome, OUTCOME_SENT)
        row = TelegramDelivery.objects.get(idempotency_key=self.key)
        self.assertEqual(row.status, TelegramDelivery.STATUS_QUEUED)
        self.assertIsNone(row.telegram_message_id)
        self.assertIsNotNone(row.next_check_at)
        self.assertIn("message_id", row.last_error)
        self.assertNotEqual(row.payload, {})

    def test_payload_has_no_token(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(202, QUEUED)
        self._deliver()
        row = TelegramDelivery.objects.get(idempotency_key=self.key)
        self.assertNotIn("bot_token", row.payload)
        self.assertNotIn(BOT_TOKEN, json.dumps(row.payload))
        self.assertEqual(row.payload["idempotency_key"], self.key)
        self.assertEqual(row.payload["text"], "Approve?")

    def test_binder_outside_allowlist_is_rejected(self, mocked_post, _sleep):
        with self.assertRaises(ValueError):
            self._deliver(binder="os.system")
        with self.assertRaises(ValueError):
            self._deliver(binder="apps.modules.x;drop")
        mocked_post.assert_not_called()
        self.assertFalse(TelegramDelivery.objects.exists())

    def test_model_rejects_binder_and_strips_token_on_save(self, mocked_post, _sleep):
        row = TelegramDelivery(
            tenant=self.tenant,
            idempotency_key="t1:x:1",
            key_base="t1:x:1",
            status=TelegramDelivery.STATUS_QUEUED,
            action="send",
            recipient_id="1",
            payload={"text": "hi", "bot_token": BOT_TOKEN},
            binder="apps.mcp_server.binders.bind",
        )
        row.save()
        row.refresh_from_db()
        self.assertNotIn("bot_token", row.payload)
        row.binder = "django.contrib.auth.logout"
        with self.assertRaises(ValueError):
            row.save()

    @override_settings(MESSAGING_GATEWAY_SEND_URL="")
    def test_no_gateway_url_writes_no_journal(self, mocked_post, _sleep):
        outcome = self._deliver()
        self.assertEqual(outcome.outcome, OUTCOME_SKIPPED)
        mocked_post.assert_not_called()
        self.assertFalse(TelegramDelivery.objects.exists())

    def test_journal_failure_does_not_break_deliver(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(202, QUEUED)
        with patch.object(TelegramDelivery.objects, "update_or_create", side_effect=DatabaseError("db down")):
            with self.assertLogs(SERVICES, level="ERROR"):
                outcome = self._deliver()
        self.assertEqual(outcome.outcome, OUTCOME_QUEUED)
        self.assertFalse(TelegramDelivery.objects.exists())


class TelegramDeliveryAdminTests(TestCase):
    def test_admin_is_read_only(self):
        model_admin = TelegramDeliveryAdmin(TelegramDelivery, admin.site)
        request = RequestFactory().get("/")
        request.user = User.objects.create_user(username="ledger-admin", password="x", is_staff=True, is_superuser=True)
        self.assertIn(TelegramDelivery, admin.site._registry)
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_change_permission(request))
        self.assertFalse(model_admin.has_delete_permission(request))
