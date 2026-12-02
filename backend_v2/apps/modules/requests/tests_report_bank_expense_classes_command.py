"""Read-only command `report_bank_expense_classes`."""

from datetime import date
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from apps.modules.bank_expenses.models import BankExpense
from apps.modules.requests.models import Request, RequestApprovalConfig, RequestApprovalPaymentTypeConfig
from apps.modules.vendors.models import Vendor
from apps.modules.wallets.resolution import get_or_create_bank_wallet_for_account
from apps.tenants.models import Tenant

User = get_user_model()

OWN_COMPANY = "ООО LEMON-SPORT-GROUP"


class ReportBankExpenseClassesCommandTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="clf_report", password="x")
        self.tenant = Tenant.objects.create(name="Lemonfit ONE", subdomain="clf-report", is_active=True)
        self.wallet = get_or_create_bank_wallet_for_account(
            tenant=self.tenant, account_no="20208000900000000001", mfo="00000", account_type="controlled"
        )
        appr_cfg = RequestApprovalConfig.objects.create(tenant=self.tenant)
        RequestApprovalPaymentTypeConfig.objects.create(
            config=appr_cfg, payment_type=Request.PAYMENT_TYPE_TRANSFER, is_enabled=True,
            request_not_required_rules=[
                {"field": "vendor", "operator": "eq", "value": OWN_COMPANY},
                {"field": "payment_purpose", "operator": "contains_all_words", "value": "снятие, наличных"},
            ],
        )
        self._seq = 0
        fee_vendor = self._vendor("АКБ Капиталбанк", "16401000505425326000")
        self.fee = self._expense(fee_vendor, "5000.00")
        self.fee_double = self._expense(fee_vendor, "3000.00")
        Request.objects.create(
            tenant=self.tenant, created_by=self.user, requester=self.user, title="Комиссия",
            amount=Decimal("3500.00"), currency="UZS", payment_type=Request.PAYMENT_TYPE_TRANSFER,
            urgency=Request.URGENCY_NORMAL, billing_date=date(2026, 9, 15), status=Request.STATUS_PAYED,
            expense_id=self.fee_double.doc_no, expense_year=2026,
        )
        self.own_vendor = self._vendor(OWN_COMPANY, "20208000000000000777", inn="308765632")
        self.foreign_vendor = self._vendor("ООО Чужая", "20208000000000000888", inn="309999999")
        self._expense(self.own_vendor, "100000.00")
        self.cut_by_rule = self._expense(
            self._vendor("Кассовый счёт", "23230000000000000001"), "70000.00", purpose="Снятие наличных"
        )

    def _vendor(self, name, account_number, inn=None):
        return Vendor.objects.create(
            tenant=self.tenant, kind=Vendor.KIND_TRANSFER, name=name, inn=inn,
            account_number=account_number, created_by=self.user,
        )

    def _expense(self, vendor, amount, purpose="оплата"):
        self._seq += 1
        d = date(2026, 9, 15)
        return BankExpense.objects.create(
            tenant=self.tenant, created_by=self.user, wallet=self.wallet, row_no=self._seq,
            doc_date=d, process_date=d, expense_year=2026, expense_month=9, expense_day=15,
            doc_no=f"R{self._seq}", debit_turnover=Decimal(amount), payment_purpose=purpose, vendor=vendor,
        )

    def _counts(self):
        return (
            Request.all_objects.count(),
            BankExpense.objects.count(),
            Vendor.objects.count(),
            RequestApprovalPaymentTypeConfig.objects.get(config__tenant=self.tenant).request_not_required_rules,
        )

    def test_prints_all_blocks_and_writes_nothing(self):
        before = self._counts()
        out = StringIO()
        call_command("report_bank_expense_classes", "--tenant=clf-report", "--date-from=2026-01-01", stdout=out)
        text = out.getvalue()
        self.assertEqual(self._counts(), before)

        self.assertIn("1. Классы банковских расходов:", text)
        self.assertIn("bank_fee: 2 строк, 8000.00", text)
        self.assertIn("own_transfer: 1 строк, 100000.00", text)
        self.assertIn("request_required: 1 строк, 70000.00", text)

        self.assertIn("2. Вендоры со счётом 20208:", text)
        self.assertIn(f"vendor id={self.own_vendor.id} 'ООО LEMON-SPORT-GROUP' ИНН=308765632: own_transfer (имя совпало)", text)
        self.assertIn(f"vendor id={self.foreign_vendor.id} 'ООО Чужая' ИНН=309999999: request_required (чужая компания)", text)

        self.assertIn("3. Дельта P&L «Комиссии банка» с 2026-01-01: 2 строк, 8000.00", text)

        self.assertIn("4. Кандидаты на двойной учёт", text)
        self.assertIn(f"BankExpense id={self.fee_double.id} doc_no={self.fee_double.doc_no}", text)
        self.assertNotIn(f"BankExpense id={self.fee.id} doc_no=", text)

        self.assertIn("5. Обязательные строки без оплаченной заявки", text)
        self.assertIn(f"BankExpense id={self.cut_by_rule.id} ", text)
        self.assertIn("правило #1 (payment_purpose contains_all_words 'снятие, наличных')", text)
