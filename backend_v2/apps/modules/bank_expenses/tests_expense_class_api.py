"""`expense_class` in the bank expenses API (requests.bank_expense_classifier)."""

from datetime import date

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from apps.modules.bank_expenses.models import BankExpense
from apps.modules.requests.models import Request, RequestApprovalConfig, RequestApprovalPaymentTypeConfig
from apps.modules.vendors.models import Vendor
from apps.modules.wallets.resolution import get_or_create_bank_wallet
from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()

OWN_COMPANY = "ООО LEMON-SPORT-GROUP"


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class BankExpenseClassApiTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Lemonfit ONE", subdomain="classbank", is_active=True)
        self.admin = User.objects.create_user(username="class_bank_admin", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=self.admin, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.admin, role=TenantUserRole.ROLE_ADMIN)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="bank", is_enabled=True)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="requests", is_enabled=True)
        self.wallet = get_or_create_bank_wallet(tenant=self.tenant)
        appr_cfg = RequestApprovalConfig.objects.create(tenant=self.tenant, updated_by=self.admin)
        RequestApprovalPaymentTypeConfig.objects.create(
            config=appr_cfg,
            payment_type=Request.PAYMENT_TYPE_TRANSFER,
            is_enabled=True,
            request_not_required_rules=[{"field": "vendor", "operator": "eq", "value": OWN_COMPANY}],
        )
        self.fee = self._expense("FEE", self._vendor("Банк комиссия", "16413000111111111111"))
        self.transfer = self._expense("TRANSFER", self._vendor("Свой счёт", "29896000222222222222"))
        self.own_name_required = self._expense("SALARY", self._vendor(OWN_COMPANY, "23102000333333333333"))
        self.no_account = self._expense("NO-ACCOUNT", self._vendor("Без счёта", None))

    def _vendor(self, name, account_number):
        return Vendor.objects.create(
            tenant=self.tenant, kind=Vendor.KIND_TRANSFER, name=name, inn="123456789",
            account_number=account_number, created_by=self.admin,
        )

    def _expense(self, doc_no, vendor):
        d = date(2026, 4, 1)
        return BankExpense.objects.create(
            tenant=self.tenant, created_by=self.admin, wallet=self.wallet, row_no=0,
            doc_date=d, process_date=d, expense_year=2026, expense_month=4, expense_day=1,
            doc_no=doc_no, debit_turnover="10.00", payment_purpose=f"Оплата {doc_no}", vendor=vendor,
        )

    def _headers(self):
        token = str(RefreshToken.for_user(self.admin).access_token)
        return {"HTTP_HOST": "classbank.example.com", "HTTP_AUTHORIZATION": f"Bearer {token}"}

    def _rows(self, query=""):
        res = self.client.get(f"/api/bank/expenses/{query}", **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        payload = res.json()
        rows = payload if isinstance(payload, list) else payload.get("results", [])
        return {row["id"]: row for row in rows}

    def test_list_and_detail_expose_class_and_required_flag(self):
        expected = {
            self.fee.id: ("bank_fee", False),
            self.transfer.id: ("own_transfer", False),
            self.own_name_required.id: ("request_required", True),
            self.no_account.id: (None, True),
        }
        rows = self._rows()
        for expense_id, (expense_class, required) in expected.items():
            with self.subTest(expense_id=expense_id):
                self.assertEqual(rows[expense_id]["expense_class"], expense_class)
                self.assertEqual(rows[expense_id]["request_required"], required)
                res = self.client.get(f"/api/bank/expenses/{expense_id}/", **self._headers())
                self.assertEqual(res.status_code, 200, res.content)
                self.assertEqual(res.json()["expense_class"], expense_class)
                self.assertEqual(res.json()["request_required"], required)

    def test_missing_request_filter_excludes_fees_and_own_transfers(self):
        rows = self._rows("?missing_request=1")
        self.assertEqual(set(rows), {self.own_name_required.id, self.no_account.id})

    def test_create_ignores_client_expense_class(self):
        payload = {
            "row_no": 10,
            "doc_date": "2026-04-02",
            "process_date": "2026-04-02",
            "doc_no": "NEW-FEE",
            "debit_turnover": "15.00",
            "payment_purpose": "Комиссия",
            "vendor": self.fee.vendor_id,
            "expense_class": "own_transfer",
        }
        res = self.client.post("/api/bank/expenses/", payload, format="json", **self._headers())
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()["expense_class"], "bank_fee")
        self.assertFalse(res.json()["request_required"])
