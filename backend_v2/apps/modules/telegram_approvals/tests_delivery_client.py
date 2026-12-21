"""Gateway client with idempotency keys: post_messaging_gateway_result, deliver(), delivery keys."""

from __future__ import annotations

import json
from http.client import RemoteDisconnected
from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from apps.modules.requests.models import Approval, Request
from apps.modules.telegram_approvals.delivery_keys import (
    MAX_KEY_LENGTH,
    key_base,
    make_delivery_key,
    new_event_nonce,
)
from apps.modules.telegram_approvals.models import TelegramMessage, TelegramMessageHistory
from apps.modules.telegram_approvals.services import (
    OUTCOME_FAILED_PERMANENT,
    OUTCOME_FAILED_TEMPORARY,
    OUTCOME_QUEUED,
    OUTCOME_SENT,
    OUTCOME_SKIPPED,
    OUTCOME_UNKNOWN,
    TelegramDispatcher,
    post_messaging_gateway_result,
)
from apps.tenants.models import Tenant

User = get_user_model()

GATEWAY_URL = "https://example.com/v1/messaging/send"
BOT_TOKEN = "111:AAASECRETTOKEN"
SERVICES = "apps.modules.telegram_approvals.services"


def _resp(status: int, body=None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.content = json.dumps(body).encode() if body is not None else b""
    resp.json.return_value = body
    resp.text = json.dumps(body) if body is not None else ""
    return resp


def _refused() -> requests.exceptions.ConnectionError:
    reason = NewConnectionError(None, "Failed to establish a new connection: [Errno 111] Connection refused")
    return requests.exceptions.ConnectionError(MaxRetryError(None, "/v1/messaging/send", reason=reason))


def _aborted() -> requests.exceptions.ConnectionError:
    cause = RemoteDisconnected("Remote end closed connection without response")
    return requests.exceptions.ConnectionError(ProtocolError("Connection aborted.", cause))


def _payload() -> dict:
    return {"action": "send_interactive", "recipient_id": "42", "text": "hi", "bot_token": BOT_TOKEN, "tenant_id": "1"}


class DeliveryKeysTests(SimpleTestCase):
    def test_key_has_tenant_prefix_and_parts(self):
        self.assertEqual(make_delivery_key(7, "req-approval", 15, "to", "4242", "g0"), "t7:req-approval:15:to:4242:g0")

    def test_parts_are_normalized_to_allowed_charset(self):
        key = make_delivery_key(3, "note", "чат 1/2")
        self.assertRegex(key, r"^[A-Za-z0-9:._-]+$")
        self.assertTrue(key.startswith("t3:note:"))

    def test_long_key_is_cut_to_limit_deterministically(self):
        long_part = "x" * 300
        first = make_delivery_key(1, "kind", long_part, "g2")
        second = make_delivery_key(1, "kind", long_part, "g2")
        other = make_delivery_key(1, "kind", long_part + "y", "g2")
        self.assertLessEqual(len(first), MAX_KEY_LENGTH)
        self.assertEqual(first, second)
        self.assertNotEqual(first, other)
        self.assertTrue(first.endswith(":g2"))
        self.assertEqual(key_base(first), key_base(make_delivery_key(1, "kind", long_part, "g3")))

    def test_key_base_strips_generation_only(self):
        self.assertEqual(key_base("t1:req-approval:5:to:9:g12"), "t1:req-approval:5:to:9")
        self.assertEqual(key_base("t1:cashdesk-msg:5"), "t1:cashdesk-msg:5")
        self.assertEqual(key_base("t1:task:5:gx"), "t1:task:5:gx")

    def test_nonce_is_random_hex(self):
        nonce = new_event_nonce()
        self.assertRegex(nonce, r"^[0-9a-f]{16}$")
        self.assertNotEqual(nonce, new_event_nonce())


@override_settings(MESSAGING_GATEWAY_SEND_URL=GATEWAY_URL, MESSAGING_GATEWAY_IDEMPOTENCY_ENABLED=False)
@patch(f"{SERVICES}.time.sleep")
@patch(f"{SERVICES}.requests.post")
class GatewayResultFlagOffTests(TestCase):
    def test_key_is_not_sent_and_timeout_is_legacy(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(200, {"ok": True, "message_id": 77})
        result = post_messaging_gateway_result(tenant=None, payload=_payload(), idempotency_key="t1:x:1")
        self.assertEqual(result.outcome, OUTCOME_SENT)
        self.assertEqual(result.message_id, 77)
        mocked_post.assert_called_once()
        self.assertNotIn("idempotency_key", mocked_post.call_args.kwargs["json"])
        self.assertEqual(mocked_post.call_args.kwargs["timeout"], 10)

    def test_connection_error_is_not_repeated(self, mocked_post, sleep):
        mocked_post.side_effect = _refused()
        result = post_messaging_gateway_result(tenant=None, payload=_payload(), idempotency_key="t1:x:1")
        self.assertEqual(result.outcome, OUTCOME_FAILED_TEMPORARY)
        self.assertEqual(mocked_post.call_count, 1)
        sleep.assert_not_called()


@override_settings(
    MESSAGING_GATEWAY_SEND_URL=GATEWAY_URL,
    MESSAGING_GATEWAY_IDEMPOTENCY_ENABLED=True,
    MESSAGING_GATEWAY_TIMEOUT_SECONDS=12,
)
@patch(f"{SERVICES}.time.sleep")
@patch(f"{SERVICES}.requests.post")
class GatewayResultFlagOnTests(TestCase):
    KEY = "t1:cashdesk-msg:5"

    def _call(self):
        return post_messaging_gateway_result(tenant=None, payload=_payload(), idempotency_key=self.KEY)

    def test_key_and_timeout_are_sent(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(200, {"ok": True, "message_id": 5, "outbox_id": 1})
        result = self._call()
        self.assertEqual(result.outcome, OUTCOME_SENT)
        self.assertEqual(mocked_post.call_args.kwargs["json"]["idempotency_key"], self.KEY)
        self.assertEqual(mocked_post.call_args.kwargs["timeout"], (3, 12))

    @override_settings(MESSAGING_GATEWAY_CONNECT_TIMEOUT_SECONDS=2, MESSAGING_GATEWAY_TIMEOUT_SECONDS=15)
    def test_connect_and_read_timeouts_are_separate(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(200, {"ok": True, "message_id": 5})
        self._call()
        self.assertEqual(mocked_post.call_args.kwargs["timeout"], (2, 15))

    def test_payload_of_caller_is_not_mutated(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(200, {"ok": True, "message_id": 5})
        payload = _payload()
        post_messaging_gateway_result(tenant=None, payload=payload, idempotency_key=self.KEY)
        self.assertNotIn("idempotency_key", payload)

    def test_connect_timeout_is_repeated_once_with_same_key(self, mocked_post, sleep):
        mocked_post.side_effect = [requests.exceptions.ConnectTimeout("connect timeout"), _resp(200, {"message_id": 9})]
        result = self._call()
        self.assertEqual(result.outcome, OUTCOME_SENT)
        self.assertEqual(result.message_id, 9)
        self.assertEqual(mocked_post.call_count, 2)
        keys = [c.kwargs["json"]["idempotency_key"] for c in mocked_post.call_args_list]
        self.assertEqual(keys, [self.KEY, self.KEY])
        sleep.assert_called_once_with(0.5)

    def test_refused_connection_twice_is_failed_temporary(self, mocked_post, _sleep):
        mocked_post.side_effect = [_refused(), _refused()]
        result = self._call()
        self.assertEqual(result.outcome, OUTCOME_FAILED_TEMPORARY)
        self.assertEqual(mocked_post.call_count, 2)

    def test_read_timeout_is_unknown_without_repeat(self, mocked_post, _sleep):
        mocked_post.side_effect = requests.exceptions.ReadTimeout("read timeout")
        result = self._call()
        self.assertEqual(result.outcome, OUTCOME_UNKNOWN)
        self.assertEqual(mocked_post.call_count, 1)

    def test_remote_disconnected_is_unknown_without_repeat(self, mocked_post, _sleep):
        mocked_post.side_effect = _aborted()
        result = self._call()
        self.assertEqual(result.outcome, OUTCOME_UNKNOWN)
        self.assertEqual(mocked_post.call_count, 1)

    def test_outbox_unavailable_is_repeated_then_sent(self, mocked_post, sleep):
        mocked_post.side_effect = [
            _resp(503, {"detail": "Outbox storage unavailable", "status": "outbox_unavailable"}),
            _resp(200, {"ok": True, "message_id": 11}),
        ]
        result = self._call()
        self.assertEqual(result.outcome, OUTCOME_SENT)
        self.assertEqual(result.message_id, 11)
        self.assertEqual(mocked_post.call_count, 2)
        sleep.assert_called_once_with(0.5)

    def test_outbox_unavailable_twice_is_failed_temporary(self, mocked_post, _sleep):
        unavailable = {"detail": "Outbox storage unavailable", "status": "outbox_unavailable"}
        mocked_post.side_effect = [_resp(503, unavailable), _resp(503, unavailable)]
        result = self._call()
        self.assertEqual(result.outcome, OUTCOME_FAILED_TEMPORARY)
        self.assertEqual(mocked_post.call_count, 2)

    def test_202_is_queued(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(202, {"ok": True, "queued": True, "outbox_id": 3, "status": "pending"})
        result = self._call()
        self.assertEqual(result.outcome, OUTCOME_QUEUED)
        self.assertIsNone(result.message_id)

    def test_200_without_message_id_is_sent_with_none(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(200, {"ok": True})
        result = self._call()
        self.assertEqual(result.outcome, OUTCOME_SENT)
        self.assertIsNone(result.message_id)

    def test_409_is_failed_permanent_and_logged(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(409, {"detail": "idempotency_key is already used", "status": "key_conflict"})
        with self.assertLogs(SERVICES, level="ERROR") as logs:
            result = self._call()
        self.assertEqual(result.outcome, OUTCOME_FAILED_PERMANENT)
        self.assertTrue(any("idempotency_key conflict" in line and self.KEY in line for line in logs.output))

    def test_502_failed_permanent_carries_error_code(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(
            502, {"detail": "Telegram error: Forbidden", "status": "failed_permanent", "error_code": 403}
        )
        result = self._call()
        self.assertEqual(result.outcome, OUTCOME_FAILED_PERMANENT)
        self.assertEqual(result.error_code, 403)
        self.assertEqual(mocked_post.call_count, 1)

    def test_502_without_status_is_failed_temporary(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(502, {"detail": "Telegram error"})
        self.assertEqual(self._call().outcome, OUTCOME_FAILED_TEMPORARY)

    def test_500_is_failed_temporary(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(500, {"detail": "boom"})
        result = self._call()
        self.assertEqual(result.outcome, OUTCOME_FAILED_TEMPORARY)
        self.assertEqual(mocked_post.call_count, 1)

    def test_4xx_is_failed_permanent(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(422, {"detail": "bad payload"})
        self.assertEqual(self._call().outcome, OUTCOME_FAILED_PERMANENT)

    @override_settings(MESSAGING_GATEWAY_SEND_URL="")
    def test_no_url_is_skipped(self, mocked_post, _sleep):
        result = self._call()
        self.assertEqual(result.outcome, OUTCOME_SKIPPED)
        mocked_post.assert_not_called()

    def test_token_is_not_in_error_or_logs(self, mocked_post, _sleep):
        mocked_post.side_effect = [
            _resp(500, {"detail": f"bad token {BOT_TOKEN}"}),
        ]
        with self.assertLogs(SERVICES, level="WARNING") as logs:
            result = self._call()
        self.assertNotIn(BOT_TOKEN, result.error)
        self.assertIn("***", result.error)
        self.assertFalse(any(BOT_TOKEN in line for line in logs.output))

    def test_token_is_not_in_error_of_exception(self, mocked_post, _sleep):
        mocked_post.side_effect = requests.exceptions.ReadTimeout(f"timeout for {BOT_TOKEN}")
        with self.assertLogs(SERVICES, level="WARNING") as logs:
            result = self._call()
        self.assertNotIn(BOT_TOKEN, result.error)
        self.assertFalse(any(BOT_TOKEN in line for line in logs.output))


@override_settings(MESSAGING_GATEWAY_SEND_URL=GATEWAY_URL, MESSAGING_GATEWAY_IDEMPOTENCY_ENABLED=True)
@patch(f"{SERVICES}.time.sleep")
@patch(f"{SERVICES}.requests.post")
class DeliverTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="DeliverCo", subdomain="deliverco", is_active=True)
        self.tenant.set_telegram_bot_token(BOT_TOKEN)
        self.tenant.save(update_fields=["telegram_bot_token_enc"])
        self.user = User.objects.create_user(username="deliver-user", password="x")
        self.request_row = Request.objects.create(
            tenant=self.tenant,
            created_by=self.user,
            requester=self.user,
            title="Deliver test",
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

    def _key(self) -> str:
        return f"t{self.tenant.pk}:req-approval:{self.approval.pk}:to:424242:g0"

    def _deliver(self, **kwargs):
        params = {
            "action": "send_interactive",
            "recipient_id": 424242,
            "text": "Approve?",
            "idempotency_key": self._key(),
            "kind": "req-approval",
            "link": self.approval,
            "approval_id": self.approval.pk,
            "request_id": self.request_row.pk,
        }
        params.update(kwargs)
        return TelegramDispatcher(self.tenant).deliver(**params)

    def test_sent_creates_telegram_message_and_links(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(200, {"ok": True, "message_id": 501, "outbox_id": 1})
        outcome = self._deliver()
        self.assertEqual(outcome.outcome, OUTCOME_SENT)
        self.assertIsNotNone(outcome.telegram_message)
        self.assertEqual(outcome.telegram_message.message_id, 501)
        self.approval.refresh_from_db()
        self.assertEqual(self.approval.telegram_message_id, outcome.telegram_message.pk)
        history = TelegramMessageHistory.objects.get(telegram_message=outcome.telegram_message)
        self.assertEqual(history.action, TelegramMessageHistory.ACTION_SEND)
        self.assertEqual(history.request_payload["bot_token"], "***")
        self.assertEqual(history.request_payload["idempotency_key"], self._key())

    def test_queued_creates_nothing_and_does_not_raise(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(202, {"ok": True, "queued": True, "outbox_id": 3, "status": "pending"})
        outcome = self._deliver()
        self.assertEqual(outcome.outcome, OUTCOME_QUEUED)
        self.assertIsNone(outcome.telegram_message)
        self.assertFalse(TelegramMessage.objects.exists())
        self.approval.refresh_from_db()
        self.assertIsNone(self.approval.telegram_message_id)

    def test_sent_without_message_id_creates_nothing(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(200, {"ok": True})
        outcome = self._deliver()
        self.assertEqual(outcome.outcome, OUTCOME_SENT)
        self.assertIsNone(outcome.telegram_message)
        self.assertFalse(TelegramMessage.objects.exists())

    def test_key_of_another_tenant_is_rejected(self, mocked_post, _sleep):
        foreign = f"t{self.tenant.pk + 1000}:req-approval:{self.approval.pk}:to:424242:g0"
        prefixed = f"t{self.tenant.pk}0:req-approval:{self.approval.pk}:to:424242:g0"
        for key in (foreign, prefixed, "req-approval:1"):
            with self.assertRaises(ValueError):
                self._deliver(idempotency_key=key)
        mocked_post.assert_not_called()
        self.assertFalse(TelegramMessage.objects.exists())

    def test_adhoc_key_is_generated_when_missing(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(200, {"ok": True, "message_id": 1})
        self._deliver(idempotency_key=None, kind="")
        key = mocked_post.call_args.kwargs["json"]["idempotency_key"]
        self.assertRegex(key, rf"^t{self.tenant.pk}:adhoc:send_interactive:[0-9a-f]{{16}}$")

    def test_adhoc_key_is_reused_on_connect_retry(self, mocked_post, _sleep):
        mocked_post.side_effect = [_refused(), _resp(200, {"ok": True, "message_id": 2})]
        self._deliver(idempotency_key=None)
        keys = [c.kwargs["json"]["idempotency_key"] for c in mocked_post.call_args_list]
        self.assertEqual(len(keys), 2)
        self.assertEqual(keys[0], keys[1])

    @override_settings(MESSAGING_GATEWAY_IDEMPOTENCY_ENABLED=False)
    def test_flag_off_sends_without_key(self, mocked_post, _sleep):
        mocked_post.return_value = _resp(200, {"ok": True, "message_id": 3})
        outcome = self._deliver()
        self.assertEqual(outcome.outcome, OUTCOME_SENT)
        self.assertNotIn("idempotency_key", mocked_post.call_args.kwargs["json"])
        self.assertEqual(mocked_post.call_args.kwargs["timeout"], 10)
