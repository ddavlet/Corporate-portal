"""The n8n approvals endpoint edits approval rows but never makes or moves a decision."""

from datetime import date

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.modules.requests.models import Approval, Request
from apps.tenants.models import Tenant, TenantMembership

User = get_user_model()


@override_settings(
    BASE_DOMAIN="example.com",
    N8N_INTEGRATION_TOKEN="integ-test-secret",
    ALLOWED_HOSTS=["*"],
)
class N8nApprovalUpsertDecisionTests(APITestCase):
    def setUp(self):
        User.objects.update_or_create(pk=1, defaults={"username": "n8n_system"})
        self.tenant = Tenant.objects.create(name="Acme", subdomain="acme", is_active=True)
        self.approver = User.objects.create_user(username="n8n_appr", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=self.approver, is_active=True)
        self.request_row = self._request()
        self.approval = Approval.objects.create(
            request=self.request_row,
            approver_user=self.approver,
            step=1,
            step_type=Approval.STEP_TYPE_SERIAL,
            decision=Approval.DECISION_PENDING,
        )
        self.url = f"{settings.N8N_INTEGRATION_URL_PREFIX.rstrip('/')}/approvals/"

    def _request(self):
        return Request.objects.create(
            tenant=self.tenant,
            created_by=self.approver,
            requester=self.approver,
            title="n8n",
            status=Request.STATUS_PROGRESS_1,
            billing_date=date(2026, 4, 1),
        )

    def _post(self, body, url=None):
        return self.client.post(
            url or self.url,
            body,
            format="json",
            HTTP_HOST="acme.example.com",
            HTTP_X_N8N_INTEGRATION_TOKEN="integ-test-secret",
        )

    def _body(self, **extra):
        return {"id": self.approval.id, "request": self.request_row.id, **extra}

    def _decide(self, decision=Approval.DECISION_APPROVED):
        Approval.objects.filter(pk=self.approval.pk).update(decision=decision, decided_at=timezone.now())

    def _assert_decision(self, decision):
        self.approval.refresh_from_db()
        self.assertEqual(self.approval.decision, decision)

    def test_pending_approval_cannot_be_decided(self):
        for decision in (Approval.DECISION_APPROVED, Approval.DECISION_REJECTED, Approval.DECISION_CANCELED):
            with self.subTest(decision=decision):
                res = self._post(self._body(decision=decision))
                self.assertEqual(res.status_code, 400, res.content)
                self.assertIn("decision", res.data["errors"])
                self._assert_decision(Approval.DECISION_PENDING)

    def test_made_decision_cannot_be_overwritten_or_reopened(self):
        self._decide()
        for decision in (Approval.DECISION_REJECTED, Approval.DECISION_PENDING):
            with self.subTest(decision=decision):
                res = self._post(self._body(decision=decision))
                self.assertEqual(res.status_code, 400, res.content)
                self._assert_decision(Approval.DECISION_APPROVED)

    def test_decision_date_and_request_cannot_be_changed(self):
        self._decide()
        other = self._request()
        res = self._post(self._body(request=other.id, decided_at="2026-01-01T00:00:00Z"))
        self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(set(res.data["errors"]), {"request", "decided_at"})
        self.approval.refresh_from_db()
        self.assertEqual(self.approval.request_id, self.request_row.id)

    def test_decided_row_is_frozen(self):
        """Who decided, at which step and with what comment cannot be rewritten afterwards."""
        self._decide()
        other = User.objects.create_user(username="n8n_other", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=other, is_active=True)
        for field, value in (
            ("approver_user", other.id),
            ("step", 2),
            ("step_type", Approval.STEP_TYPE_PAYMENT),
            ("comment", "rewritten"),
        ):
            with self.subTest(field=field):
                res = self._post(self._body(**{field: value}))
                self.assertEqual(res.status_code, 400, res.content)
                self.assertEqual(set(res.data["errors"]), {field})
        self.approval.refresh_from_db()
        self.assertEqual(self.approval.approver_user_id, self.approver.id)

    def test_repeated_values_are_accepted(self):
        self._decide()
        self.approval.refresh_from_db()
        res = self._post(
            self._body(
                approver_user=self.approver.id,
                step=1,
                step_type=Approval.STEP_TYPE_SERIAL,
                decision=Approval.DECISION_APPROVED,
                decided_at=self.approval.decided_at.isoformat(),
            )
        )
        self.assertEqual(res.status_code, 200, res.content)
        self._assert_decision(Approval.DECISION_APPROVED)

    def test_decided_approval_cannot_be_created(self):
        for extra in ({}, {"id": 990001}):
            with self.subTest(extra=extra):
                res = self._post(
                    {
                        "request": self.request_row.id,
                        "approver_user": self.approver.id,
                        "step": 2,
                        "decision": Approval.DECISION_APPROVED,
                        **extra,
                    }
                )
                self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(Approval.objects.filter(request=self.request_row).count(), 1)

    def test_batch_with_a_decision_is_rolled_back(self):
        res = self._post(
            [
                self._body(approver_recipient_id="555001"),
                self._body(decision=Approval.DECISION_APPROVED),
            ],
            url=f"{self.url}batch/",
        )
        self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(res.data["failed_index"], 1)
        self._assert_decision(Approval.DECISION_PENDING)
        self.assertIsNone(self.approval.approver_recipient_id)

    def test_parallel_decision_is_not_overwritten_by_an_edit(self):
        """Regression: the row was read without a lock and saved whole, so the edit brought `pending` back.

        The other transaction is reproduced without threads: it decides right before the request is
        locked. The refusal rolls that write back too, so the test checks that the edit wrote nothing.
        """
        locked = []
        late_writes = []

        def wrapper(execute, sql, params, many, context):
            if "FOR UPDATE" in sql:
                if not locked:
                    self._decide()
                locked.append("request" if 'FROM "requests"' in sql else "approval")
            elif locked and sql.startswith('UPDATE "approvals"'):
                late_writes.append(sql)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(wrapper):
            res = self._post(self._body(approver_recipient_id="555001"))
        self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(locked, ["request", "approval"])
        self.assertEqual(late_writes, [])
