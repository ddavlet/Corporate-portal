"""admin_request_status: status from approvals, set status, approval decisions, delete."""

import itertools
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.request import Request as DrfRequest
from rest_framework.test import APIRequestFactory

from apps.modules.bank_expenses.models import BankExpense
from apps.modules.requests import status_events
from apps.modules.requests.admin_request_edit import RequestEditRefused
from apps.modules.requests.admin_request_status import (
    APPROVAL_ASSISTANT_MARK,
    apply_status_plan,
    confirm_refusal_text,
    derive_status_from_approvals,
    plan_approval_decision,
    plan_delete_request,
    plan_set_status,
)
from apps.modules.requests.approval_workflow import ApprovalDecisionAlreadyMade, _recalculate_request_status
from apps.modules.requests.models import Approval, Request
from apps.modules.requests.payment_type_policies import (
    _restore_registry_for_tests,
    _snapshot_registry_for_tests,
    register_request_mutation_guard,
)
from apps.modules.wallets.models import BankAccount, Wallet
from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()

DAY = date(2026, 3, 10)
PAYED_AT = 20260310
SERIAL = Approval.STEP_TYPE_SERIAL
PAYMENT = Approval.STEP_TYPE_PAYMENT
NOTIFICATION = Approval.STEP_TYPE_NOTIFICATION
PENDING = Approval.DECISION_PENDING
APPROVED = Approval.DECISION_APPROVED
REJECTED = Approval.DECISION_REJECTED
CANCELED = Approval.DECISION_CANCELED


class _StatusTestBase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="ars2", subdomain="ars2", is_active=True)
        for key in ("requests", "bank"):
            TenantModuleConfig.objects.create(tenant=self.tenant, module_key=key, is_enabled=True)
        self.user = User.objects.create_user(username="ars2_user", password="x", telegram_chat_id=72101)
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.user, role=TenantUserRole.ROLE_ADMIN)
        self.approver = self._member("ars2_appr")
        self.approver2 = self._member("ars2_appr2")
        bank_account = BankAccount.objects.create(tenant=self.tenant, label="Main")
        self.bank_wallet = Wallet.objects.create(
            tenant=self.tenant, wallet_type=Wallet.Type.BANK, currency="UZS", bank_account=bank_account
        )
        self._seq = 0

    def _member(self, username):
        user = User.objects.create_user(username=username, password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=user, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=user, role=TenantUserRole.ROLE_APPROVER)
        return user

    def _request(self, **extra):
        fields = {
            "tenant": self.tenant,
            "created_by": self.user,
            "requester": self.user,
            "category": "Office",
            "amount": Decimal("500.00"),
            "currency": "UZS",
            "status": Request.STATUS_PROGRESS_1,
            "payment_type": Request.PAYMENT_TYPE_TRANSFER,
            "billing_date": date(2026, 3, 1),
        }
        fields.update(extra)
        return Request.objects.create(**fields)

    def _approval(self, req, step, step_type=SERIAL, decision=PENDING, approver=None, **extra):
        return Approval.objects.create(
            request=req, approver_user=approver or self.approver, step=step, step_type=step_type,
            decision=decision, decided_at=None if decision == PENDING else timezone.now(), **extra
        )

    def _chain(self, status=Request.STATUS_PROGRESS_1, decisions=(PENDING, PENDING, PENDING), **extra):
        """Steps 1 and 2 serial, step 3 payment."""
        req = self._request(status=status, **extra)
        rows = [
            self._approval(req, step, step_type, decision)
            for step, step_type, decision in zip((1, 2, 3), (SERIAL, SERIAL, PAYMENT), decisions)
        ]
        return req, rows

    def _bank(self):
        self._seq += 1
        return BankExpense.objects.create(
            tenant=self.tenant, created_by=self.user, row_no=self._seq, doc_date=DAY, process_date=DAY,
            expense_year=DAY.year, expense_month=DAY.month, expense_day=DAY.day, doc_no=f"S-{self._seq}",
            debit_turnover=Decimal("500.00"), payment_purpose="services", wallet=self.bank_wallet,
        )

    def _linked_paid(self):
        expense = self._bank()
        req = self._request(
            status=Request.STATUS_PAYED, payed_at=PAYED_AT, expense_year=DAY.year,
            expense_id=expense.doc_no, expense_ref_id=expense.id, expense_ref_target=Request.EXPENSE_REF_TARGET_BANK,
        )
        return req, expense

    def _fresh(self, req):
        return Request.all_objects.get(pk=req.pk)

    def _decisions(self, req):
        return list(Approval.objects.filter(request=req).order_by("step", "id").values_list("decision", flat=True))

    def _assert_refused(self, code, call):
        with self.assertRaises(RequestEditRefused) as ctx:
            call()
        self.assertEqual(ctx.exception.code, code, str(ctx.exception))


# ---------------------------------------------------------------------------
# derive_status_from_approvals
# ---------------------------------------------------------------------------

@patch("apps.modules.requests.approval_workflow.dispatch_request_rejected_event_handlers")
@patch("apps.modules.requests.approval_workflow.dispatch_request_payed_event_handlers")
class DeriveStatusTests(_StatusTestBase):
    def _assert_twin(self, status, rows):
        req = self._request(status=status)
        for step, step_type, decision in rows:
            self._approval(req, step, step_type, decision)
        expected = derive_status_from_approvals(current_status=status, approvals=Approval.objects.filter(request=req))
        self.assertEqual(_recalculate_request_status(self._fresh(req)), expected, (status, rows))

    def test_matches_recalculation_on_matrix(self, *_mocks):
        decisions = (PENDING, APPROVED, REJECTED, CANCELED)
        layouts = (
            (SERIAL, SERIAL, PAYMENT),
            (SERIAL, NOTIFICATION, SERIAL),
        )
        for layout in layouts:
            for combo in itertools.product(decisions, repeat=3):
                rows = list(zip((1, 2, 3), layout, combo))
                with self.subTest(layout=layout, combo=combo):
                    self._assert_twin(Request.STATUS_PROGRESS_1, rows)

    def test_matches_recalculation_on_edges(self, *_mocks):
        cases = [
            (Request.STATUS_PROGRESS_2, []),
            (Request.STATUS_DELETED, [(1, SERIAL, REJECTED)]),
            (Request.STATUS_PAYED, [(1, PAYMENT, PENDING)]),
            (Request.STATUS_APPROVED, [(1, SERIAL, APPROVED)]),
            (Request.STATUS_PROGRESS_3, [(1, SERIAL, APPROVED), (2, SERIAL, PENDING), (2, SERIAL, APPROVED)]),
            (Request.STATUS_PROGRESS_1, [(7, SERIAL, PENDING)]),
            (Request.STATUS_REJECTED, [(1, PAYMENT, APPROVED), (2, PAYMENT, CANCELED)]),
        ]
        for status, rows in cases:
            with self.subTest(status=status, rows=rows):
                self._assert_twin(status, rows)


# ---------------------------------------------------------------------------
# set status
# ---------------------------------------------------------------------------

class SetStatusPlanTests(_StatusTestBase):
    def test_reason_is_required(self):
        req, _ = self._chain()
        self._assert_refused(
            "reason_required",
            lambda: plan_set_status(tenant=self.tenant, request_obj=req, status="PAYED", reason="  "),
        )

    def test_draft_and_unknown_statuses_are_refused(self):
        req, _ = self._chain()
        for status in ("DRAFT", "6", ""):
            with self.subTest(status=status):
                self._assert_refused(
                    "status_not_supported",
                    lambda: plan_set_status(tenant=self.tenant, request_obj=req, status=status, reason="r"),
                )

    def test_return_to_step_two_resets_this_and_following_steps(self):
        req, rows = self._chain(
            status=Request.STATUS_PAYED, decisions=(APPROVED, APPROVED, APPROVED), payed_at=PAYED_AT,
            expense_year=DAY.year,
        )

        plan = plan_set_status(tenant=self.tenant, request_obj=req, status="2", reason="re-approve")
        apply_status_plan(tenant=self.tenant, plan=plan)

        self.assertEqual(self._fresh(req).status, Request.STATUS_PROGRESS_2)
        self.assertEqual(self._decisions(req), [APPROVED, PENDING, PENDING])
        self.assertIsNotNone(Approval.objects.get(pk=rows[0].pk).decided_at)
        self.assertIsNone(Approval.objects.get(pk=rows[1].pk).decided_at)
        self.assertIsNone(Approval.objects.get(pk=rows[2].pk).decided_at)
        self.assertEqual(Approval.objects.filter(request=req).count(), 3)
        self.assertTrue(any("Payroll" in w for w in plan.warnings))
        self.assertTrue(any("Dividends" in w for w in plan.warnings))
        self.assertTrue(any("Cash withdrawals" in w for w in plan.warnings))

    def test_closing_status_cancels_pending(self):
        req, _ = self._chain(status=Request.STATUS_PROGRESS_2, decisions=(APPROVED, PENDING, PENDING))

        plan = plan_set_status(tenant=self.tenant, request_obj=req, status="REJECTED", reason="duplicate")
        apply_status_plan(tenant=self.tenant, plan=plan)

        self.assertEqual(self._fresh(req).status, Request.STATUS_REJECTED)
        self.assertEqual(self._decisions(req), [APPROVED, CANCELED, CANCELED])

    def test_payed_fills_empty_dates_only(self):
        req, _ = self._chain(status=Request.STATUS_APPROVED, decisions=(APPROVED, APPROVED, PENDING))
        plan = plan_set_status(tenant=self.tenant, request_obj=req, status="PAYED", reason="paid by hand")
        apply_status_plan(tenant=self.tenant, plan=plan)
        stored = self._fresh(req)
        today = timezone.localdate()
        self.assertEqual(stored.payed_at, today.year * 10000 + today.month * 100 + today.day)
        self.assertEqual((stored.expense_year, stored.expense_month, stored.expense_day), (today.year, today.month, today.day))

        kept, _ = self._chain(status=Request.STATUS_APPROVED, payed_at=PAYED_AT, expense_year=2025, expense_month=2, expense_day=3)
        plan = plan_set_status(tenant=self.tenant, request_obj=kept, status="PAYED", reason="paid by hand")
        self.assertEqual([c["field"] for c in plan.field_changes], ["status"])

    def test_deleted_request_can_get_a_status_back(self):
        req, _ = self._chain()
        Request.all_objects.filter(pk=req.pk).update(status=Request.STATUS_DELETED)

        plan = plan_set_status(tenant=self.tenant, request_obj=self._fresh(req), status="1", reason="restore")
        apply_status_plan(tenant=self.tenant, plan=plan)

        self.assertTrue(Request.objects.filter(pk=req.pk, status=Request.STATUS_PROGRESS_1).exists())

    def test_link_is_removed_only_with_unlink(self):
        req, expense = self._linked_paid()

        plan = plan_set_status(tenant=self.tenant, request_obj=req, status="APPROVED", reason="not paid yet")
        self.assertNotIn("expense_ref_id", plan.request_updates)
        self.assertIsNone(plan.diff()["expense_link"])

        plan = plan_set_status(tenant=self.tenant, request_obj=req, status="APPROVED", reason="not paid yet", unlink=True)
        apply_status_plan(tenant=self.tenant, plan=plan)
        stored = self._fresh(req)
        self.assertEqual((stored.expense_id, stored.expense_ref_id, stored.expense_ref_target), (None, None, None))
        self.assertEqual(plan.diff()["expense_link"]["before"][1], expense.id)

    def test_unlink_without_link_is_refused(self):
        req, _ = self._chain()
        self._assert_refused(
            "no_expense_link",
            lambda: plan_set_status(tenant=self.tenant, request_obj=req, status="2", reason="r", unlink=True),
        )

    def test_mutation_guard_is_not_bypassed(self):
        snapshot = _snapshot_registry_for_tests()
        self.addCleanup(_restore_registry_for_tests, snapshot)
        register_request_mutation_guard(lambda request_obj, attrs: "locked by test" if "status" in attrs else None)
        req, _ = self._chain()

        with self.assertRaisesMessage(ValidationError, "locked by test"):
            plan_set_status(tenant=self.tenant, request_obj=req, status="REJECTED", reason="r")

    def test_same_status_is_nothing_to_change(self):
        req, _ = self._chain()
        with self.assertRaisesMessage(ValueError, "Nothing to change"):
            plan_set_status(tenant=self.tenant, request_obj=req, status="1", reason="r")

    def test_deleted_is_left_to_delete_request(self):
        req, _ = self._linked_paid()
        with self.assertRaisesMessage(RequestEditRefused, "use delete_request"):
            plan_set_status(tenant=self.tenant, request_obj=req, status="DELETED", reason="duplicate")

    def _assert_waits_for_payment(self, req, plan):
        apply_status_plan(tenant=self.tenant, plan=plan)
        self.assertFalse([w for w in plan.warnings if "lead to status" in w], plan.warnings)
        self.assertEqual(self._fresh(req).status, Request.STATUS_APPROVED)
        rows = list(Approval.objects.filter(request=req).order_by("step"))
        self.assertEqual(
            derive_status_from_approvals(current_status=Request.STATUS_APPROVED, approvals=rows),
            Request.STATUS_APPROVED,
        )
        self.assertEqual((rows[2].decision, rows[2].decided_at), (PENDING, None))

    def test_approved_from_a_step_keeps_the_payment_step_pending(self):
        req, _ = self._chain(status=Request.STATUS_PROGRESS_2, decisions=(APPROVED, PENDING, PENDING))

        plan = plan_set_status(tenant=self.tenant, request_obj=req, status="APPROVED", reason="approved by phone")

        self._assert_waits_for_payment(req, plan)
        self.assertEqual(self._decisions(req), [APPROVED, CANCELED, PENDING])

    def test_approved_from_payed_puts_the_payment_step_back_to_pending(self):
        req, _ = self._chain(
            status=Request.STATUS_PAYED, decisions=(APPROVED, APPROVED, APPROVED), payed_at=PAYED_AT,
            expense_year=DAY.year,
        )

        plan = plan_set_status(tenant=self.tenant, request_obj=req, status="APPROVED", reason="not paid yet")

        self._assert_waits_for_payment(req, plan)
        self.assertEqual(self._decisions(req), [APPROVED, APPROVED, PENDING])

    def test_return_to_step_after_earlier_rejection(self):
        req, _ = self._chain(status=Request.STATUS_REJECTED, decisions=(REJECTED, CANCELED, CANCELED))

        self._assert_refused(
            "status_inconsistent_with_approvals",
            lambda: plan_set_status(tenant=self.tenant, request_obj=req, status="2", reason="r", notify=True),
        )
        plan = plan_set_status(tenant=self.tenant, request_obj=req, status="2", reason="r")
        self.assertTrue(any("lead to status REJECTED" in w for w in plan.warnings), plan.warnings)

    def test_payed_and_rejected_warn_about_a_suppressed_payment_step(self):
        req, _ = self._chain(status=Request.STATUS_APPROVED, decisions=(APPROVED, APPROVED, PENDING))
        with patch(
            "apps.modules.requests.admin_request_status.payment_step_suppression_reason", return_value="payroll pays"
        ):
            for status in ("PAYED", "REJECTED"):
                with self.subTest(status=status):
                    plan = plan_set_status(tenant=self.tenant, request_obj=req, status=status, reason="r")
                    self.assertTrue(any("payroll pays" in w for w in plan.warnings), plan.warnings)
            plan = plan_set_status(tenant=self.tenant, request_obj=req, status="2", reason="r")
            self.assertFalse(any("payroll pays" in w for w in plan.warnings), plan.warnings)


# ---------------------------------------------------------------------------
# approval decision
# ---------------------------------------------------------------------------

def _recorder(calls):
    def handler(*, request_obj):
        calls.append(request_obj.pk)

    handler.__name__ = "recording_handler"
    return handler


class ApprovalDecisionPlanTests(_StatusTestBase):
    def _plan(self, req, step, decision, **kwargs):
        return plan_approval_decision(tenant=self.tenant, request_obj=self._fresh(req), step=step, decision=decision, **kwargs)

    def test_notify_false_payed_and_rejected_run_no_handlers(self):
        payed_calls, rejected_calls = [], []
        with patch.object(status_events, "REQUEST_PAYED_EVENT_HANDLERS", (_recorder(payed_calls),)), \
                patch.object(status_events, "REQUEST_REJECTED_EVENT_HANDLERS", (_recorder(rejected_calls),)):
            paid, _ = self._chain(status=Request.STATUS_APPROVED, decisions=(APPROVED, APPROVED, PENDING))
            plan = self._plan(paid, 3, APPROVED)
            apply_status_plan(tenant=self.tenant, plan=plan)
            self.assertEqual(self._fresh(paid).status, Request.STATUS_PAYED)
            self.assertIsNotNone(self._fresh(paid).payed_at)
            self.assertTrue(any(h.endswith("recording_handler") for h in plan.handlers))

            rejected, _ = self._chain(status=Request.STATUS_PROGRESS_2, decisions=(APPROVED, PENDING, PENDING))
            plan = self._plan(rejected, 2, REJECTED)
            apply_status_plan(tenant=self.tenant, plan=plan)
            self.assertEqual(self._fresh(rejected).status, Request.STATUS_REJECTED)

        self.assertEqual((payed_calls, rejected_calls), ([], []))

    def test_skipped_handlers_include_payroll_revert(self):
        req, _ = self._chain(status=Request.STATUS_PROGRESS_1)
        plan = self._plan(req, 1, REJECTED)
        self.assertTrue(any("revert_document_to_draft_on_reject" in h for h in plan.handlers), plan.handlers)

    def test_rejection_cancels_pending_and_marks_comment(self):
        req, rows = self._chain(status=Request.STATUS_PROGRESS_1)

        plan = self._plan(req, 1, REJECTED, comment="wrong vendor")
        apply_status_plan(tenant=self.tenant, plan=plan)

        self.assertEqual(self._decisions(req), [REJECTED, CANCELED, CANCELED])
        decided = Approval.objects.get(pk=rows[0].pk)
        self.assertTrue(decided.comment.startswith(APPROVAL_ASSISTANT_MARK))
        self.assertIn("wrong vendor", decided.comment)
        self.assertIsNotNone(decided.decided_at)

    def test_reopen_sets_pending_and_status_back(self):
        req, rows = self._chain(status=Request.STATUS_PROGRESS_2, decisions=(APPROVED, PENDING, PENDING))
        plan = self._plan(req, 1, PENDING)
        apply_status_plan(tenant=self.tenant, plan=plan)
        self.assertEqual(self._fresh(req).status, Request.STATUS_PROGRESS_1)
        self.assertIsNone(Approval.objects.get(pk=rows[0].pk).decided_at)

    def test_several_rows_need_approver(self):
        req, _ = self._chain()
        self._approval(req, 1, approver=self.approver2)
        self._assert_refused("approver_required", lambda: self._plan(req, 1, APPROVED))
        plan = self._plan(req, 1, APPROVED, approver_user_id=self.approver2.id)
        self.assertEqual(plan.approver_user_id, self.approver2.id)

    def test_deleted_request_is_refused(self):
        req, _ = self._chain()
        Request.all_objects.filter(pk=req.pk).update(status=Request.STATUS_DELETED)
        self._assert_refused("request_deleted", lambda: self._plan(req, 1, APPROVED))

    def test_notify_supports_approved_and_rejected_only(self):
        req, _ = self._chain(decisions=(APPROVED, PENDING, PENDING), status=Request.STATUS_PROGRESS_2)
        for decision in (PENDING, CANCELED):
            with self.subTest(decision=decision):
                self._assert_refused("notify_not_supported", lambda: self._plan(req, 1, decision, notify=True))

    def test_notify_plan_writes_nothing(self):
        req, rows = self._chain()
        plan = self._plan(req, 1, APPROVED, notify=True)
        self.assertTrue(plan.deferred)
        apply_status_plan(tenant=self.tenant, plan=plan)
        self.assertEqual(self._decisions(req), [PENDING, PENDING, PENDING])
        self.assertEqual(plan.status_after, Request.STATUS_PROGRESS_2)

    def test_notify_precheck_codes(self):
        not_pending, _ = self._chain(decisions=(APPROVED, PENDING, PENDING), status=Request.STATUS_PROGRESS_2)
        self._assert_refused("approval_not_pending", lambda: self._plan(not_pending, 1, REJECTED, notify=True))

        inactive_step, _ = self._chain()
        self._assert_refused("step_not_active", lambda: self._plan(inactive_step, 2, APPROVED, notify=True))

        notification = self._request()
        self._approval(notification, 1, NOTIFICATION)
        self._assert_refused("notification_step", lambda: self._plan(notification, 1, APPROVED, notify=True))

        payment, _ = self._chain(decisions=(APPROVED, APPROVED, PENDING), status=Request.STATUS_APPROVED)
        with patch(
            "apps.modules.requests.admin_request_status.payment_step_suppression_reason", return_value="payroll pays"
        ):
            self._assert_refused("payment_step_suppressed", lambda: self._plan(payment, 3, APPROVED, notify=True))

        gone, _ = self._chain()
        TenantMembership.objects.filter(user=self.approver, tenant=self.tenant).update(is_active=False)
        self._assert_refused("approver_inactive", lambda: self._plan(gone, 1, APPROVED, notify=True))

    def test_notify_rejection_hits_the_guard(self):
        snapshot = _snapshot_registry_for_tests()
        self.addCleanup(_restore_registry_for_tests, snapshot)
        register_request_mutation_guard(
            lambda request_obj, attrs: "collected into investment" if attrs.get("status") == Request.STATUS_REJECTED else None
        )
        req, _ = self._chain()
        with self.assertRaisesMessage(ValidationError, "collected into investment"):
            self._plan(req, 1, REJECTED, notify=True)

    def _rejected_on_step_one(self):
        req, rows = self._chain(status=Request.STATUS_PROGRESS_1)
        apply_status_plan(tenant=self.tenant, plan=self._plan(req, 1, REJECTED))
        self.assertEqual(self._decisions(req), [REJECTED, CANCELED, CANCELED])
        return req, rows

    def test_lifting_a_rejection_puts_the_stopped_rows_back(self):
        for decision, status in ((APPROVED, Request.STATUS_PROGRESS_2), (PENDING, Request.STATUS_PROGRESS_1)):
            with self.subTest(decision=decision):
                req, rows = self._rejected_on_step_one()

                plan = self._plan(req, 1, decision)
                apply_status_plan(tenant=self.tenant, plan=plan)

                self.assertEqual(plan.status_after, status)
                self.assertEqual(self._fresh(req).status, status)
                self.assertEqual(self._decisions(req)[1:], [PENDING, PENDING])
                for row in rows[1:]:
                    stored = Approval.objects.get(pk=row.pk)
                    self.assertEqual((stored.decided_at, stored.comment), (None, None))
                self.assertEqual(plan.handlers, [])

    def test_lifting_a_rejection_that_would_end_in_payed_is_refused(self):
        # Rows cancelled by a status set by hand carry no rejection mark and stay cancelled.
        req, _ = self._chain(status=Request.STATUS_REJECTED, decisions=(REJECTED, CANCELED, CANCELED))

        self._assert_refused("status_inconsistent_with_approvals", lambda: self._plan(req, 1, APPROVED))
        self.assertEqual(self._fresh(req).status, Request.STATUS_REJECTED)

    def test_notify_false_payment_in_create_mode_warns_no_expense(self):
        from types import SimpleNamespace

        from apps.modules.requests.admin_request_status import PAYMENT_CREATE_MODE_SKIPPED_WARNING
        from apps.modules.requests.models import RequestApprovalStepConfig

        req, _ = self._chain(status=Request.STATUS_APPROVED, decisions=(APPROVED, APPROVED, PENDING))
        self.assertNotIn(PAYMENT_CREATE_MODE_SKIPPED_WARNING, self._plan(req, 3, APPROVED).warnings)
        create_mode = SimpleNamespace(payment_action_mode=RequestApprovalStepConfig.PAYMENT_ACTION_MODE_CREATE)
        with patch(
            "apps.modules.requests.admin_request_status.resolve_effective_payment_step_config_for_request",
            return_value=create_mode,
        ):
            self.assertIn(PAYMENT_CREATE_MODE_SKIPPED_WARNING, self._plan(req, 3, APPROVED).warnings)
            self.assertNotIn(PAYMENT_CREATE_MODE_SKIPPED_WARNING, self._plan(req, 3, APPROVED, notify=True).warnings)

    def test_confirm_refusals_get_codes(self):
        self.assertTrue(confirm_refusal_text(ApprovalDecisionAlreadyMade()).startswith("approval_not_pending"))
        self.assertTrue(confirm_refusal_text(PermissionDenied("x")).startswith("approver_inactive"))
        self.assertTrue(confirm_refusal_text(NotFound("x")).startswith("approval_not_found"))
        text = confirm_refusal_text(ValidationError({"detail": "guard says no"}))
        self.assertTrue(text.startswith("confirm_refused"))
        self.assertIn("guard says no", text)


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------

class DeletePlanTests(_StatusTestBase):
    def _drf_get(self):
        drf = DrfRequest(APIRequestFactory().get("/api/requests/"))
        drf.user = self.user
        drf.tenant = self.tenant
        drf._request.tenant = self.tenant
        return drf

    def test_delete_cancels_pending_unlinks_and_keeps_row(self):
        req, expense = self._linked_paid()
        self._approval(req, 1, PAYMENT, PENDING)

        plan = plan_delete_request(tenant=self.tenant, request_obj=req, reason="duplicate")
        self.assertEqual(plan.related["expense"]["id"], expense.id)
        self.assertTrue(any(f"#{expense.id}" in w for w in plan.warnings))
        apply_status_plan(tenant=self.tenant, plan=plan)

        self.assertFalse(Request.objects.filter(pk=req.pk).exists())
        stored = Request.all_objects.get(pk=req.pk)
        self.assertEqual(stored.status, Request.STATUS_DELETED)
        self.assertEqual((stored.expense_id, stored.expense_ref_id, stored.expense_ref_target), (None, None, None))
        self.assertEqual(self._decisions(req), [CANCELED])

    def test_portal_serializer_does_not_restore_link_of_deleted_request(self):
        from apps.modules.requests.serializers import PortalRequestSerializer

        req, _ = self._linked_paid()
        apply_status_plan(
            tenant=self.tenant, plan=plan_delete_request(tenant=self.tenant, request_obj=req, reason="duplicate")
        )

        PortalRequestSerializer(instance=self._fresh(req), context={"request": self._drf_get()}).data

        stored = self._fresh(req)
        self.assertEqual((stored.expense_ref_id, stored.expense_ref_target), (None, None))

    def test_already_deleted_is_refused(self):
        req, _ = self._chain()
        Request.all_objects.filter(pk=req.pk).update(status=Request.STATUS_DELETED)
        self._assert_refused(
            "request_already_deleted",
            lambda: plan_delete_request(tenant=self.tenant, request_obj=self._fresh(req), reason="r"),
        )

    def test_reason_is_required(self):
        req, _ = self._chain()
        self._assert_refused("reason_required", lambda: plan_delete_request(tenant=self.tenant, request_obj=req, reason=""))

    def test_payroll_document_request_is_refused(self):
        req = self._request(
            status=Request.STATUS_PAYED, payed_at=PAYED_AT, payment_type=Request.PAYMENT_TYPE_PAYROLL,
            expense_ref_id=7, expense_ref_target=Request.EXPENSE_REF_TARGET_PAYROLL,
        )

        self._assert_refused(
            "request_linked_to_payroll_or_investment",
            lambda: plan_delete_request(tenant=self.tenant, request_obj=req, reason="duplicate"),
        )
        stored = self._fresh(req)
        self.assertEqual(stored.status, Request.STATUS_PAYED)
        self.assertEqual((stored.expense_ref_id, stored.expense_ref_target), (7, Request.EXPENSE_REF_TARGET_PAYROLL))

    def test_investment_guard_refuses_delete(self):
        from apps.modules.investments.models import ProjectInvestment, ProjectInvestmentRequestLink

        req, _ = self._linked_paid()
        investment = ProjectInvestment.objects.create(
            tenant=self.tenant, date=DAY, amount=Decimal("10"), created_by=self.user
        )
        ProjectInvestmentRequestLink.objects.create(tenant=self.tenant, project_investment=investment, request=req)

        with self.assertRaises(ValidationError):
            plan_delete_request(tenant=self.tenant, request_obj=req, reason="duplicate")
        self.assertEqual(self._fresh(req).status, Request.STATUS_PAYED)
