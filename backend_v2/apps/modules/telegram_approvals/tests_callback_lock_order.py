"""The request webhook takes the locks in the order of the card binders: request, then approval.

A parallel transaction is reproduced without threads: its write is made right before the webhook
gets the lock of the request, which is what a waiting transaction sees once the other one commits.
"""

from contextlib import contextmanager
from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.modules.requests.models import Approval, Request
from apps.modules.telegram_approvals.models import TelegramMessage
from apps.tenants.models import Tenant, TenantMembership

User = get_user_model()

DEACTIVATE = "apps.modules.telegram_approvals.views.deactivate_approval_message_buttons"
MESSAGE_ID = 4321


def _is_request_lock(sql: str) -> bool:
    return "FOR UPDATE" in sql and 'FROM "requests"' in sql


@contextmanager
def before_the_request_lock(action):
    """Run ``action`` once, just before the first lock of the request row."""
    fired = []

    def wrapper(execute, sql, params, many, context):
        if not fired and _is_request_lock(sql):
            fired.append(True)
            action()
        return execute(sql, params, many, context)

    with connection.execute_wrapper(wrapper):
        yield
    if not fired:
        raise AssertionError("The request row was never locked.")


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class RequestCallbackLockOrderTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Locks", subdomain="locks", is_active=True)
        self.approver = User.objects.create_user(
            username="locks_appr", password="x", telegram_chat_id=555001, telegram_from_id=777001
        )
        TenantMembership.objects.create(tenant=self.tenant, user=self.approver, is_active=True)
        self.request_row = Request.objects.create(
            tenant=self.tenant,
            created_by=self.approver,
            requester=self.approver,
            title="Locks",
            status=Request.STATUS_PROGRESS_1,
            billing_date=date(2026, 3, 31),
        )
        self.approval = Approval.objects.create(
            request=self.request_row,
            approver_user=self.approver,
            approver_recipient_id="555001",
            approver_external_user_id=777001,
            step=1,
            step_type=Approval.STEP_TYPE_SERIAL,
            decision=Approval.DECISION_PENDING,
        )

    def _press(self, code="a"):
        return self.client.post(
            "/api/messaging-gateway/webhook/",
            {
                "event": "interaction",
                "payload": f"v2_{self.approval.id}:{code}",
                "user_id": "777001",
                "recipient_id": "555001",
                "message_id": MESSAGE_ID,
                "platform": "telegram",
            },
            format="json",
            HTTP_HOST="locks.example.com",
        )

    def _bind(self, message_id) -> TelegramMessage:
        """What a binder of a parallel transaction does."""
        message = TelegramMessage.objects.create(
            tenant=self.tenant, recipient_id="555001", message_id=message_id, sent_at=timezone.now()
        )
        Approval.objects.filter(pk=self.approval.pk).update(telegram_message=message)
        return message

    def _decide(self):
        Approval.objects.filter(pk=self.approval.pk).update(
            decision=Approval.DECISION_APPROVED, decided_at=timezone.now()
        )

    def test_request_is_locked_before_the_approval_of_an_unbound_card(self):
        """Regression: the card was saved to the approval first, a deadlock with the binders."""
        with CaptureQueriesContext(connection) as queries:
            res = self._press()
        self.assertEqual(res.status_code, 200, res.content)
        locking = [
            "request" if _is_request_lock(q["sql"]) else "approval"
            for q in queries.captured_queries
            if _is_request_lock(q["sql"])
            or ("FOR UPDATE" in q["sql"] and 'FROM "approvals"' in q["sql"])
            or q["sql"].startswith('UPDATE "approvals"')
        ]
        self.assertEqual(locking[:2], ["request", "approval"])
        self.approval.refresh_from_db()
        self.assertEqual(self.approval.gateway_message_id, MESSAGE_ID)
        self.assertEqual(self.approval.decision, Approval.DECISION_APPROVED)

    def test_card_bound_while_waiting_is_kept(self):
        bound = []
        with before_the_request_lock(lambda: bound.append(self._bind(MESSAGE_ID))):
            res = self._press()
        self.assertEqual(res.status_code, 200, res.content)
        self.approval.refresh_from_db()
        self.assertEqual(self.approval.telegram_message_id, bound[0].pk)
        self.assertEqual(self.approval.decision, Approval.DECISION_APPROVED)
        self.assertEqual(TelegramMessage.objects.filter(tenant=self.tenant).count(), 1)

    def test_card_replaced_while_waiting_is_refused(self):
        """The approval got another card: the old one must not decide, as with a press after the resend."""
        with before_the_request_lock(lambda: self._bind(MESSAGE_ID + 1)):
            res = self._press()
        self.assertEqual(res.status_code, 400, res.content)
        self.assertIn("message_id", res.data)
        self.approval.refresh_from_db()
        self.assertEqual(self.approval.decision, Approval.DECISION_PENDING)

    def test_buttons_of_a_decided_card_are_removed_outside_the_transaction(self):
        """Regression: the gateway was called under the row locks and the 409 rolled the card link back."""
        self._decide()
        depth = len(connection.savepoint_ids)
        seen = []

        def deactivate(*, approval, request_context):
            seen.append((len(connection.savepoint_ids), approval.gateway_message_id, approval.decision))
            return True

        with patch(DEACTIVATE, side_effect=deactivate):
            res = self._press()
        self.assertEqual(res.status_code, 409, res.content)
        self.assertEqual(seen, [(depth, MESSAGE_ID, Approval.DECISION_APPROVED)])
        self.approval.refresh_from_db()
        self.assertEqual(self.approval.gateway_message_id, MESSAGE_ID)

    def test_failed_button_removal_still_answers_409(self):
        self._decide()
        with patch(DEACTIVATE, side_effect=RuntimeError("gateway")), self.assertLogs(
            "apps.modules.telegram_approvals.views", level="ERROR"
        ):
            res = self._press()
        self.assertEqual(res.status_code, 409, res.content)
