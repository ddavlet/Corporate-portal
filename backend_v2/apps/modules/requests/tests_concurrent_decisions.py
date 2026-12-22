"""Two simultaneous decisions on one request approval: the second one must not overwrite the first.

The race is reproduced without threads: the other decision is written right before the request
lock is taken, which is what a waiting transaction sees once the first one commits. It shares the
connection, so the refusal rolls it back too; the tests therefore check that the late decision was
refused and wrote nothing, not the stored row.
"""

from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.utils import timezone
from rest_framework.exceptions import APIException
from rest_framework.test import APITestCase

from apps.modules.requests.approval_workflow import ApprovalDecisionAlreadyMade, confirm_approval_by_id
from apps.modules.requests.models import Approval, Request, RequestApprovalStepConfig
from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()

WORKFLOW = "apps.modules.requests.approval_workflow"
WRITES = ('UPDATE "approvals"', 'UPDATE "requests"')


@contextmanager
def decided_while_waiting_for_the_lock(approval, decision):
    """Another transaction decides `approval` just before this one gets the lock of the request.

    Yields the list of writes to approvals and requests made after that.
    """
    fired = []
    late_writes = []

    def wrapper(execute, sql, params, many, context):
        if not fired and "FOR UPDATE" in sql and 'FROM "requests"' in sql:
            fired.append(True)
            Approval.objects.filter(pk=approval.pk).update(decision=decision, decided_at=timezone.now())
            late_writes.clear()
        elif sql.startswith(WRITES):
            late_writes.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(wrapper):
        yield late_writes
    if not fired:
        raise AssertionError("The request row was never locked.")


@override_settings(BASE_DOMAIN="example.com", N8N_INTEGRATION_TOKEN="", ALLOWED_HOSTS=["*"])
class ConcurrentRequestDecisionTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Race", subdomain="race", is_active=True)
        self.host = "race.example.com"
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="requests", is_enabled=True)
        self.approver = self._member("race_appr", telegram_chat_id=555001, telegram_from_id=777001)
        self.approver2 = self._member("race_appr2", telegram_chat_id=555002, telegram_from_id=777002)
        send = patch("apps.modules.telegram_approvals.services.TelegramDispatcher.send", return_value=None)
        send.start()
        self.addCleanup(send.stop)

    def _member(self, username, **extra):
        user = User.objects.create_user(username=username, password="x", **extra)
        TenantMembership.objects.create(tenant=self.tenant, user=user, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=user, role=TenantUserRole.ROLE_APPROVER)
        return user

    def _request(self, *, status=Request.STATUS_PROGRESS_1, step_type=Approval.STEP_TYPE_SERIAL, **extra):
        """A request with two approvers on one step: the step stays active after the first decision."""
        req = Request.objects.create(
            tenant=self.tenant,
            created_by=self.approver,
            requester=self.approver,
            title="Race",
            category="Office",
            amount=Decimal("100"),
            currency="UZS",
            payment_type=Request.PAYMENT_TYPE_TRANSFER,
            status=status,
            billing_date=date(2026, 1, 15),
            **extra,
        )
        rows = [
            Approval.objects.create(
                request=req,
                approver_user=user,
                approver_recipient_id=str(user.telegram_chat_id),
                approver_external_user_id=user.telegram_from_id,
                step=1,
                step_type=step_type,
            )
            for user in (self.approver, self.approver2)
        ]
        return req, rows[0]

    def test_late_rejection_does_not_overwrite_approval(self):
        _req, approval = self._request()
        with decided_while_waiting_for_the_lock(approval, Approval.DECISION_APPROVED) as late_writes:
            with self.assertRaises(ApprovalDecisionAlreadyMade):
                confirm_approval_by_id(
                    tenant=self.tenant,
                    approval_id=approval.id,
                    approver_user_id=self.approver.id,
                    decision=Approval.DECISION_REJECTED,
                )
        self.assertEqual(late_writes, [])

    def test_late_telegram_press_gets_409(self):
        _req, approval = self._request()
        with decided_while_waiting_for_the_lock(approval, Approval.DECISION_APPROVED) as late_writes:
            res = self.client.post(
                "/api/messaging-gateway/webhook/",
                {
                    "event": "interaction",
                    "payload": f"v2_{approval.id}:r",
                    "user_id": "777001",
                    "recipient_id": "555001",
                    "platform": "telegram",
                },
                format="json",
                HTTP_HOST=self.host,
            )
        self.assertEqual(res.status_code, 409, res.content)
        self.assertEqual(late_writes, [])

    def test_late_portal_confirm_gets_409(self):
        req, approval = self._request()
        self.client.force_authenticate(self.approver)
        with decided_while_waiting_for_the_lock(approval, Approval.DECISION_REJECTED) as late_writes:
            res = self.client.post(
                f"/api/requests/{req.id}/approvals/confirm/",
                {"approval_id": approval.id},
                format="json",
                HTTP_HOST=self.host,
            )
        self.assertEqual(res.status_code, 409, res.content)
        self.assertEqual(late_writes, [])

    def test_late_payment_approval_does_not_create_an_expense(self):
        _req, approval = self._request(status=Request.STATUS_APPROVED, step_type=Approval.STEP_TYPE_PAYMENT)
        create_mode = SimpleNamespace(payment_action_mode=RequestApprovalStepConfig.PAYMENT_ACTION_MODE_CREATE)
        with (
            patch(f"{WORKFLOW}.resolve_effective_payment_step_config_for_request", return_value=create_mode),
            patch(f"{WORKFLOW}.create_expense_for_request_payment") as create_expense,
            decided_while_waiting_for_the_lock(approval, Approval.DECISION_REJECTED) as late_writes,
            self.assertRaises(ApprovalDecisionAlreadyMade),
        ):
            confirm_approval_by_id(tenant=self.tenant, approval_id=approval.id, approver_user_id=self.approver.id)
        create_expense.assert_not_called()
        self.assertEqual(late_writes, [])

    def test_card_of_a_deleted_request(self):
        """A closed row answers 409 (the webhook then removes the buttons), a pending one 404."""
        for decision, expected in ((Approval.DECISION_CANCELED, 409), (Approval.DECISION_PENDING, 404)):
            with self.subTest(decision=decision):
                req, approval = self._request(status=Request.STATUS_DELETED)
                Approval.objects.filter(request=req).update(decision=decision)
                with self.assertRaises(APIException) as caught:
                    confirm_approval_by_id(
                        tenant=self.tenant, approval_id=approval.id, approver_user_id=self.approver.id
                    )
                self.assertEqual(caught.exception.status_code, expected)

    def test_repeated_webapp_confirmation_keeps_the_expense_of_a_paid_request(self):
        """Regression: the expense was saved before the 409, so a paid request got another expense."""
        req, approval = self._request(
            status=Request.STATUS_PAYED, step_type=Approval.STEP_TYPE_PAYMENT, expense_id="INV-1", expense_year=2026
        )
        Approval.objects.filter(request=req).update(decision=Approval.DECISION_APPROVED, decided_at=timezone.now())
        self.client.force_authenticate(self.approver)
        res = self.client.post(
            "/api/requests/approvals/payment-webapp/confirm/",
            {"approval_id": approval.id, "expense_id": "INV-2"},
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(res.status_code, 409, res.content)
        req.refresh_from_db()
        self.assertEqual(req.expense_id, "INV-1")
        self.assertEqual(req.status, Request.STATUS_PAYED)
