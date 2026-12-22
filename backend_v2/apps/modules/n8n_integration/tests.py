
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import Mock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from apps.modules.telegram_approvals.fixtures import fake_deliver
from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantUserRole
from apps.modules.bank_expenses.models import BankExpense, BankRevenue
from apps.modules.cashier.models import CashExpense
from apps.modules.cashier.models import CashRevenue
from apps.modules.corporate_card.models import CardExpense, CardRevenue
from apps.modules.clients_debt.models import ClientDebtSnapshot
from apps.modules.requests.models import (
    Approval,
    Request,
    RequestApprovalConfig,
    RequestApprovalPaymentTypeConfig,
    RequestApprovalStepConfig,
    RequestApprovalStepApproverConfig,
    RequestFormConfig,
    RequestFormPaymentTypeConfig,
    RequestPaymentPurposeConfig,
)
from apps.modules.investments.models import (
    CbuExchangeRate,
    InvestmentApprovalConfigStep,
    InvestmentReturnApproval,
    InvestReturn,
    ProjectInvestment,
)
from apps.modules.payroll.models import PayrollDocument
from apps.modules.requests.services import list_payment_purposes_by_payment_type
from apps.modules.vendors.models import Vendor
from apps.modules.wallets.models import BankAccount, CashRegister, Wallet
from apps.modules.wallets.resolution import (
    get_or_create_bank_wallet,
    get_or_create_cash_wallet,
    get_or_create_corporate_wallet,
)

User = get_user_model()


@override_settings(
    BASE_DOMAIN="example.com",
    N8N_INTEGRATION_TOKEN="integ-test-secret",
    ALLOWED_HOSTS=["acme.example.com", "beta.example.com", "testserver"],
)
class N8nIntegrationAuthTests(APITestCase):
    def setUp(self):
        su, _ = User.objects.update_or_create(
            pk=1,
            defaults={"username": "n8n_system"},
        )
        if not su.has_usable_password():
            su.set_unusable_password()
            su.save(update_fields=["password"])

        self.tenant = Tenant.objects.create(name="Acme", subdomain="acme", is_active=True)
        self.admin = User.objects.create_user(username="admin", password="pass12345")
        self.other = User.objects.create_user(username="member", password="pass12345")
        self.requester = User.objects.create_user(username="requester", password="pass12345")
        self.approver = User.objects.create_user(username="approver", password="pass12345")
        TenantMembership.objects.create(tenant=self.tenant, user=self.admin, is_active=True)
        TenantMembership.objects.create(tenant=self.tenant, user=self.other, is_active=True)
        TenantMembership.objects.create(tenant=self.tenant, user=self.requester, is_active=True)
        TenantMembership.objects.create(tenant=self.tenant, user=self.approver, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.admin, role=TenantUserRole.ROLE_ADMIN)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.other, role=TenantUserRole.ROLE_REQUESTER)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.requester, role=TenantUserRole.ROLE_REQUESTER)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.approver, role=TenantUserRole.ROLE_APPROVER)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="vendors", is_enabled=True)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="requests", is_enabled=True)

        appr_cfg = RequestApprovalConfig.objects.create(tenant=self.tenant, updated_by=self.admin)
        pt_cfg = RequestApprovalPaymentTypeConfig.objects.create(
            config=appr_cfg, payment_type=Request.PAYMENT_TYPE_CASH, is_enabled=True
        )
        step_cfg = RequestApprovalStepConfig.objects.create(
            payment_type_config=pt_cfg,
            step=1,
            step_type=Approval.STEP_TYPE_SERIAL,
            is_enabled=True,
        )
        RequestApprovalStepApproverConfig.objects.create(step_config=step_cfg, approver_user=self.approver)

        self.n8n_prefix = settings.N8N_INTEGRATION_URL_PREFIX.rstrip("/")
        self.vendor_url = f"{self.n8n_prefix}/vendors/"

    def _headers(self, user=None, integration=True, host="acme.example.com"):
        h = {
            "HTTP_HOST": host,
        }
        if integration:
            h["HTTP_X_N8N_INTEGRATION_TOKEN"] = "integ-test-secret"
        if user is not None:
            access = str(RefreshToken.for_user(user).access_token)
            h["HTTP_AUTHORIZATION"] = f"Bearer {access}"
        return h

    def test_missing_integration_token_401(self):
        res = self.client.post(
            self.vendor_url,
            {"id": 1, "kind": Vendor.KIND_CASH, "name": "V"},
            format="json",
            **self._headers(self.admin, integration=False),
        )
        self.assertEqual(res.status_code, 401)

    def test_upsert_works_without_jwt(self):
        res = self.client.post(
            self.vendor_url,
            {"id": 1, "kind": Vendor.KIND_CASH, "name": "V"},
            format="json",
            HTTP_HOST="acme.example.com",
            HTTP_X_N8N_INTEGRATION_TOKEN="integ-test-secret",
        )
        self.assertEqual(res.status_code, 201, res.content)

    def test_vendors_list_returns_id_and_name_grouped_by_payment_type(self):
        cash_vendor = Vendor.objects.create(
            tenant=self.tenant,
            kind=Vendor.KIND_CASH,
            name="Cash Vendor",
            created_by=self.admin,
        )
        transfer_vendor = Vendor.objects.create(
            tenant=self.tenant,
            kind=Vendor.KIND_TRANSFER,
            name="Transfer Vendor",
            created_by=self.admin,
        )
        url = f"{self.n8n_prefix}/vendors-list/"
        res = self.client.get(
            url,
            HTTP_HOST="acme.example.com",
            HTTP_X_N8N_INTEGRATION_TOKEN="integ-test-secret",
        )
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        self.assertEqual(
            data[Request.PAYMENT_TYPE_CASH],
            [{"id": cash_vendor.id, "name": "Cash Vendor"}],
        )
        transfer_row = {"id": transfer_vendor.id, "name": "Transfer Vendor"}
        self.assertEqual(data[Request.PAYMENT_TYPE_TRANSFER], [transfer_row])
        self.assertEqual(data[Request.PAYMENT_TYPE_TOPUP], [transfer_row])
        self.assertEqual(data[Request.PAYMENT_TYPE_CARD], [transfer_row])

    def test_vendors_list_requires_integration_token(self):
        url = f"{self.n8n_prefix}/vendors-list/"
        res = self.client.get(url, HTTP_HOST="acme.example.com")
        self.assertEqual(res.status_code, 401)

    def test_payment_purposes_list_uses_form_config_and_request_history(self):
        cfg = RequestFormConfig.objects.create(tenant=self.tenant, updated_by=self.admin)
        cash_pt = RequestFormPaymentTypeConfig.objects.create(
            config=cfg,
            payment_type=Request.PAYMENT_TYPE_CASH,
            is_enabled=True,
        )
        RequestPaymentPurposeConfig.objects.create(
            payment_type_config=cash_pt,
            name="Configured purpose",
            category="Admin",
            is_active=True,
        )
        Request.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            payment_type=Request.PAYMENT_TYPE_CASH,
            payment_purpose="Historical purpose",
            billing_date=date(2026, 1, 1),
        )
        Request.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            payment_type=Request.PAYMENT_TYPE_TRANSFER,
            payment_purpose="Transfer purpose",
            billing_date=date(2026, 1, 1),
        )

        url = f"{self.n8n_prefix}/payment-purposes/"
        res = self.client.get(
            url,
            HTTP_HOST="acme.example.com",
            HTTP_X_N8N_INTEGRATION_TOKEN="integ-test-secret",
        )
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        self.assertEqual(
            data[Request.PAYMENT_TYPE_CASH],
            ["Configured purpose", "Historical purpose"],
        )
        self.assertEqual(data[Request.PAYMENT_TYPE_TRANSFER], ["Transfer purpose"])
        self.assertEqual(data[Request.PAYMENT_TYPE_TOPUP], [])
        self.assertEqual(data[Request.PAYMENT_TYPE_CARD], [])

        service_data = list_payment_purposes_by_payment_type(tenant_id=self.tenant.id)
        self.assertEqual(service_data, data)

    def test_payment_purposes_list_requires_integration_token(self):
        url = f"{self.n8n_prefix}/payment-purposes/"
        res = self.client.get(url, HTTP_HOST="acme.example.com")
        self.assertEqual(res.status_code, 401)

    def test_wallet_balances_without_jwt(self):
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="cash", is_enabled=True)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="bank", is_enabled=True)
        cash_wallet = get_or_create_cash_wallet(tenant=self.tenant, currency="UZS")
        bank_wallet = get_or_create_bank_wallet(tenant=self.tenant)
        url = f"{self.n8n_prefix}/wallet-balances/"
        res = self.client.get(
            url,
            HTTP_HOST="acme.example.com",
            HTTP_X_N8N_INTEGRATION_TOKEN="integ-test-secret",
        )
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        self.assertIn("cash", data)
        self.assertIn("bank", data)
        self.assertIn("corporate_card", data)
        self.assertTrue(any(row["wallet_id"] == cash_wallet.id for row in data["cash"]))
        self.assertTrue(any(row["wallet_id"] == bank_wallet.id for row in data["bank"]))
        self.assertEqual(data["corporate_card"], [])

    def test_wallet_balances_channel_filter(self):
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="cash", is_enabled=True)
        cash_wallet = get_or_create_cash_wallet(tenant=self.tenant, currency="UZS")
        url = f"{self.n8n_prefix}/wallet-balances/?channel=cash"
        res = self.client.get(
            url,
            HTTP_HOST="acme.example.com",
            HTTP_X_N8N_INTEGRATION_TOKEN="integ-test-secret",
        )
        self.assertEqual(res.status_code, 200, res.content)
        rows = res.json()
        self.assertIsInstance(rows, list)
        self.assertTrue(any(row["wallet_id"] == cash_wallet.id for row in rows))

    def test_wallet_balances_bank_channel_includes_account_no_and_mfo(self):
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="bank", is_enabled=True)
        bank_account = BankAccount.objects.create(
            tenant=self.tenant,
            label="Основной",
            account_no="20208000123456789012",
            mfo="00450",
            is_default=True,
        )
        bank_wallet = Wallet.objects.create(
            tenant=self.tenant,
            wallet_type=Wallet.Type.BANK,
            currency="UZS",
            opening_balance=0,
            bank_account=bank_account,
        )
        url = f"{self.n8n_prefix}/wallet-balances/?channel=bank"
        res = self.client.get(
            url,
            HTTP_HOST="acme.example.com",
            HTTP_X_N8N_INTEGRATION_TOKEN="integ-test-secret",
        )
        self.assertEqual(res.status_code, 200, res.content)
        rows = res.json()
        row = next(r for r in rows if r["wallet_id"] == bank_wallet.id)
        self.assertEqual(row["account_no"], "20208000123456789012")
        self.assertEqual(row["mfo"], "00450")

    def test_wallet_balances_requires_integration_token(self):
        url = f"{self.n8n_prefix}/wallet-balances/"
        res = self.client.get(url, HTTP_HOST="acme.example.com")
        self.assertEqual(res.status_code, 401)

    def test_upsert_vendor_created_by_system_user(self):
        res = self.client.post(
            self.vendor_url,
            {"id": 42, "kind": Vendor.KIND_CASH, "name": "Imported"},
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(res.status_code, 201, res.content)
        v = Vendor.objects.get(pk=42)
        self.assertEqual(v.tenant_id, self.tenant.id)
        self.assertEqual(v.created_by_id, 1)

        res2 = self.client.post(
            self.vendor_url,
            {"id": 42, "kind": Vendor.KIND_CASH, "name": "Updated"},
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(res2.status_code, 200)
        v.refresh_from_db()
        self.assertEqual(v.name, "Updated")

    def test_vendor_upsert_by_account_no_when_id_missing(self):
        Vendor.objects.create(
            tenant=self.tenant,
            kind=Vendor.KIND_TRANSFER,
            name="Imported by Account",
            inn="987654321",
            account_number="20208000999999999999",
            created_by=self.admin,
        )
        res = self.client.post(
            self.vendor_url,
            {"kind": Vendor.KIND_TRANSFER, "name": "Renamed Vendor", "account_no": "20208000999999999999"},
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(res.status_code, 200, res.content)
        v = Vendor.objects.get(tenant=self.tenant, account_number="20208000999999999999")
        self.assertEqual(v.name, "Renamed Vendor")

    def test_payroll_line_upsert(self):
        from apps.modules.payroll.models import PayrollLine

        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="payroll", is_enabled=True)
        url = f"{self.n8n_prefix}/payroll/lines/"
        body = {
            "id": 1001,
            "doc_id": "DOC-PAY-1",
            "line_no": 1,
            "employee": "Ivan",
            "item": "Зарплата",
            "description": "",
            "sum": "1000.00",
            "days_plan": 22,
            "days_fact": 20,
            "period_start": "2025-01-01",
            "period_end": "2025-01-31",
            "approval": False,
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        line = PayrollLine.objects.get(pk=1001)
        self.assertEqual(line.document.doc_id, "DOC-PAY-1")
        self.assertEqual(line.document.tenant_id, self.tenant.id)

        res2 = self.client.post(
            url,
            {**body, "sum": "1100.00", "employee": "Ivan I."},
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(res2.status_code, 200)
        line.refresh_from_db()
        self.assertEqual(str(line.sum), "1100.00")
        self.assertEqual(line.employee, "Ivan I.")

    def test_payroll_line_upsert_by_doc_id_and_line_no_without_id(self):
        from apps.modules.payroll.models import PayrollLine

        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="payroll", is_enabled=True)
        url = f"{self.n8n_prefix}/payroll/lines/"
        body = {
            "doc_id": "DOC-PAY-NATURAL-1",
            "line_no": 3,
            "employee": "Ivan",
            "item": "Зарплата",
            "description": "",
            "sum": "1000.00",
            "days_plan": 22,
            "days_fact": 20,
            "period_start": "2025-01-01",
            "period_end": "2025-01-31",
            "approval": False,
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        line = PayrollLine.objects.get(document__tenant=self.tenant, document__doc_id="DOC-PAY-NATURAL-1", line_no=3)
        first_id = line.id
        self.assertEqual(str(line.sum), "1000.00")

        res2 = self.client.post(
            url,
            {**body, "sum": "1100.00", "employee": "Ivan I."},
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(res2.status_code, 200, res2.content)
        line.refresh_from_db()
        self.assertEqual(line.id, first_id)
        self.assertEqual(str(line.sum), "1100.00")
        self.assertEqual(line.employee, "Ivan I.")

    def test_bank_revenue_upsert_tenant_isolation(self):
        from apps.modules.bank_expenses.models import BankRevenue

        tenant_b = Tenant.objects.create(name="Beta Corp", subdomain="beta", is_active=True)
        admin_b = User.objects.create_user(username="admin_beta", password="pass12345")
        TenantMembership.objects.create(tenant=tenant_b, user=admin_b, is_active=True)
        TenantUserRole.objects.create(tenant=tenant_b, user=admin_b, role=TenantUserRole.ROLE_ADMIN)

        url = f"{self.n8n_prefix}/bank/revenues/"
        body = {
            "id": 92001,
            "row_no": 1,
            "doc_date": "2026-03-30",
            "process_date": "2026-03-30",
            "doc_no": "BREV-N8N-1",
            "account_name": "Плательщик",
            "inn": "111222333",
            "account_no": "20208000999999999999",
            "mfo": "01001",
            "kredit_turnover": "500.00",
            "payment_purpose": "Поступление",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = BankRevenue.objects.get(pk=92001)
        self.assertEqual(row.tenant_id, self.tenant.id)

        res_conflict = self.client.post(
            url, body, format="json", **self._headers(admin_b, host="beta.example.com")
        )
        self.assertEqual(res_conflict.status_code, 400)
        self.assertIn("id", res_conflict.json())

        res2 = self.client.post(
            url,
            {**body, "kredit_turnover": "600.00", "payment_purpose": "Поступление 2"},
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(res2.status_code, 200)
        row.refresh_from_db()
        self.assertEqual(str(row.kredit_turnover), "600.00")

    def test_bank_expense_resolves_vendor_by_account_no(self):
        vendor = Vendor.objects.create(
            tenant=self.tenant,
            kind=Vendor.KIND_TRANSFER,
            name="Bank Supplier",
            inn="123456789",
            account_number="20208000999999999999",
            created_by=self.admin,
        )
        url = f"{self.n8n_prefix}/bank/expenses/"
        body = {
            "id": 93001,
            "row_no": 1,
            "doc_date": "2026-03-30",
            "process_date": "2026-03-30",
            "doc_no": "BEXP-N8N-1",
            "account_no": "20208000999999999999",
            "debit_turnover": "500.00",
            "payment_purpose": "Оплата поставки",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = BankExpense.objects.get(pk=93001)
        self.assertEqual(row.vendor_id, vendor.id)

    def test_bank_expense_upserts_by_external_id_and_updates_amount(self):
        """Re-import with the same external_id updates the row (amount may change)."""
        url = f"{self.n8n_prefix}/bank/expenses/"
        body = {
            "external_id": "BANK-EXT-1",
            "row_no": 1,
            "doc_date": "2026-07-31",
            "process_date": "2026-07-31",
            "doc_no": "BEXP-EXT-1",
            "debit_turnover": "1000.00",
            "payment_purpose": "Оплата",
        }
        r1 = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(r1.status_code, 201, r1.content)
        row = BankExpense.objects.get(tenant=self.tenant, external_id="BANK-EXT-1")
        self.assertEqual(str(row.debit_turnover), "1000.00")

        body2 = {**body, "debit_turnover": "1500.00", "payment_purpose": "Оплата исправлена"}
        r2 = self.client.post(url, body2, format="json", **self._headers(self.admin))
        self.assertEqual(r2.status_code, 200, r2.content)
        self.assertEqual(BankExpense.objects.filter(tenant=self.tenant, external_id="BANK-EXT-1").count(), 1)
        row.refresh_from_db()
        self.assertEqual(str(row.debit_turnover), "1500.00")
        self.assertEqual(row.payment_purpose, "Оплата исправлена")

    def test_bank_expense_batch_upserts_by_external_id(self):
        url = f"{self.n8n_prefix}/bank/expenses/batch/"
        item = {
            "external_id": "BANK-BATCH-EXT-1",
            "row_no": 1,
            "doc_date": "2026-07-31",
            "process_date": "2026-07-31",
            "doc_no": "BEXP-BATCH-EXT-1",
            "debit_turnover": "200.00",
            "payment_purpose": "Batch",
        }
        r1 = self.client.post(url, [item], format="json", **self._headers(self.admin))
        self.assertEqual(r1.status_code, 200, r1.content)
        self.assertEqual(r1.data["count"], 1)
        self.assertEqual(r1.data["skipped"], 0)

        r2 = self.client.post(
            url,
            [{**item, "debit_turnover": "250.00"}],
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(r2.status_code, 200, r2.content)
        self.assertEqual(r2.data["count"], 1)
        self.assertEqual(r2.data["skipped"], 0)
        row = BankExpense.objects.get(tenant=self.tenant, external_id="BANK-BATCH-EXT-1")
        self.assertEqual(str(row.debit_turnover), "250.00")

    def test_bank_expense_our_account_no_creates_named_wallet(self):
        url = f"{self.n8n_prefix}/bank/expenses/?our_account_no=20208000222222222222&our_mfo=00450"
        body = {
            "external_id": "BANK-ACCT-1",
            "row_no": 1,
            "doc_date": "2026-09-01",
            "process_date": "2026-09-01",
            "doc_no": "BEXP-ACCT-1",
            "debit_turnover": "100.00",
            "payment_purpose": "Оплата",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = BankExpense.objects.get(tenant=self.tenant, external_id="BANK-ACCT-1")
        ba = BankAccount.objects.get(tenant=self.tenant, account_no="20208000222222222222", mfo="00450")
        self.assertEqual(row.wallet.bank_account_id, ba.id)
        self.assertFalse(ba.is_default)

    def test_bank_expense_our_account_no_too_long_returns_400(self):
        url = f"{self.n8n_prefix}/bank/expenses/?our_account_no={'1' * 35}"
        body = {
            "external_id": "BANK-ACCT-TOOLONG-1",
            "row_no": 1,
            "doc_date": "2026-09-01",
            "process_date": "2026-09-01",
            "doc_no": "BEXP-ACCT-TOOLONG-1",
            "debit_turnover": "5.00",
            "payment_purpose": "Оплата",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 400, res.content)

    def test_bank_expense_batch_applies_our_account_no_to_every_item(self):
        url = f"{self.n8n_prefix}/bank/expenses/batch/?our_account_no=20208000333333333333"
        items = [
            {
                "external_id": "BANK-ACCT-BATCH-1",
                "row_no": 1,
                "doc_date": "2026-09-01",
                "process_date": "2026-09-01",
                "doc_no": "BEXP-ACCT-BATCH-1",
                "debit_turnover": "10.00",
                "payment_purpose": "Оплата 1",
            },
            {
                "external_id": "BANK-ACCT-BATCH-2",
                "row_no": 2,
                "doc_date": "2026-09-01",
                "process_date": "2026-09-01",
                "doc_no": "BEXP-ACCT-BATCH-2",
                "debit_turnover": "20.00",
                "payment_purpose": "Оплата 2",
            },
        ]
        res = self.client.post(url, items, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 200, res.content)
        ba = BankAccount.objects.get(tenant=self.tenant, account_no="20208000333333333333")
        rows = BankExpense.objects.filter(
            tenant=self.tenant, external_id__in=["BANK-ACCT-BATCH-1", "BANK-ACCT-BATCH-2"]
        )
        self.assertEqual(rows.count(), 2)
        for row in rows:
            self.assertEqual(row.wallet.bank_account_id, ba.id)

    def test_bank_expense_explicit_wallet_id_overrides_our_account_no(self):
        other_wallet = get_or_create_bank_wallet(tenant=self.tenant)
        url = f"{self.n8n_prefix}/bank/expenses/?our_account_no=20208000444444444444"
        body = {
            "external_id": "BANK-ACCT-OVERRIDE-1",
            "row_no": 1,
            "doc_date": "2026-09-01",
            "process_date": "2026-09-01",
            "doc_no": "BEXP-ACCT-OVERRIDE-1",
            "debit_turnover": "5.00",
            "payment_purpose": "Оплата",
            "wallet_id": other_wallet.id,
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = BankExpense.objects.get(tenant=self.tenant, external_id="BANK-ACCT-OVERRIDE-1")
        self.assertEqual(row.wallet_id, other_wallet.id)
        self.assertFalse(BankAccount.objects.filter(tenant=self.tenant, account_no="20208000444444444444").exists())

    def test_bank_expense_without_our_account_no_keeps_default_wallet_behavior(self):
        url = f"{self.n8n_prefix}/bank/expenses/"
        body = {
            "external_id": "BANK-ACCT-DEFAULT-1",
            "row_no": 1,
            "doc_date": "2026-09-01",
            "process_date": "2026-09-01",
            "doc_no": "BEXP-ACCT-DEFAULT-1",
            "debit_turnover": "7.00",
            "payment_purpose": "Оплата",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = BankExpense.objects.get(tenant=self.tenant, external_id="BANK-ACCT-DEFAULT-1")
        self.assertTrue(row.wallet.bank_account.is_default)

    def test_bank_revenue_our_account_no_creates_named_wallet(self):
        url = f"{self.n8n_prefix}/bank/revenues/?our_account_no=20208000555555555555&our_mfo=00450"
        body = {
            "external_id": "BREV-ACCT-1",
            "row_no": 1,
            "doc_date": "2026-09-01",
            "process_date": "2026-09-01",
            "doc_no": "BREV-ACCT-1",
            "account_name": "Client",
            "inn": "123",
            "account_no": "202080009999",
            "mfo": "01001",
            "kredit_turnover": "50.00",
            "payment_purpose": "Оплата",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = BankRevenue.objects.get(tenant=self.tenant, external_id="BREV-ACCT-1")
        ba = BankAccount.objects.get(tenant=self.tenant, account_no="20208000555555555555", mfo="00450")
        self.assertEqual(row.wallet.bank_account_id, ba.id)

    def test_bank_revenue_upserts_by_external_id(self):
        url = f"{self.n8n_prefix}/bank/revenues/"
        body = {
            "external_id": "BREV-EXT-1",
            "row_no": 1,
            "doc_date": "2026-07-31",
            "process_date": "2026-07-31",
            "doc_no": "BREV-1",
            "account_name": "Client",
            "inn": "123",
            "account_no": "202080001",
            "mfo": "01001",
            "kredit_turnover": "900.00",
            "payment_purpose": "Поступление",
        }
        r1 = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(r1.status_code, 201, r1.content)
        r2 = self.client.post(
            url,
            {**body, "kredit_turnover": "950.00"},
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(r2.status_code, 200, r2.content)
        row = BankRevenue.objects.get(tenant=self.tenant, external_id="BREV-EXT-1")
        self.assertEqual(str(row.kredit_turnover), "950.00")

    def test_card_expense_upserts_by_external_id(self):
        from apps.modules.wallets.resolution import get_or_create_corporate_wallet

        get_or_create_corporate_wallet(tenant=self.tenant, currency="UZS")
        url = f"{self.n8n_prefix}/corporate-card/expenses/"
        body = {
            "external_id": "CARD-EXT-1",
            "title": "Card pay",
            "amount": "100.00",
            "currency": "UZS",
            "expense_at": "2026-07-31T10:00:00+05:00",
        }
        r1 = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(r1.status_code, 201, r1.content)
        r2 = self.client.post(
            url,
            {**body, "amount": "120.00", "title": "Card pay fixed"},
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(r2.status_code, 200, r2.content)
        row = CardExpense.objects.get(tenant=self.tenant, external_id="CARD-EXT-1")
        self.assertEqual(str(row.amount), "120.00")
        self.assertEqual(row.title, "Card pay fixed")

    def test_card_revenue_upserts_by_external_id(self):
        from apps.modules.wallets.resolution import get_or_create_corporate_wallet

        get_or_create_corporate_wallet(tenant=self.tenant, currency="UZS")
        url = f"{self.n8n_prefix}/corporate-card/revenues/"
        body = {
            "external_id": "CARD-REV-EXT-1",
            "date": "2026-07-31T10:00:00+05:00",
            "total_sum": "200.00",
            "currency": "UZS",
            "operation": "Возврат",
        }
        r1 = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(r1.status_code, 201, r1.content)
        r2 = self.client.post(
            url,
            {**body, "total_sum": "220.00"},
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(r2.status_code, 200, r2.content)
        row = CardRevenue.objects.get(tenant=self.tenant, external_id="CARD-REV-EXT-1")
        self.assertEqual(str(row.total_sum), "220.00")

    def test_bank_expense_resolves_vendor_by_account_name(self):
        vendor = Vendor.objects.create(
            tenant=self.tenant,
            kind=Vendor.KIND_TRANSFER,
            name="Vendor by Name",
            inn="123456789",
            account_number="20208000111111111111",
            created_by=self.admin,
        )
        url = f"{self.n8n_prefix}/bank/expenses/"
        body = {
            "id": 93002,
            "row_no": 1,
            "doc_date": "2026-03-30",
            "process_date": "2026-03-30",
            "doc_no": "BEXP-N8N-2",
            "account_name": "Vendor by Name",
            "debit_turnover": "300.00",
            "payment_purpose": "Оплата по названию",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = BankExpense.objects.get(pk=93002)
        self.assertEqual(row.vendor_id, vendor.id)

    def test_bank_expense_prefers_account_no_when_account_name_is_ambiguous(self):
        vendor_by_account = Vendor.objects.create(
            tenant=self.tenant,
            kind=Vendor.KIND_TRANSFER,
            name="ООО LEMON-SPORT-GROUP",
            inn="308765632",
            account_number="16401000505425326000",
            created_by=self.admin,
        )
        Vendor.objects.create(
            tenant=self.tenant,
            kind=Vendor.KIND_TRANSFER,
            name="ООО LEMON-SPORT-GROUP",
            # Use a different INN to avoid DB-level uniqueness conflicts in CI databases
            # that still enforce tenant+inn uniqueness for transfer vendors.
            inn="308765633",
            account_number="16401000505425326001",
            created_by=self.admin,
        )
        url = f"{self.n8n_prefix}/bank/expenses/"
        body = {
            "id": 93003,
            "row_no": 1,
            "doc_date": "2026-03-30",
            "process_date": "2026-03-30",
            "doc_no": "BEXP-N8N-3",
            "account_name": "ООО LEMON-SPORT-GROUP",
            "account_no": "16401000505425326000",
            "debit_turnover": "1000.00",
            "payment_purpose": "Оплата по счету",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = BankExpense.objects.get(pk=93003)
        self.assertEqual(row.vendor_id, vendor_by_account.id)

    def test_bank_expense_upsert_relinks_matching_transfer_request(self):
        req = Request.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            requester=self.requester,
            title="Bank relink request",
            description="",
            amount="500.00",
            currency="UZS",
            payment_type=Request.PAYMENT_TYPE_TRANSFER,
            urgency=Request.URGENCY_NORMAL,
            billing_date=date(2026, 3, 30),
            expense_id="BEXP-REL-1",
            expense_year=2026,
            status=Request.STATUS_PAYED,
        )
        url = f"{self.n8n_prefix}/bank/expenses/"
        body = {
            "id": 93010,
            "row_no": 1,
            "doc_date": "2026-03-30",
            "process_date": "2026-03-30",
            "doc_no": "BEXP-REL-1",
            "account_no": "20208000999999999999",
            "debit_turnover": "500.00",
            "payment_purpose": "Оплата поставки",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        req.refresh_from_db()
        self.assertEqual(req.expense_ref_target, Request.EXPENSE_REF_TARGET_BANK)
        self.assertEqual(req.expense_ref_id, 93010)

    def test_bank_expense_upsert_does_not_relink_when_amount_mismatch(self):
        req = Request.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            requester=self.requester,
            title="Bank relink amount mismatch",
            description="",
            amount="500.00",
            currency="UZS",
            payment_type=Request.PAYMENT_TYPE_TRANSFER,
            urgency=Request.URGENCY_NORMAL,
            billing_date=date(2026, 3, 30),
            expense_id="BEXP-REL-AMT",
            expense_year=2026,
            status=Request.STATUS_PAYED,
        )
        url = f"{self.n8n_prefix}/bank/expenses/"
        body = {
            "id": 93011,
            "row_no": 1,
            "doc_date": "2026-03-30",
            "process_date": "2026-03-30",
            "doc_no": "BEXP-REL-AMT",
            "account_no": "20208000999999999999",
            "debit_turnover": "999.00",
            "payment_purpose": "Другая сумма",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        req.refresh_from_db()
        self.assertIsNone(req.expense_ref_id)

    @patch("apps.modules.n8n_integration.views._relink_requests_to_bank_expenses")
    def test_bank_expense_batch_runs_relink_once(self, relink_mock):
        url = f"{self.n8n_prefix}/bank/expenses/batch/"
        body = [
            {
                "id": 93020,
                "row_no": 1,
                "doc_date": "2026-03-30",
                "process_date": "2026-03-30",
                "doc_no": "BEXP-BATCH-1",
                "account_no": "20208000999999999991",
                "debit_turnover": "500.00",
                "payment_purpose": "Оплата 1",
            },
            {
                "id": 93021,
                "row_no": 2,
                "doc_date": "2026-03-30",
                "process_date": "2026-03-30",
                "doc_no": "BEXP-BATCH-2",
                "account_no": "20208000999999999992",
                "debit_turnover": "600.00",
                "payment_purpose": "Оплата 2",
            },
        ]
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(relink_mock.call_count, 1)

    def test_cash_revenue_import_fields_supported(self):
        url = f"{self.n8n_prefix}/cash/revenues/"
        body = {
            "id": 94001,
            "external_id": "1-000004435",
            "date": "2026-03-19T19:00:00.000Z",
            "confirmed": True,
            "direction": "in",
            "organization": "LEMONFIT",
            "unit": "LEMONFIT",
            "employee": "",
            "cash_type": "Наличные",
            "operation": "Взнос на лицевой счет",
            "account": "Основная касса (касса)",
            "counterparty": "Encarnacion Jose",
            "contract": "",
            "total_sum": "20000",
            "comment": "",
            "source_year": 2026,
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = CashRevenue.objects.get(pk=94001)
        self.assertEqual(row.external_id, "1-000004435")
        self.assertEqual(str(row.total_sum), "20000.00")
        self.assertEqual(row.payload.get("account"), "Основная касса (касса)")
        self.assertEqual(row.payload.get("direction"), "in")
        self.assertEqual(row.payload.get("source_year"), 2026)

    def test_cash_revenue_string_id_maps_to_external_id(self):
        url = f"{self.n8n_prefix}/cash/revenues/"
        body = {
            "id": "1-000004435",
            "date": "2026-03-19T19:00:00.000Z",
            "confirmed": True,
            "direction": "in",
            "organization": "LEMONFIT",
            "unit": "LEMONFIT",
            "total_sum": "20000",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = CashRevenue.objects.get(tenant=self.tenant, external_id="1-000004435")
        self.assertEqual(str(row.total_sum), "20000.00")

        res2 = self.client.post(
            url,
            {**body, "total_sum": "21000"},
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(res2.status_code, 200, res2.content)
        row.refresh_from_db()
        self.assertEqual(str(row.total_sum), "21000.00")

    def test_cash_revenue_without_id_upserts_by_external_id_source_year(self):
        url = f"{self.n8n_prefix}/cash/revenues/"
        body = {
            "external_id": "1-000004500",
            "source_year": 2026,
            "date": "2026-03-19T19:00:00.000Z",
            "confirmed": True,
            "direction": "in",
            "organization": "LEMONFIT",
            "unit": "LEMONFIT",
            "total_sum": "20000",
            "cash_register_name": "Main cash",
        }
        cash_register = CashRegister.objects.create(tenant=self.tenant, currency="UZS", name="Main cash")
        Wallet.objects.create(
            tenant=self.tenant,
            wallet_type=Wallet.Type.CASH,
            currency="UZS",
            cash_register=cash_register,
        )

        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)

        res2 = self.client.post(
            url,
            {**body, "total_sum": "21000"},
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(res2.status_code, 200, res2.content)
        row = CashRevenue.objects.get(tenant=self.tenant, external_id="1-000004500", source_year=2026)
        self.assertEqual(str(row.total_sum), "21000.00")

    def test_cash_revenue_pk_as_id_and_id_as_external(self):
        url = f"{self.n8n_prefix}/cash/revenues/"
        body = {
            "pk": "95001",
            "id": "1-000009999",
            "date": "2026-03-19T19:00:00.000Z",
            "confirmed": True,
            "direction": "in",
            "total_sum": "30000",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = CashRevenue.objects.get(pk=95001)
        self.assertEqual(row.external_id, "1-000009999")

    def test_cash_revenue_explicit_id_keeps_id_sequence_ahead(self):
        # Regression: explicit-id imports left the Postgres sequence behind, so the next ordinary
        # insert (the cash-withdrawal «Деньги получены» button) failed on a duplicate pk.
        wallet = get_or_create_cash_wallet(tenant=self.tenant, currency="UZS")
        probe = CashRevenue.objects.create(tenant=self.tenant, wallet=wallet, created_by=self.admin, total_sum=1)
        url = f"{self.n8n_prefix}/cash/revenues/"
        for explicit_id in (probe.pk + 1, probe.pk + 2):
            body = {
                "id": explicit_id,
                "external_id": f"SEQ-{explicit_id}",
                "date": "2026-03-19T19:00:00.000Z",
                "confirmed": True,
                "direction": "in",
                "total_sum": "100",
                "source_year": 2026,
            }
            res = self.client.post(url, body, format="json", **self._headers(self.admin))
            self.assertEqual(res.status_code, 201, res.content)
        after = CashRevenue.objects.create(tenant=self.tenant, wallet=wallet, created_by=self.admin, total_sum=2)
        self.assertGreater(after.pk, probe.pk + 2)

    def test_cash_revenue_prefers_natural_key_when_numeric_id_conflicts(self):
        cash_register = CashRegister.objects.create(tenant=self.tenant, currency="UZS", name="Сейф (касса)")
        cash_wallet = Wallet.objects.create(
            tenant=self.tenant,
            wallet_type=Wallet.Type.CASH,
            currency="UZS",
            cash_register=cash_register,
        )
        target = CashRevenue.objects.create(
            id=97001,
            tenant=self.tenant,
            external_id="1-000005033",
            source_year=2026,
            revenue_at=datetime(2026, 3, 29, 19, 0, 0),
            currency="UZS",
            total_sum="18000.00",
            wallet=cash_wallet,
            created_by=self.admin,
        )
        other_by_id = CashRevenue.objects.create(
            id=1335922,
            tenant=self.tenant,
            external_id="OTHER-ROW",
            source_year=2026,
            revenue_at=datetime(2026, 3, 28, 19, 0, 0),
            currency="UZS",
            total_sum="999.00",
            wallet=cash_wallet,
            created_by=self.admin,
        )

        url = f"{self.n8n_prefix}/cash/revenues/"
        body = {
            "id": 1335922,
            "external_id": "1-000005033",
            "date": "2026-03-29T19:00:00.000Z",
            "confirmed": True,
            "direction": "in",
            "organization": "LEMONFIT",
            "unit": "LEMONFIT",
            "employee": "Сумина Наталья",
            "cash_type": "Наличные",
            "operation": "Поступление розничной выручки из операционной кассы",
            "counterparty": "",
            "contract": "",
            "total_sum": "18786000",
            "comment": "",
            "source_year": 2026,
            "currency": "UZS",
            "cash_register_name": "Сейф (касса)",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 200, res.content)

        target.refresh_from_db()
        self.assertEqual(str(target.total_sum), "18786000.00")
        self.assertEqual(target.external_id, "1-000005033")

        other_by_id.refresh_from_db()
        self.assertEqual(other_by_id.external_id, "OTHER-ROW")
        self.assertEqual(str(other_by_id.total_sum), "999.00")

    def test_cash_revenue_can_bind_wallet_by_cash_register_name(self):
        cash_register = CashRegister.objects.create(tenant=self.tenant, currency="UZS", name="Main cash")
        cash_wallet = Wallet.objects.create(
            tenant=self.tenant,
            wallet_type=Wallet.Type.CASH,
            currency="UZS",
            cash_register=cash_register,
        )
        url = f"{self.n8n_prefix}/cash/revenues/"
        body = {
            "id": 95011,
            "date": "2026-03-19T19:00:00.000Z",
            "confirmed": True,
            "total_sum": "30000",
            "currency": "UZS",
            "cash_register_name": "Main cash",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = CashRevenue.objects.get(pk=95011)
        self.assertEqual(row.wallet_id, cash_wallet.id)

    def test_card_revenue_import_minimal_fields(self):
        get_or_create_corporate_wallet(tenant=self.tenant, currency="UZS")
        url = f"{self.n8n_prefix}/corporate-card/revenues/"
        body = {
            "date": "2026-03-19T19:00:00.000Z",
            "total_sum": "20000",
            "currency": "UZS",
            "operation": "Возврат по карте",
            "counterparty": "Encarnacion Jose",
            "external_id": "1-000004435",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        payload = res.json()
        self.assertNotIn("amount", payload)
        self.assertNotIn("note", payload)
        self.assertNotIn("title", payload)
        self.assertEqual(payload.get("total_sum"), "20000.00")
        row = CardRevenue.objects.get(tenant=self.tenant, external_id="1-000004435")
        self.assertEqual(str(row.total_sum), "20000.00")
        self.assertIsNotNone(row.wallet_id)

    def test_card_revenue_import_legacy_fields_go_to_payload(self):
        get_or_create_corporate_wallet(tenant=self.tenant, currency="UZS")
        url = f"{self.n8n_prefix}/corporate-card/revenues/"
        body = {
            "date": "2026-03-19T19:00:00.000Z",
            "total_sum": "20000",
            "direction": "in",
            "organization": "LEMONFIT",
            "unit": "LEMONFIT",
            "employee": "John",
            "cash_type": "Карта",
            "account": "Corp card",
            "source_year": 2026,
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = CardRevenue.objects.latest("id")
        self.assertEqual(row.payload.get("direction"), "in")
        self.assertEqual(row.payload.get("organization"), "LEMONFIT")
        self.assertEqual(row.payload.get("source_year"), 2026)

    def test_card_revenue_import_amount_and_note_aliases(self):
        get_or_create_corporate_wallet(tenant=self.tenant, currency="UZS")
        url = f"{self.n8n_prefix}/corporate-card/revenues/"
        body = {
            "date": "2026-03-19T19:00:00.000Z",
            "amount": "15000",
            "note": "alias note",
            "currency": "UZS",
            "operation": "Top-up",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = CardRevenue.objects.latest("id")
        self.assertEqual(str(row.total_sum), "15000.00")
        self.assertEqual(row.comment, "alias note")

    def test_request_upsert_with_client_id(self):
        url = f"{self.n8n_prefix}/requests/"
        body = {
            "id": 5010,
            "title": "Imported request",
            "description": "from n8n",
            "amount": "1200.00",
            "currency": "UZS",
            "payment_type": "Наличные",
            "urgency": "Обычно",
            "requester": self.requester.id,
            "status": "DRAFT",
            "billing_date": "2026-04-01",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        req = Request.objects.get(pk=5010)
        self.assertEqual(req.tenant_id, self.tenant.id)
        self.assertEqual(req.created_by_id, 1)
        self.assertEqual(req.requester_id, self.requester.id)

        res2 = self.client.post(
            url,
            {**body, "title": "Imported request updated"},
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(res2.status_code, 200, res2.content)
        req.refresh_from_db()
        # Title is derived from tenant name at model-level.
        self.assertEqual(req.title, self.tenant.name)

    def test_requests_amortization_endpoint_works_without_jwt(self):
        url = f"{self.n8n_prefix}/requests/amortization/"
        res = self.client.get(
            url,
            HTTP_HOST="acme.example.com",
            HTTP_X_N8N_INTEGRATION_TOKEN="integ-test-secret",
        )
        self.assertEqual(res.status_code, 200, res.content)

    def test_requests_amortization_endpoint_returns_only_amortized_by_default(self):
        Request.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            requester=self.requester,
            title="Amortized request",
            description="",
            amount="100.00",
            currency="UZS",
            payment_type=Request.PAYMENT_TYPE_CASH,
            urgency=Request.URGENCY_NORMAL,
            billing_date=date(2026, 4, 1),
            amortization_months=3,
            amortization_start_date=date(2026, 4, 1),
            status=Request.STATUS_DRAFT,
        )
        Request.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            requester=self.requester,
            title="Plain request",
            description="",
            amount="50.00",
            currency="UZS",
            payment_type=Request.PAYMENT_TYPE_CASH,
            urgency=Request.URGENCY_NORMAL,
            billing_date=date(2026, 4, 1),
            amortization_months=1,
            amortization_start_date=date(2026, 4, 1),
            status=Request.STATUS_DRAFT,
        )
        url = f"{self.n8n_prefix}/requests/amortization/"
        res = self.client.get(url, **self._headers(self.admin))
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data["count"], 1)
        item = res.data["results"][0]
        self.assertTrue(item["is_amortized"])
        self.assertEqual(item["amortization_months"], 3)
        self.assertEqual(len(item["amortization_schedule"]), 3)

    def test_requests_amortization_endpoint_can_return_all(self):
        req = Request.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            requester=self.requester,
            title="Plain request",
            description="",
            amount="50.00",
            currency="UZS",
            payment_type=Request.PAYMENT_TYPE_CASH,
            urgency=Request.URGENCY_NORMAL,
            billing_date=date(2026, 4, 1),
            amortization_months=1,
            amortization_start_date=date(2026, 4, 1),
            status=Request.STATUS_DRAFT,
        )
        url = f"{self.n8n_prefix}/requests/amortization/?amortized_only=0&request_id={req.id}"
        res = self.client.get(url, **self._headers(self.admin))
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data["count"], 1)
        self.assertEqual(res.data["results"][0]["id"], req.id)
        self.assertFalse(res.data["results"][0]["is_amortized"])

    def test_cash_expense_can_bind_wallet_by_cash_register_name(self):
        cash_register = CashRegister.objects.create(tenant=self.tenant, currency="UZS", name="Main cash")
        cash_wallet = Wallet.objects.create(
            tenant=self.tenant,
            wallet_type=Wallet.Type.CASH,
            currency="UZS",
            cash_register=cash_register,
        )
        url = f"{self.n8n_prefix}/cash/expenses/"
        body = {
            "id": 96011,
            "external_id": "CASH-NAME-1",
            "confirmed": True,
            "title": "By cash name",
            "amount": "1200.00",
            "currency": "UZS",
            "expense_at": "2026-04-01T10:00:00.000Z",
            "cash_register_name": "Main cash",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = CashExpense.objects.get(pk=96011)
        self.assertEqual(row.wallet_id, cash_wallet.id)

    def test_cash_expense_validation_error_has_reason_and_location(self):
        cash_register = CashRegister.objects.create(tenant=self.tenant, currency="UZS", name="Main cash")
        Wallet.objects.create(
            tenant=self.tenant,
            wallet_type=Wallet.Type.CASH,
            currency="UZS",
            cash_register=cash_register,
        )
        url = f"{self.n8n_prefix}/cash/expenses/"
        body = {
            "id": 96012,
            "external_id": "CASH-NAME-2",
            "confirmed": True,
            "title": "Broken payload",
            "amount": "1200.00",
            "currency": "UZS",
            "cash_register_name": "Main cash",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(res.data.get("error_type"), "validation_error")
        self.assertEqual(res.data.get("error_location"), url)
        self.assertEqual(res.data.get("detail"), "Validation failed.")
        self.assertIn("errors", res.data)
        self.assertIn("expense_at", res.data["errors"])

    def test_cash_expense_batch_error_has_failed_item_and_rollback(self):
        cash_register = CashRegister.objects.create(tenant=self.tenant, currency="UZS", name="Main cash")
        Wallet.objects.create(
            tenant=self.tenant,
            wallet_type=Wallet.Type.CASH,
            currency="UZS",
            cash_register=cash_register,
        )
        url = f"{self.n8n_prefix}/cash/expenses/batch/"
        body = [
            {
                "id": 96013,
                "external_id": "CASH-BATCH-1",
                "confirmed": True,
                "title": "Good item",
                "amount": "1200.00",
                "currency": "UZS",
                "expense_at": "2026-04-01T10:00:00.000Z",
                "cash_register_name": "Main cash",
            },
            {
                "id": 96014,
                "external_id": "CASH-BATCH-2",
                "confirmed": True,
                "title": "Bad item",
                "amount": "1300.00",
                "currency": "UZS",
                "cash_register_name": "Main cash",
            },
        ]
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(res.data.get("error_type"), "batch_item_failed")
        self.assertEqual(res.data.get("error_location"), "batch")
        self.assertEqual(res.data.get("failed_index"), 1)
        self.assertEqual(res.data.get("failed_item", {}).get("external_id"), "CASH-BATCH-2")
        self.assertEqual(res.data.get("failed_item_summary", {}).get("external_id"), "CASH-BATCH-2")
        self.assertIn("expense_at", res.data.get("failed_data", {}))
        self.assertFalse(CashExpense.objects.filter(pk=96013).exists())

    def test_cash_expense_without_id_upserts_by_external_id_and_expense_year(self):
        cash_register = CashRegister.objects.create(tenant=self.tenant, currency="UZS", name="Main cash")
        Wallet.objects.create(
            tenant=self.tenant,
            wallet_type=Wallet.Type.CASH,
            currency="UZS",
            cash_register=cash_register,
        )
        url = f"{self.n8n_prefix}/cash/expenses/"
        body = {
            "external_id": "1-000000329",
            "title": "Зарплата по ведомости",
            "amount": "8536000",
            "currency": "UZS",
            "expense_at": "2026-04-09T00:00:00.000+05:00",
            "note": "рецепция",
            "confirmed": True,
            "cash_register_name": "Main cash",
            "payload": {"id": "1-000000329"},
        }

        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = CashExpense.objects.get(tenant=self.tenant, external_id="1-000000329", expense_year=2026)
        self.assertEqual(str(row.amount), "8536000.00")

        res2 = self.client.post(
            url,
            {**body, "amount": "8537000", "note": "обновление"},
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(res2.status_code, 200, res2.content)
        row.refresh_from_db()
        self.assertEqual(str(row.amount), "8537000.00")
        self.assertEqual(row.note, "обновление")

    def test_cash_expense_prefers_natural_key_when_numeric_id_conflicts(self):
        cash_register = CashRegister.objects.create(tenant=self.tenant, currency="UZS", name="Main cash")
        cash_wallet = Wallet.objects.create(
            tenant=self.tenant,
            wallet_type=Wallet.Type.CASH,
            currency="UZS",
            cash_register=cash_register,
        )
        target = CashExpense.objects.create(
            id=98001,
            tenant=self.tenant,
            external_id="1-000000329",
            confirmed=True,
            title="Зарплата по ведомости",
            amount="1000.00",
            currency="UZS",
            expense_at=datetime(2026, 4, 9, 0, 0, 0),
            expense_year=2026,
            expense_month=4,
            expense_day=9,
            note="before",
            wallet=cash_wallet,
            created_by=self.admin,
        )
        other_by_id = CashExpense.objects.create(
            id=1335922,
            tenant=self.tenant,
            external_id="OTHER-EXP-1",
            confirmed=True,
            title="Other row",
            amount="999.00",
            currency="UZS",
            expense_at=datetime(2026, 4, 8, 0, 0, 0),
            expense_year=2026,
            expense_month=4,
            expense_day=8,
            note="untouched",
            wallet=cash_wallet,
            created_by=self.admin,
        )

        url = f"{self.n8n_prefix}/cash/expenses/"
        body = {
            "id": 1335922,
            "external_id": "1-000000329",
            "title": "Зарплата по ведомости",
            "amount": "8537000",
            "currency": "UZS",
            "expense_at": "2026-04-09T00:00:00.000+05:00",
            "note": "обновление",
            "confirmed": True,
            "cash_register_name": "Main cash",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 200, res.content)

        target.refresh_from_db()
        self.assertEqual(str(target.amount), "8537000.00")
        self.assertEqual(target.note, "обновление")

        other_by_id.refresh_from_db()
        self.assertEqual(other_by_id.external_id, "OTHER-EXP-1")
        self.assertEqual(str(other_by_id.amount), "999.00")

    def test_request_upsert_resolves_expense_ref_id_for_cash(self):
        cash_register = CashRegister.objects.create(tenant=self.tenant, currency="UZS", name="Main cash")
        cash_wallet = Wallet.objects.create(
            tenant=self.tenant,
            wallet_type=Wallet.Type.CASH,
            currency="UZS",
            cash_register=cash_register,
        )
        cash_expense = CashExpense.objects.create(
            tenant=self.tenant,
            external_id="CASH-1",
            confirmed=True,
            title="Imported expense",
            amount="1200.00",
            currency="UZS",
            expense_at=datetime(2026, 4, 1, 10, 0, 0),
            expense_year=2026,
            expense_month=4,
            expense_day=1,
            created_by=self.admin,
            wallet=cash_wallet,
        )
        url = f"{self.n8n_prefix}/requests/"
        body = {
            "id": 5011,
            "title": "Imported request",
            "description": "from n8n",
            "amount": "1200.00",
            "currency": "UZS",
            "payment_type": "Наличные",
            "urgency": "Обычно",
            "requester": self.requester.id,
            "status": "DRAFT",
            "billing_date": "2026-04-01",
            "expense_id": "CASH-1",
            "expense_year": 2026,
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        req = Request.objects.get(pk=5011)
        self.assertEqual(req.expense_ref_id, cash_expense.id)

    def test_request_upsert_resolves_expense_ref_id_for_card_by_external_id(self):
        from apps.modules.wallets.resolution import get_or_create_corporate_wallet

        wallet = get_or_create_corporate_wallet(tenant=self.tenant, currency="UZS")
        card_expense = CardExpense.objects.create(
            tenant=self.tenant,
            external_id="6282688315",
            title="Card pay",
            amount="1000000.00",
            currency="UZS",
            expense_at=datetime(2026, 7, 20, 0, 0, 0),
            created_by=self.admin,
            wallet=wallet,
        )
        url = f"{self.n8n_prefix}/requests/"
        body = {
            "id": 5020,
            "title": "Card request",
            "description": "from n8n",
            "amount": "1000000.00",
            "currency": "UZS",
            "payment_type": Request.PAYMENT_TYPE_CARD,
            "urgency": "Обычно",
            "requester": self.requester.id,
            "status": Request.STATUS_PAYED,
            "billing_date": "2026-07-20",
            "expense_id": "6282688315",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        req = Request.objects.get(pk=5020)
        self.assertEqual(req.expense_ref_id, card_expense.id)
        self.assertEqual(req.expense_ref_target, Request.EXPENSE_REF_TARGET_CARD)
        self.assertEqual(req.expense_id, "6282688315")

    def test_request_upsert_resolves_card_by_pk_when_external_id_absent(self):
        from apps.modules.wallets.resolution import get_or_create_corporate_wallet

        wallet = get_or_create_corporate_wallet(tenant=self.tenant, currency="UZS")
        card_expense = CardExpense.objects.create(
            tenant=self.tenant,
            external_id="",
            title="Card pay pk",
            amount="150.00",
            currency="UZS",
            expense_at=datetime(2026, 7, 20, 0, 0, 0),
            created_by=self.admin,
            wallet=wallet,
        )
        url = f"{self.n8n_prefix}/requests/"
        body = {
            "id": 5021,
            "title": "Card request pk",
            "description": "from n8n",
            "amount": "150.00",
            "currency": "UZS",
            "payment_type": Request.PAYMENT_TYPE_CARD,
            "urgency": "Обычно",
            "requester": self.requester.id,
            "status": Request.STATUS_PAYED,
            "billing_date": "2026-07-20",
            "expense_id": str(card_expense.id),
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        req = Request.objects.get(pk=5021)
        self.assertEqual(req.expense_ref_id, card_expense.id)
        self.assertEqual(req.expense_ref_target, Request.EXPENSE_REF_TARGET_CARD)

    def test_request_upsert_does_not_resolve_card_external_id_when_amount_mismatch(self):
        from apps.modules.wallets.resolution import get_or_create_corporate_wallet

        wallet = get_or_create_corporate_wallet(tenant=self.tenant, currency="UZS")
        CardExpense.objects.create(
            tenant=self.tenant,
            external_id="CARD-AMT-MIS",
            title="Card pay",
            amount="100.00",
            currency="UZS",
            expense_at=datetime(2026, 7, 20, 0, 0, 0),
            created_by=self.admin,
            wallet=wallet,
        )
        url = f"{self.n8n_prefix}/requests/"
        body = {
            "id": 5022,
            "title": "Card request amount mismatch",
            "description": "from n8n",
            "amount": "999.00",
            "currency": "UZS",
            "payment_type": Request.PAYMENT_TYPE_CARD,
            "urgency": "Обычно",
            "requester": self.requester.id,
            "status": Request.STATUS_PAYED,
            "billing_date": "2026-07-20",
            "expense_id": "CARD-AMT-MIS",
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        req = Request.objects.get(pk=5022)
        self.assertIsNone(req.expense_ref_id)
        self.assertEqual(req.expense_id, "CARD-AMT-MIS")

    def test_request_upsert_resolves_numeric_cash_expense_id_to_canonical(self):
        cash_register = CashRegister.objects.create(tenant=self.tenant, currency="UZS", name="Main cash")
        cash_wallet = Wallet.objects.create(
            tenant=self.tenant,
            wallet_type=Wallet.Type.CASH,
            currency="UZS",
            cash_register=cash_register,
        )
        cash_expense = CashExpense.objects.create(
            tenant=self.tenant,
            external_id="1-000000343",
            confirmed=True,
            title="Imported expense",
            amount="1200.00",
            currency="UZS",
            expense_at=datetime(2026, 4, 1, 10, 0, 0),
            expense_year=2026,
            expense_month=4,
            expense_day=1,
            created_by=self.admin,
            wallet=cash_wallet,
        )
        url = f"{self.n8n_prefix}/requests/"
        body = {
            "id": 5013,
            "title": "Imported request canonicalize cash id",
            "description": "from n8n",
            "amount": "1200.00",
            "currency": "UZS",
            "payment_type": "Наличные",
            "urgency": "Обычно",
            "requester": self.requester.id,
            "status": "DRAFT",
            "billing_date": "2026-04-01",
            "expense_id": "343",
            "expense_year": 2026,
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        req = Request.objects.get(pk=5013)
        self.assertEqual(req.expense_ref_id, cash_expense.id)
        self.assertEqual(req.expense_id, "1-000000343")

    def test_request_upsert_allows_two_requests_same_resolved_cash_expense(self):
        cash_register = CashRegister.objects.create(tenant=self.tenant, currency="UZS", name="Dup cash")
        cash_wallet = Wallet.objects.create(
            tenant=self.tenant,
            wallet_type=Wallet.Type.CASH,
            currency="UZS",
            cash_register=cash_register,
        )
        cash_expense = CashExpense.objects.create(
            tenant=self.tenant,
            external_id="CASH-DUP-1",
            confirmed=True,
            title="Shared expense",
            amount="900.00",
            currency="UZS",
            expense_at=datetime(2026, 4, 2, 11, 0, 0),
            expense_year=2026,
            expense_month=4,
            expense_day=2,
            created_by=self.admin,
            wallet=cash_wallet,
        )
        url = f"{self.n8n_prefix}/requests/"
        body_a = {
            "id": 5020,
            "title": "First request",
            "description": "from n8n",
            "amount": "900.00",
            "currency": "UZS",
            "payment_type": "Наличные",
            "urgency": "Обычно",
            "requester": self.requester.id,
            "status": "DRAFT",
            "billing_date": "2026-04-02",
            "expense_id": "CASH-DUP-1",
            "expense_year": 2026,
        }
        res1 = self.client.post(url, body_a, format="json", **self._headers(self.admin))
        self.assertEqual(res1.status_code, 201, res1.content)
        req1 = Request.objects.get(pk=5020)
        self.assertEqual(req1.expense_ref_id, cash_expense.id)

        body_b = {
            **body_a,
            "id": 5021,
            "title": "Second request",
        }
        res2 = self.client.post(url, body_b, format="json", **self._headers(self.admin))
        self.assertEqual(res2.status_code, 201, res2.content)
        req2 = Request.objects.get(pk=5021)
        self.assertEqual(req2.expense_ref_id, cash_expense.id)

    def test_request_upsert_does_not_resolve_cash_expense_when_amount_mismatch(self):
        cash_register = CashRegister.objects.create(tenant=self.tenant, currency="UZS", name="Cash amt mismatch")
        cash_wallet = Wallet.objects.create(
            tenant=self.tenant,
            wallet_type=Wallet.Type.CASH,
            currency="UZS",
            cash_register=cash_register,
        )
        CashExpense.objects.create(
            tenant=self.tenant,
            external_id="CASH-AMT-MIS",
            confirmed=True,
            title="Imported expense",
            amount="1200.00",
            currency="UZS",
            expense_at=datetime(2026, 4, 1, 10, 0, 0),
            expense_year=2026,
            expense_month=4,
            expense_day=1,
            created_by=self.admin,
            wallet=cash_wallet,
        )
        url = f"{self.n8n_prefix}/requests/"
        body = {
            "id": 5014,
            "title": "Amount mismatch",
            "description": "from n8n",
            "amount": "500.00",
            "currency": "UZS",
            "payment_type": "Наличные",
            "urgency": "Обычно",
            "requester": self.requester.id,
            "status": "DRAFT",
            "billing_date": "2026-04-01",
            "expense_id": "CASH-AMT-MIS",
            "expense_year": 2026,
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        req = Request.objects.get(pk=5014)
        self.assertEqual(req.expense_id, "CASH-AMT-MIS")
        self.assertIsNone(req.expense_ref_id)

    def test_request_upsert_keeps_expense_id_when_expense_not_yet_imported(self):
        url = f"{self.n8n_prefix}/requests/"
        body = {
            "id": 5012,
            "title": "Pending link",
            "description": "",
            "amount": "500.00",
            "currency": "UZS",
            "payment_type": "Наличные",
            "urgency": "Обычно",
            "requester": self.requester.id,
            "status": "DRAFT",
            "billing_date": "2026-04-01",
            "expense_id": "NOT-IMPORTED-YET",
            "expense_year": 2026,
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        req = Request.objects.get(pk=5012)
        self.assertEqual(req.expense_id, "NOT-IMPORTED-YET")
        self.assertIsNone(req.expense_ref_id)

    def test_clients_debt_upsert_with_client_id(self):
        url = f"{self.n8n_prefix}/clients-debt/"
        body = {
            "id": 98001,
            "date": "2026-04-10T00:00:00.000+05:00",
            "doc_type": "client_debt_total",
            "organization": "LEMONFIT",
            "client": "Тураев Артур Таштемирович",
            "client_id": "000000006",
            "debt_sum": "8000",
            "quantity": "0",
            "cert_discount": "0",
            "payload": {"source": "n8n"},
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = ClientDebtSnapshot.objects.get(pk=98001)
        self.assertEqual(row.tenant_id, self.tenant.id)
        self.assertEqual(row.created_by_id, 1)
        self.assertEqual(row.client_id, "000000006")

        res2 = self.client.post(
            url,
            {**body, "debt_sum": "9000"},
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(res2.status_code, 200, res2.content)
        row.refresh_from_db()
        self.assertEqual(str(row.debt_sum), "9000.00")

    def test_clients_debt_upsert_by_date_and_client_without_id(self):
        url = f"{self.n8n_prefix}/clients-debt/"
        body = {
            "date": "2026-04-10T00:00:00.000+05:00",
            "doc_type": "client_debt_total",
            "organization": "LEMONFIT",
            "client": "Тураев Артур Таштемирович",
            "client_id": "000000006",
            "debt_sum": "8000",
            "quantity": "0",
            "cert_discount": "0",
            "payload": {"source": "n8n"},
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        row = ClientDebtSnapshot.objects.get(
            tenant=self.tenant,
            client="Тураев Артур Таштемирович",
            client_id="000000006",
        )
        first_id = row.id
        self.assertEqual(str(row.debt_sum), "8000.00")

        res2 = self.client.post(
            url,
            {**body, "debt_sum": "9000"},
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(res2.status_code, 200, res2.content)
        row.refresh_from_db()
        self.assertEqual(row.id, first_id)
        self.assertEqual(str(row.debt_sum), "9000.00")

    def test_approval_upsert_with_client_id(self):
        req = Request.objects.create(
            id=6010,
            tenant=self.tenant,
            created_by=self.admin,
            requester=self.requester,
            title="Seed request",
            billing_date=date(2026, 4, 1),
        )
        url = f"{self.n8n_prefix}/approvals/"
        body = {
            "id": 7010,
            "request": req.id,
            "approver_user": self.approver.id,
            "approver_recipient_id": "555001",
            "step": 1,
            "step_type": "serial",
            "decision": "pending",
            "message_sent": True,
        }
        res = self.client.post(url, body, format="json", **self._headers(self.admin))
        self.assertEqual(res.status_code, 201, res.content)
        appr = Approval.objects.get(pk=7010)
        self.assertEqual(appr.request_id, req.id)
        self.assertEqual(appr.approver_user_id, self.approver.id)
        self.assertEqual(appr.approver_recipient_id, "555001")

        res2 = self.client.post(
            url,
            {**body, "approver_recipient_id": "555002"},
            format="json",
            **self._headers(self.admin),
        )
        self.assertEqual(res2.status_code, 200, res2.content)
        appr.refresh_from_db()
        self.assertEqual(appr.approver_recipient_id, "555002")
        self.assertEqual(appr.decision, "pending")


@override_settings(
    BASE_DOMAIN="example.com",
    N8N_INTEGRATION_TOKEN="integ-test-secret",
    ALLOWED_HOSTS=["acme.example.com", "testserver"],
)
class N8nInvestReturnPortalCreateTests(APITestCase):
    """
    Verify that portal-create creates InvestReturn AND launches the approval chain,
    unlike the upsert endpoint which only stores the record.
    """

    def setUp(self):
        User.objects.update_or_create(pk=1, defaults={"username": "n8n_system"})
        self.tenant = Tenant.objects.create(name="InvPortal", subdomain="acme", is_active=True)
        self.admin = User.objects.create_user(username="inv_portal_admin", password="x")
        self.approver = User.objects.create_user(
            username="inv_portal_appr",
            password="x",
            telegram_chat_id=123001,
            telegram_from_id=123002,
        )
        for user in (self.admin, self.approver):
            TenantMembership.objects.create(tenant=self.tenant, user=user, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.admin, role=TenantUserRole.ROLE_ADMIN)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.approver, role=TenantUserRole.ROLE_DIRECTOR)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="investments", is_enabled=True)

        self.client.force_authenticate(self.admin)
        cfg_payload = {
            "return_type": None,
            "recipient": None,
            "is_enabled": True,
            "steps": [
                {
                    "step": 1,
                    "step_type": InvestmentApprovalConfigStep.STEP_TYPE_SERIAL,
                    "is_enabled": True,
                    "approver_user_ids": [self.approver.id],
                },
            ],
        }
        r = self.client.put(
            "/api/investments/approval-config/",
            cfg_payload,
            format="json",
            HTTP_HOST="acme.example.com",
        )
        self.assertEqual(r.status_code, 200)

        # Суммы выплат считаются по архиву курсов ЦБ (без сети): нужен хотя бы один курс.
        CbuExchangeRate.objects.create(date=date(2026, 6, 8), usd_uzs_rate=Decimal("12500.000000"))

        self.url = f"{settings.N8N_INTEGRATION_URL_PREFIX.rstrip('/')}/investments/returns/portal-create/"

    def _headers(self):
        return {"HTTP_HOST": "acme.example.com", "HTTP_X_N8N_INTEGRATION_TOKEN": "integ-test-secret"}

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.deliver")
    def test_portal_create_returns_201_and_creates_approval(self, tg_mock):
        tg_mock.side_effect = fake_deliver(self.tenant)
        payload = {
            "date": "2026-06-08",
            "billing_date": "2026-06-01",
            "sum": "500.00",
            "currency": "USD",
            "type": "дивиденды",
            "recipient": "инвестор",
            "comment": "from n8n portal-create",
        }
        res = self.client.post(self.url, payload, format="json", **self._headers())
        self.assertEqual(res.status_code, 201, res.content)
        invest_return = InvestReturn.objects.get(pk=res.json()["id"])
        self.assertEqual(invest_return.tenant_id, self.tenant.id)
        approvals = InvestmentReturnApproval.objects.filter(invest_return=invest_return)
        self.assertEqual(approvals.count(), 1, "approval chain must be launched on portal-create")
        self.assertEqual(approvals.first().decision, InvestmentReturnApproval.DECISION_PENDING)

    def test_upsert_endpoint_does_not_create_approvals(self):
        upsert_url = f"{settings.N8N_INTEGRATION_URL_PREFIX.rstrip('/')}/investments/returns/"
        payload = {
            "date": "2026-06-08",
            "billing_date": "2026-06-01",
            "sum": "500.00",
            "currency": "USD",
            "type": "дивиденды",
            "recipient": "инвестор",
        }
        res = self.client.post(upsert_url, payload, format="json", **self._headers())
        self.assertEqual(res.status_code, 201, res.content)
        invest_return = InvestReturn.objects.get(pk=res.json()["id"])
        self.assertEqual(
            InvestmentReturnApproval.objects.filter(invest_return=invest_return).count(),
            0,
            "upsert endpoint must not trigger approvals — use portal-create for that",
        )


@override_settings(
    BASE_DOMAIN="example.com",
    N8N_INTEGRATION_TOKEN="integ-test-secret",
    ALLOWED_HOSTS=["acme.example.com", "testserver"],
)
class N8nInvestmentsRawDataListTests(APITestCase):
    """GET on the batch upsert paths returns raw rows for n8n to aggregate itself (ROI reporting)."""

    def setUp(self):
        su, _ = User.objects.update_or_create(pk=1, defaults={"username": "n8n_system"})
        if not su.has_usable_password():
            su.set_unusable_password()
            su.save(update_fields=["password"])

        self.tenant = Tenant.objects.create(name="RawDataCo", subdomain="acme", is_active=True)
        self.admin = User.objects.create_user(username="rawdata_admin", password="pass12345")
        TenantMembership.objects.create(tenant=self.tenant, user=self.admin, is_active=True)

        self.other_tenant = Tenant.objects.create(name="OtherCo", subdomain="other", is_active=True)

        self.returns_url = f"{settings.N8N_INTEGRATION_URL_PREFIX.rstrip('/')}/investments/returns/batch/"
        self.project_investments_url = (
            f"{settings.N8N_INTEGRATION_URL_PREFIX.rstrip('/')}/investments/project-investments/batch/"
        )
        self.exchange_rates_url = (
            f"{settings.N8N_INTEGRATION_URL_PREFIX.rstrip('/')}/investments/exchange-rates/"
        )

    def _headers(self, *, integration=True):
        h = {"HTTP_HOST": "acme.example.com"}
        if integration:
            h["HTTP_X_N8N_INTEGRATION_TOKEN"] = "integ-test-secret"
        return h

    def test_returns_list_requires_integration_token(self):
        res = self.client.get(self.returns_url, **self._headers(integration=False))
        self.assertEqual(res.status_code, 401)

    def test_project_investments_list_requires_integration_token(self):
        res = self.client.get(self.project_investments_url, **self._headers(integration=False))
        self.assertEqual(res.status_code, 401)

    def test_returns_list_scoped_to_tenant(self):
        own = InvestReturn.objects.create(
            tenant=self.tenant,
            date=date(2026, 6, 1),
            billing_date=date(2026, 6, 1),
            sum="500.00",
            currency="USD",
            type=InvestReturn.ReturnType.INTEREST,
            recipient=InvestReturn.Recipient.INVESTOR,
            confirmed=True,
            created_by=self.admin,
        )
        InvestReturn.objects.create(
            tenant=self.other_tenant,
            date=date(2026, 6, 1),
            billing_date=date(2026, 6, 1),
            sum="999.00",
            currency="USD",
            type=InvestReturn.ReturnType.INTEREST,
            recipient=InvestReturn.Recipient.INVESTOR,
            confirmed=True,
            created_by=self.admin,
        )

        res = self.client.get(self.returns_url, **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        self.assertEqual(len(data), 1)
        row = data[0]
        self.assertEqual(row["id"], own.id)
        self.assertEqual(Decimal(str(row["sum"])), Decimal("500.00"))
        self.assertNotIn("sum_uzs", row)
        self.assertEqual(row["type"], InvestReturn.ReturnType.INTEREST)
        self.assertEqual(row["recipient"], InvestReturn.Recipient.INVESTOR)
        self.assertTrue(row["confirmed"])

    def test_project_investments_list_scoped_to_tenant(self):
        own = ProjectInvestment.objects.create(
            tenant=self.tenant,
            date=date(2026, 1, 10),
            amount="50000.00",
            currency="USD",
            confirmed=True,
            created_by=self.admin,
        )
        ProjectInvestment.objects.create(
            tenant=self.other_tenant,
            date=date(2026, 1, 10),
            amount="1234.00",
            currency="USD",
            confirmed=True,
            created_by=self.admin,
        )

        res = self.client.get(self.project_investments_url, **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        self.assertEqual(len(data), 1)
        row = data[0]
        self.assertEqual(row["id"], own.id)
        self.assertEqual(Decimal(str(row["amount"])), Decimal("50000.00"))
        self.assertTrue(row["confirmed"])

    def _legacy_invest_company(self):
        # Legacy fixture: the invest_companies table still exists until stage 2;
        # it checks that stale company links are not exposed anymore.
        from apps.modules.investments.models import InvestCompany

        return InvestCompany.objects.create(tenant=self.tenant, name="LegacyCo", created_by=self.admin)

    def test_returns_list_exposes_company_id_as_null(self):
        company = self._legacy_invest_company()
        InvestReturn.objects.create(
            tenant=self.tenant,
            company=company,
            date=date(2026, 6, 1),
            billing_date=date(2026, 6, 1),
            sum="500.00",
            currency="USD",
            type=InvestReturn.ReturnType.INTEREST,
            recipient=InvestReturn.Recipient.INVESTOR,
            confirmed=True,
            created_by=self.admin,
        )

        res = self.client.get(self.returns_url, **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        rows = res.json()
        self.assertEqual(len(rows), 1)
        self.assertIn("company_id", rows[0])
        self.assertIsNone(rows[0]["company_id"])

    def test_project_investments_list_exposes_company_id_as_null(self):
        company = self._legacy_invest_company()
        ProjectInvestment.objects.create(
            tenant=self.tenant,
            company=company,
            date=date(2026, 1, 10),
            amount="50000.00",
            currency="USD",
            confirmed=True,
            created_by=self.admin,
        )

        res = self.client.get(self.project_investments_url, **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        rows = res.json()
        self.assertEqual(len(rows), 1)
        self.assertIn("company_id", rows[0])
        self.assertIsNone(rows[0]["company_id"])

    def test_invest_companies_upsert_endpoints_are_gone(self):
        prefix = settings.N8N_INTEGRATION_URL_PREFIX.rstrip("/")
        single = self.client.post(
            f"{prefix}/investments/companies/", {"name": "NeuronMed"}, format="json", **self._headers()
        )
        batch = self.client.post(
            f"{prefix}/investments/companies/batch/", [{"name": "NeuronMed"}], format="json", **self._headers()
        )
        self.assertEqual(single.status_code, 404)
        self.assertEqual(batch.status_code, 404)

    def test_exchange_rates_requires_integration_token(self):
        res = self.client.get(self.exchange_rates_url, **self._headers(integration=False))
        self.assertEqual(res.status_code, 401)

    def test_exchange_rates_without_filters_returns_whole_archive(self):
        CbuExchangeRate.objects.create(date=date(2026, 5, 9), usd_uzs_rate=Decimal("12500.000000"))
        CbuExchangeRate.objects.create(date=date(2026, 5, 10), usd_uzs_rate=Decimal("12510.000000"))

        res = self.client.get(self.exchange_rates_url, **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        self.assertEqual([r["date"] for r in data], ["2026-05-10", "2026-05-09"])

    def test_exchange_rates_filters_by_exact_date(self):
        CbuExchangeRate.objects.create(date=date(2026, 5, 9), usd_uzs_rate=Decimal("12500.000000"))
        CbuExchangeRate.objects.create(date=date(2026, 5, 10), usd_uzs_rate=Decimal("12510.000000"))

        res = self.client.get(self.exchange_rates_url, {"date": "2026-05-09"}, **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["date"], "2026-05-09")
        self.assertEqual(Decimal(str(data[0]["usd_uzs_rate"])), Decimal("12500.000000"))

    def test_exchange_rates_filters_by_date_range(self):
        CbuExchangeRate.objects.create(date=date(2026, 5, 8), usd_uzs_rate=Decimal("12490.000000"))
        CbuExchangeRate.objects.create(date=date(2026, 5, 9), usd_uzs_rate=Decimal("12500.000000"))
        CbuExchangeRate.objects.create(date=date(2026, 5, 10), usd_uzs_rate=Decimal("12510.000000"))

        res = self.client.get(
            self.exchange_rates_url,
            {"date_from": "2026-05-09", "date_to": "2026-05-10"},
            **self._headers(),
        )
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        self.assertEqual([r["date"] for r in data], ["2026-05-10", "2026-05-09"])

    def test_exchange_rates_rejects_invalid_date(self):
        res = self.client.get(self.exchange_rates_url, {"date": "not-a-date"}, **self._headers())
        self.assertEqual(res.status_code, 400)
        self.assertIn("date", res.json())


@override_settings(
    BASE_DOMAIN="example.com",
    N8N_INTEGRATION_TOKEN="integ-test-secret",
    ALLOWED_HOSTS=["acme.example.com", "testserver"],
)
class N8nBankStatementDuplicateTests(APITestCase):
    """
    Verify that re-uploading a bank statement skips duplicate transactions
    instead of failing the entire batch import.
    """

    def setUp(self):
        su, _ = User.objects.update_or_create(pk=1, defaults={"username": "n8n_system"})
        if not su.has_usable_password():
            su.set_unusable_password()
            su.save(update_fields=["password"])

        self.tenant = Tenant.objects.create(name="BankCo", subdomain="acme", is_active=True)
        self.admin = User.objects.create_user(username="bank_admin", password="pass12345")
        TenantMembership.objects.create(tenant=self.tenant, user=self.admin, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.admin, role=TenantUserRole.ROLE_ADMIN)

        prefix = settings.N8N_INTEGRATION_URL_PREFIX.rstrip("/")
        self.expense_batch_url = f"{prefix}/bank/expenses/batch/"
        self.revenue_batch_url = f"{prefix}/bank/revenues/batch/"

    def _headers(self):
        access = str(RefreshToken.for_user(self.admin).access_token)
        return {
            "HTTP_HOST": "acme.example.com",
            "HTTP_X_N8N_INTEGRATION_TOKEN": "integ-test-secret",
            "HTTP_AUTHORIZATION": f"Bearer {access}",
        }

    def _expense_item(self, doc_no, *, debit_turnover="1000.00", doc_date="2026-04-01"):
        return {
            "row_no": 1,
            "doc_date": doc_date,
            "process_date": doc_date,
            "doc_no": doc_no,
            "account_no": "20208000999999999999",
            "debit_turnover": debit_turnover,
            "payment_purpose": "Тест дублей апрель",
        }

    def _revenue_item(self, doc_no, *, kredit_turnover="1000.00", doc_date="2026-04-01"):
        return {
            "row_no": 1,
            "doc_date": doc_date,
            "process_date": doc_date,
            "doc_no": doc_no,
            "account_no": "20208000999999991",
            "account_name": "ООО Тест",
            "inn": "987654321",
            "mfo": "01001",
            "kredit_turnover": kredit_turnover,
            "payment_purpose": "Тест дублей апрель",
        }

    # ── Bank Expenses ────────────────────────────────────────────────────────

    def test_expense_batch_second_upload_skips_all(self):
        """Re-uploading the same expense statement returns 200 with all records skipped."""
        batch = [self._expense_item("BEXP-DUP-1"), self._expense_item("BEXP-DUP-2")]

        r1 = self.client.post(self.expense_batch_url, batch, format="json", **self._headers())
        self.assertEqual(r1.status_code, 200, r1.content)
        self.assertEqual(r1.data["count"], 2)
        self.assertEqual(r1.data["skipped"], 0)
        self.assertEqual(BankExpense.objects.filter(tenant=self.tenant).count(), 2)

        r2 = self.client.post(self.expense_batch_url, batch, format="json", **self._headers())
        self.assertEqual(r2.status_code, 200, r2.content)
        self.assertEqual(r2.data["count"], 0)
        self.assertEqual(r2.data["skipped"], 2)
        # Existing records untouched — still exactly 2.
        self.assertEqual(BankExpense.objects.filter(tenant=self.tenant).count(), 2)

    def test_expense_batch_new_records_inserted_duplicates_skipped(self):
        """Mixed batch: new transactions are imported, duplicate ones are silently skipped."""
        r1 = self.client.post(
            self.expense_batch_url,
            [self._expense_item("BEXP-MIX-1")],
            format="json",
            **self._headers(),
        )
        self.assertEqual(r1.status_code, 200, r1.content)
        self.assertEqual(BankExpense.objects.filter(tenant=self.tenant).count(), 1)

        batch = [
            self._expense_item("BEXP-MIX-1"),  # duplicate — must be skipped
            self._expense_item("BEXP-MIX-2"),  # new — must be inserted
        ]
        r2 = self.client.post(self.expense_batch_url, batch, format="json", **self._headers())
        self.assertEqual(r2.status_code, 200, r2.content)
        self.assertEqual(r2.data["count"], 1)
        self.assertEqual(r2.data["skipped"], 1)
        self.assertEqual(BankExpense.objects.filter(tenant=self.tenant).count(), 2)
        self.assertTrue(BankExpense.objects.filter(tenant=self.tenant, doc_no="BEXP-MIX-2").exists())

    def test_expense_batch_validation_error_still_rolls_back(self):
        """A genuine validation error (not a duplicate) must still fail the batch and roll back."""
        batch = [
            self._expense_item("BEXP-VALERR-1"),
            {**self._expense_item("BEXP-VALERR-2"), "debit_turnover": "not-a-number"},
        ]
        res = self.client.post(self.expense_batch_url, batch, format="json", **self._headers())
        self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(res.data.get("error_type"), "batch_item_failed")
        self.assertEqual(res.data.get("failed_index"), 1)
        # Rollback: the valid first item must not have been persisted.
        self.assertFalse(BankExpense.objects.filter(tenant=self.tenant, doc_no="BEXP-VALERR-1").exists())

    def test_expense_batch_duplicate_does_not_overwrite_existing_record(self):
        """Skipping a duplicate must leave the original record completely unchanged."""
        r1 = self.client.post(
            self.expense_batch_url,
            [self._expense_item("BEXP-OVERWRITE-1", debit_turnover="500.00")],
            format="json",
            **self._headers(),
        )
        self.assertEqual(r1.status_code, 200, r1.content)
        original = BankExpense.objects.get(tenant=self.tenant, doc_no="BEXP-OVERWRITE-1")
        original_pk = original.pk
        original_created_at = original.created_at

        # Re-upload the same item — should be skipped, not overwritten.
        r2 = self.client.post(
            self.expense_batch_url,
            [self._expense_item("BEXP-OVERWRITE-1", debit_turnover="500.00")],
            format="json",
            **self._headers(),
        )
        self.assertEqual(r2.status_code, 200, r2.content)
        self.assertEqual(r2.data["skipped"], 1)

        original.refresh_from_db()
        self.assertEqual(original.pk, original_pk)
        self.assertEqual(original.created_at, original_created_at)
        self.assertEqual(str(original.debit_turnover), "500.00")

    # ── Bank Revenues ────────────────────────────────────────────────────────

    def test_revenue_batch_second_upload_skips_all(self):
        """Re-uploading the same revenue statement returns 200 with all records skipped."""
        batch = [self._revenue_item("BREV-DUP-1"), self._revenue_item("BREV-DUP-2")]

        r1 = self.client.post(self.revenue_batch_url, batch, format="json", **self._headers())
        self.assertEqual(r1.status_code, 200, r1.content)
        self.assertEqual(r1.data["count"], 2)
        self.assertEqual(r1.data["skipped"], 0)
        self.assertEqual(BankRevenue.objects.filter(tenant=self.tenant).count(), 2)

        r2 = self.client.post(self.revenue_batch_url, batch, format="json", **self._headers())
        self.assertEqual(r2.status_code, 200, r2.content)
        self.assertEqual(r2.data["count"], 0)
        self.assertEqual(r2.data["skipped"], 2)
        self.assertEqual(BankRevenue.objects.filter(tenant=self.tenant).count(), 2)

    def test_revenue_batch_new_records_inserted_duplicates_skipped(self):
        """Mixed revenue batch: new transactions imported, duplicates silently skipped."""
        r1 = self.client.post(
            self.revenue_batch_url,
            [self._revenue_item("BREV-MIX-1")],
            format="json",
            **self._headers(),
        )
        self.assertEqual(r1.status_code, 200, r1.content)
        self.assertEqual(BankRevenue.objects.filter(tenant=self.tenant).count(), 1)

        batch = [
            self._revenue_item("BREV-MIX-1"),  # duplicate — must be skipped
            self._revenue_item("BREV-MIX-2"),  # new — must be inserted
        ]
        r2 = self.client.post(self.revenue_batch_url, batch, format="json", **self._headers())
        self.assertEqual(r2.status_code, 200, r2.content)
        self.assertEqual(r2.data["count"], 1)
        self.assertEqual(r2.data["skipped"], 1)
        self.assertEqual(BankRevenue.objects.filter(tenant=self.tenant).count(), 2)
        self.assertTrue(BankRevenue.objects.filter(tenant=self.tenant, doc_no="BREV-MIX-2").exists())

    def test_revenue_batch_same_doc_no_and_amount_different_external_id_both_inserted(self):
        """
        Some sources (e.g. Payme) always send doc_no="1", so two unrelated payments
        processed on the same day can share (doc_no, doc_date, kredit_turnover). When
        external_id is present and distinct, that combo must not be treated as a dup.
        """
        batch = [
            {**self._revenue_item("1"), "external_id": "PAYME-EXT-1"},
            {**self._revenue_item("1"), "external_id": "PAYME-EXT-2"},
        ]
        res = self.client.post(self.revenue_batch_url, batch, format="json", **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data["count"], 2)
        self.assertEqual(res.data["skipped"], 0)
        self.assertEqual(BankRevenue.objects.filter(tenant=self.tenant, doc_no="1").count(), 2)

    def test_revenue_batch_same_external_id_resent_updates_instead_of_duplicating(self):
        """Re-sending the same external_id (even with a changed doc_no) must update, not skip."""
        first = {**self._revenue_item("BREV-UPD-1"), "external_id": "PAYME-EXT-3"}
        r1 = self.client.post(self.revenue_batch_url, [first], format="json", **self._headers())
        self.assertEqual(r1.status_code, 200, r1.content)
        self.assertEqual(BankRevenue.objects.filter(tenant=self.tenant, external_id="PAYME-EXT-3").count(), 1)

        second = {**first, "doc_no": "BREV-UPD-1-RENAMED", "kredit_turnover": "1500.00"}
        r2 = self.client.post(self.revenue_batch_url, [second], format="json", **self._headers())
        self.assertEqual(r2.status_code, 200, r2.content)
        self.assertEqual(r2.data["skipped"], 0)
        self.assertEqual(BankRevenue.objects.filter(tenant=self.tenant, external_id="PAYME-EXT-3").count(), 1)
        row = BankRevenue.objects.get(tenant=self.tenant, external_id="PAYME-EXT-3")
        self.assertEqual(str(row.kredit_turnover), "1500.00")

    def test_revenue_batch_without_external_id_still_dedupes_by_doc_no_date_amount(self):
        """Regression guard: legacy dedup behavior for rows without external_id is unchanged."""
        batch = [self._revenue_item("BREV-NOEXT-1"), self._revenue_item("BREV-NOEXT-1")]
        res = self.client.post(self.revenue_batch_url, batch, format="json", **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data["count"], 1)
        self.assertEqual(res.data["skipped"], 1)
        self.assertEqual(BankRevenue.objects.filter(tenant=self.tenant, doc_no="BREV-NOEXT-1").count(), 1)


@override_settings(
    BASE_DOMAIN="example.com",
    N8N_INTEGRATION_TOKEN="integ-test-secret",
    ALLOWED_HOSTS=["reassign-acme.example.com", "testserver"],
)
class N8nBankExpenseReassignUnmatchedTests(APITestCase):
    """Cross-tenant reconciliation: move an unmatched BankExpense to whichever
    tenant actually has its request, fixing vendor and linking it there; the
    wallet (the account the money left) is kept."""

    def setUp(self):
        su, _ = User.objects.update_or_create(pk=1, defaults={"username": "n8n_system"})
        if not su.has_usable_password():
            su.set_unusable_password()
            su.save(update_fields=["password"])
        self.system_user = su

        self.tenant = Tenant.objects.create(name="ReassignAcme", subdomain="reassign-acme", is_active=True)
        self.other_tenant = Tenant.objects.create(name="ReassignBeta", subdomain="reassign-beta", is_active=True)
        self.wallet = get_or_create_bank_wallet(tenant=self.tenant)

        self.n8n_prefix = settings.N8N_INTEGRATION_URL_PREFIX.rstrip("/")
        self.url = f"{self.n8n_prefix}/bank/expenses/reassign-unmatched/"

    def _headers(self):
        return {"HTTP_HOST": "reassign-acme.example.com", "HTTP_X_N8N_INTEGRATION_TOKEN": "integ-test-secret"}

    def _post(self, other_tenant="reassign-beta"):
        return self.client.post(self.url, {"other_tenant": other_tenant}, format="json", **self._headers())

    def _make_expense(self, *, doc_no, amount="500.00", vendor=None, tenant=None, wallet=None):
        return BankExpense.objects.create(
            tenant=tenant or self.tenant,
            created_by=self.system_user,
            row_no=1,
            doc_date=date(2026, 4, 1),
            process_date=date(2026, 4, 1),
            expense_year=2026,
            expense_month=4,
            expense_day=1,
            doc_no=doc_no,
            debit_turnover=amount,
            payment_purpose="Тест реассайна",
            vendor=vendor,
            wallet=wallet or self.wallet,
        )

    def _make_request(self, *, tenant, doc_no, amount="500.00", status=Request.STATUS_PAYED):
        return Request.objects.create(
            tenant=tenant,
            created_by=self.system_user,
            title="Заявка на реассайн",
            amount=amount,
            currency="UZS",
            payment_type=Request.PAYMENT_TYPE_TRANSFER,
            urgency=Request.URGENCY_NORMAL,
            billing_date=date(2026, 4, 1),
            status=status,
            expense_id=doc_no,
            expense_year=2026,
        )

    def test_moves_expense_and_links_request_on_single_match(self):
        vendor = Vendor.objects.create(
            tenant=self.tenant,
            kind=Vendor.KIND_TRANSFER,
            name="Acme Vendor",
            account_number="99988877",
            created_by=self.system_user,
        )
        expense = self._make_expense(doc_no="RA-1", vendor=vendor)
        matched_request = self._make_request(tenant=self.other_tenant, doc_no="RA-1")

        res = self._post()
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data["count"], 1)

        expense.refresh_from_db()
        self.assertEqual(expense.tenant_id, self.other_tenant.id)
        self.assertEqual(expense.wallet_id, self.wallet.id)
        self.assertIsNotNone(expense.vendor_id)
        self.assertEqual(expense.vendor.tenant_id, self.other_tenant.id)
        self.assertEqual(expense.vendor.account_number, "99988877")

        matched_request.refresh_from_db()
        self.assertEqual(matched_request.expense_ref_id, expense.pk)
        self.assertEqual(matched_request.expense_ref_target, Request.EXPENSE_REF_TARGET_BANK)

    def test_already_matched_in_own_tenant_is_left_alone(self):
        expense = self._make_expense(doc_no="RA-2")
        own_request = self._make_request(tenant=self.tenant, doc_no="RA-2")
        Request.objects.filter(pk=own_request.pk).update(
            expense_ref_id=expense.pk, expense_ref_target=Request.EXPENSE_REF_TARGET_BANK,
        )
        # Also plant a matching request in the other tenant — must NOT be touched,
        # since the expense already "belongs" to its own tenant.
        other_request = self._make_request(tenant=self.other_tenant, doc_no="RA-2")

        res = self._post()
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data["count"], 0)

        expense.refresh_from_db()
        self.assertEqual(expense.tenant_id, self.tenant.id)
        other_request.refresh_from_db()
        self.assertIsNone(other_request.expense_ref_id)

    def test_no_match_anywhere_leaves_expense_untouched(self):
        expense = self._make_expense(doc_no="RA-3")

        res = self._post()
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data["count"], 0)
        expense.refresh_from_db()
        self.assertEqual(expense.tenant_id, self.tenant.id)

    def test_ambiguous_match_is_skipped(self):
        expense = self._make_expense(doc_no="RA-4")
        self._make_request(tenant=self.other_tenant, doc_no="RA-4")
        self._make_request(tenant=self.other_tenant, doc_no="RA-4")  # second — ambiguous

        res = self._post()
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data["count"], 0)
        expense.refresh_from_db()
        self.assertEqual(expense.tenant_id, self.tenant.id)

    def test_no_vendor_or_no_account_number_leaves_vendor_null(self):
        expense = self._make_expense(doc_no="RA-5", vendor=None)
        self._make_request(tenant=self.other_tenant, doc_no="RA-5")

        res = self._post()
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data["count"], 1)
        expense.refresh_from_db()
        self.assertEqual(expense.tenant_id, self.other_tenant.id)
        self.assertIsNone(expense.vendor_id)

    def test_reassignment_keeps_source_wallet(self):
        self._make_request(tenant=self.other_tenant, doc_no="RA-6A", amount="100.00")
        self._make_request(tenant=self.other_tenant, doc_no="RA-6B", amount="200.00")
        expense_1 = self._make_expense(doc_no="RA-6A", amount="100.00")
        expense_2 = self._make_expense(doc_no="RA-6B", amount="200.00")

        res = self._post()
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data["count"], 2)

        expense_1.refresh_from_db()
        expense_2.refresh_from_db()
        self.assertEqual(expense_1.tenant_id, self.other_tenant.id)
        self.assertEqual(expense_2.tenant_id, self.other_tenant.id)
        self.assertEqual(expense_1.wallet_id, self.wallet.id)
        self.assertEqual(expense_2.wallet_id, self.wallet.id)
        self.assertFalse(
            Wallet.objects.filter(tenant=self.other_tenant, wallet_type=Wallet.Type.BANK).exists()
        )

    def test_unlinked_local_request_blocks_move(self):
        # Expense not relinked yet, but a local request claims the same
        # doc_no/year/amount — both tenants claiming it is ambiguous, so it stays.
        expense = self._make_expense(doc_no="RA-7")
        self._make_request(tenant=self.tenant, doc_no="RA-7")
        self._make_request(tenant=self.other_tenant, doc_no="RA-7")

        res = self._post()
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data["count"], 0)
        expense.refresh_from_db()
        self.assertEqual(expense.tenant_id, self.tenant.id)

    def test_other_tenant_request_already_linked_is_not_rematched(self):
        expense = self._make_expense(doc_no="RA-8")
        satisfied = self._make_request(tenant=self.other_tenant, doc_no="RA-8")
        Request.objects.filter(pk=satisfied.pk).update(
            expense_ref_id=999_999, expense_ref_target=Request.EXPENSE_REF_TARGET_BANK,
        )

        res = self._post()
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data["count"], 0)
        expense.refresh_from_db()
        self.assertEqual(expense.tenant_id, self.tenant.id)
        satisfied.refresh_from_db()
        self.assertEqual(satisfied.expense_ref_id, 999_999)

    def test_other_tenant_validation(self):
        res = self.client.post(self.url, {}, format="json", **self._headers())
        self.assertEqual(res.status_code, 400, res.content)

        res = self._post(other_tenant="does-not-exist")
        self.assertEqual(res.status_code, 400, res.content)

        res = self._post(other_tenant="reassign-acme")
        self.assertEqual(res.status_code, 400, res.content)


@override_settings(
    BASE_DOMAIN="example.com",
    N8N_INTEGRATION_TOKEN="integ-test-secret",
    ALLOWED_HOSTS=["acme.example.com", "testserver"],
)
class NotifyRequestPayedTests(APITestCase):
    def setUp(self):
        su, _ = User.objects.update_or_create(pk=1, defaults={"username": "n8n_system"})
        if not su.has_usable_password():
            su.set_unusable_password()
            su.save(update_fields=["password"])
        self.tenant = Tenant.objects.create(name="Acme", subdomain="acme", is_active=True)
        self.admin = User.objects.create_user(username="notify_admin", password="pass12345")

    def _make_payed_request(self):
        return Request.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            billing_date=date(2026, 1, 1),
            amount="500.00",
            currency="UZS",
            payment_type=Request.PAYMENT_TYPE_CASH,
            payment_purpose="Test purpose",
            status=Request.STATUS_PAYED,
        )

    @patch("apps.modules.n8n_integration.event_handlers.threading.Thread")
    @patch("apps.modules.n8n_integration.views._n8n_session.post")
    def test_sends_correct_url_and_payload(self, mock_post, mock_thread):
        mock_post.return_value = Mock(status_code=200)
        # Run _send synchronously by calling the target directly
        mock_thread.side_effect = lambda target, daemon: Mock(start=target)

        from apps.modules.n8n_integration.event_handlers import notify_request_payed
        req = self._make_payed_request()
        with self.captureOnCommitCallbacks(execute=True):
            notify_request_payed(request_obj=req)

        mock_post.assert_called_once()
        call_url = mock_post.call_args.args[0]
        self.assertIn("/n8n/events/new-payed-request", call_url)
        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["id"], req.id)
        self.assertEqual(payload["status"], "PAYED")
        self.assertEqual(payload["tenant"], "acme")
        self.assertEqual(payload["amount"], "500.00")

    @patch("apps.modules.n8n_integration.event_handlers.threading.Thread")
    @patch("apps.modules.n8n_integration.views._n8n_session.post")
    def test_sends_only_after_transaction_commit(self, mock_post, mock_thread):
        """Regression: n8n must not see the event before PAYED is committed."""
        mock_post.return_value = Mock(status_code=200)
        mock_thread.side_effect = lambda target, daemon: Mock(start=target)

        from apps.modules.n8n_integration.event_handlers import notify_request_payed
        req = self._make_payed_request()
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            notify_request_payed(request_obj=req)
            mock_post.assert_not_called()

        self.assertEqual(len(callbacks), 1)
        mock_post.assert_not_called()
        callbacks[0]()
        mock_post.assert_called_once()

    @override_settings(BASE_DOMAIN="")
    @patch("apps.modules.n8n_integration.views._n8n_session.post")
    def test_skips_when_no_base_domain(self, mock_post):
        from apps.modules.n8n_integration.event_handlers import notify_request_payed
        req = self._make_payed_request()
        notify_request_payed(request_obj=req)
        mock_post.assert_not_called()

    # Override is required: class-level sets N8N_INTEGRATION_TOKEN="integ-test-secret",
    # which is the settings fallback in get_n8n_integration_settings(). Without this
    # override the fallback would supply a non-empty token and the guard would not fire.
    @override_settings(N8N_INTEGRATION_TOKEN="")
    @patch("apps.modules.n8n_integration.views._n8n_session.post")
    def test_skips_when_no_token(self, mock_post):
        from apps.modules.n8n_integration.event_handlers import notify_request_payed
        req = self._make_payed_request()
        notify_request_payed(request_obj=req)
        mock_post.assert_not_called()


@override_settings(
    BASE_DOMAIN="example.com",
    N8N_INTEGRATION_TOKEN="integ-test-secret",
    ALLOWED_HOSTS=["acme.example.com", "testserver"],
)
class N8nUnmatchedExpensesTests(APITestCase):
    def setUp(self):
        su, _ = User.objects.update_or_create(pk=1, defaults={"username": "n8n_system"})
        if not su.has_usable_password():
            su.set_unusable_password()
            su.save(update_fields=["password"])

        self.tenant = Tenant.objects.create(name="Acme", subdomain="acme", is_active=True)
        self.admin = User.objects.create_user(username="unmatched_admin", password="pass12345")
        self.approver = User.objects.create_user(username="unmatched_approver", password="pass12345")
        TenantMembership.objects.create(tenant=self.tenant, user=self.admin, is_active=True)
        TenantMembership.objects.create(tenant=self.tenant, user=self.approver, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.admin, role=TenantUserRole.ROLE_ADMIN)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.approver, role=TenantUserRole.ROLE_APPROVER)

        for module_key in ("cash", "bank", "requests", "vendors"):
            TenantModuleConfig.objects.create(tenant=self.tenant, module_key=module_key, is_enabled=True)

        appr_cfg = RequestApprovalConfig.objects.create(tenant=self.tenant, updated_by=self.admin)
        self.cash_pt_cfg = RequestApprovalPaymentTypeConfig.objects.create(
            config=appr_cfg,
            payment_type=Request.PAYMENT_TYPE_CASH,
            is_enabled=True,
        )
        cash_step = RequestApprovalStepConfig.objects.create(
            payment_type_config=self.cash_pt_cfg,
            step=1,
            step_type=Approval.STEP_TYPE_SERIAL,
            is_enabled=True,
        )
        RequestApprovalStepApproverConfig.objects.create(step_config=cash_step, approver_user=self.approver)

        self.transfer_pt_cfg = RequestApprovalPaymentTypeConfig.objects.create(
            config=appr_cfg,
            payment_type=Request.PAYMENT_TYPE_TRANSFER,
            is_enabled=True,
        )
        for step_no in (1, 2):
            step_cfg = RequestApprovalStepConfig.objects.create(
                payment_type_config=self.transfer_pt_cfg,
                step=step_no,
                step_type=Approval.STEP_TYPE_SERIAL,
                is_enabled=True,
            )
            RequestApprovalStepApproverConfig.objects.create(
                step_config=step_cfg,
                approver_user=self.approver,
            )

        self.cash_wallet = get_or_create_cash_wallet(tenant=self.tenant, currency="UZS")
        self.bank_wallet = get_or_create_bank_wallet(tenant=self.tenant)
        self.vendor = Vendor.objects.create(
            tenant=self.tenant,
            kind=Vendor.KIND_TRANSFER,
            name="Transfer Vendor",
            inn="123456789",
            account_number="20208000999999999999",
            created_by=self.admin,
        )
        self.n8n_prefix = settings.N8N_INTEGRATION_URL_PREFIX.rstrip("/")
        self.url = f"{self.n8n_prefix}/unmatched-expenses/"

    def _headers(self, *, integration=True):
        h = {"HTTP_HOST": "acme.example.com"}
        if integration:
            h["HTTP_X_N8N_INTEGRATION_TOKEN"] = "integ-test-secret"
        return h

    def test_unmatched_expenses_requires_integration_token(self):
        res = self.client.get(self.url, **self._headers(integration=False))
        self.assertEqual(res.status_code, 401)

    def test_cash_missing_paid_request_respects_optional_rules(self):
        dt = datetime(2026, 5, 20, 12, 0, 0)
        required_missing = CashExpense.objects.create(
            tenant=self.tenant,
            external_id="n8n-cash-req-miss",
            confirmed=True,
            title="Required missing",
            amount="10.00",
            currency="UZS",
            wallet=self.cash_wallet,
            expense_at=dt,
            expense_year=2026,
            expense_month=5,
            expense_day=20,
            payload={},
            created_by=self.admin,
        )
        CashExpense.objects.create(
            tenant=self.tenant,
            external_id="n8n-cash-opt",
            confirmed=True,
            title="Optional by rule",
            amount="30.00",
            currency="UZS",
            wallet=self.cash_wallet,
            expense_at=dt,
            expense_year=2026,
            expense_month=5,
            expense_day=20,
            payload={},
            created_by=self.admin,
        )
        self.cash_pt_cfg.request_not_required_rules = [
            {"field": "title", "operator": "eq", "value": "Optional by rule"},
        ]
        self.cash_pt_cfg.save(update_fields=["request_not_required_rules"])

        res = self.client.get(self.url, **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        missing_ids = {row["id"] for row in data["cash"]["missing_paid_request"]}
        self.assertIn(required_missing.id, missing_ids)
        self.assertEqual(data["cash"]["counts"]["missing_paid_request"], 1)
        self.assertIn("rules", data["cash"])
        self.assertIn("request_not_required_rules", data["cash"]["rules"])

    def test_bank_expense_with_linked_request_in_progress(self):
        d = date(2026, 5, 21)
        bank_expense = BankExpense.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            wallet=self.bank_wallet,
            row_no=1,
            doc_date=d,
            process_date=d,
            expense_year=2026,
            expense_month=5,
            expense_day=21,
            doc_no="N8N-LINKED",
            debit_turnover="100.00",
            payment_purpose="Linked purpose",
            vendor=self.vendor,
        )
        req = Request.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            requester=self.admin,
            title="Linked",
            amount="100.00",
            currency="UZS",
            payment_type=Request.PAYMENT_TYPE_TRANSFER,
            urgency=Request.URGENCY_NORMAL,
            billing_date=d,
            status=Request.STATUS_PROGRESS_1,
            expense_ref_id=bank_expense.id,
            expense_ref_target=Request.EXPENSE_REF_TARGET_BANK,
            expense_id=bank_expense.doc_no,
            expense_year=bank_expense.expense_year,
        )
        Approval.objects.create(
            request=req,
            approver_user=self.approver,
            step=1,
            step_type=Approval.STEP_TYPE_SERIAL,
            decision=Approval.DECISION_PENDING,
        )

        res = self.client.get(self.url, **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        linked_ids = {row["id"] for row in data["bank"]["linked_request_in_progress"]}
        self.assertIn(bank_expense.id, linked_ids)
        row = next(r for r in data["bank"]["linked_request_in_progress"] if r["id"] == bank_expense.id)
        self.assertEqual(row["matched_request_id"], req.id)
        self.assertEqual(row["matched_request_status"], Request.STATUS_PROGRESS_1)
        self.assertEqual(row["pending_approval_step"], 1)

    def test_transfer_request_without_expense_in_pending_approval(self):
        d = date(2026, 5, 22)
        req = Request.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            requester=self.admin,
            title="No expense yet",
            amount="5000.00",
            currency="UZS",
            payment_type=Request.PAYMENT_TYPE_TRANSFER,
            urgency=Request.URGENCY_NORMAL,
            billing_date=d,
            status=Request.STATUS_PROGRESS_2,
            payment_purpose="Аванс",
        )
        Approval.objects.create(
            request=req,
            approver_user=self.approver,
            step=1,
            step_type=Approval.STEP_TYPE_SERIAL,
            decision=Approval.DECISION_APPROVED,
        )
        Approval.objects.create(
            request=req,
            approver_user=self.approver,
            step=2,
            step_type=Approval.STEP_TYPE_SERIAL,
            decision=Approval.DECISION_PENDING,
        )

        res = self.client.get(self.url, **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        pt_block = data["requests_pending_approval"][Request.PAYMENT_TYPE_TRANSFER]
        without = pt_block["without_expense_link"]
        self.assertEqual(len(without), 1)
        self.assertEqual(without[0]["id"], req.id)
        self.assertFalse(without[0]["expense_linked"])
        self.assertIsNone(without[0]["expense_ref_id"])
        self.assertEqual(without[0]["pending_approval_step"], 2)
        self.assertEqual(without[0]["pending_approver_user_ids"], [self.approver.id])
        bank_missing_ids = {row["id"] for row in data["bank"]["missing_paid_request"]}
        bank_linked_ids = {row["id"] for row in data["bank"]["linked_request_in_progress"]}
        self.assertNotIn(req.id, bank_missing_ids)
        self.assertNotIn(req.id, bank_linked_ids)


@override_settings(
    BASE_DOMAIN="example.com",
    N8N_INTEGRATION_TOKEN="integ-test-secret",
    ALLOWED_HOSTS=["*"],
)
class PayrollLineUpsertLinkedRequestHookTests(APITestCase):
    def setUp(self):
        User.objects.update_or_create(pk=1, defaults={"username": "n8n_system"})
        self.tenant = Tenant.objects.create(name="PayrollHook", subdomain="payroll-hook", is_active=True)
        self.approver = User.objects.create_user(username="payroll-hook-approver", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=self.approver, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.approver, role=TenantUserRole.ROLE_DIRECTOR)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="payroll", is_enabled=True)

        approval_cfg = RequestApprovalConfig.objects.create(tenant=self.tenant)
        pt_cfg = RequestApprovalPaymentTypeConfig.objects.create(
            config=approval_cfg, payment_type=Request.PAYMENT_TYPE_PAYROLL, is_enabled=True,
        )
        step_cfg = RequestApprovalStepConfig.objects.create(payment_type_config=pt_cfg, step=1, is_enabled=True)
        RequestApprovalStepApproverConfig.objects.create(step_config=step_cfg, approver_user=self.approver)

        prefix = settings.N8N_INTEGRATION_URL_PREFIX.rstrip("/")
        self.single_url = f"{prefix}/payroll/lines/"
        self.batch_url = f"{prefix}/payroll/lines/batch/"

    def _headers(self):
        return {"HTTP_HOST": "payroll-hook.example.com", "HTTP_X_N8N_INTEGRATION_TOKEN": "integ-test-secret"}

    def test_single_upsert_does_not_create_request_when_flag_disabled(self):
        payload = {
            "doc_id": "PAY-HOOK-1", "line_no": 1, "employee": "Alice", "item": "Salary",
            "sum": "500.00", "days_plan": 20, "days_fact": 20,
            "period_start": "2026-08-01", "period_end": "2026-08-31", "approval": True,
        }
        res = self.client.post(self.single_url, payload, format="json", **self._headers())
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(Request.objects.filter(tenant=self.tenant).count(), 0)

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.send")
    def test_batch_upsert_creates_one_request_per_document_when_flag_enabled(self, tg_mock):
        tg_mock.return_value = None
        self.tenant.create_payment_request_on_payroll_accrual = True
        self.tenant.save(update_fields=["create_payment_request_on_payroll_accrual"])

        payload = [
            {
                "doc_id": "PAY-HOOK-2", "line_no": 1, "employee": "Alice", "item": "Salary",
                "sum": "600.00", "days_plan": 20, "days_fact": 20,
                "period_start": "2026-08-01", "period_end": "2026-08-31", "approval": True,
            },
            {
                "doc_id": "PAY-HOOK-2", "line_no": 2, "employee": "Bob", "item": "Bonus",
                "sum": "400.00", "days_plan": 20, "days_fact": 18,
                "period_start": "2026-08-01", "period_end": "2026-08-31", "approval": True,
            },
        ]
        res = self.client.post(self.batch_url, payload, format="json", **self._headers())
        self.assertEqual(res.status_code, 200, res.content)

        doc = PayrollDocument.objects.get(tenant=self.tenant, doc_id="PAY-HOOK-2")
        requests_qs = Request.objects.filter(
            tenant=self.tenant, expense_ref_id=doc.pk, expense_ref_target=Request.EXPENSE_REF_TARGET_PAYROLL,
        )
        self.assertEqual(requests_qs.count(), 1, "must be exactly one Request for the whole document, not per line")
        self.assertEqual(requests_qs.first().amount, Decimal("1000.00"))

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.send")
    def test_second_batch_for_same_doc_id_does_not_duplicate_request(self, tg_mock):
        tg_mock.return_value = None
        self.tenant.create_payment_request_on_payroll_accrual = True
        self.tenant.save(update_fields=["create_payment_request_on_payroll_accrual"])

        line_payload = {
            "doc_id": "PAY-HOOK-3", "line_no": 1, "employee": "Carol", "item": "Salary",
            "sum": "200.00", "days_plan": 20, "days_fact": 20,
            "period_start": "2026-08-01", "period_end": "2026-08-31", "approval": True,
        }
        self.client.post(self.batch_url, [line_payload], format="json", **self._headers())
        self.client.post(self.batch_url, [line_payload], format="json", **self._headers())

        doc = PayrollDocument.objects.get(tenant=self.tenant, doc_id="PAY-HOOK-3")
        self.assertEqual(
            Request.objects.filter(
                tenant=self.tenant, expense_ref_id=doc.pk, expense_ref_target=Request.EXPENSE_REF_TARGET_PAYROLL,
            ).count(),
            1,
        )


@override_settings(
    BASE_DOMAIN="example.com",
    N8N_INTEGRATION_TOKEN="integ-test-secret",
    ALLOWED_HOSTS=["lemonaqua.example.com", "testserver"],
)
class NotifyCashWithdrawalReceivedTests(APITestCase):
    def setUp(self):
        from apps.modules.cash_withdrawals.fixtures import CashWithdrawalFixtures

        self.fx = CashWithdrawalFixtures()
        self.fx.make_fixtures()

    def _confirmed_receipt(self):
        from django.utils import timezone

        from apps.modules.cash_withdrawals.models import CashWithdrawalReceipt
        from apps.modules.cashier.models import CashRevenue

        receipt = self.fx.make_receipt()
        revenue = CashRevenue.objects.create(
            tenant=self.fx.tenant,
            wallet=self.fx.wallet,
            total_sum=receipt.amount,
            currency="UZS",
            revenue_at=timezone.now(),
            external_id=f"cash-{receipt.request_id}",
            created_by=self.fx.cashier,
        )
        receipt.status = CashWithdrawalReceipt.Status.CONFIRMED
        receipt.confirmed_by = self.fx.cashier
        receipt.confirmed_at = timezone.now()
        receipt.cash_revenue = revenue
        receipt.save()
        return receipt

    @patch("apps.modules.n8n_integration.event_handlers.threading.Thread")
    @patch("apps.modules.n8n_integration.views._n8n_session.post")
    def test_posts_new_cash_revenue_event(self, mock_post, mock_thread):
        mock_post.return_value = Mock(status_code=200)
        mock_thread.side_effect = lambda target, daemon: Mock(start=target)
        from apps.modules.n8n_integration.event_handlers import notify_cash_withdrawal_received

        receipt = self._confirmed_receipt()
        notify_cash_withdrawal_received(receipt=receipt)

        mock_post.assert_called_once()
        self.assertIn("/n8n/events/new-cash-revenue", mock_post.call_args.args[0])
        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["event"], "cash_withdrawal_received")
        self.assertEqual(payload["external_id"], f"cash-{receipt.request_id}")
        self.assertEqual(payload["amount"], "100000000.00")
        self.assertEqual(payload["wallet_id"], self.fx.wallet.id)
        self.assertEqual(payload["wallet_name"], "Основная касса (касса)")
        self.assertTrue(payload["revenue_at"].endswith("+05:00"))
        self.assertIn("wallet_balance", payload)
        self.assertEqual(payload["confirmed_by"], "Иван Петров")
        self.assertEqual(payload["request"]["id"], receipt.request_id)
        self.assertEqual(payload["tenant"], "lemonaqua")

    def test_handler_is_registered_for_receipt_confirmed(self):
        from apps.modules.cash_withdrawals import events
        from apps.modules.n8n_integration.event_handlers import notify_cash_withdrawal_received

        self.assertIn(notify_cash_withdrawal_received, events.RECEIPT_CONFIRMED_HANDLERS)

    @override_settings(N8N_INTEGRATION_TOKEN="")
    @patch("apps.modules.n8n_integration.views._n8n_session.post")
    def test_skips_without_token(self, mock_post):
        from apps.modules.n8n_integration.event_handlers import notify_cash_withdrawal_received

        notify_cash_withdrawal_received(receipt=self._confirmed_receipt())
        mock_post.assert_not_called()



@override_settings(
    BASE_DOMAIN="example.com",
    N8N_INTEGRATION_TOKEN="integ-test-secret",
    ALLOWED_HOSTS=["neuron.example.com", "testserver"],
)
class NotifyInvestReturnConfirmedTests(APITestCase):
    LOGGER = "apps.modules.n8n_integration.event_handlers"

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Neuron", subdomain="neuron", is_active=True)
        self.admin = User.objects.create_user(username="invret_notify_admin", password="pass12345")
        self.invest_return = InvestReturn.objects.create(
            tenant=self.tenant,
            date=date(2026, 11, 10),
            billing_date=date(2026, 11, 1),
            sum=Decimal("600000000.00"),
            currency="UZS",
            type=InvestReturn.ReturnType.DIVIDEND,
            recipient=InvestReturn.Recipient.INVESTOR,
            comment="Дивиденды за октябрь",
            confirmed=True,
            created_by=self.admin,
        )

    def _notify(self):
        from apps.modules.n8n_integration.event_handlers import notify_invest_return_confirmed

        notify_invest_return_confirmed(invest_return=self.invest_return)

    @patch("apps.modules.n8n_integration.event_handlers.threading.Thread")
    @patch("apps.modules.n8n_integration.views._n8n_session.post")
    def test_posts_invest_return_confirmed_event(self, mock_post, mock_thread):
        mock_post.return_value = Mock(status_code=200)
        mock_thread.side_effect = lambda target, daemon: Mock(start=target)

        self._notify()

        mock_post.assert_called_once()
        self.assertIn("/n8n/events/new-invest-return-confirmed", mock_post.call_args.args[0])
        headers = mock_post.call_args.kwargs["headers"]
        self.assertEqual(headers["X-Tenant"], "neuron")
        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["event"], "invest_return_confirmed")
        self.assertEqual(payload["id"], self.invest_return.id)
        self.assertEqual(payload["tenant"], "neuron")
        self.assertEqual(payload["sum"], "600000000.00")
        self.assertEqual(payload["currency"], "UZS")
        self.assertEqual(payload["type"], "дивиденды")
        self.assertEqual(payload["type_label"], "Дивиденды")
        self.assertEqual(payload["recipient"], "инвестор")
        self.assertEqual(payload["recipient_label"], "Инвестор")
        self.assertIsNone(payload["company_id"])
        self.assertEqual(payload["company"], "")
        self.assertEqual(payload["date"], "2026-11-10")
        self.assertEqual(payload["billing_date"], "2026-11-01")
        self.assertEqual(payload["comment"], "Дивиденды за октябрь")

    @patch("apps.modules.n8n_integration.event_handlers.threading.Thread")
    @patch("apps.modules.n8n_integration.views._n8n_session.post")
    def test_legacy_company_link_is_not_exposed_in_event(self, mock_post, mock_thread):
        # Legacy fixture: a stale company link (table kept until stage 2) must not leak
        # into the event; the keys stay for n8n compatibility with null/"" values.
        from apps.modules.investments.models import InvestCompany

        mock_post.return_value = Mock(status_code=200)
        mock_thread.side_effect = lambda target, daemon: Mock(start=target)
        company = InvestCompany.objects.create(tenant=self.tenant, name="NeuronMed", created_by=self.admin)
        InvestReturn.objects.filter(pk=self.invest_return.pk).update(company=company)
        self.invest_return.refresh_from_db()

        self._notify()

        payload = mock_post.call_args.kwargs["json"]
        self.assertIsNone(payload["company_id"])
        self.assertEqual(payload["company"], "")

    @patch("apps.modules.n8n_integration.event_handlers.threading.Thread")
    @patch("apps.modules.n8n_integration.views._n8n_session.post")
    def test_missing_webhook_is_logged_as_info_not_error(self, mock_post, mock_thread):
        # У тенанта нет такого вебхука в n8n — это штатная ситуация, а не ошибка.
        mock_post.return_value = Mock(status_code=404, text="webhook not registered")
        mock_thread.side_effect = lambda target, daemon: Mock(start=target)

        with self.assertLogs(self.LOGGER, level="INFO") as logs:
            self._notify()

        self.assertTrue(logs.records)
        self.assertTrue(all(r.levelname == "INFO" for r in logs.records), logs.output)

    @patch("apps.modules.n8n_integration.event_handlers.threading.Thread")
    @patch("apps.modules.n8n_integration.views._n8n_session.post")
    def test_server_error_is_logged_as_warning(self, mock_post, mock_thread):
        mock_post.return_value = Mock(status_code=500, text="boom")
        mock_thread.side_effect = lambda target, daemon: Mock(start=target)

        with self.assertLogs(self.LOGGER, level="WARNING") as logs:
            self._notify()

        self.assertEqual(len(logs.records), 1)

    @patch("apps.modules.n8n_integration.event_handlers.threading.Thread")
    @patch("apps.modules.n8n_integration.views._n8n_session.post")
    def test_network_error_is_logged_as_warning(self, mock_post, mock_thread):
        mock_post.side_effect = ConnectionError("n8n unreachable")
        mock_thread.side_effect = lambda target, daemon: Mock(start=target)

        with self.assertLogs(self.LOGGER, level="WARNING") as logs:
            self._notify()

        self.assertEqual(len(logs.records), 1)

    @patch("apps.modules.n8n_integration.event_handlers.threading.Thread")
    def test_short_command_waits_for_the_sender(self, mock_thread):
        # Выплату может подтвердить cron-команда: daemon-поток погиб бы вместе с её процессом.
        self._notify()

        self.assertIs(mock_thread.call_args.kwargs["daemon"], False)
        mock_thread.return_value.start.assert_called_once()

    @override_settings(N8N_INTEGRATION_TOKEN="")
    @patch("apps.modules.n8n_integration.views._n8n_session.post")
    def test_skips_without_token(self, mock_post):
        self._notify()
        mock_post.assert_not_called()

    def test_handler_is_registered_for_invest_return_confirmed(self):
        from apps.modules.investments import events
        from apps.modules.n8n_integration.event_handlers import notify_invest_return_confirmed

        self.assertIn(notify_invest_return_confirmed, events.INVEST_RETURN_CONFIRMED_HANDLERS)
