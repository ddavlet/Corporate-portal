"""Request approval cards go out after commit: three-phase dispatch, binder, notification steps."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.modules.requests.approval_workflow import route_request_approvals
from apps.modules.requests.models import Approval, Request
from apps.modules.telegram_approvals.binders import (
    BIND_ALREADY,
    BIND_BOUND,
    BIND_STALE,
    _deactivate_stale_card,
    bind_approval_card,
    bind_resend_card,
)
from apps.modules.telegram_approvals.models import TelegramDelivery, TelegramMessage
from apps.tenants.models import Tenant

User = get_user_model()

GATEWAY_URL = "https://example.com/v1/messaging/send"
BOT_TOKEN = "333:CCCONCOMMITTOKEN"
SERVICES = "apps.modules.telegram_approvals.services"
SEND_ACTION = "send_interactive"


def gateway_response(status: int, body=None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.content = json.dumps(body).encode() if body is not None else b""
    resp.json.return_value = body
    resp.text = json.dumps(body) if body is not None else ""
    return resp


def sent_response(message_id: int, *, duplicate: bool = False) -> MagicMock:
    body = {"ok": True, "message_id": message_id, "outbox_id": 1}
    if duplicate:
        body["duplicate"] = True
    return gateway_response(200, body)


def queued_response() -> MagicMock:
    return gateway_response(202, {"ok": True, "queued": True, "outbox_id": 3, "status": "pending"})


def failed_permanent_response(detail: str = "Telegram error: Forbidden: bot was blocked by the user", code=403):
    return gateway_response(502, {"detail": detail, "status": "failed_permanent", "error_code": code})


def simulate_autocommit(testcase) -> None:
    """Make a TestCase behave like a shell/cron run in autocommit for the redispatch commands.

    TestCase wraps the test in transaction.atomic(), so on_commit callbacks never fire and
    ``redispatch_request`` refuses to run. Here the on_commit hooks run at once (the cards go out
    before the command counts them) and the "outside transaction.atomic()" guard of
    ``redispatch_request`` sees a connection without an open transaction.
    """

    def run_now(func, using=None, robust=False):
        func()

    on_commit_patcher = patch("django.db.transaction.on_commit", side_effect=run_now)
    on_commit_patcher.start()
    testcase.addCleanup(on_commit_patcher.stop)
    guard_patcher = patch(
        "apps.modules.requests.approval_redispatch.transaction",
        new=SimpleNamespace(get_connection=lambda: SimpleNamespace(in_atomic_block=False)),
    )
    guard_patcher.start()
    testcase.addCleanup(guard_patcher.stop)


class FakeGateway:
    """Stand-in for tg-gateway behind ``requests.post``: send actions take queued answers, edits answer 200."""

    def __init__(self):
        self.sends: list[dict] = []
        self.edits: list[dict] = []
        self.send_responses: list = []
        self.on_call = None
        self._next_message_id = 7000

    def __call__(self, url, json=None, headers=None, timeout=None):
        payload = dict(json or {})
        if self.on_call is not None:
            self.on_call(payload)
        if payload.get("action") != SEND_ACTION:
            self.edits.append(payload)
            return gateway_response(200, {"ok": True})
        self.sends.append(payload)
        if self.send_responses:
            answer = self.send_responses.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            return answer
        self._next_message_id += 1
        return sent_response(self._next_message_id)


class ApprovalCardFixtureMixin:
    """Tenant with a bot token, a request and approvals with Telegram recipients; gateway faked."""

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="CardsCo", subdomain="cardsco", is_active=True)
        self.tenant.set_telegram_bot_token(BOT_TOKEN)
        self.tenant.save(update_fields=["telegram_bot_token_enc"])
        self.requester = User.objects.create_user(username="cards-requester", password="x")
        self.approver = User.objects.create_user(username="cards-approver", password="x")
        self.second_approver = User.objects.create_user(username="cards-approver-2", password="x")
        self.gateway = FakeGateway()
        post_patcher = patch(f"{SERVICES}.requests.post", side_effect=self.gateway)
        self.mock_post = post_patcher.start()
        self.addCleanup(post_patcher.stop)
        sleep_patcher = patch(f"{SERVICES}.time.sleep")
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

    def make_request(self, *, status=Request.STATUS_PROGRESS_1, submitted_at=None, tenant=None) -> Request:
        return Request.objects.create(
            tenant=tenant or self.tenant,
            created_by=self.requester,
            requester=self.requester,
            title="Card test",
            status=status,
            billing_date=timezone.now().date(),
            payment_type=Request.PAYMENT_TYPE_CASH,
            submitted_at=submitted_at or timezone.now(),
        )

    def add_approval(
        self,
        request_obj: Request,
        *,
        user=None,
        step: int = 1,
        step_type: str = Approval.STEP_TYPE_SERIAL,
        recipient: str | None = "5001",
        decision: str = Approval.DECISION_PENDING,
    ) -> Approval:
        return Approval.objects.create(
            request=request_obj,
            approver_user=user or self.approver,
            approver_recipient_id=recipient,
            approver_external_user_id=int(recipient) if recipient else None,
            step=step,
            step_type=step_type,
            decision=decision,
        )

    def card_key(self, approval: Approval, *, recipient: str | None = None, generation: int = 0) -> str:
        recipient = recipient or approval.approver_recipient_id
        return f"t{approval.request.tenant_id}:req-approval:{approval.pk}:to:{recipient}:g{generation}"

    def route(self, request_obj: Request) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            route_request_approvals(request_obj=request_obj)


@override_settings(MESSAGING_GATEWAY_SEND_URL=GATEWAY_URL)
class DispatchAfterCommitTests(ApprovalCardFixtureMixin, TestCase):
    def test_card_goes_out_only_after_commit(self):
        req = self.make_request()
        approval = self.add_approval(req)

        with self.captureOnCommitCallbacks(execute=True):
            route_request_approvals(request_obj=req)
            self.assertEqual(self.gateway.sends, [], "no HTTP before the routing transaction commits")

        self.assertEqual(len(self.gateway.sends), 1)
        self.assertEqual(self.gateway.sends[0]["idempotency_key"], self.card_key(approval))
        approval.refresh_from_db()
        self.assertIsNotNone(approval.telegram_message_id)
        self.assertEqual(approval.telegram_message.message_id, 7001)

    def test_rolled_back_routing_sends_nothing(self):
        req = self.make_request()
        approval = self.add_approval(req)

        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    route_request_approvals(request_obj=req)
                    raise RuntimeError("rollback")

        self.mock_post.assert_not_called()
        approval.refresh_from_db()
        self.assertIsNone(approval.telegram_message_id)

    def test_notification_sent_with_200_is_approved_and_next_step_goes_out(self):
        req = self.make_request()
        notification = self.add_approval(req, step=1, step_type=Approval.STEP_TYPE_NOTIFICATION, recipient="5001")
        serial = self.add_approval(req, user=self.second_approver, step=2, recipient="5002")

        self.route(req)

        notification.refresh_from_db()
        serial.refresh_from_db()
        req.refresh_from_db()
        self.assertEqual(notification.decision, Approval.DECISION_APPROVED)
        self.assertIsNotNone(notification.telegram_message_id)
        self.assertEqual(req.status, Request.STATUS_PROGRESS_2)
        self.assertIsNotNone(serial.telegram_message_id)
        self.assertEqual([s["recipient_id"] for s in self.gateway.sends], ["5001", "5002"])
        self.assertEqual(self.gateway.sends[0]["buttons"], [])
        self.assertTrue(self.gateway.sends[1]["buttons"])

    def test_notification_queued_with_202_waits_for_reconcile(self):
        req = self.make_request()
        notification = self.add_approval(req, step=1, step_type=Approval.STEP_TYPE_NOTIFICATION, recipient="5001")
        serial = self.add_approval(req, user=self.second_approver, step=2, recipient="5002")
        self.gateway.send_responses = [queued_response()]

        self.route(req)

        notification.refresh_from_db()
        serial.refresh_from_db()
        req.refresh_from_db()
        self.assertEqual(notification.decision, Approval.DECISION_PENDING)
        self.assertIsNone(notification.telegram_message_id)
        self.assertEqual(req.status, Request.STATUS_PROGRESS_1)
        self.assertIsNone(serial.telegram_message_id)
        self.assertEqual(len(self.gateway.sends), 1)
        row = TelegramDelivery.objects.get(idempotency_key=self.card_key(notification))
        self.assertEqual(row.status, TelegramDelivery.STATUS_QUEUED)
        self.assertEqual(row.binder, "apps.modules.telegram_approvals.binders.bind_approval_card")
        self.assertEqual(row.link, notification)

    def test_repeated_routing_does_not_send_a_bound_card_again(self):
        req = self.make_request()
        self.add_approval(req)

        self.route(req)
        self.route(req)

        self.assertEqual(len(self.gateway.sends), 1)
        self.assertEqual(TelegramMessage.objects.count(), 1)

    def test_repeated_routing_does_not_repeat_a_queued_card_before_its_check(self):
        req = self.make_request()
        approval = self.add_approval(req)
        self.gateway.send_responses = [queued_response()]

        self.route(req)
        self.route(req)

        self.assertEqual(len(self.gateway.sends), 1)
        approval.refresh_from_db()
        self.assertIsNone(approval.telegram_message_id)

    def test_dispatch_counts_only_cards_sent_at_once(self):
        from apps.modules.telegram_approvals.services import dispatch_pending_approvals

        req = self.make_request()
        self.add_approval(req, recipient="5001")
        self.add_approval(req, user=self.second_approver, recipient="5002")
        self.gateway.send_responses = [sent_response(8101), queued_response()]

        self.assertEqual(dispatch_pending_approvals(request_obj=req), 1)


@override_settings(MESSAGING_GATEWAY_SEND_URL=GATEWAY_URL)
class BindApprovalCardTests(ApprovalCardFixtureMixin, TestCase):
    def _message(self, message_id=9100, recipient="5001") -> TelegramMessage:
        return TelegramMessage.objects.create(
            tenant=self.tenant, recipient_id=recipient, message_id=message_id, sent_at=timezone.now()
        )

    def test_bind_is_idempotent(self):
        req = self.make_request()
        approval = self.add_approval(req)
        message = self._message()

        self.assertEqual(bind_approval_card(approval, message), BIND_BOUND)
        self.assertEqual(bind_approval_card(approval, message), BIND_ALREADY)

        approval.refresh_from_db()
        self.assertEqual(approval.telegram_message_id, message.pk)

    def test_card_of_decided_approval_is_deactivated_and_not_linked(self):
        req = self.make_request()
        approval = self.add_approval(req)
        Approval.objects.filter(pk=approval.pk).update(
            decision=Approval.DECISION_APPROVED, decided_at=timezone.now()
        )
        message = self._message()

        with self.assertLogs("apps.modules.telegram_approvals.binders", level="INFO") as logs:
            with self.captureOnCommitCallbacks(execute=True):
                result = bind_approval_card(approval, message)

        self.assertEqual(result, BIND_STALE)
        approval.refresh_from_db()
        self.assertIsNone(approval.telegram_message_id)
        self.assertEqual(len(self.gateway.edits), 1)
        self.assertEqual(self.gateway.edits[0]["message_id"], message.message_id)
        self.assertEqual(self.gateway.edits[0]["buttons"], [])
        self.assertIn("stale approval card", "\n".join(logs.output))

    def test_card_of_approval_linked_to_another_message_is_stale(self):
        req = self.make_request()
        approval = self.add_approval(req)
        first = self._message(message_id=9101)
        bind_approval_card(approval, first)

        with self.captureOnCommitCallbacks(execute=True):
            result = bind_approval_card(approval, self._message(message_id=9102))

        self.assertEqual(result, BIND_STALE)
        approval.refresh_from_db()
        self.assertEqual(approval.telegram_message_id, first.pk)

    def test_same_chat_message_stored_twice_is_not_stale(self):
        # Two senders of one key both stored the 200 answer: two rows, one chat message.
        req = self.make_request()
        approval = self.add_approval(req)
        first = self._message(message_id=9105)
        bind_approval_card(approval, first)
        twin = self._message(message_id=9105)

        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(bind_approval_card(approval, twin), BIND_ALREADY)
            self.assertEqual(bind_resend_card(approval, twin), BIND_ALREADY)

        approval.refresh_from_db()
        self.assertEqual(approval.telegram_message_id, first.pk)
        self.assertEqual(self.gateway.edits, [])

    def test_stale_deactivation_keeps_the_buttons_of_the_bound_chat_message(self):
        req = self.make_request()
        approval = self.add_approval(req)
        first = self._message(message_id=9106)
        bind_approval_card(approval, first)
        twin = self._message(message_id=9106)

        _deactivate_stale_card(approval.pk, twin.pk)

        self.assertEqual(self.gateway.edits, [])

    def test_card_of_rejected_request_is_stale(self):
        req = self.make_request(status=Request.STATUS_REJECTED)
        approval = self.add_approval(req)

        with self.captureOnCommitCallbacks(execute=True):
            result = bind_approval_card(approval, self._message())

        self.assertEqual(result, BIND_STALE)
        approval.refresh_from_db()
        self.assertIsNone(approval.telegram_message_id)

    def test_deactivation_error_does_not_break_binding(self):
        req = self.make_request()
        approval = self.add_approval(req, decision=Approval.DECISION_CANCELED)

        with patch(f"{SERVICES}.TelegramDispatcher.deactivate", side_effect=RuntimeError("gateway down")):
            with self.assertLogs("apps.modules.telegram_approvals.binders", level="ERROR"):
                with self.captureOnCommitCallbacks(execute=True):
                    result = bind_approval_card(approval, self._message())

        self.assertEqual(result, BIND_STALE)

    def test_notification_is_approved_once(self):
        req = self.make_request()
        notification = self.add_approval(req, step_type=Approval.STEP_TYPE_NOTIFICATION)
        message = self._message()

        with self.captureOnCommitCallbacks(execute=True):
            bind_approval_card(notification, message)
        decided_at = Approval.objects.get(pk=notification.pk).decided_at
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(bind_approval_card(notification, message), BIND_ALREADY)

        notification.refresh_from_db()
        self.assertEqual(notification.decision, Approval.DECISION_APPROVED)
        self.assertEqual(notification.decided_at, decided_at)


@override_settings(MESSAGING_GATEWAY_SEND_URL=GATEWAY_URL)
class DispatchOutsideTransactionTests(ApprovalCardFixtureMixin, TestCase):
    """The gateway is called outside any transaction opened by the code.

    TestCase keeps its own atomic blocks open, so the check compares the savepoint depth at the
    gateway call with the depth at the start of the test: the code must not add a level.
    """

    def test_gateway_is_called_outside_any_transaction(self):
        req = self.make_request()
        approval = self.add_approval(req)
        baseline = len(connection.savepoint_ids)
        depths: list[int] = []
        self.gateway.on_call = lambda payload: depths.append(len(connection.savepoint_ids))

        with self.captureOnCommitCallbacks(execute=True):
            route_request_approvals(request_obj=req)

        self.assertEqual(len(self.gateway.sends), 1)
        self.assertTrue(depths)
        self.assertEqual(depths, [baseline] * len(depths))
        approval.refresh_from_db()
        self.assertIsNotNone(approval.telegram_message_id)

    def test_rolled_back_routing_sends_nothing(self):
        req = self.make_request()
        self.add_approval(req)

        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    route_request_approvals(request_obj=req)
                    raise RuntimeError("rollback")

        self.assertEqual(callbacks, [])
        self.mock_post.assert_not_called()

    def test_queued_card_row_waits_five_minutes(self):
        req = self.make_request()
        approval = self.add_approval(req)
        self.gateway.send_responses = [queued_response()]
        before = timezone.now()

        with self.captureOnCommitCallbacks(execute=True):
            route_request_approvals(request_obj=req)

        row = TelegramDelivery.objects.get(idempotency_key=self.card_key(approval))
        self.assertGreaterEqual(row.next_check_at, before + timedelta(minutes=5))
