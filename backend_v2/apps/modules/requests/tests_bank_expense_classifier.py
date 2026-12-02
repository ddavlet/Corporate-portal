"""Bank expense classes by counterparty account prefix (requests.bank_expense_classifier).

Covers:
  1. "own company" identity: tenant name + vendor `eq` rules of bank payment types, INNs of such vendors;
  2. prefix → class table, account normalization, memoization;
  3. is_request_required_for_expense: classes decide for bank rows, tenant rules are not applied to them;
  4. unmatched-expenses payload, missing_request filter and backfill dry-run skip fees and own transfers.
"""

from datetime import date
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from apps.modules.bank_expenses.models import BankExpense
from apps.modules.cashier.models import CashExpense
from apps.modules.kapitalbank.models import BankAccountLink
from apps.modules.requests import bank_expense_classifier
from apps.modules.requests.bank_expense_classifier import (
    BANK_FEE,
    OWN_TRANSFER,
    REQUEST_REQUIRED,
    classify_bank_expense,
    counterparty_prefix,
    is_own_company_vendor,
    normalize_company_name,
    normalize_inn,
    own_company_identity,
)
from apps.modules.requests.expense_compliance import (
    annotate_bank_expense_compliance,
    build_approval_rules_snapshot,
    collect_bank_channel_payload,
    filter_expenses_missing_request,
)
from apps.modules.requests.models import Request, RequestApprovalConfig, RequestApprovalPaymentTypeConfig
from apps.modules.requests.request_required import is_request_required_for_expense
from apps.modules.vendors.models import Vendor
from apps.modules.wallets.resolution import get_or_create_bank_wallet_for_account
from apps.tenants.models import Tenant, TenantModuleConfig

User = get_user_model()

TRANSFER = Request.PAYMENT_TYPE_TRANSFER
OWN_ACCOUNT = "20208000900000000001"
INFO_ACCOUNT = "20208000900000000002"
LSG = "ООО LEMON-SPORT-GROUP"
LSG_INN = "308765632"
_AUTO = object()


class _Base(TestCase):
    tenant_name = "Lemonfit"

    def setUp(self):
        self.user = User.objects.create_user(username="bank_clf", password="x")
        self.tenant = Tenant.objects.create(name=self.tenant_name, subdomain="bank-clf", is_active=True)
        self.wallet = get_or_create_bank_wallet_for_account(
            tenant=self.tenant, account_no=OWN_ACCOUNT, mfo="00000", account_type="controlled"
        )
        self._seq = 0
        self._appr_cfg = None

    def _account(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}{self._seq:015d}"

    def _vendor(self, *, prefix="23102", name="ООО Поставщик", inn=None, account_number=_AUTO, tenant=None):
        return Vendor.objects.create(
            tenant=tenant or self.tenant,
            kind=Vendor.KIND_TRANSFER,
            name=name,
            inn=inn,
            account_number=self._account(prefix) if account_number is _AUTO else account_number,
            created_by=self.user,
        )

    def _expense(self, *, vendor=None, wallet=None, amount="1000.00", purpose="оплата", doc_no=None):
        self._seq += 1
        d = date(2026, 9, 15)
        return BankExpense.objects.create(
            tenant=self.tenant, created_by=self.user, row_no=self._seq,
            doc_date=d, process_date=d, expense_year=2026, expense_month=9, expense_day=15,
            doc_no=doc_no or f"D{self._seq}", debit_turnover=Decimal(amount), payment_purpose=purpose,
            vendor=vendor, wallet=wallet or self.wallet,
        )

    def _fresh(self, expense):
        return BankExpense.objects.select_related("vendor", "wallet__bank_account").get(pk=expense.pk)

    def _fresh_tenant(self):
        return Tenant.objects.get(pk=self.tenant.pk)

    def _rules(self, rules, *, payment_type=TRANSFER, tenant=None):
        tenant = tenant or self.tenant
        appr_cfg, _ = RequestApprovalConfig.objects.get_or_create(tenant=tenant)
        RequestApprovalPaymentTypeConfig.objects.update_or_create(
            config=appr_cfg, payment_type=payment_type,
            defaults={"is_enabled": True, "request_not_required_rules": rules},
        )

    @staticmethod
    def _vendor_rule(value, operator="eq"):
        return {"field": "vendor", "operator": operator, "value": value}


class NormalizationTests(TestCase):
    def test_company_name_drops_org_forms_quotes_and_case(self):
        self.assertEqual(normalize_company_name('ООО "LEMON-SPORT-GROUP"'), "lemon sport group")
        self.assertEqual(normalize_company_name("lemon sport group MCHJ"), "lemon sport group")
        self.assertEqual(normalize_company_name("«Ёлка» XK"), "елка")
        self.assertEqual(normalize_company_name(None), "")

    def test_inn_keeps_digits_only(self):
        self.assertEqual(normalize_inn(" 308-765 632 "), "308765632")
        self.assertEqual(normalize_inn(None), "")
        self.assertEqual(normalize_inn("30180900712345"), "30180900712345")

    def test_inn_placeholders_are_empty(self):
        for raw in ("0", "000000000", "111111111", "0 0 0", "12345", "-"):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_inn(raw), "")

    def test_counterparty_prefix(self):
        self.assertEqual(counterparty_prefix("16401000505425326000"), "16401")
        self.assertEqual(counterparty_prefix(" 1640 1000-5054 "), "16401")
        self.assertEqual(counterparty_prefix("\t164.01 000"), "16401")
        for raw in (None, "", "1640", "AB401000"):
            with self.subTest(raw=raw):
                self.assertIsNone(counterparty_prefix(raw))


class OwnCompanyIdentityTests(_Base):
    def test_vendor_named_as_tenant_with_org_form_is_own(self):
        self.assertTrue(is_own_company_vendor(tenant=self.tenant, vendor=self._vendor(name='ООО "Lemonfit"')))

    def test_vendor_rule_name_is_own_company(self):
        tenant = Tenant.objects.create(name="Lemonfit ONE", subdomain="bank-clf-one", is_active=True)
        self._rules([self._vendor_rule(LSG)], tenant=tenant)
        vendor = self._vendor(name=LSG, inn=LSG_INN, tenant=tenant)
        self.assertTrue(is_own_company_vendor(tenant=tenant, vendor=vendor))
        self.assertTrue(is_own_company_vendor(tenant=tenant, vendor=SimpleNamespace(name='"Lemon Sport Group" МЧЖ')))

    def test_vendor_rule_of_topup_and_invest_transfer_counts(self):
        self._rules([self._vendor_rule("ООО Топап")], payment_type=Request.PAYMENT_TYPE_TOPUP)
        self._rules([self._vendor_rule("ООО Инвест")], payment_type=Request.PAYMENT_TYPE_INVEST_TRANSFER)
        identity = own_company_identity(self.tenant)
        self.assertEqual(identity.names, frozenset({"lemonfit", "топап", "инвест"}))

    def test_non_vendor_or_non_eq_rules_and_cash_rules_are_ignored(self):
        self._rules([
            self._vendor_rule("ООО Слова", operator="contains_all_words"),
            {"field": "payment_purpose", "operator": "eq", "value": "ООО Назначение"},
        ])
        self._rules([{"field": "vendor", "operator": "eq", "value": "ООО Касса"}], payment_type=Request.PAYMENT_TYPE_CASH)
        self.assertEqual(own_company_identity(self.tenant).names, frozenset({"lemonfit"}))

    def test_vendor_with_other_name_and_same_inn_is_own(self):
        self._rules([self._vendor_rule(LSG)])
        self._vendor(name=LSG, inn=LSG_INN)
        renamed = self._vendor(name="LSG Toshkent filiali", inn="308 765 632")
        self.assertTrue(is_own_company_vendor(tenant=self.tenant, vendor=renamed))

    def test_placeholder_inn_does_not_make_stranger_own(self):
        # Regression: own company stored with INN "0" made every vendor with INN "0" own (neuron, kp).
        self._rules([self._vendor_rule("ООО KOLBERG MEDICAL")])
        self._vendor(name="ООО KOLBERG MEDICAL", inn="0")
        self._vendor(name="ООО KOLBERG MEDICAL", inn="310809007")
        stranger = self._vendor(prefix="20208", name='"GRAND PHARM TRADE" MCHJ', inn="0")
        self.assertEqual(own_company_identity(self._fresh_tenant()).inns, frozenset({"310809007"}))
        self.assertFalse(is_own_company_vendor(tenant=self._fresh_tenant(), vendor=stranger))
        expense = self._expense(vendor=stranger)
        self.assertEqual(
            classify_bank_expense(tenant=self._fresh_tenant(), expense=self._fresh(expense)), REQUEST_REQUIRED
        )

    def test_similar_name_is_not_own(self):
        self.assertFalse(is_own_company_vendor(tenant=self.tenant, vendor=self._vendor(name="Lemonfit Aqua")))

    def test_vendor_without_inn_and_foreign_name_is_not_own(self):
        self._vendor(name="Lemonfit", inn=None)
        self.assertFalse(is_own_company_vendor(tenant=self.tenant, vendor=self._vendor(name="ООО Чужая", inn=None)))

    def test_other_tenant_does_not_affect(self):
        other = Tenant.objects.create(name="Qulay Storage", subdomain="bank-clf-qulay", is_active=True)
        self._rules([self._vendor_rule('ООО "QULAY BOX"')], tenant=other)
        self._vendor(name='ООО "QULAY BOX"', inn="301111111", tenant=other)
        same_name = self._vendor(name='ООО "QULAY BOX"', inn="302222222")
        same_inn = self._vendor(name="Qulay", inn="301111111")
        self.assertFalse(is_own_company_vendor(tenant=self.tenant, vendor=same_name))
        self.assertFalse(is_own_company_vendor(tenant=self.tenant, vendor=same_inn))
        self.assertEqual(own_company_identity(self.tenant).inns, frozenset())

    def test_identity_is_cached_on_tenant(self):
        vendor = self._vendor(name=LSG, inn=LSG_INN)
        with self.assertNumQueries(2):
            own_company_identity(self.tenant)
        with self.assertNumQueries(0):
            own_company_identity(self.tenant)
            is_own_company_vendor(tenant=self.tenant, vendor=vendor)

    def test_failure_is_logged_and_treated_as_not_own(self):
        vendor = self._vendor(name="Lemonfit")
        with patch.object(bank_expense_classifier, "_load_own_company_identity", side_effect=RuntimeError("boom")):
            with self.assertLogs(bank_expense_classifier.logger, level="ERROR"):
                self.assertFalse(is_own_company_vendor(tenant=self.tenant, vendor=vendor))


class ClassifierTests(_Base):
    def _classify(self, expense):
        return classify_bank_expense(tenant=self.tenant, expense=self._fresh(expense))

    def test_prefix_table(self):
        cases = {
            "16401": BANK_FEE, "16413": BANK_FEE, "45249": BANK_FEE, "45265": BANK_FEE, "45200": BANK_FEE,
            "22613": OWN_TRANSFER, "29896": OWN_TRANSFER,
            "23102": REQUEST_REQUIRED, "17101": REQUEST_REQUIRED, "23230": REQUEST_REQUIRED,
            "23106": REQUEST_REQUIRED, "29801": REQUEST_REQUIRED, "22628": REQUEST_REQUIRED,
            "22896": REQUEST_REQUIRED, "99999": REQUEST_REQUIRED, "20208": REQUEST_REQUIRED,
        }
        for prefix, expected in cases.items():
            with self.subTest(prefix=prefix):
                self.assertEqual(self._classify(self._expense(vendor=self._vendor(prefix=prefix))), expected)

    def test_settlement_account_of_own_company(self):
        self._rules([self._vendor_rule(LSG)])
        by_name = self._vendor(prefix="20208", name=f'ООО "{LSG[4:]}"', inn=LSG_INN)
        by_inn = self._vendor(prefix="20208", name="LSG filial", inn=LSG_INN)
        by_tenant_name = self._vendor(prefix="20208", name="Lemonfit МЧЖ")
        foreign = self._vendor(prefix="20208", name="ООО Чужая", inn="309999999")
        for vendor, expected in (
            (by_name, OWN_TRANSFER), (by_inn, OWN_TRANSFER), (by_tenant_name, OWN_TRANSFER), (foreign, REQUEST_REQUIRED),
        ):
            with self.subTest(vendor=vendor.name):
                self.assertEqual(self._classify(self._expense(vendor=vendor)), expected)

    def test_unclassified_without_vendor_or_usable_account(self):
        self.assertIsNone(self._classify(self._expense(vendor=None)))
        for account in (None, "", "1640"):
            with self.subTest(account=account):
                vendor = self._vendor(name=f"V {account!r}", account_number=account)
                self.assertIsNone(self._classify(self._expense(vendor=vendor)))

    def test_account_with_spaces_and_dashes(self):
        vendor = self._vendor(account_number="1640 1000-5054 2532 6000")
        self.assertEqual(self._classify(self._expense(vendor=vendor)), BANK_FEE)

    def test_result_is_memoized_including_none(self):
        fee = BankExpense.objects.get(pk=self._expense(vendor=self._vendor(prefix="16401")).pk)
        short = BankExpense.objects.get(pk=self._expense(vendor=self._vendor(account_number="12")).pk)
        with self.assertNumQueries(2):
            self.assertEqual(classify_bank_expense(tenant=self.tenant, expense=fee), BANK_FEE)
            self.assertIsNone(classify_bank_expense(tenant=self.tenant, expense=short))
        with self.assertNumQueries(0):
            self.assertEqual(classify_bank_expense(tenant=self.tenant, expense=fee), BANK_FEE)
            self.assertIsNone(classify_bank_expense(tenant=self.tenant, expense=short))


class RequestRequiredClassifierTests(_Base):
    def _required(self, expense, tenant=None):
        return is_request_required_for_expense(
            tenant=tenant or self.tenant, payment_type=TRANSFER, expense_obj=self._fresh(expense)
        )

    def test_bank_fees_need_no_request(self):
        for prefix in ("16401", "45249"):
            with self.subTest(prefix=prefix):
                self.assertFalse(self._required(self._expense(vendor=self._vendor(prefix=prefix))))

    def test_own_company_name_does_not_exempt_required_prefixes(self):
        self._rules([self._vendor_rule(LSG)])
        for prefix in ("23102", "23106", "22628"):
            with self.subTest(prefix=prefix):
                vendor = self._vendor(prefix=prefix, name=LSG, inn=LSG_INN)
                self.assertTrue(self._required(self._expense(vendor=vendor)))

    def test_foreign_settlement_account_requires_request_despite_vendor_rule(self):
        self._rules([self._vendor_rule(LSG)])
        foreign = self._vendor(prefix="20208", name="ООО Чужая", inn="309999999")
        own = self._vendor(prefix="20208", name=LSG, inn=LSG_INN)
        self.assertTrue(self._required(self._expense(vendor=foreign)))
        self.assertFalse(self._required(self._expense(vendor=own)))

    def test_non_vendor_rules_are_not_applied_to_classified_rows(self):
        self._rules([
            {"field": "payment_purpose", "operator": "eq", "value": "Снятие наличных"},
            {"field": "category", "operator": "eq", "value": "Налоги"},
        ])
        expense = self._expense(vendor=self._vendor(prefix="23230"), purpose="Снятие наличных")
        self.assertTrue(self._required(expense))

    def test_unclassified_rows_keep_tenant_rules(self):
        self._rules([
            self._vendor_rule("ООО Без счёта"),
            {"field": "payment_purpose", "operator": "eq", "value": "Снятие наличных"},
        ])
        no_account = self._vendor(name="ООО Без счёта", account_number=None)
        self.assertFalse(self._required(self._expense(vendor=no_account)))
        self.assertFalse(self._required(self._expense(vendor=None, purpose="Снятие наличных")))
        self.assertTrue(self._required(self._expense(vendor=None, purpose="Другое")))

    def test_uncontrolled_account_needs_no_request(self):
        info = get_or_create_bank_wallet_for_account(
            tenant=self.tenant, account_no=INFO_ACCOUNT, mfo="00000", account_type="informational"
        )
        self.assertFalse(self._required(self._expense(vendor=self._vendor(prefix="23102"), wallet=info)))

    def test_ignored_kapitalbank_link_is_not_a_transfer_marker(self):
        required = self._vendor(prefix="23102")
        transfer = self._vendor(prefix="22613")
        fee = self._vendor(prefix="16401")
        for vendor in (required, transfer, fee):
            BankAccountLink.objects.create(
                tenant=self.tenant, account_no=vendor.account_number, branch="00000",
                name="Служебный", decision=BankAccountLink.IGNORED, ignore_reason="свой счёт",
            )
        self.assertTrue(self._required(self._expense(vendor=required)))
        self.assertFalse(self._required(self._expense(vendor=transfer)))
        self.assertFalse(self._required(self._expense(vendor=fee)))

    def test_non_bank_objects_keep_legacy_result(self):
        fee_vendor = self._vendor(prefix="16401")
        namespace = SimpleNamespace(
            wallet=None, vendor=fee_vendor, vendor_id=fee_vendor.id, payment_purpose="x", payload={}
        )
        cash = CashExpense(tenant=self.tenant, title="x", vendor=fee_vendor)
        self.assertTrue(self._required_raw(namespace))
        self.assertTrue(self._required_raw(cash))

    def _required_raw(self, obj):
        return is_request_required_for_expense(tenant=self.tenant, payment_type=TRANSFER, expense_obj=obj)


class ComplianceClassifierTests(_Base):
    def setUp(self):
        super().setUp()
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="bank", is_enabled=True)
        self._rules([self._vendor_rule(LSG)])
        self.fee = self._expense(vendor=self._vendor(prefix="16401"))
        self.transfer = self._expense(vendor=self._vendor(prefix="22613"))
        self.own = self._expense(vendor=self._vendor(prefix="20208", name=LSG, inn=LSG_INN))
        self.required = self._expense(vendor=self._vendor(prefix="23102", name=LSG))

    def _payload(self, tenant=None):
        tenant = tenant or self.tenant
        return collect_bank_channel_payload(
            tenant=tenant, rules_by_pt=build_approval_rules_snapshot(tenant=tenant),
            date_from=None, date_to=None, limit=50,
        )

    def test_payload_misses_only_required_rows_and_exposes_class(self):
        payload = self._payload()
        self.assertEqual([row["id"] for row in payload["missing_paid_request"]], [self.required.id])
        self.assertEqual(payload["missing_paid_request"][0]["expense_class"], REQUEST_REQUIRED)
        self.assertEqual(payload["counts"]["missing_paid_request"], 1)

    def test_missing_request_filter_returns_only_required_rows(self):
        qs = annotate_bank_expense_compliance(
            BankExpense.objects.filter(tenant=self.tenant).select_related("vendor", "wallet__bank_account"),
            tenant=self.tenant,
        )
        result = filter_expenses_missing_request(qs, tenant=self.tenant, payment_type=TRANSFER)
        self.assertEqual(list(result.values_list("pk", flat=True)), [self.required.pk])

    def test_classifier_adds_no_queries_per_row(self):
        tenant = self._fresh_tenant()
        with CaptureQueriesContext(connection) as small:
            self._payload(tenant)
        self._expense(vendor=self._vendor(prefix="16413"))
        self._expense(vendor=self._vendor(prefix="29896"))
        self._expense(vendor=self._vendor(prefix="20208", name="LSG filial", inn=LSG_INN))
        self._expense(vendor=self._vendor(prefix="17101"))
        tenant = self._fresh_tenant()
        with CaptureQueriesContext(connection) as large:
            self._payload(tenant)
        self.assertEqual(len(large.captured_queries), len(small.captured_queries))

    def test_backfill_dry_run_skips_fees_and_own_transfers(self):
        if not User.objects.filter(pk=1).exists():
            User.objects.create_user(id=1, username="app", password="x")
        out = StringIO()
        call_command("backfill_bank_expense_requests", "--tenant=bank-clf", stdout=out)
        text = out.getvalue()
        self.assertIn("1 require a request", text)
        self.assertIn(f"BankExpense id={self.required.id} ", text)
        for skipped in (self.fee, self.transfer, self.own):
            self.assertNotIn(f"BankExpense id={skipped.id} ", text)
        self.assertFalse(Request.all_objects.filter(tenant=self.tenant).exists())
