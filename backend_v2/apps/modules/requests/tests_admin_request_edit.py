"""admin_request_edit: admin field edits and expense unlink without the portal form."""

import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request as DrfRequest
from rest_framework.test import APIRequestFactory

from apps.modules.bank_expenses.models import BankExpense
from apps.modules.contracts.models import Contract
from apps.modules.requests import payment_type_policies as policies
from apps.modules.requests.admin_request_edit import (
    EDITABLE_FIELDS,
    LINK_BREAK,
    LINK_KEEP,
    LINK_LINK,
    LINK_UNLINK,
    PAID_PAYED_AT_WARNING,
    PAID_REPORTS_WARNING,
    PAID_WALLET_WARNING,
    RequestEditRefused,
    apply_request_update,
    apply_unlink_expense,
    plan_request_update,
    plan_unlink_expense,
)
from apps.modules.requests.models import Request
from apps.modules.vendors.models import Vendor
from apps.modules.wallets.models import BankAccount, Wallet
from apps.modules.wallets.resolution import get_or_create_cash_wallet
from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()

DAY = date(2026, 3, 10)
PAYED_AT = 20260310
ROUTE = "apps.modules.requests.approval_workflow.route_request_approvals"


class _EditTestBase(TestCase):
    def setUp(self):
        self.tenant = self._tenant("are")
        self.other = self._tenant("are-other")
        self.admin = self._member("are_admin", self.tenant)
        self.member = self._member("are_member", self.tenant)
        self.outsider = self._member("are_outsider", self.other)
        bank_account = BankAccount.objects.create(tenant=self.tenant, label="Main")
        self.bank_wallet = Wallet.objects.create(
            tenant=self.tenant, wallet_type=Wallet.Type.BANK, currency="UZS", bank_account=bank_account
        )
        self.cash_wallet = get_or_create_cash_wallet(tenant=self.tenant, currency="UZS")
        self.vendor = Vendor.objects.create(
            tenant=self.tenant, kind=Vendor.KIND_TRANSFER, name="Acme LLC", created_by=self.admin
        )
        self.other_vendor = Vendor.objects.create(
            tenant=self.tenant, kind=Vendor.KIND_TRANSFER, name="Other LLC", created_by=self.admin
        )
        self._seq = 0

    @staticmethod
    def _tenant(subdomain):
        tenant = Tenant.objects.create(name=subdomain, subdomain=subdomain, is_active=True)
        for key in ("requests", "bank", "cash"):
            TenantModuleConfig.objects.create(tenant=tenant, module_key=key, is_enabled=True)
        return tenant

    @staticmethod
    def _member(username, tenant):
        user = User.objects.create_user(username=username, password="x", full_name=username.title())
        TenantMembership.objects.create(tenant=tenant, user=user, is_active=True)
        TenantUserRole.objects.create(tenant=tenant, user=user, role=TenantUserRole.ROLE_ADMIN)
        return user

    def _bank(self, amount="500.00", doc_no=None):
        self._seq += 1
        return BankExpense.objects.create(
            tenant=self.tenant, created_by=self.admin, row_no=self._seq, doc_date=DAY, process_date=DAY,
            expense_year=DAY.year, expense_month=DAY.month, expense_day=DAY.day,
            doc_no=doc_no or f"D-{self._seq}", debit_turnover=Decimal(amount), payment_purpose="services",
            wallet=self.bank_wallet,
        )

    def _request(self, **extra):
        fields = {
            "tenant": self.tenant,
            "created_by": self.admin,
            "requester": self.admin,
            "category": "Office",
            "amount": Decimal("500.00"),
            "currency": "UZS",
            "status": Request.STATUS_PAYED,
            "payment_type": Request.PAYMENT_TYPE_TRANSFER,
            "payed_at": PAYED_AT,
            "expense_year": DAY.year,
            "billing_date": date(2026, 3, 1),
        }
        fields.update(extra)
        return Request.objects.create(**fields)

    def _linked(self, **extra):
        expense = self._bank()
        req = self._request(
            expense_id=expense.doc_no, expense_ref_id=expense.id,
            expense_ref_target=Request.EXPENSE_REF_TARGET_BANK, **extra,
        )
        return req, expense

    def _fresh(self, req):
        return Request.all_objects.get(pk=req.pk)

    def _plan(self, req, changes, **kwargs):
        return plan_request_update(tenant=self.tenant, request_obj=self._fresh(req), changes=changes, **kwargs)

    def _edit(self, req, changes, **kwargs):
        plan = self._plan(req, changes, **kwargs)
        apply_request_update(tenant=self.tenant, plan=plan)
        return plan

    def _assert_refused(self, code, call):
        with self.assertRaises(RequestEditRefused) as ctx:
            call()
        self.assertEqual(ctx.exception.code, code)
        self.assertTrue(str(ctx.exception).startswith(code))
        return ctx.exception

    def _read_in_portal(self, req):
        from apps.modules.requests.serializers import PortalRequestSerializer

        drf = DrfRequest(APIRequestFactory().get("/api/requests/"))
        drf.user = self.admin
        drf.tenant = self.tenant
        drf._request.tenant = self.tenant
        return PortalRequestSerializer(instance=self._fresh(req), context={"request": drf}).data


class UpdatePlanFieldTests(_EditTestBase):
    def test_simple_edit_writes_only_changed_fields(self):
        req = self._request(status=Request.STATUS_PROGRESS_1)

        plan = self._edit(req, {"payment_purpose": "Rent", "category": "Office", "amount": "650.50"})

        stored = self._fresh(req)
        self.assertEqual((stored.payment_purpose, stored.amount), ("Rent", Decimal("650.50")))
        self.assertEqual([d["field"] for d in plan.diff], ["amount", "payment_purpose"])
        self.assertEqual(stored.status, Request.STATUS_PROGRESS_1)

    def test_forbidden_and_unknown_fields_are_refused(self):
        req = self._request()
        for name in ("status", "title", "tenant", "expense_id", "expense_ref_id", "expense_ref_target", "foo"):
            with self.subTest(field=name):
                error = self._assert_refused("field_not_editable", lambda: self._plan(req, {name: "x"}))
                self.assertIn(name, str(error))
        self.assertNotIn("title", EDITABLE_FIELDS)
        self.assertNotIn("status", EDITABLE_FIELDS)

    def test_deleted_request_is_refused(self):
        req = self._request()
        Request.all_objects.filter(pk=req.pk).update(status=Request.STATUS_DELETED)

        self._assert_refused("request_deleted", lambda: self._plan(req, {"category": "X"}))

    def test_invalid_values_are_refused(self):
        req = self._request()
        cases = [
            {"amount": "0"},
            {"amount": "-5"},
            {"payed_at": "2026-03-10"},
            {"payed_at": 20261340},
            {"currency": "GBP"},
            {"expense_month": 13},
            {"billing_date": "10.03.2026"},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    self._plan(req, changes)
        self.assertEqual(self._fresh(req).amount, Decimal("500.00"))

    def test_nothing_to_change_is_refused(self):
        req = self._request()
        with self.assertRaisesMessage(ValueError, "Nothing to change"):
            self._plan(req, {"category": "Office"})

    def test_vendor_ref_sets_vendor_name_and_raw_vendor_follows_it(self):
        req = self._request(status=Request.STATUS_PROGRESS_1)

        self._edit(req, {"vendor_ref": self.vendor.id})

        stored = self._fresh(req)
        self.assertEqual((stored.vendor_ref_id, stored.vendor), (self.vendor.id, "Acme LLC"))
        self._assert_refused("field_not_editable", lambda: self._plan(req, {"vendor": "Free text"}))

    def test_invest_payment_type_change_is_refused(self):
        invest = self._request(status=Request.STATUS_PROGRESS_1, payment_type=Request.PAYMENT_TYPE_INVEST_CASH)
        plain = self._request(status=Request.STATUS_PROGRESS_1, payment_type=Request.PAYMENT_TYPE_CASH)

        self._assert_refused(
            "invest_payment_type_change", lambda: self._plan(invest, {"payment_type": Request.PAYMENT_TYPE_CASH})
        )
        self._assert_refused(
            "invest_payment_type_change", lambda: self._plan(plain, {"payment_type": Request.PAYMENT_TYPE_INVEST_CASH})
        )

    def test_payroll_linked_request_is_refused(self):
        req = self._request(
            payment_type=Request.PAYMENT_TYPE_PAYROLL, expense_ref_id=7,
            expense_ref_target=Request.EXPENSE_REF_TARGET_PAYROLL,
        )

        self._assert_refused("request_linked_to_payroll_or_investment", lambda: self._plan(req, {"category": "X"}))

    def test_investment_linked_request_is_refused(self):
        from apps.modules.investments.models import ProjectInvestment, ProjectInvestmentRequestLink

        req = self._request()
        investment = ProjectInvestment.objects.create(
            tenant=self.tenant, date=DAY, amount=Decimal("10"), created_by=self.admin
        )
        ProjectInvestmentRequestLink.objects.create(tenant=self.tenant, project_investment=investment, request=req)

        self._assert_refused("request_linked_to_payroll_or_investment", lambda: self._plan(req, {"category": "X"}))

    def test_mutation_guard_refuses_with_its_text(self):
        snapshot = policies._snapshot_registry_for_tests()
        self.addCleanup(policies._restore_registry_for_tests, snapshot)
        policies.register_request_mutation_guard(
            lambda request_obj, attrs: "Заявка заблокирована тестом" if "amount" in attrs else None
        )
        req = self._request(status=Request.STATUS_PROGRESS_1)

        with self.assertRaises(ValidationError) as ctx:
            self._plan(req, {"amount": "700"})
        self.assertIn("заблокирована тестом", str(ctx.exception.detail))
        self._edit(req, {"category": "Other"})  # fields the guard does not watch pass

    def test_apply_never_routes_approvals(self):
        req = self._request(status=Request.STATUS_PROGRESS_1)
        with patch(ROUTE) as route:
            self._edit(req, {"amount": "800"})
        route.assert_not_called()


class ForeignTenantReferenceTests(_EditTestBase):
    def _assert_foreign(self, field, value):
        req = self._request(status=Request.STATUS_PROGRESS_1)
        error = self._assert_refused("foreign_tenant_reference", lambda: self._plan(req, {field: value}))
        self.assertIn(field, str(error))
        self.assertEqual(self._fresh(req).requester_id, self.admin.id)

    def test_vendor_ref_of_other_company(self):
        foreign = Vendor.objects.create(tenant=self.other, kind=Vendor.KIND_TRANSFER, name="X", created_by=self.outsider)
        self._assert_foreign("vendor_ref", foreign.id)

    def test_contract_ref_of_other_company(self):
        vendor = Vendor.objects.create(tenant=self.other, kind=Vendor.KIND_TRANSFER, name="Y", created_by=self.outsider)
        foreign = Contract.objects.create(
            tenant=self.other, vendor=vendor, contract_number="C-1", date_from=DAY, created_by=self.outsider
        )
        self._assert_foreign("contract_ref", foreign.id)

    def test_wallet_ref_of_other_company(self):
        foreign = get_or_create_cash_wallet(tenant=self.other, currency="UZS")
        self._assert_foreign("wallet_ref", foreign.id)

    def test_requester_outside_company(self):
        self._assert_foreign("requester", self.outsider.id)

    def test_requester_system_or_inactive_member(self):
        if not User.objects.filter(pk=1).exists():
            User.objects.create(pk=1, username="are_system", full_name="Система")
        TenantMembership.objects.get_or_create(tenant=self.tenant, user_id=1, defaults={"is_active": True})
        self._assert_foreign("requester", 1)
        TenantMembership.objects.filter(tenant=self.tenant, user=self.member).update(is_active=False)
        self._assert_foreign("requester", self.member.id)

    def test_unknown_id_gets_the_same_answer_as_foreign_id(self):
        foreign = Vendor.objects.create(tenant=self.other, kind=Vendor.KIND_TRANSFER, name="Z", created_by=self.outsider)
        req = self._request(status=Request.STATUS_PROGRESS_1)
        missing = Vendor.objects.order_by("-pk").first().pk + 1000

        foreign_error = self._assert_refused("foreign_tenant_reference", lambda: self._plan(req, {"vendor_ref": foreign.id}))
        missing_error = self._assert_refused("foreign_tenant_reference", lambda: self._plan(req, {"vendor_ref": missing}))

        self.assertEqual(str(foreign_error), f"foreign_tenant_reference: vendor_ref: {foreign.id} not found in this company")
        self.assertEqual(str(missing_error), f"foreign_tenant_reference: vendor_ref: {missing} not found in this company")

    def test_own_references_pass(self):
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="contracts", is_enabled=True)
        req = self._request(status=Request.STATUS_PROGRESS_1)
        contract = Contract.objects.create(
            tenant=self.tenant, vendor=self.vendor, contract_number="C-2", date_from=DAY, created_by=self.admin
        )

        self._edit(req, {
            "vendor_ref": self.vendor.id, "contract_ref": contract.id,
            "wallet_ref": self.cash_wallet.id, "requester": self.member.id,
        })

        stored = self._fresh(req)
        self.assertEqual(
            (stored.vendor_ref_id, stored.contract_ref_id, stored.wallet_ref_id, stored.requester_id),
            (self.vendor.id, contract.id, self.cash_wallet.id, self.member.id),
        )


class PortalRuleTests(_EditTestBase):
    """The portal form rules (PortalRequestSerializer.validate) hold for admin edits too."""

    def _open(self, **extra):
        return self._request(status=Request.STATUS_PROGRESS_1, **extra)

    def _contracts_on(self):
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="contracts", is_enabled=True)

    def _contract(self, vendor, **extra):
        return Contract.objects.create(
            tenant=self.tenant, vendor=vendor, contract_number=f"C-{vendor.pk}-{len(extra)}", date_from=DAY,
            created_by=self.admin, **extra,
        )

    def _assert_rule(self, req, changes, field):
        error = self._assert_refused("portal_rule_violation", lambda: self._plan(req, changes))
        self.assertIn(field, str(error))
        return error

    def test_bank_wallet_for_plain_request_is_refused(self):
        self._assert_rule(self._open(), {"wallet_ref": self.bank_wallet.id}, "wallet_ref")

    def test_cash_register_in_other_currency_is_refused(self):
        usd_wallet = get_or_create_cash_wallet(tenant=self.tenant, currency="USD")
        self._assert_rule(self._open(), {"wallet_ref": usd_wallet.id}, "wallet_ref")

    def test_currency_change_against_cash_register_is_refused(self):
        req = self._open(wallet_ref=self.cash_wallet)
        self._assert_rule(req, {"currency": "USD"}, "wallet_ref")
        self.assertEqual(self._fresh(req).currency, "UZS")

    def test_amortization_above_six_is_refused(self):
        req = self._open()
        self._assert_rule(req, {"amortization_months": 12}, "amortization_months")
        self._edit(req, {"amortization_months": 6})
        self.assertEqual(self._fresh(req).amortization_months, 6)

    def test_cash_vendor_on_transfer_request_is_refused(self):
        cash_vendor = Vendor.objects.create(tenant=self.tenant, kind=Vendor.KIND_CASH, name="Shop", created_by=self.admin)
        self._assert_rule(self._open(), {"vendor_ref": cash_vendor.id}, "vendor_ref")

    def test_payment_type_change_against_vendor_kind_is_refused(self):
        req = self._open(vendor_ref=self.vendor, vendor=self.vendor.name)
        self._assert_rule(req, {"payment_type": Request.PAYMENT_TYPE_CASH}, "vendor_ref")

    def test_payment_type_disabled_by_form_config_is_refused(self):
        from apps.modules.requests.models import RequestFormConfig, RequestFormPaymentTypeConfig

        cfg = RequestFormConfig.objects.create(tenant=self.tenant)
        RequestFormPaymentTypeConfig.objects.create(config=cfg, payment_type=Request.PAYMENT_TYPE_TRANSFER)
        RequestFormPaymentTypeConfig.objects.create(
            config=cfg, payment_type=Request.PAYMENT_TYPE_CASH, is_enabled=False
        )
        self._assert_rule(self._open(), {"payment_type": Request.PAYMENT_TYPE_CASH}, "payment_type")

    def test_contract_of_other_vendor_is_refused(self):
        self._contracts_on()
        contract = self._contract(self.other_vendor)
        req = self._open(vendor_ref=self.vendor, vendor=self.vendor.name)
        self._assert_rule(req, {"contract_ref": contract.id}, "contract_ref")

    def test_vendor_change_away_from_contract_vendor_is_refused(self):
        self._contracts_on()
        contract = self._contract(self.vendor)
        req = self._open(vendor_ref=self.vendor, vendor=self.vendor.name, contract_ref=contract)
        self._assert_rule(req, {"vendor_ref": self.other_vendor.id}, "contract_ref")

    def test_refused_contract_is_refused(self):
        self._contracts_on()
        contract = self._contract(self.vendor, contract_status=Contract.STATUS_REFUSED)
        req = self._open(vendor_ref=self.vendor, vendor=self.vendor.name)
        self._assert_rule(req, {"contract_ref": contract.id}, "contract_ref")

    def test_contract_without_contracts_module_is_refused(self):
        contract = self._contract(self.vendor)
        req = self._open(vendor_ref=self.vendor, vendor=self.vendor.name)
        self._assert_rule(req, {"contract_ref": contract.id}, "contract_ref")

    def test_required_contract_cannot_be_removed(self):
        from apps.modules.requests.models import RequestFormConfig, RequestFormPaymentTypeConfig

        self._contracts_on()
        cfg = RequestFormConfig.objects.create(tenant=self.tenant)
        RequestFormPaymentTypeConfig.objects.create(
            config=cfg, payment_type=Request.PAYMENT_TYPE_TRANSFER, contracts_required=True
        )
        contract = self._contract(self.vendor)
        req = self._open(vendor_ref=self.vendor, vendor=self.vendor.name, contract_ref=contract)
        self._assert_rule(req, {"contract_ref": None}, "contract_ref")

    def test_unrelated_edit_is_not_blocked_by_older_values(self):
        req = self._open(wallet_ref=self.bank_wallet, amortization_months=12)

        self._edit(req, {"payment_purpose": "Rent"})

        self.assertEqual(self._fresh(req).payment_purpose, "Rent")


class PaidWarningTests(_EditTestBase):
    def test_wallet_ref_of_paid_request_warns(self):
        plan = self._plan(self._request(), {"wallet_ref": self.cash_wallet.id})
        self.assertIn(PAID_WALLET_WARNING, plan.warnings)

    def test_payed_at_of_paid_request_warns(self):
        plan = self._plan(self._request(), {"payed_at": 20260311})
        self.assertIn(PAID_PAYED_AT_WARNING, plan.warnings)
        self.assertIn(PAID_REPORTS_WARNING, plan.warnings)

    def test_unpaid_request_has_no_paid_warnings(self):
        plan = self._plan(self._request(status=Request.STATUS_PROGRESS_1), {"wallet_ref": self.cash_wallet.id})
        self.assertEqual(plan.warnings, [])


class ExpenseLinkTests(_EditTestBase):
    def test_vendor_of_paid_request_keeps_link(self):
        req, expense = self._linked(vendor_ref=self.vendor)

        plan = self._edit(req, {"vendor_ref": self.other_vendor.id})
        self._read_in_portal(req)

        self.assertEqual(plan.link_action, LINK_KEEP)
        stored = self._fresh(req)
        self.assertEqual((stored.expense_ref_id, stored.expense_id), (expense.id, expense.doc_no))

    def test_breaking_link_is_refused_without_flag(self):
        req, _ = self._linked()

        self._assert_refused("expense_link_would_break", lambda: self._plan(req, {"amount": "499.00"}))

    def test_breaking_link_with_flag_warns_and_keeps_ref(self):
        req, expense = self._linked()

        plan = self._edit(req, {"amount": "499.00"}, allow_mismatch=True)
        self._read_in_portal(req)

        self.assertEqual(plan.link_action, LINK_BREAK)
        self.assertTrue(plan.warnings)
        self.assertEqual(self._fresh(req).expense_ref_id, expense.id)

    def test_relink_to_other_expense_is_refused(self):
        req, _ = self._linked()
        self._bank(amount="700.00", doc_no=self._fresh(req).expense_id)

        self._assert_refused("expense_link_would_change", lambda: self._plan(req, {"amount": "700.00"}))

    def test_amount_fix_links_number_that_found_nothing(self):
        expense = self._bank(amount="500.00")
        req = self._request(amount=Decimal("600.00"), expense_id=expense.doc_no)

        plan = self._edit(req, {"amount": "500.00"})
        self._read_in_portal(req)

        self.assertEqual(plan.link_action, LINK_LINK)
        self.assertEqual(plan.link_before[1], None)
        self.assertEqual((plan.link_after[1], plan.link_after[2]), (expense.id, Request.EXPENSE_REF_TARGET_BANK))
        link_diff = next(d for d in plan.diff if d["field"] == "expense_link")
        self.assertEqual(link_diff["after"][1], expense.id)
        stored = self._fresh(req)
        self.assertEqual((stored.amount, stored.expense_ref_id), (Decimal("500.00"), expense.id))

    def test_unlink_with_edit_clears_number_and_ref(self):
        req, _ = self._linked()

        plan = self._edit(req, {"payment_purpose": "fixed"}, unlink=True)
        self._read_in_portal(req)

        self.assertEqual(plan.link_action, LINK_UNLINK)
        stored = self._fresh(req)
        self.assertEqual((stored.expense_id, stored.expense_ref_id, stored.expense_ref_target), (None, None, None))


class UnlinkPlanTests(_EditTestBase):
    def test_unlink_survives_portal_read(self):
        req, expense = self._linked()

        plan = plan_unlink_expense(tenant=self.tenant, request_obj=self._fresh(req))
        apply_unlink_expense(tenant=self.tenant, plan=plan)
        self._read_in_portal(req)

        self.assertEqual(plan.expense["id"], expense.id)
        stored = self._fresh(req)
        self.assertIsNone(stored.expense_ref_id)
        self.assertIsNone(stored.expense_ref_target)
        self.assertFalse(stored.expense_id)

    def test_typed_number_without_expense_is_unlinked_too(self):
        req = self._request(expense_id="NO-SUCH")

        plan = plan_unlink_expense(tenant=self.tenant, request_obj=self._fresh(req))

        self.assertIsNone(plan.expense)
        apply_unlink_expense(tenant=self.tenant, plan=plan)
        self.assertIsNone(self._fresh(req).expense_id)

    def test_request_without_link_is_refused(self):
        req = self._request()
        self._assert_refused(
            "no_expense_link", lambda: plan_unlink_expense(tenant=self.tenant, request_obj=self._fresh(req))
        )

    def test_deleted_request_is_refused(self):
        req, _ = self._linked()
        Request.all_objects.filter(pk=req.pk).update(status=Request.STATUS_DELETED)
        self._assert_refused(
            "request_deleted", lambda: plan_unlink_expense(tenant=self.tenant, request_obj=self._fresh(req))
        )

    def test_payroll_document_link_is_refused(self):
        req = self._request(
            payment_type=Request.PAYMENT_TYPE_PAYROLL, expense_ref_id=7,
            expense_ref_target=Request.EXPENSE_REF_TARGET_PAYROLL,
        )

        self._assert_refused(
            "request_linked_to_payroll_or_investment",
            lambda: plan_unlink_expense(tenant=self.tenant, request_obj=self._fresh(req)),
        )
        stored = self._fresh(req)
        self.assertEqual((stored.expense_ref_id, stored.expense_ref_target), (7, Request.EXPENSE_REF_TARGET_PAYROLL))

    def test_investment_request_is_refused(self):
        from apps.modules.investments.models import ProjectInvestment, ProjectInvestmentRequestLink

        req, _ = self._linked()
        investment = ProjectInvestment.objects.create(
            tenant=self.tenant, date=DAY, amount=Decimal("10"), created_by=self.admin
        )
        ProjectInvestmentRequestLink.objects.create(tenant=self.tenant, project_investment=investment, request=req)

        self._assert_refused(
            "request_linked_to_payroll_or_investment",
            lambda: plan_unlink_expense(tenant=self.tenant, request_obj=self._fresh(req)),
        )


class ModuleBoundaryTests(TestCase):
    def test_requests_modules_do_not_import_mcp_server(self):
        base = Path(__file__).resolve().parent
        for name in ("admin_request_edit.py", "admin_request_state.py", "admin_request_rules.py"):
            with self.subTest(module=name):
                source = (base / name).read_text(encoding="utf-8")
                self.assertIsNone(re.search(r"^\s*(from|import)\s+apps\.mcp_server", source, re.MULTILINE))
