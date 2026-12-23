"""The n8n requests endpoint edits request rows but never moves a request past its approvals."""

from datetime import date, datetime, timezone
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from rest_framework.test import APITestCase

from apps.modules.cashier.models import CashExpense
from apps.modules.requests.models import Approval, Request
from apps.modules.vendors.models import Vendor
from apps.modules.wallets.models import CashRegister, Wallet
from apps.tenants.models import Tenant, TenantMembership, TenantUserRole

User = get_user_model()


@override_settings(
    BASE_DOMAIN="example.com",
    N8N_INTEGRATION_TOKEN="integ-test-secret",
    ALLOWED_HOSTS=["*"],
)
class N8nRequestUpsertStatusTests(APITestCase):
    def setUp(self):
        User.objects.update_or_create(pk=1, defaults={"username": "n8n_system"})
        self.tenant = Tenant.objects.create(name="Acme", subdomain="acme", is_active=True)
        self.requester = User.objects.create_user(username="n8n_req", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=self.requester, is_active=True)
        TenantUserRole.objects.create(
            tenant=self.tenant, user=self.requester, role=TenantUserRole.ROLE_REQUESTER
        )
        self.vendor = self._vendor("Vendor A")
        self.url = f"{settings.N8N_INTEGRATION_URL_PREFIX.rstrip('/')}/requests/"

    def _vendor(self, name):
        return Vendor.objects.create(
            tenant=self.tenant, kind=Vendor.KIND_CASH, name=name, created_by=self.requester
        )

    def _request(self, status=Request.STATUS_DRAFT, **extra):
        return Request.objects.create(
            tenant=self.tenant,
            created_by=self.requester,
            requester=self.requester,
            amount=Decimal("100.00"),
            currency="UZS",
            payment_type=Request.PAYMENT_TYPE_CASH,
            vendor=self.vendor.name,
            vendor_ref=self.vendor,
            status=status,
            billing_date=date(2026, 4, 1),
            **extra,
        )

    def _post(self, body, url=None):
        return self.client.post(
            url or self.url,
            body,
            format="json",
            HTTP_HOST="acme.example.com",
            HTTP_X_N8N_INTEGRATION_TOKEN="integ-test-secret",
        )

    def _create_body(self, **extra):
        return {"requester": self.requester.id, "billing_date": "2026-04-01", "amount": "100.00", **extra}

    def _assert_refused(self, res, *fields):
        self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(set(res.data["errors"]), set(fields))

    def test_status_cannot_be_changed(self):
        for current, new in (
            (Request.STATUS_DRAFT, Request.STATUS_PAYED),
            (Request.STATUS_DRAFT, Request.STATUS_APPROVED),
            # Without approval rows a progress status is routed on to APPROVED.
            (Request.STATUS_DRAFT, Request.STATUS_PROGRESS_5),
            (Request.STATUS_PROGRESS_1, Request.STATUS_PAYED),
            (Request.STATUS_APPROVED, Request.STATUS_PAYED),
            # Back to DRAFT would unlock the amount and the vendor.
            (Request.STATUS_PAYED, Request.STATUS_DRAFT),
            (Request.STATUS_PAYED, Request.STATUS_DELETED),
        ):
            with self.subTest(current=current, new=new):
                req = self._request(current)
                self._assert_refused(self._post({"id": req.id, "status": new}), "status")
                req.refresh_from_db()
                self.assertEqual(req.status, current)

    def test_payment_date_cannot_be_changed(self):
        req = self._request(Request.STATUS_PAYED, payed_at=20260401)
        for value in (20260101, None):
            with self.subTest(value=value):
                self._assert_refused(self._post({"id": req.id, "payed_at": value}), "payed_at")
        req.refresh_from_db()
        self.assertEqual(req.payed_at, 20260401)

    def test_content_is_fixed_after_the_draft(self):
        other = self._vendor("Vendor B")
        for status in (Request.STATUS_PROGRESS_1, Request.STATUS_APPROVED, Request.STATUS_PAYED):
            req = self._request(status)
            for field, value in (
                ("amount", "999.00"),
                ("currency", "USD"),
                ("vendor", "Somebody else"),
                ("vendor_ref", other.id),
                ("vendor_ref", None),
                ("payment_type", Request.PAYMENT_TYPE_TRANSFER),
                ("description", "Pay to another account"),
                ("payment_purpose", "Another purpose"),
                ("category", "Another category"),
                ("file_link", "https://example.com/other.pdf"),
                ("billing_date", "2026-05-01"),
                ("requester", None),
            ):
                with self.subTest(status=status, field=field, value=value):
                    self._assert_refused(self._post({"id": req.id, field: value}), field)
            req.refresh_from_db()
            self.assertEqual(req.amount, Decimal("100.00"))
            self.assertEqual(req.vendor_ref_id, self.vendor.id)

    def test_terms_of_a_draft_can_be_edited(self):
        other = self._vendor("Vendor B")
        req = self._request()
        res = self._post({"id": req.id, "amount": "250.00", "vendor_ref": other.id})
        self.assertEqual(res.status_code, 200, res.content)
        req.refresh_from_db()
        self.assertEqual(req.amount, Decimal("250.00"))
        self.assertEqual(req.vendor, "Vendor B")
        self.assertEqual(req.status, Request.STATUS_DRAFT)

    def test_draft_with_approval_rows_is_closed(self):
        req = self._request()
        Approval.objects.create(request=req, approver_user=self.requester, step=1)
        self._assert_refused(self._post({"id": req.id, "amount": "999.00"}), "amount")

    def _cash_expense(self):
        wallet = Wallet.objects.create(
            tenant=self.tenant,
            wallet_type=Wallet.Type.CASH,
            currency="UZS",
            cash_register=CashRegister.objects.create(tenant=self.tenant, currency="UZS", name="Main cash"),
        )
        return CashExpense.objects.create(
            tenant=self.tenant,
            external_id="EXP-1",
            amount=Decimal("100.00"),
            expense_at=datetime(2026, 4, 1, 12, tzinfo=timezone.utc),
            expense_year=2026,
            expense_month=4,
            expense_day=1,
            created_by=self.requester,
            wallet=wallet,
        )

    def test_missing_expense_of_a_paid_request_is_linked(self):
        """Stored values may be repeated in the same call; a renamed vendor does not rewrite the request."""
        req = self._request(Request.STATUS_PAYED, payed_at=20260401)
        expense = self._cash_expense()
        Vendor.objects.filter(pk=self.vendor.pk).update(name="Renamed")
        res = self._post(
            {
                "id": req.id,
                "status": Request.STATUS_PAYED,
                "payed_at": 20260401,
                "amount": "100.00",
                "currency": "UZS",
                "vendor": "Vendor A",
                "vendor_ref": self.vendor.id,
                "payment_type": Request.PAYMENT_TYPE_CASH,
                "expense_id": "EXP-1",
                "expense_year": 2026,
            }
        )
        self.assertEqual(res.status_code, 200, res.content)
        req.refresh_from_db()
        self.assertEqual(req.expense_ref_id, expense.id)
        self.assertEqual(req.expense_ref_target, Request.EXPENSE_REF_TARGET_CASH)
        self.assertEqual(req.vendor, "Vendor A")
        self.assertEqual(req.status, Request.STATUS_PAYED)
        # Once linked, the expense is fixed too.
        self._assert_refused(self._post({"id": req.id, "expense_id": "EXP-2"}), "expense_id")

    def test_expense_cannot_be_linked_before_the_payment(self):
        """Regression: a linked expense makes the payment skip the write-off."""
        req = self._request(Request.STATUS_APPROVED)
        self._cash_expense()
        self._assert_refused(self._post({"id": req.id, "expense_id": "EXP-1"}), "expense_id")
        self._assert_refused(self._post({"id": req.id, "expense_year": 0}), "expense_year")
        req.refresh_from_db()
        self.assertIsNone(req.expense_ref_id)
        self.assertIsNone(req.expense_year)

    def test_link_to_a_deleted_expense_is_restored(self):
        req = self._request(
            Request.STATUS_PAYED,
            expense_id="EXP-1",
            expense_year=2026,
            expense_ref_id=990077,
            expense_ref_target=Request.EXPENSE_REF_TARGET_CASH,
        )
        expense = self._cash_expense()
        # An expense that is not loaded yet is remembered, the old link is not cleared.
        res = self._post({"id": req.id, "expense_id": "NOT-YET"})
        self.assertEqual(res.status_code, 200, res.content)
        req.refresh_from_db()
        self.assertEqual(req.expense_id, "NOT-YET")
        self.assertEqual((req.expense_ref_id, req.expense_ref_target), (990077, Request.EXPENSE_REF_TARGET_CASH))
        res = self._post({"id": req.id, "expense_id": "EXP-1"})
        self.assertEqual(res.status_code, 200, res.content)
        req.refresh_from_db()
        self.assertEqual(req.expense_ref_id, expense.id)

    def test_existing_expense_link_survives_an_edit(self):
        """Regression: any edit dropped a link that was set without `expense_id` (payroll, reconciliation)."""
        for status, target in (
            (Request.STATUS_APPROVED, Request.EXPENSE_REF_TARGET_PAYROLL),
            (Request.STATUS_PAYED, Request.EXPENSE_REF_TARGET_CARD_REVENUE),
            (Request.STATUS_DRAFT, Request.EXPENSE_REF_TARGET_CASH),
        ):
            with self.subTest(status=status, target=target):
                req = self._request(status, expense_ref_id=77, expense_ref_target=target)
                res = self._post({"id": req.id, "amount": "100.00", "urgency": Request.URGENCY_NORMAL})
                self.assertEqual(res.status_code, 200, res.content)
                req.refresh_from_db()
                self.assertEqual((req.expense_ref_id, req.expense_ref_target), (77, target))

    def test_payroll_draft_is_closed(self):
        req = self._request(expense_ref_id=77, expense_ref_target=Request.EXPENSE_REF_TARGET_PAYROLL)
        self._assert_refused(self._post({"id": req.id, "amount": "999.00"}), "amount")
        req.refresh_from_db()
        self.assertEqual(req.expense_ref_id, 77)

    def test_only_a_draft_can_be_created(self):
        before = Request.all_objects.count()
        for extra in ({}, {"id": 990001}):
            for status in (Request.STATUS_PAYED, Request.STATUS_APPROVED, Request.STATUS_PROGRESS_1):
                with self.subTest(extra=extra, status=status):
                    self._assert_refused(self._post(self._create_body(status=status, **extra)), "status")
        self._assert_refused(self._post(self._create_body(payed_at=20260401)), "payed_at")
        self.assertEqual(Request.all_objects.count(), before)
        res = self._post(self._create_body())
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.data["status"], Request.STATUS_DRAFT)

    def test_batch_with_a_status_is_rolled_back(self):
        req = self._request()
        res = self._post(
            [{"id": req.id, "description": "edited"}, {"id": req.id, "status": Request.STATUS_PAYED}],
            url=f"{self.url}batch/",
        )
        self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(res.data["failed_index"], 1)
        req.refresh_from_db()
        self.assertEqual(req.status, Request.STATUS_DRAFT)
        self.assertEqual(req.description, "")

    def test_parallel_status_change_survives_an_edit(self):
        """Regression: the row was read without a lock and saved whole, so an edit brought the old status back.

        The other transaction is reproduced without threads: it writes right before the request is
        locked, which is what a waiting transaction sees once the other one commits.
        """
        req = self._request(Request.STATUS_APPROVED)
        locked = []

        def wrapper(execute, sql, params, many, context):
            if not locked and "FOR UPDATE" in sql and 'FROM "requests"' in sql:
                locked.append(True)
                Request.objects.filter(pk=req.pk).update(status=Request.STATUS_PAYED, payed_at=20260401)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(wrapper):
            res = self._post({"id": req.id, "expense_id": "EXP-1"})
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(locked, [True])
        req.refresh_from_db()
        self.assertEqual(req.status, Request.STATUS_PAYED)
        self.assertEqual(req.payed_at, 20260401)
        self.assertEqual(req.expense_id, "EXP-1")
