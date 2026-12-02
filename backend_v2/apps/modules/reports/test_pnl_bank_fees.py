"""P&L line «Комиссии банка»: bank fees without a paid request (reports.bank_fee_scope)."""

from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings

from apps.modules.bank_expenses.models import BankExpense
from apps.modules.reports.ledger import build_ledger
from apps.modules.reports.models import TenantReportSettings
from apps.modules.reports.pnl_builder import build_pnl_payload_from_db
from apps.modules.reports.services import finalize_report_payload
from apps.modules.reports.tests import full_backend_pnl_config
from apps.modules.requests.models import Request, RequestApprovalConfig, RequestApprovalPaymentTypeConfig
from apps.modules.vendors.models import Vendor
from apps.modules.wallets.models import BankAccount
from apps.modules.wallets.resolution import get_or_create_bank_wallet_for_account
from apps.tenants.models import Tenant

User = get_user_model()

OPERATIONAL = "Операционное назначение"
OWN_COMPANY = "ООО LEMON-SPORT-GROUP"


@override_settings(BASE_DOMAIN="example.com", REPORTS_CACHE_TTL_SECONDS=60)
class PnlBankFeeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tenant = Tenant.objects.create(name="Fees", subdomain="pnl-fees")
        self.user = User.objects.create_user(username="pnl_fees_u", password="x")
        TenantReportSettings.objects.create(
            tenant=self.tenant, pnl_source="backend", pnl_config=full_backend_pnl_config(opening_balance="0"),
        )
        A = BankAccount.AccountType
        self.main = get_or_create_bank_wallet_for_account(
            tenant=self.tenant, account_no="20208000000000000001", mfo="01001", account_type=A.CONTROLLED
        )
        self.info = get_or_create_bank_wallet_for_account(
            tenant=self.tenant, account_no="20208000000000000002", mfo="01001", account_type=A.INFORMATIONAL
        )
        self.usd = get_or_create_bank_wallet_for_account(
            tenant=self.tenant, account_no="20208840000000000003", mfo="01001", currency="USD",
            account_type=A.CONTROLLED,
        )
        self._seq = 0
        self.fee_vendor = self._vendor("АКБ Капиталбанк", "16401000505425326000")

    def _vendor(self, name, account_number, inn=None):
        return Vendor.objects.create(
            tenant=self.tenant, kind=Vendor.KIND_TRANSFER, name=name, inn=inn,
            account_number=account_number, created_by=self.user,
        )

    def _expense(self, *, vendor=None, wallet=None, amount="5000.00", doc_date=date(2026, 3, 10)):
        self._seq += 1
        return BankExpense.objects.create(
            tenant=self.tenant, created_by=self.user, wallet=wallet or self.main, row_no=self._seq,
            doc_date=doc_date, process_date=doc_date, expense_year=doc_date.year,
            expense_month=doc_date.month, expense_day=doc_date.day, doc_no=f"FEE{self._seq}",
            debit_turnover=Decimal(amount), payment_purpose=f"Комиссия за обслуживание {self._seq}",
            vendor=vendor or self.fee_vendor,
        )

    def _request(self, *, amount, status=Request.STATUS_PAYED, ref=None, doc=None):
        return Request.objects.create(
            tenant=self.tenant, created_by=self.user, requester=self.user, title="Комиссия",
            amount=Decimal(amount), currency="UZS", payment_type=Request.PAYMENT_TYPE_TRANSFER,
            urgency=Request.URGENCY_NORMAL, billing_date=date(2026, 3, 10), status=status,
            payment_purpose=OPERATIONAL,
            expense_ref_id=ref.id if ref else None,
            expense_ref_target=Request.EXPENSE_REF_TARGET_BANK if ref else None,
            expense_id=doc.doc_no if doc else None,
            expense_year=doc.expense_year if doc else None,
        )

    def _payload(self):
        return build_pnl_payload_from_db(tenant=self.tenant, query_params={})

    def _lines(self, payload=None):
        payload = payload or self._payload()
        return [row for row in payload["operational_expenses"] if row["source"] == "bank_fee"]

    def _request_lines(self, payload):
        return [row for row in payload["operational_expenses"] if row["source"] == "request"]

    def test_fee_without_request_is_operational_expense(self):
        fee = self._expense(amount="5000.00")
        (line,) = self._lines()
        self.assertEqual(line["id"], f"bank_fee:{fee.pk}")
        self.assertEqual(line["date"], "2026-03-10")
        self.assertEqual(Decimal(line["amount"]), Decimal("5000.00"))
        self.assertEqual((line["category"], line["purpose"]), ("Комиссии банка", "Комиссии банка"))
        self.assertEqual(line["description"], fee.payment_purpose)
        self.assertEqual(line["vendor"], "АКБ Капиталбанк")
        self.assertNotIn("request_id", line)

    def test_fee_before_start_month_is_skipped(self):
        self._expense(doc_date=date(2026, 1, 31))  # start_month is 2026-02
        self.assertEqual(self._lines(), [])

    def test_paid_request_by_ref_with_same_amount_wins(self):
        fee = self._expense(amount="5000.00")
        req = self._request(amount="5000.00", ref=fee)
        payload = self._payload()
        self.assertEqual(self._lines(payload), [])
        self.assertEqual([row["id"] for row in self._request_lines(payload)], [str(req.id)])

    def test_paid_request_by_ref_with_other_amount_wins(self):
        fee = self._expense(amount="5000.00")
        req = self._request(amount="7000.00", ref=fee)
        payload = self._payload()
        self.assertEqual(self._lines(payload), [])
        self.assertEqual([row["id"] for row in self._request_lines(payload)], [str(req.id)])

    def test_paid_request_by_doc_no_with_other_amount_is_not_detected(self):
        # Known limitation: doc_no + year links need the exact amount; such pairs are listed by
        # `report_bank_expense_classes` (block 4) for a manual check.
        fee = self._expense(amount="5000.00")
        self._request(amount="7000.00", doc=fee)
        payload = self._payload()
        self.assertEqual(len(self._lines(payload)), 1)
        self.assertEqual(len(self._request_lines(payload)), 1)

    def test_paid_request_by_doc_no_with_same_amount_wins(self):
        fee = self._expense(amount="5000.00")
        self._request(amount="5000.00", doc=fee)
        self.assertEqual(self._lines(), [])

    def test_unpaid_request_keeps_fee(self):
        fee = self._expense(amount="5000.00")
        self._request(amount="5000.00", ref=fee, status=Request.STATUS_APPROVED)
        self.assertEqual(len(self._lines()), 1)

    def test_transfers_and_required_rows_without_request_are_not_expenses(self):
        appr_cfg = RequestApprovalConfig.objects.create(tenant=self.tenant)
        RequestApprovalPaymentTypeConfig.objects.create(
            config=appr_cfg, payment_type=Request.PAYMENT_TYPE_TRANSFER, is_enabled=True,
            request_not_required_rules=[{"field": "vendor", "operator": "eq", "value": OWN_COMPANY}],
        )
        self._expense(vendor=self._vendor("Свой транзит", "22613000000000000001"))
        self._expense(vendor=self._vendor(OWN_COMPANY, "20208000000000000777"))
        self._expense(vendor=self._vendor("ООО Поставщик", "23102000000000000001"))
        self.assertEqual(self._payload()["operational_expenses"], [])

    def test_informational_account_and_foreign_currency_are_skipped(self):
        self._expense(wallet=self.info)
        self._expense(wallet=self.usd)
        self.assertEqual(self._lines(), [])

    def test_fee_prefixes_match_account_with_separators(self):
        self._expense(vendor=self._vendor("Комиссия 452", "45249 000-0000 0000 0001"))
        self._expense(vendor=self._vendor("Комиссия 16413", "16413000000000000001"))
        self.assertEqual(len(self._lines()), 2)

    def test_fee_prefix_split_by_any_classifier_separator_is_found(self):
        # The SQL pre-filter must strip the same separators as counterparty_prefix.
        for account in ("164.01000000000000001", "\t16401000000000000002", "16 40100000000000003",
                        "4\n52490000000000000004"):
            self._expense(vendor=self._vendor(f"Комиссия {account!r}", account))
        self.assertEqual(len(self._lines()), 4)

    def test_fees_are_skipped_when_transfer_is_not_a_pnl_payment_type(self):
        settings_obj = TenantReportSettings.objects.get(tenant=self.tenant)
        settings_obj.pnl_config = {
            **settings_obj.pnl_config, "request_payment_types_for_pnl": [Request.PAYMENT_TYPE_CASH],
        }
        settings_obj.save(update_fields=["pnl_config"])
        self._expense(amount="5000.00")
        self.assertEqual(self._lines(), [])

    def test_totals_include_fee(self):
        self._expense(amount="5000.00")
        self._request(amount="1000.00")
        result = finalize_report_payload(payload_obj=self._payload(), endpoint="backend", source="backend")
        self.assertEqual(Decimal(result["totals"]["operational_expense"]), Decimal("6000.00"))

    def test_ledger_treats_fee_as_unknown_operational_row(self):
        self._expense(amount="5000.00")
        result = finalize_report_payload(payload_obj=self._payload(), endpoint="backend", source="backend")
        (entry,) = build_ledger(result)
        self.assertEqual((entry.section, entry.source, entry.request_id), ("operational", "unknown", None))
        self.assertEqual(entry.amount, Decimal("5000.00"))
        self.assertEqual(entry.category, "Комиссии банка")
