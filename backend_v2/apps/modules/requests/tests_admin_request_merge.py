"""admin_request_merge: checks, plan, apply and preview context of merging requests."""

from datetime import date, datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.modules.bank_expenses.models import BankExpense
from apps.modules.requests.admin_request_edit import LINK_BREAK_WARNING, PAID_REPORTS_WARNING, RequestEditRefused
from apps.modules.requests.admin_request_merge import (
    MATCH_AMOUNT,
    MATCH_DOCUMENT_NUMBER,
    MONEY_LINK_KEYS,
    apply_merge_plan,
    expense_candidates,
    merge_context,
    merged_description,
    plan_merge_requests,
)
from apps.modules.requests.models import Approval, Request, RequestAttachment
from apps.modules.requests.payment_type_policies import (
    _restore_registry_for_tests,
    _snapshot_registry_for_tests,
    register_request_mutation_guard,
)
from apps.modules.wallets.models import BankAccount, Wallet
from apps.modules.wallets.resolution import get_or_create_cash_wallet
from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()

DAY = date(2026, 3, 10)
PAYED_AT = 20260310


class _MergeTestBase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="arm", subdomain="arm", is_active=True)
        for key in ("requests", "bank", "cash"):
            TenantModuleConfig.objects.create(tenant=self.tenant, module_key=key, is_enabled=True)
        self.user = User.objects.create_user(username="arm_user", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.user, role=TenantUserRole.ROLE_ADMIN)
        bank_account = BankAccount.objects.create(tenant=self.tenant, label="Main")
        self.bank_wallet = Wallet.objects.create(
            tenant=self.tenant, wallet_type=Wallet.Type.BANK, currency="UZS", bank_account=bank_account
        )
        self._seq = 0

    def _paid(self, amount, **extra):
        fields = {
            "tenant": self.tenant,
            "created_by": self.user,
            "requester": self.user,
            "category": "Office",
            "amount": Decimal(amount),
            "currency": "UZS",
            "status": Request.STATUS_PAYED,
            "payment_type": Request.PAYMENT_TYPE_TRANSFER,
            "billing_date": date(2026, 3, 1),
            "payed_at": PAYED_AT,
            "expense_year": DAY.year,
        }
        fields.update(extra)
        return Request.objects.create(**fields)

    def _bank(self, amount, doc_no=None):
        self._seq += 1
        return BankExpense.objects.create(
            tenant=self.tenant, created_by=self.user, row_no=self._seq, doc_date=DAY, process_date=DAY,
            expense_year=DAY.year, expense_month=DAY.month, expense_day=DAY.day,
            doc_no=doc_no or f"M-{self._seq}", debit_turnover=Decimal(amount), payment_purpose="services",
            wallet=self.bank_wallet,
        )

    def _plan(self, target, sources, reason="one payment"):
        return plan_merge_requests(tenant=self.tenant, target=target, sources=sources, reason=reason)

    def _fresh(self, req):
        return Request.all_objects.get(pk=req.pk)


class PlanMergeTests(_MergeTestBase):
    def test_amount_is_the_sum_and_description_lists_each_source(self):
        target = self._paid("38000000.00", description="Aircon")
        first = self._paid("100000000.00")
        second = self._paid("2.50")

        plan = self._plan(target, [second, first])

        self.assertEqual(plan.amount_after, Decimal("138000002.50"))
        self.assertEqual(plan.source_ids, [first.pk, second.pk])
        self.assertEqual(
            plan.description_after,
            f"Aircon\nОбъединена с №{first.pk} (сумма 100 000 000.00 UZS)\n"
            f"Объединена с №{second.pk} (сумма 2.50 UZS)",
        )
        self.assertEqual(plan.diff()["target"]["fields"][0]["after"], "138000002.50")
        self.assertEqual([p.status_after for p in plan.sources], [Request.STATUS_DELETED] * 2)

    def test_empty_description_gets_only_the_lines(self):
        source = self._paid("1.00")
        self.assertEqual(
            merged_description("", [source]), f"Объединена с №{source.pk} (сумма 1.00 UZS)"
        )

    def test_sources_cancel_pending_approvals_and_lose_the_link(self):
        target = self._paid("38.00")
        expense = self._bank("100.00")
        source = self._paid(
            "100.00", expense_id=expense.doc_no, expense_ref_id=expense.id,
            expense_ref_target=Request.EXPENSE_REF_TARGET_BANK,
        )
        pending = Approval.objects.create(
            request=source, approver_user=self.user, step=2, step_type=Approval.STEP_TYPE_PAYMENT
        )

        plan = self._plan(target, [source])
        source_plan = plan.sources[0]

        self.assertTrue(source_plan.unlink)
        self.assertEqual([c.approval_id for c in source_plan.approval_changes], [pending.pk])
        self.assertEqual(source_plan.approval_changes[0].after, Approval.DECISION_CANCELED)

    def test_refusals(self):
        target = self._paid("38.00")
        source = self._paid("100.00")
        cases = [
            (lambda: self._plan(target, []), ValueError, "source_ids must not be empty"),
            (lambda: self._plan(target, [target]), RequestEditRefused, "same_request"),
            (lambda: self._plan(target, [source, source]), RequestEditRefused, "same_request"),
            (lambda: self._plan(target, [source], reason=""), RequestEditRefused, "reason_required"),
            (lambda: self._plan(target, [self._paid("1.00", currency="USD")]), RequestEditRefused, "currency_mismatch"),
        ]
        for call, error, text in cases:
            with self.subTest(text=text), self.assertRaisesMessage(error, text):
                call()

    def test_deleted_request_is_refused(self):
        target = self._paid("38.00")
        source = self._paid("100.00")
        Request.all_objects.filter(pk=source.pk).update(status=Request.STATUS_DELETED)
        with self.assertRaisesMessage(RequestEditRefused, "request_deleted"):
            self._plan(target, [self._fresh(source)])

    def test_request_of_another_tenant_is_refused(self):
        other = Tenant.objects.create(name="arm2", subdomain="arm2", is_active=True)
        target = self._paid("38.00")
        foreign = self._paid("100.00", tenant=other)
        with self.assertRaisesMessage(ValueError, "not found in this tenant"):
            self._plan(target, [foreign])

    def test_payroll_request_is_refused_as_target_or_source(self):
        target = self._paid("38.00")
        payroll = self._paid("100.00", expense_ref_target=Request.EXPENSE_REF_TARGET_PAYROLL, expense_ref_id=1)
        for t, s in ((target, payroll), (payroll, target)):
            with self.subTest(target=t.pk), self.assertRaisesMessage(
                RequestEditRefused, "request_linked_to_payroll_or_investment"
            ):
                self._plan(t, [s])

    def _money_record(self, key, req):
        cash_wallet = get_or_create_cash_wallet(tenant=self.tenant, currency="UZS")
        if key == "dividend_payout_link":
            from apps.modules.dividend_payouts.models import DividendPayoutLink

            return DividendPayoutLink.objects.create(request=req, status=DividendPayoutLink.Status.CREATED)
        if key == "cash_withdrawal_receipt":
            from apps.modules.cash_withdrawals.models import CashWithdrawalReceipt

            return CashWithdrawalReceipt.objects.create(
                tenant=self.tenant, request=req, wallet=cash_wallet, amount=req.amount, currency="UZS"
            )
        from apps.modules.cash_desk.models import CashRegisterTransferTarget

        return CashRegisterTransferTarget.objects.create(
            tenant=self.tenant, request=req, to_wallet=cash_wallet, to_amount=req.amount
        )

    def test_money_records_refuse_source_and_target_and_name_the_record(self):
        for key in MONEY_LINK_KEYS:
            for role in ("source", "target"):
                with self.subTest(key=key, role=role):
                    target = self._paid("38.00")
                    source = self._paid("100.00")
                    held = source if role == "source" else target
                    record = self._money_record(key, held)

                    with self.assertRaises(RequestEditRefused) as ctx:
                        self._plan(target, [source])

                    self.assertEqual(ctx.exception.code, "request_has_money_records")
                    self.assertIn(f"#{held.pk}", str(ctx.exception))
                    self.assertIn(f"{key} [{record.pk}]", str(ctx.exception))
                    self.assertEqual(self._fresh(source).status, Request.STATUS_PAYED)
                    self.assertEqual(self._fresh(target).amount, Decimal("38.00"))

    def test_messages_without_money_do_not_refuse(self):
        from apps.modules.cash_desk.models import CashDeskMessage

        target = self._paid("38.00")
        source = self._paid("100.00")
        CashDeskMessage.objects.create(tenant=self.tenant, request=source, kind=CashDeskMessage.Kind.EXPENSE)

        self.assertEqual(self._plan(target, [source]).amount_after, Decimal("138.00"))

    def test_amount_overflow_is_refused(self):
        target = self._paid("9999999999.00")
        source = self._paid("9999999999.00")
        with self.assertRaisesMessage(ValueError, "amount"):
            self._plan(target, [source])

    def test_mutation_guard_is_not_bypassed(self):
        snapshot = _snapshot_registry_for_tests()
        self.addCleanup(_restore_registry_for_tests, snapshot)
        register_request_mutation_guard(lambda request_obj, attrs: "locked by test" if "amount" in attrs else None)
        with self.assertRaisesMessage(ValidationError, "locked by test"):
            self._plan(self._paid("38.00"), [self._paid("100.00")])

    def test_different_statuses_warn(self):
        target = self._paid("38.00")
        source = self._paid("100.00", status=Request.STATUS_APPROVED)
        plan = self._plan(target, [source])
        self.assertTrue(any("different statuses" in w for w in plan.warnings), plan.warnings)
        self.assertTrue(any(f"sources #{source.pk} are not" in w for w in plan.warnings), plan.warnings)

    def test_paid_target_warns_about_reports_of_past_periods(self):
        plan = self._plan(self._paid("38.00"), [self._paid("100.00")])
        self.assertIn(PAID_REPORTS_WARNING, plan.warnings)

        unpaid = self._plan(
            self._paid("38.00", status=Request.STATUS_APPROVED), [self._paid("100.00", status=Request.STATUS_APPROVED)]
        )
        self.assertNotIn(PAID_REPORTS_WARNING, unpaid.warnings)

    def test_differing_attributes_warn(self):
        target = self._paid("38.00", company_payer="ООО А", expense_month=3)
        same = self._paid("1.00", company_payer="ООО А", expense_month=3)
        self.assertFalse(any("differ from the target" in w for w in self._plan(target, [same]).warnings))

        cash = self._paid(
            "100.00", payment_type=Request.PAYMENT_TYPE_CASH, category="Rent", company_payer="ООО Б", expense_month=2,
        )
        warnings = self._plan(target, [same, cash]).warnings
        differ = [w for w in warnings if "differ from the target" in w]
        self.assertEqual(len(differ), 1, warnings)
        for name in ("payment_type", "category", "company_payer", "expense_month"):
            self.assertIn(name, differ[0])
        self.assertNotIn("expense_year", differ[0])

    def test_invest_type_is_the_same_payment_type(self):
        target = self._paid("38.00")
        invest = self._paid("100.00", payment_type=Request.PAYMENT_TYPE_INVEST_TRANSFER)
        self.assertFalse(any("differ from the target" in w for w in self._plan(target, [invest]).warnings))

    def test_unpaid_target_with_given_approvals_warns(self):
        target = self._paid("38.00", status=Request.STATUS_APPROVED)
        source = self._paid("100.00", status=Request.STATUS_APPROVED)
        self.assertFalse(any("re-approved" in w for w in self._plan(target, [source]).warnings))
        Approval.objects.create(
            request=target, approver_user=self.user, step=1, decision=Approval.DECISION_APPROVED,
        )
        warnings = self._plan(target, [source]).warnings
        self.assertTrue(any("re-approved" in w and "set_request_status" in w for w in warnings), warnings)


class ApplyMergeTests(_MergeTestBase):
    def test_apply_writes_target_and_sources(self):
        target = self._paid("38.00", description="Aircon")
        expense = self._bank("100.00")
        source = self._paid(
            "100.00", expense_id=expense.doc_no, expense_ref_id=expense.id,
            expense_ref_target=Request.EXPENSE_REF_TARGET_BANK,
        )

        apply_merge_plan(tenant=self.tenant, plan=self._plan(target, [source]))

        merged = self._fresh(target)
        self.assertEqual(merged.amount, Decimal("138.00"))
        self.assertIn(f"Объединена с №{source.pk}", merged.description)
        stored = self._fresh(source)
        self.assertEqual(stored.status, Request.STATUS_DELETED)
        self.assertEqual((stored.expense_id, stored.expense_ref_id, stored.expense_ref_target), (None, None, None))
        self.assertEqual(stored.amount, Decimal("100.00"))


class MergeContextTests(_MergeTestBase):
    def _context(self, target, sources):
        plan = self._plan(target, sources)
        return merge_context(tenant=self.tenant, plan=plan, target=target, sources=sources)

    def test_candidate_by_amount_and_year(self):
        target = self._paid("38000000.00")
        source = self._paid("100000000.00")
        expense = self._bank("138000000.00")
        last_year = self._bank("138000000.00")
        BankExpense.objects.filter(pk=last_year.pk).update(expense_year=DAY.year - 1)

        context = self._context(target, [source])

        self.assertEqual([c["id"] for c in context["expense_candidates"]], [expense.id])
        self.assertEqual(context["expense_candidates"][0]["match"], MATCH_AMOUNT)
        self.assertEqual(context["expense_type"], "bank")

    def test_candidate_by_document_number_of_a_source(self):
        target = self._paid("38000000.00")
        expense = self._bank("138000000.00", doc_no="63194")
        source = self._paid("100000000.00", expense_id="63194")

        context = self._context(target, [source])

        self.assertEqual(context["expense_candidates"][0]["id"], expense.id)
        self.assertEqual(context["expense_candidates"][0]["match"], MATCH_DOCUMENT_NUMBER)

    def test_several_candidates_or_none_warn(self):
        target = self._paid("38.00")
        source = self._paid("100.00")
        self.assertTrue(any("No bank expense" in w for w in self._context(target, [source])["warnings"]))
        self._bank("138.00")
        self._bank("138.00")
        context = self._context(target, [source])
        self.assertEqual(len(context["expense_candidates"]), 2)
        self.assertTrue(any("Several bank expenses" in w for w in context["warnings"]))

    def test_stored_target_link_without_number_with_old_amount_warns(self):
        expense = self._bank("38.00")
        target = self._paid(
            "38.00", expense_ref_id=expense.id, expense_ref_target=Request.EXPENSE_REF_TARGET_BANK,
        )
        source = self._paid("100.00")

        context = self._context(target, [source])

        self.assertTrue(any("stays linked" in w for w in context["warnings"]), context["warnings"])
        self.assertEqual(context["unlinked_expenses"], [])

    def test_stored_target_link_found_by_number_warns_that_the_portal_drops_it(self):
        expense = self._bank("38.00")
        target = self._paid(
            "38.00", expense_id=expense.doc_no, expense_ref_id=expense.id,
            expense_ref_target=Request.EXPENSE_REF_TARGET_BANK,
        )
        source = self._paid("100.00")

        context = self._context(target, [source])

        self.assertIn(LINK_BREAK_WARNING, context["warnings"])
        self.assertFalse(any("stays linked" in w for w in context["warnings"]), context["warnings"])

    def test_target_linked_only_by_number_loses_the_link(self):
        expense = self._bank("38.00")
        target = self._paid("38.00", expense_id=expense.doc_no)
        source = self._paid("100.00")

        context = self._context(target, [source])

        self.assertEqual(context["target_link"]["before"][1], expense.id)
        self.assertIsNone(context["target_link"]["after"][1])
        self.assertTrue(any("becomes without an expense" in w for w in context["warnings"]), context["warnings"])
        self.assertEqual(
            [(u["request_id"], u["expense"]["id"]) for u in context["unlinked_expenses"]], [(target.pk, expense.id)]
        )

    def test_unlinked_expenses_and_attachments(self):
        target = self._paid("38.00")
        expense = self._bank("100.00")
        source = self._paid(
            "100.00", expense_id=expense.doc_no, expense_ref_id=expense.id,
            expense_ref_target=Request.EXPENSE_REF_TARGET_BANK,
        )
        attachment = RequestAttachment.objects.create(
            request=source, tenant=self.tenant, created_by=self.user, file_path="x/invoice.pdf", file_name="invoice.pdf"
        )

        context = self._context(target, [source])

        self.assertEqual(context["unlinked_expenses"][0]["expense"]["id"], expense.id)
        self.assertEqual(context["attachments"], [{"id": attachment.pk, "request_id": source.pk, "file_name": "invoice.pdf"}])

    def test_cash_revenues_by_amount_or_comment(self):
        from apps.modules.cashier.models import CashRevenue

        target = self._paid("38.00")
        source = self._paid("100.00")
        wallet = get_or_create_cash_wallet(tenant=self.tenant, currency="UZS")
        noon = timezone.make_aware(datetime(DAY.year, DAY.month, DAY.day, 12, 0))
        by_amount = CashRevenue.objects.create(
            tenant=self.tenant, external_id="406724", source_year=DAY.year, operation="Наличные с банка",
            total_sum=Decimal("100.00"), created_by=self.user, wallet=wallet, revenue_at=noon,
        )
        by_comment = CashRevenue.objects.create(
            tenant=self.tenant, external_id="406725", source_year=DAY.year, operation="Наличные с банка",
            total_sum=Decimal("7.00"), created_by=self.user, wallet=wallet, revenue_at=noon,
            comment=f"по заявке {target.pk}",
        )
        CashRevenue.objects.create(
            tenant=self.tenant, external_id="406726", source_year=DAY.year, operation="Other",
            total_sum=Decimal("100.00"), created_by=self.user, wallet=wallet,
            revenue_at=timezone.make_aware(datetime(2025, 1, 1, 12, 0)),
        )

        context = self._context(target, [source])

        found = {r["id"]: r["match"] for r in context["cash_revenues"]}
        self.assertEqual(found, {by_amount.pk: MATCH_AMOUNT, by_comment.pk: "comment"})
        self.assertTrue(any("not changed" in w for w in context["warnings"]))

    def test_cash_revenues_need_the_whole_number_and_the_same_currency(self):
        from apps.modules.cashier.models import CashRevenue

        target = self._paid("38.00")
        source = self._paid("100.00")
        wallet = get_or_create_cash_wallet(tenant=self.tenant, currency="UZS")
        noon = timezone.make_aware(datetime(DAY.year, DAY.month, DAY.day, 12, 0))
        common = {"tenant": self.tenant, "source_year": DAY.year, "operation": "Other", "created_by": self.user,
                  "wallet": wallet, "revenue_at": noon}
        CashRevenue.objects.create(external_id="1", total_sum=Decimal("7.00"), comment=f"заявка {target.pk}9", **common)
        CashRevenue.objects.create(external_id="2", total_sum=Decimal("7.00"), comment=f"заявка 1{target.pk}", **common)
        CashRevenue.objects.create(external_id="3", total_sum=Decimal("100.00"), currency="USD", **common)
        exact = CashRevenue.objects.create(
            external_id="4", total_sum=Decimal("7.00"), comment=f"по №{target.pk}, наличные", **common
        )

        context = self._context(target, [source])

        self.assertEqual({r["id"]: r["match"] for r in context["cash_revenues"]}, {exact.pk: "comment"})

    def test_card_candidates_are_limited_to_the_target_year(self):
        from apps.modules.corporate_card.models import CardExpense
        from apps.modules.wallets.resolution import get_or_create_corporate_wallet

        wallet = get_or_create_corporate_wallet(tenant=self.tenant, currency="UZS")
        target = self._paid("38.00", payment_type=Request.PAYMENT_TYPE_CARD)
        source = self._paid("100.00", payment_type=Request.PAYMENT_TYPE_CARD)

        def card(year):
            return CardExpense.objects.create(
                tenant=self.tenant, title="Taxi", amount=Decimal("138.00"), currency="UZS", wallet=wallet,
                expense_at=timezone.make_aware(datetime(year, 3, 10, 12, 0)), note="", payload={},
                created_by=self.user,
            )

        this_year = card(DAY.year)
        card(DAY.year - 1)

        found = expense_candidates(tenant=self.tenant, target=target, requests=[target, source], total=Decimal("138.00"))

        self.assertEqual([c["id"] for c in found], [this_year.id])
