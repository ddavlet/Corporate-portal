"""admin_request_state: effective expense link, stable hash, restore and dependent records."""

from datetime import date, datetime
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.request import Request as DrfRequest
from rest_framework.test import APIRequestFactory

from apps.modules.bank_expenses.models import BankExpense
from apps.modules.cashier.models import CashExpense
from apps.modules.requests import admin_request_state as state_mod
from apps.modules.requests.admin_request_state import (
    RELATED_LINKS,
    RelatedLink,
    capture_request_state,
    combined_hash,
    effective_expense_link,
    expense_claimed_elsewhere,
    hash_state,
    load_request,
    related_added,
    restore_request_state,
)
from apps.modules.requests.expense_refs import maybe_persist_request_expense_ref
from apps.modules.requests.models import Approval, Request
from apps.modules.wallets.models import BankAccount, Wallet
from apps.modules.wallets.resolution import get_or_create_cash_wallet
from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()

DAY = date(2026, 3, 10)
PAYED_AT = 20260310


class _StateTestBase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="ars", subdomain="ars", is_active=True)
        for key in ("requests", "bank", "cash"):
            TenantModuleConfig.objects.create(tenant=self.tenant, module_key=key, is_enabled=True)
        self.user = User.objects.create_user(username="ars_user", password="x", telegram_chat_id=72001)
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.user, role=TenantUserRole.ROLE_ADMIN)
        self.approver = User.objects.create_user(username="ars_appr", password="x")
        bank_account = BankAccount.objects.create(tenant=self.tenant, label="Main")
        self.bank_wallet = Wallet.objects.create(
            tenant=self.tenant, wallet_type=Wallet.Type.BANK, currency="UZS", bank_account=bank_account
        )
        self.cash_wallet = get_or_create_cash_wallet(tenant=self.tenant, currency="UZS")
        self._seq = 0

    def _next(self):
        self._seq += 1
        return self._seq

    def _bank(self, amount="500.00", doc_no=None, purpose="services"):
        n = self._next()
        return BankExpense.objects.create(
            tenant=self.tenant, created_by=self.user, row_no=n, doc_date=DAY, process_date=DAY,
            expense_year=DAY.year, expense_month=DAY.month, expense_day=DAY.day, doc_no=doc_no or f"D-{n}",
            debit_turnover=Decimal(amount), payment_purpose=purpose, wallet=self.bank_wallet,
        )

    def _cash(self, external_id, amount="500.00"):
        return CashExpense.objects.create(
            tenant=self.tenant, external_id=external_id, amount=Decimal(amount), currency="UZS",
            expense_at=timezone.make_aware(datetime(2026, 3, 10, 12, 0)),
            expense_year=DAY.year, expense_month=DAY.month, expense_day=DAY.day,
            created_by=self.user, wallet=self.cash_wallet,
        )

    def _request(self, **extra):
        fields = {
            "tenant": self.tenant,
            "created_by": self.user,
            "requester": self.user,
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

    def _fresh(self, req):
        return load_request(tenant=self.tenant, request_id=req.pk)

    def _state(self, req):
        return capture_request_state(request_obj=self._fresh(req), tenant=self.tenant)

    def _drf_get(self):
        drf = DrfRequest(APIRequestFactory().get("/api/requests/"))
        drf.user = self.user
        drf.tenant = self.tenant
        drf._request.tenant = self.tenant
        return drf

    def _read_in_portal(self, req):
        from apps.modules.requests.serializers import PortalRequestSerializer

        return PortalRequestSerializer(instance=self._fresh(req), context={"request": self._drf_get()}).data


class EffectiveExpenseLinkTests(_StateTestBase):
    """The mirror must give exactly what maybe_persist_request_expense_ref writes."""

    def _assert_mirror(self, req):
        fresh = self._fresh(req)
        mirrored = effective_expense_link(request_obj=fresh, tenant=self.tenant)
        maybe_persist_request_expense_ref(request_obj=fresh, tenant=self.tenant)
        stored = Request.all_objects.get(pk=req.pk)
        self.assertEqual(mirrored, (stored.expense_id, stored.expense_ref_id, stored.expense_ref_target))
        return mirrored

    def test_exact_bank_match(self):
        expense = self._bank(doc_no="77")
        req = self._request(expense_id="77")

        self.assertEqual(self._assert_mirror(req), ("77", expense.id, Request.EXPENSE_REF_TARGET_BANK))

    def test_cash_number_is_normalised(self):
        expense = self._cash("1-000000042")
        req = self._request(payment_type=Request.PAYMENT_TYPE_CASH, expense_id="42")

        self.assertEqual(
            self._assert_mirror(req), ("1-000000042", expense.id, Request.EXPENSE_REF_TARGET_CASH)
        )

    def test_ambiguous_number_keeps_stored_ref(self):
        self._bank(doc_no="55")
        self._bank(doc_no="55", purpose="second payment")
        req = self._request(expense_id="55", expense_ref_id=999, expense_ref_target=Request.EXPENSE_REF_TARGET_BANK)

        self.assertEqual(self._assert_mirror(req), ("55", 999, Request.EXPENSE_REF_TARGET_BANK))

    def test_empty_expense_id_keeps_stored_ref(self):
        req = self._request(expense_id=None, expense_ref_id=321, expense_ref_target=Request.EXPENSE_REF_TARGET_BANK)

        self.assertEqual(self._assert_mirror(req), (None, 321, Request.EXPENSE_REF_TARGET_BANK))

    def test_stored_ref_without_resolution_is_kept(self):
        expense = self._bank(amount="900.00", doc_no="88")
        req = self._request(
            expense_id="88", expense_ref_id=expense.id, expense_ref_target=Request.EXPENSE_REF_TARGET_BANK
        )

        self.assertEqual(self._assert_mirror(req), ("88", expense.id, Request.EXPENSE_REF_TARGET_BANK))


class StableHashTests(_StateTestBase):
    def test_portal_read_of_stale_ref_does_not_change_hash(self):
        expense = self._bank(doc_no="61")
        req = self._request(expense_id="61")  # ref not persisted yet: the first read writes it
        before = hash_state(self._state(req))

        self._read_in_portal(req)

        stored = Request.all_objects.get(pk=req.pk)
        self.assertEqual(stored.expense_ref_id, expense.id)
        self.assertEqual(hash_state(self._state(req)), before)

    def test_cash_normalisation_on_read_does_not_change_hash(self):
        self._cash("1-000000043")
        req = self._request(payment_type=Request.PAYMENT_TYPE_CASH, expense_id="43")
        before = hash_state(self._state(req))

        self._read_in_portal(req)

        self.assertEqual(Request.all_objects.get(pk=req.pk).expense_id, "1-000000043")
        self.assertEqual(hash_state(self._state(req)), before)

    def test_card_bookkeeping_and_refresh_do_not_change_hash(self):
        from apps.modules.telegram_approvals.models import TelegramMessage
        from apps.modules.telegram_approvals.services import refresh_request_messages

        req = self._request(status=Request.STATUS_PROGRESS_1)
        approval = Approval.objects.create(request=req, approver_user=self.approver, step=1)
        before = hash_state(self._state(req))

        message = TelegramMessage.objects.create(
            tenant=self.tenant, recipient_id="72002", message_id=5, sent_at=timezone.now()
        )
        Approval.objects.filter(pk=approval.pk).update(
            telegram_message=message, decided_at=timezone.now(), approver_recipient_id="72002"
        )
        with patch("apps.modules.telegram_approvals.services.edit_approval_message", return_value=False), patch(
            "apps.modules.telegram_approvals.services.deactivate_approval_message_buttons", return_value=False
        ):
            refresh_request_messages(request_obj=self._fresh(req))

        self.assertEqual(hash_state(self._state(req)), before)

    def test_hash_changes_with_amount_status_expense_id_and_decision(self):
        req = self._request(status=Request.STATUS_PROGRESS_1, expense_id="X-1")
        approval = Approval.objects.create(request=req, approver_user=self.approver, step=1)
        cases = [
            ("amount", lambda: Request.all_objects.filter(pk=req.pk).update(amount=Decimal("501.00"))),
            ("status", lambda: Request.all_objects.filter(pk=req.pk).update(status=Request.STATUS_APPROVED)),
            ("expense_id", lambda: Request.all_objects.filter(pk=req.pk).update(expense_id="X-2")),
            ("decision", lambda: Approval.objects.filter(pk=approval.pk).update(decision=Approval.DECISION_APPROVED)),
        ]
        for name, change in cases:
            with self.subTest(change=name):
                before = hash_state(self._state(req))
                change()
                self.assertNotEqual(hash_state(self._state(req)), before)

    def test_combined_hash_does_not_depend_on_order(self):
        first = self._state(self._request())
        second = self._state(self._request())

        self.assertEqual(combined_hash([first, second]), combined_hash([second, first]))
        self.assertNotEqual(combined_hash([first]), combined_hash([first, second]))


class RestoreTests(_StateTestBase):
    def test_snapshot_restore_snapshot_gives_same_hash(self):
        expense = self._bank(doc_no="70")
        req = self._request(expense_id="70", expense_ref_id=expense.id, expense_ref_target=Request.EXPENSE_REF_TARGET_BANK)
        approval = Approval.objects.create(
            request=req, approver_user=self.approver, step=1, decision=Approval.DECISION_APPROVED
        )
        saved = self._state(req)

        Request.all_objects.filter(pk=req.pk).update(
            amount=Decimal("1.00"), status=Request.STATUS_REJECTED, expense_id=None, expense_ref_id=None,
            expense_ref_target=None, vendor="changed", billing_date=date(2025, 1, 1),
        )
        Approval.objects.filter(pk=approval.pk).update(decision=Approval.DECISION_REJECTED, comment="x")
        restore_request_state(tenant=self.tenant, state=saved)

        self.assertEqual(hash_state(self._state(req)), hash_state(saved))
        stored = Request.all_objects.get(pk=req.pk)
        self.assertEqual(
            (stored.expense_id, stored.expense_ref_id, stored.expense_ref_target, stored.status),
            ("70", expense.id, Request.EXPENSE_REF_TARGET_BANK, Request.STATUS_PAYED),
        )

    def test_approval_created_after_snapshot_is_cancelled_not_deleted(self):
        req = self._request(status=Request.STATUS_PROGRESS_1)
        saved = self._state(req)
        added = Approval.objects.create(request=req, approver_user=self.approver, step=1)

        cancelled = restore_request_state(tenant=self.tenant, state=saved)

        self.assertEqual(cancelled, 1)
        added.refresh_from_db()
        self.assertEqual(added.decision, Approval.DECISION_CANCELED)

    def test_card_link_of_approval_is_not_touched(self):
        from apps.modules.telegram_approvals.models import TelegramMessage

        req = self._request(status=Request.STATUS_PROGRESS_1)
        approval = Approval.objects.create(request=req, approver_user=self.approver, step=1)
        saved = self._state(req)
        message = TelegramMessage.objects.create(
            tenant=self.tenant, recipient_id="72002", message_id=6, sent_at=timezone.now()
        )
        Approval.objects.filter(pk=approval.pk).update(telegram_message=message)

        restore_request_state(tenant=self.tenant, state=saved)

        approval.refresh_from_db()
        self.assertEqual(approval.telegram_message_id, message.id)

    def test_deleted_request_is_captured_and_restored(self):
        req = self._request(status=Request.STATUS_PROGRESS_1)
        Request.all_objects.filter(pk=req.pk).update(status=Request.STATUS_DELETED)
        self.assertIsNone(Request.objects.filter(pk=req.pk).first())

        saved = self._state(req)
        self.assertEqual(saved["fields"]["status"], Request.STATUS_DELETED)
        Request.all_objects.filter(pk=req.pk).update(status=Request.STATUS_PROGRESS_1)
        restore_request_state(tenant=self.tenant, state=saved)

        self.assertEqual(Request.all_objects.get(pk=req.pk).status, Request.STATUS_DELETED)


# Reverse relations of Request that are part of the request itself (snapshot, comments) or of
# the requests module's own bookkeeping, not dependent records of other modules.
REQUESTS_OWN_RELATIONS = frozenset({
    "attachments",
    "approvals",
    "user_request_approvals",
    "comments",
    "card_auto_request_notifications",
})


class RelatedAddedTests(_StateTestBase):
    def test_related_links_cover_known_dependents(self):
        self.assertEqual(
            {link.key for link in RELATED_LINKS},
            {
                "dividend_payout_link", "cash_transfer_target", "cash_desk_message", "card_topup_notifications",
                "cash_withdrawal_receipt", "investment_links",
            },
        )
        protected = {link.key for link in RELATED_LINKS if link.protected}
        self.assertEqual(protected, {"cash_withdrawal_receipt", "investment_links"})
        # RELATED_LINKS is the full list of Request's reverse relations outside the requests
        # module's own records: a new model with an FK to Request must be added there (or here).
        accessors = {rel.get_accessor_name() for rel in Request._meta.related_objects}
        self.assertEqual(accessors - REQUESTS_OWN_RELATIONS, {link.key for link in RELATED_LINKS})

    def test_cash_withdrawal_receipt_is_caught(self):
        from apps.modules.cash_withdrawals.models import CashWithdrawalReceipt

        req = self._request()
        before = self._state(req)
        receipt = CashWithdrawalReceipt.objects.create(
            tenant=self.tenant, request=req, wallet=self.cash_wallet, amount=Decimal("500.00"), currency="UZS"
        )

        self.assertEqual(
            related_added(before, self._state(req)),
            [{"link": "cash_withdrawal_receipt", "ids": [receipt.id], "protected": True}],
        )

    def test_investment_link_is_caught(self):
        from apps.modules.investments.models import ProjectInvestment, ProjectInvestmentRequestLink

        req = self._request()
        before = self._state(req)
        investment = ProjectInvestment.objects.create(
            tenant=self.tenant, date=DAY, amount=Decimal("10"), created_by=self.user
        )
        link = ProjectInvestmentRequestLink.objects.create(tenant=self.tenant, project_investment=investment, request=req)

        self.assertEqual(
            related_added(before, self._state(req)),
            [{"link": "investment_links", "ids": [link.id], "protected": True}],
        )

    def test_dividend_link_is_caught(self):
        from apps.modules.dividend_payouts.models import DividendPayoutLink

        req = self._request()
        before = self._state(req)
        link = DividendPayoutLink.objects.create(request=req, status=DividendPayoutLink.Status.CREATED)

        self.assertEqual(
            related_added(before, self._state(req)),
            [{"link": "dividend_payout_link", "ids": [link.id], "protected": False}],
        )

    def test_payroll_target_is_caught(self):
        req = self._request(payment_type=Request.PAYMENT_TYPE_PAYROLL)
        before = self._state(req)
        Request.all_objects.filter(pk=req.pk).update(
            expense_ref_id=12, expense_ref_target=Request.EXPENSE_REF_TARGET_PAYROLL
        )

        self.assertEqual(
            related_added(before, self._state(req)), [{"link": "payroll", "ids": [], "protected": False}]
        )

    def test_nothing_added_gives_empty_list(self):
        req = self._request()
        self.assertEqual(related_added(self._state(req), self._state(req)), [])

    def test_missing_module_is_skipped(self):
        ghost = RelatedLink("ghost_link", "no_such_app", "Ghost")
        with patch.object(state_mod, "RELATED_LINKS", RELATED_LINKS + (ghost,)):
            req = self._request()
            saved = self._state(req)

            self.assertNotIn("ghost_link", saved["related"])
            self.assertEqual(related_added(saved, self._state(req)), [])


class ExpenseClaimedElsewhereTests(_StateTestBase):
    def _linked(self, expense):
        return self._request(
            expense_id=expense.doc_no, expense_ref_id=expense.id, expense_ref_target=Request.EXPENSE_REF_TARGET_BANK
        )

    def _unlink(self, req):
        Request.all_objects.filter(pk=req.pk).update(expense_id=None, expense_ref_id=None, expense_ref_target=None)

    def test_expense_taken_by_another_request_is_reported(self):
        expense = self._bank()
        req = self._linked(expense)
        before = self._state(req)
        self._unlink(req)
        other = self._linked(expense)

        claimed = expense_claimed_elsewhere(tenant=self.tenant, before=before, current=self._state(req))

        self.assertEqual(claimed, [other.id])

    def test_free_expense_is_not_reported(self):
        expense = self._bank()
        req = self._linked(expense)
        before = self._state(req)
        self._unlink(req)

        self.assertEqual(expense_claimed_elsewhere(tenant=self.tenant, before=before, current=self._state(req)), [])

    def test_requests_restored_together_are_skipped(self):
        expense = self._bank()
        req = self._linked(expense)
        before = self._state(req)
        self._unlink(req)
        other = self._linked(expense)

        claimed = expense_claimed_elsewhere(
            tenant=self.tenant, before=before, current=self._state(req), exclude_ids=[req.id, other.id]
        )

        self.assertEqual(claimed, [])

    def test_request_that_kept_its_link_is_not_checked(self):
        expense = self._bank()
        req = self._linked(expense)
        Request.all_objects.filter(pk=self._linked(expense).pk).update(status=Request.STATUS_DELETED)

        state = self._state(req)
        self.assertEqual(expense_claimed_elsewhere(tenant=self.tenant, before=state, current=state), [])
