"""
Tenant admin sets a request status, an approval decision or deletes a request, bypassing the
portal flow (MCP set_request_status, set_approval_decision, delete_request:
apps/mcp_server/tools/assistant_request_edits.py).

plan_* functions only read and raise RequestEditRefused (a ValueError whose message starts with
a stable code), ValueError or DRF errors of the mutation guards (check_request_mutation is
never bypassed); apply_status_plan writes with queryset.update() — no save(), no signals, no
approval routing, no PAYED / REJECTED hooks. External effects (routing, hooks, the regular
confirm_approval_by_id) are the caller's business, only on notify and only after commit.

- derive_status_from_approvals: a pure copy of the branches of
  approval_workflow._recalculate_request_status (a test keeps them equal).
- plan_set_status: a progress step 1-5, APPROVED, PAYED or REJECTED, from any status (DELETED
  included, through Request.all_objects); DELETED is refused (delete_request has its own limit
  and removes the expense link). PAYED / REJECTED cancel pending approvals; APPROVED cancels
  pending rows but the payment ones and puts the payment rows back to pending (the request
  waits for payment); a progress step 1-5 puts the decisions of that step and the following
  ones back to pending (decided_at=None), no new approval rows. With notify a progress step
  whose approvals lead elsewhere is refused (status_inconsistent_with_approvals). PAYED fills
  payed_at / expense_year/month/day when empty (as the recalculation does). The expense link
  is removed only with unlink.
- plan_approval_decision: one approval row of a step (approver_user_id when the step has
  several). notify=False writes the decision with the assistant mark in Approval.comment and
  recalculates the status from the approvals (REJECTED cancels the remaining pending rows) with
  no hooks; the skipped handlers are listed. Lifting the last rejection puts the rows that
  rejection stopped back to pending. notify=True writes nothing here: the caller runs
  confirm_approval_by_id after commit, so every condition of it is checked in advance with a
  stable code (approval_not_pending, approver_inactive, step_not_active, notification_step,
  payment_step_suppressed, the guard text for a rejection).
- plan_delete_request: status DELETED (nothing is removed), pending approvals cancelled, the
  expense link (expense_id + expense_ref_*) removed; the preview lists the expense that becomes
  "without a request" and the dependent records (payroll, investments, contracts, cash).

This module does not import apps.mcp_server.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.modules.requests import status_events
from apps.modules.requests.admin_request_edit import (
    RequestEditRefused,
    _ensure_not_deleted,
    _ensure_not_payroll_or_investment,
    _has_link,
    linked_expense_summary,
)
from apps.modules.requests.admin_request_state import PAYROLL_LINK_KEY, _json_value, capture_related, effective_expense_link
from apps.modules.requests.approval_config_resolver import resolve_effective_payment_step_config_for_request
from apps.modules.requests.approval_workflow import (
    _STOPPED_BY_OTHER_STEP_COMMENT,
    ApprovalDecisionAlreadyMade,
    _progress_step_from_status,
    _status_for_progress_step,
    min_pending_approval_step,
)
from apps.modules.requests.models import Approval, Request, RequestApprovalStepConfig
from apps.modules.requests.payment_step_guards import payment_step_suppression_reason
from apps.modules.requests.payment_type_policies import check_request_mutation
from apps.tenants.actor_access import is_active_tenant_actor

# Written into Approval.comment of a decision the assistant sets.
APPROVAL_ASSISTANT_MARK = "Решение поставлено помощником по команде владельца."

PROGRESS_STATUSES = (
    Request.STATUS_PROGRESS_1,
    Request.STATUS_PROGRESS_2,
    Request.STATUS_PROGRESS_3,
    Request.STATUS_PROGRESS_4,
    Request.STATUS_PROGRESS_5,
)
# Statuses that close the approval chain: pending rows are cancelled.
CLOSING_STATUSES = (
    Request.STATUS_APPROVED,
    Request.STATUS_PAYED,
    Request.STATUS_REJECTED,
    Request.STATUS_DELETED,
)
# DELETED goes through delete_request only (own limit, the expense link is removed).
SETTABLE_STATUSES = PROGRESS_STATUSES + (Request.STATUS_APPROVED, Request.STATUS_PAYED, Request.STATUS_REJECTED)
DECISIONS = (
    Approval.DECISION_APPROVED,
    Approval.DECISION_REJECTED,
    Approval.DECISION_PENDING,
    Approval.DECISION_CANCELED,
)
NOTIFY_DECISIONS = (Approval.DECISION_APPROVED, Approval.DECISION_REJECTED)
LINK_CLEARED = {"expense_id": None, "expense_ref_id": None, "expense_ref_target": None}

STATUS_DERIVED_WARNING = (
    "The approvals of the request lead to status {derived}, not {status}: the next approval "
    "recalculation (a decision in Telegram or the portal) may move the request there."
)
PAID_REVERSAL_WARNINGS = (
    "Cash: cash expenses, cash desk messages and transfers made on payment stay; check the cash register by hand.",
    "Bank: the bank expense stays; it is still linked to the request unless unlink is passed.",
    "Payroll: a payroll document paid by this request keeps its paid state.",
    "Investments: investment records collected from this request stay.",
    "Dividends: dividend payouts recorded on payment stay.",
    "Cash withdrawals: withdrawal receipts made on payment stay.",
)
PAYMENT_SUPPRESSED_WARNING = (
    "The payment step of this request is closed by another module ({reason}); a direct decision "
    "bypasses it."
)
PAYMENT_CREATE_MODE_EFFECT = (
    "A payment step in 'create' mode creates the expense record for the payment (as in Telegram)."
)
PAYMENT_CREATE_MODE_SKIPPED_WARNING = (
    "The payment step is in 'create' mode: with notify=false the expense record is NOT created; "
    "create or link it by hand."
)
DELETE_EXPENSE_WARNING = "The expense {label} becomes 'without a request'."
DELETE_RELATED_WARNING = "Records of other modules stay on the deleted request: {items}."


# ---------------------------------------------------------------------------
# Status from approvals
# ---------------------------------------------------------------------------

def _rows(approvals: Iterable) -> list[tuple[int, str, str]]:
    rows = []
    for item in approvals:
        if isinstance(item, (tuple, list)):
            step, step_type, decision = item
        elif isinstance(item, dict):
            step, step_type, decision = item["step"], item["step_type"], item["decision"]
        else:
            step, step_type, decision = item.step, item.step_type, item.decision
        rows.append((int(step), step_type, decision))
    return rows


def derive_status_from_approvals(*, current_status: str, approvals: Iterable) -> str:
    """The status _recalculate_request_status would give, without writing anything.

    approvals: Approval rows, dicts or (step, step_type, decision) tuples.
    """
    if current_status == Request.STATUS_DELETED:
        return current_status
    rows = _rows(approvals)
    if not rows:
        return current_status
    if any(decision == Approval.DECISION_REJECTED for _, _, decision in rows):
        return Request.STATUS_REJECTED
    pending = [(step, step_type) for step, step_type, decision in rows if decision == Approval.DECISION_PENDING]
    if pending:
        if all(step_type == Approval.STEP_TYPE_PAYMENT for _, step_type in pending):
            return Request.STATUS_APPROVED
        return _status_for_progress_step(min(step for step, _ in pending)) or current_status
    if any(step_type == Approval.STEP_TYPE_PAYMENT for _, step_type, _ in rows):
        return Request.STATUS_PAYED
    return Request.STATUS_APPROVED


def handlers_for_status(status: str) -> list[str]:
    """Registered PAYED / REJECTED handlers ("module.function") a status change would run."""
    if status == Request.STATUS_PAYED:
        handlers = status_events.REQUEST_PAYED_EVENT_HANDLERS
    elif status == Request.STATUS_REJECTED:
        handlers = status_events.REQUEST_REJECTED_EVENT_HANDLERS
    else:
        return []
    return [
        f"{getattr(h, '__module__', '')}.{getattr(h, '__name__', repr(h))}".lstrip(".")
        for h in handlers
    ]


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------

@dataclass
class ApprovalChange:
    approval_id: int
    step: int
    step_type: str
    before: str
    after: str
    set_comment: bool = False
    comment: str | None = None

    def updates(self, now) -> dict[str, Any]:
        values: dict[str, Any] = {
            "decision": self.after,
            "decided_at": None if self.after == Approval.DECISION_PENDING else now,
        }
        if self.set_comment:
            values["comment"] = self.comment
        return values

    def as_diff(self) -> dict[str, Any]:
        item = {
            "approval_id": self.approval_id,
            "step": self.step,
            "step_type": self.step_type,
            "before": self.before,
            "after": self.after,
        }
        if self.set_comment:
            item["comment"] = self.comment
        return item


@dataclass
class StatusPlan:
    request_id: int
    status_before: str
    status_after: str
    # attname -> new value for queryset.update() (status included when it changes)
    request_updates: dict[str, Any] = field(default_factory=dict)
    # [{"field", "before", "after"}] of request_updates, JSON-safe
    field_changes: list[dict[str, Any]] = field(default_factory=list)
    approval_changes: list[ApprovalChange] = field(default_factory=list)
    link_before: tuple = (None, None, None)
    unlink: bool = False
    warnings: list[str] = field(default_factory=list)
    related: dict[str, Any] = field(default_factory=dict)
    # PAYED / REJECTED handlers that run only with notify (notify=False skips them)
    handlers: list[str] = field(default_factory=list)
    notify_effects: list[str] = field(default_factory=list)
    # set_approval_decision with notify=True: nothing is written here, the caller runs
    # confirm_approval_by_id after commit with these values.
    deferred: bool = False
    approval_id: int | None = None
    approver_user_id: int | None = None
    decision: str = ""
    approval_comment: str = ""

    def diff(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "status": {"before": self.status_before, "after": self.status_after},
            "fields": [c for c in self.field_changes if c["field"] != "status"],
            "approvals": [c.as_diff() for c in self.approval_changes],
            "expense_link": (
                {"before": list(self.link_before), "after": [None, None, None]} if self.unlink else None
            ),
            "deferred_decision": self.deferred,
        }

    def lines(self) -> list[tuple[str, Any, Any]]:
        """(field, before, after) for the comment."""
        lines: list[tuple[str, Any, Any]] = [
            (c["field"], c["before"], c["after"]) for c in self.field_changes if c["field"] not in LINK_CLEARED
        ]
        if self.approval_changes:
            lines.append((
                "approvals",
                ", ".join(f"этап {c.step} #{c.approval_id} {c.before}" for c in self.approval_changes),
                ", ".join(f"этап {c.step} #{c.approval_id} {c.after}" for c in self.approval_changes),
            ))
        return lines


def _ensure_tenant(request_obj: Request, tenant) -> None:
    if request_obj.tenant_id != tenant.id:
        raise ValueError(f"Request {request_obj.pk} not found in this tenant")


def _require_reason(reason: str) -> str:
    clean = (reason or "").strip()
    if not clean:
        raise RequestEditRefused("reason_required", "a reason is required")
    return clean


def _set_field(plan: StatusPlan, request_obj: Request, attname: str, value: Any) -> None:
    before = getattr(request_obj, attname)
    if before == value:
        return
    plan.request_updates[attname] = value
    plan.field_changes.append({"field": attname, "before": _json_value(before), "after": _json_value(value)})


def _set_status(plan: StatusPlan, request_obj: Request, status: str) -> None:
    plan.status_after = status
    _set_field(plan, request_obj, "status", status)
    if status == Request.STATUS_PAYED:
        today = timezone.localdate()
        if request_obj.payed_at is None:
            _set_field(plan, request_obj, "payed_at", today.year * 10000 + today.month * 100 + today.day)
        if request_obj.expense_year is None:
            _set_field(plan, request_obj, "expense_year", today.year)
            _set_field(plan, request_obj, "expense_month", today.month)
            _set_field(plan, request_obj, "expense_day", today.day)


def _plan_unlink(plan: StatusPlan, request_obj: Request) -> None:
    plan.unlink = True
    for attname, value in LINK_CLEARED.items():
        _set_field(plan, request_obj, attname, value)


def _approvals(request_obj: Request) -> list[Approval]:
    return list(Approval.objects.filter(request_id=request_obj.pk).order_by("step", "id"))


def _change(approval: Approval, after: str, **extra) -> ApprovalChange:
    return ApprovalChange(
        approval_id=approval.pk,
        step=approval.step,
        step_type=approval.step_type,
        before=approval.decision,
        after=after,
        **extra,
    )


def _resulting_rows(approvals: list[Approval], changes: list[ApprovalChange]) -> list[tuple[int, str, str]]:
    after = {c.approval_id: c.after for c in changes}
    return [(a.step, a.step_type, after.get(a.pk, a.decision)) for a in approvals]


def related_entities(*, tenant, request_obj: Request, link: tuple | None = None) -> dict[str, Any]:
    """What hangs on the request: the linked expense, payroll, investments, contract, cash records."""
    link = link if link is not None else effective_expense_link(request_obj=request_obj, tenant=tenant)
    return {
        "expense_link": list(link),
        "expense": linked_expense_summary(tenant, link),
        PAYROLL_LINK_KEY: link[2] == Request.EXPENSE_REF_TARGET_PAYROLL
        or request_obj.expense_ref_target == Request.EXPENSE_REF_TARGET_PAYROLL,
        "contract_id": request_obj.contract_ref_id,
        **capture_related(request_id=request_obj.pk),
    }


def _related_items(related: dict[str, Any]) -> str:
    items = [
        f"{key} {ids}" for key, ids in related.items()
        if isinstance(ids, list) and key != "expense_link" and ids
    ]
    if related.get(PAYROLL_LINK_KEY):
        items.append("payroll document")
    if related.get("contract_id"):
        items.append(f"contract #{related['contract_id']}")
    return ", ".join(items)


def paid_reversal_warnings(related: dict[str, Any]) -> list[str]:
    warnings = list(PAID_REVERSAL_WARNINGS)
    items = _related_items(related)
    if items:
        warnings.append(f"Records on this request now: {items}.")
    return warnings


def status_notify_effects(status: str) -> list[str]:
    """What notify=True does after commit for a request now in `status`."""
    effects = []
    if status not in (Request.STATUS_PAYED, Request.STATUS_REJECTED):
        effects.append(
            "Approval routing (as after a decision in Telegram): existing cards of the current step are "
            "refreshed, new cards go only to approval rows that have no card yet."
        )
    else:
        effects.append("Existing Telegram cards are refreshed.")
    effects.extend(f"Status handler runs once: {name}" for name in handlers_for_status(status))
    return effects


# ---------------------------------------------------------------------------
# set_request_status
# ---------------------------------------------------------------------------

def _status_approval_changes(approvals: list[Approval], status: str) -> list[ApprovalChange]:
    if status == Request.STATUS_APPROVED:
        # APPROVED = only the payment step is left: payment rows wait (again), the rest is closed.
        changes = []
        for a in approvals:
            is_payment = a.step_type == Approval.STEP_TYPE_PAYMENT
            if is_payment and a.decision != Approval.DECISION_PENDING:
                changes.append(_change(a, Approval.DECISION_PENDING))
            elif not is_payment and a.decision == Approval.DECISION_PENDING:
                changes.append(_change(a, Approval.DECISION_CANCELED))
        return changes
    if status in CLOSING_STATUSES:
        return [_change(a, Approval.DECISION_CANCELED) for a in approvals if a.decision == Approval.DECISION_PENDING]
    step = _progress_step_from_status(status)
    return [
        _change(a, Approval.DECISION_PENDING)
        for a in approvals
        if a.step >= step and a.decision != Approval.DECISION_PENDING
    ]

def plan_set_status(
    *, tenant, request_obj: Request, status: str, reason: str, unlink: bool = False, notify: bool = False
) -> StatusPlan:
    """What setting a status would write; raises RequestEditRefused / ValueError / DRF ValidationError."""
    _ensure_tenant(request_obj, tenant)
    _require_reason(reason)
    status = str(status or "").strip().upper()
    if status == Request.STATUS_DELETED:
        raise RequestEditRefused("status_not_supported", "DELETED: use delete_request")
    if status not in SETTABLE_STATUSES:
        raise RequestEditRefused(
            "status_not_supported", f"{status or '(empty)'} (allowed: {', '.join(SETTABLE_STATUSES)})"
        )
    if status == request_obj.status:
        raise ValueError(f"Nothing to change: request {request_obj.pk} already has status {status}")

    link_before = effective_expense_link(request_obj=request_obj, tenant=tenant)
    attrs: dict[str, Any] = {"status": status}
    if unlink:
        _ensure_not_payroll_or_investment(request_obj, link_before)
        if not _has_link(link_before) and request_obj.expense_ref_id is None:
            raise RequestEditRefused("no_expense_link", f"request {request_obj.pk} has no expense link")
        attrs.update(LINK_CLEARED)
    check_request_mutation(request_obj=request_obj, attrs=dict(attrs))

    plan = StatusPlan(
        request_id=request_obj.pk, status_before=request_obj.status, status_after=status, link_before=link_before
    )
    _set_status(plan, request_obj, status)
    if unlink:
        _plan_unlink(plan, request_obj)

    approvals = _approvals(request_obj)
    plan.approval_changes = _status_approval_changes(approvals, status)
    if approvals:
        derived = derive_status_from_approvals(
            current_status=status, approvals=_resulting_rows(approvals, plan.approval_changes)
        )
        if derived != status:
            if notify and status in PROGRESS_STATUSES:
                # Cards of step N would go out and the first decision would move the request to
                # `derived` again (running its handlers once more).
                raise RequestEditRefused(
                    "status_inconsistent_with_approvals",
                    f"the approvals of request {request_obj.pk} lead to status {derived}, not {status}; "
                    "fix the decisions first (set_approval_decision) or pass notify=false",
                )
            plan.warnings.append(STATUS_DERIVED_WARNING.format(derived=derived, status=status))
    if status in (Request.STATUS_PAYED, Request.STATUS_REJECTED):
        suppressed = payment_step_suppression_reason(request_obj=request_obj)
        if suppressed:
            plan.warnings.append(PAYMENT_SUPPRESSED_WARNING.format(reason=suppressed))

    plan.related = related_entities(tenant=tenant, request_obj=request_obj, link=link_before)
    if request_obj.status == Request.STATUS_PAYED and status != Request.STATUS_PAYED:
        plan.warnings.extend(paid_reversal_warnings(plan.related))
    plan.handlers = handlers_for_status(status)
    plan.notify_effects = status_notify_effects(status)
    return plan


# ---------------------------------------------------------------------------
# set_approval_decision
# ---------------------------------------------------------------------------

def approval_comment(comment: str = "") -> str:
    clean = (comment or "").strip()
    return f"{APPROVAL_ASSISTANT_MARK} {clean}" if clean else APPROVAL_ASSISTANT_MARK


def _pick_approval(request_obj: Request, step: int, approver_user_id: int | None) -> Approval:
    rows = list(
        Approval.objects.filter(request_id=request_obj.pk, step=int(step)).select_related("approver_user").order_by("id")
    )
    if approver_user_id:
        rows = [r for r in rows if r.approver_user_id == int(approver_user_id)]
    if not rows:
        raise RequestEditRefused(
            "approval_not_found", f"request {request_obj.pk} has no approval on step {step}"
            + (f" for user {approver_user_id}" if approver_user_id else "")
        )
    if len(rows) > 1:
        raise RequestEditRefused(
            "approver_required",
            f"step {step} has several approval rows (approvers {sorted({r.approver_user_id for r in rows})}); "
            "pass approver_user_id",
        )
    return rows[0]


def precheck_confirm_approval(*, tenant, request_obj: Request, approval: Approval, decision: str) -> None:
    """Every refusal of confirm_approval_by_id in advance, with a stable code (the guard text as is)."""
    if not is_active_tenant_actor(user=approval.approver_user, tenant=tenant):
        raise RequestEditRefused(
            "approver_inactive", f"approver of approval {approval.pk} is no longer an active member of this company"
        )
    if approval.decision != Approval.DECISION_PENDING:
        raise RequestEditRefused(
            "approval_not_pending", f"approval {approval.pk} is already {approval.decision}"
        )
    active_step = min_pending_approval_step(request_id=request_obj.pk)
    if active_step is None or approval.step != active_step:
        raise RequestEditRefused(
            "step_not_active", f"step {approval.step} is not active (active step: {active_step or 'none'})"
        )
    if approval.step_type == Approval.STEP_TYPE_NOTIFICATION:
        raise RequestEditRefused(
            "notification_step", "a notification step is confirmed automatically when its message is sent"
        )
    if approval.step_type == Approval.STEP_TYPE_PAYMENT:
        reason = payment_step_suppression_reason(request_obj=request_obj)
        if reason:
            raise RequestEditRefused("payment_step_suppressed", reason)
    if decision == Approval.DECISION_REJECTED:
        check_request_mutation(request_obj=request_obj, attrs={"status": Request.STATUS_REJECTED})


def _detail_text(detail: Any) -> str:
    if isinstance(detail, dict):
        return "; ".join(_detail_text(value) for value in detail.values())
    if isinstance(detail, (list, tuple)):
        return "; ".join(_detail_text(value) for value in detail)
    return str(detail)


def confirm_refusal_text(exc: Exception) -> str:
    """A refusal of confirm_approval_by_id as "<code>: <detail>" (other exceptions: their text)."""
    if isinstance(exc, ApprovalDecisionAlreadyMade):
        return f"approval_not_pending: {_detail_text(exc.detail)}"
    if isinstance(exc, PermissionDenied):
        return f"approver_inactive: {_detail_text(exc.detail)}"
    if isinstance(exc, NotFound):
        return f"approval_not_found: {_detail_text(exc.detail)}"
    if isinstance(exc, ValidationError):
        return f"confirm_refused: {_detail_text(exc.detail)}"
    return str(exc) or type(exc).__name__


def _payment_create_mode(request_obj: Request, approval: Approval) -> bool:
    """Whether confirm_approval_by_id creates the expense when this payment row is approved."""
    if approval.step_type != Approval.STEP_TYPE_PAYMENT:
        return False
    step_cfg = resolve_effective_payment_step_config_for_request(
        request_obj=request_obj, step=approval.step, step_type=approval.step_type
    )
    return bool(step_cfg) and step_cfg.payment_action_mode == RequestApprovalStepConfig.PAYMENT_ACTION_MODE_CREATE


def _lifted_rejection_changes(approvals: list[Approval], main: ApprovalChange) -> list[ApprovalChange]:
    """Rows a rejection stopped go back to pending once no rejection is left (as before it)."""
    rows = _resulting_rows(approvals, [main])
    if any(decision == Approval.DECISION_REJECTED for _, _, decision in rows):
        return []
    return [
        _change(a, Approval.DECISION_PENDING, set_comment=True, comment=None)
        for a in approvals
        if a.pk != main.approval_id
        and a.decision == Approval.DECISION_CANCELED
        and a.comment == _STOPPED_BY_OTHER_STEP_COMMENT
    ]


def plan_approval_decision(
    *,
    tenant,
    request_obj: Request,
    step: int,
    decision: str,
    approver_user_id: int | None = None,
    comment: str = "",
    notify: bool = False,
) -> StatusPlan:
    """What setting one approval decision would do; raises RequestEditRefused / ValueError / DRF errors."""
    _ensure_not_deleted(request_obj)
    _ensure_tenant(request_obj, tenant)
    decision = str(decision or "").strip().lower()
    if decision not in DECISIONS:
        raise ValueError(f"decision must be one of: {', '.join(DECISIONS)}")
    if notify and decision not in NOTIFY_DECISIONS:
        raise RequestEditRefused(
            "notify_not_supported", "notify=true works only for approved / rejected (the regular Telegram path)"
        )
    approval = _pick_approval(request_obj, step, approver_user_id)
    if approval.decision == decision:
        raise ValueError(f"Nothing to change: approval {approval.pk} is already {decision}")

    approvals = _approvals(request_obj)
    mark = approval_comment(comment)
    plan = StatusPlan(
        request_id=request_obj.pk,
        status_before=request_obj.status,
        status_after=request_obj.status,
        link_before=effective_expense_link(request_obj=request_obj, tenant=tenant),
        approval_id=approval.pk,
        approver_user_id=approval.approver_user_id,
        decision=decision,
        approval_comment=mark,
    )
    main = _change(approval, decision, set_comment=True, comment=mark)
    plan.approval_changes = [main]
    if not notify and approval.decision == Approval.DECISION_REJECTED:
        plan.approval_changes.extend(_lifted_rejection_changes(approvals, main))
    derived = derive_status_from_approvals(
        current_status=request_obj.status, approvals=_resulting_rows(approvals, plan.approval_changes)
    )
    if (
        not notify
        and approval.decision == Approval.DECISION_REJECTED
        and derived == Request.STATUS_PAYED
        and request_obj.status != Request.STATUS_PAYED
    ):
        # Rows cancelled not by the rejection itself (e.g. by a status set by hand) stay
        # cancelled, and the chain would end in PAYED with nothing paid.
        raise RequestEditRefused(
            "status_inconsistent_with_approvals",
            f"lifting the rejection of approval {approval.pk} leaves no pending step and would make request "
            f"{request_obj.pk} PAYED; return it to a step with set_request_status instead",
        )

    if notify:
        precheck_confirm_approval(tenant=tenant, request_obj=request_obj, approval=approval, decision=decision)
        plan.deferred = True
        plan.status_after = derived
        plan.notify_effects = [
            "The decision goes through the regular Telegram path (confirm_approval_by_id) after commit: "
            "status recalculation, approval routing and new cards of the next step.",
            *(f"Status handler runs once: {name}" for name in handlers_for_status(derived)),
        ]
        if decision == Approval.DECISION_APPROVED and _payment_create_mode(request_obj, approval):
            plan.notify_effects.append(PAYMENT_CREATE_MODE_EFFECT)
        return plan

    if derived == Request.STATUS_REJECTED:
        # As the recalculation does: nothing pending stays after a rejection.
        plan.approval_changes.extend(
            _change(a, Approval.DECISION_CANCELED, set_comment=True, comment=_STOPPED_BY_OTHER_STEP_COMMENT)
            for a in approvals
            if a.pk != approval.pk and a.decision == Approval.DECISION_PENDING
        )
    if derived != request_obj.status:
        check_request_mutation(request_obj=request_obj, attrs={"status": derived})
        _set_status(plan, request_obj, derived)
        plan.handlers = handlers_for_status(derived)
    if approval.step_type == Approval.STEP_TYPE_PAYMENT:
        reason = payment_step_suppression_reason(request_obj=request_obj)
        if reason:
            plan.warnings.append(PAYMENT_SUPPRESSED_WARNING.format(reason=reason))
    if decision == Approval.DECISION_APPROVED and _payment_create_mode(request_obj, approval):
        plan.warnings.append(PAYMENT_CREATE_MODE_SKIPPED_WARNING)
    if request_obj.status == Request.STATUS_PAYED and derived != Request.STATUS_PAYED:
        plan.related = related_entities(tenant=tenant, request_obj=request_obj, link=plan.link_before)
        plan.warnings.extend(paid_reversal_warnings(plan.related))
    return plan


# ---------------------------------------------------------------------------
# delete_request
# ---------------------------------------------------------------------------

def plan_delete_request(*, tenant, request_obj: Request, reason: str) -> StatusPlan:
    """Status DELETED, pending approvals cancelled, expense link removed; nothing is removed."""
    _ensure_tenant(request_obj, tenant)
    _require_reason(reason)
    if request_obj.status == Request.STATUS_DELETED:
        raise RequestEditRefused("request_already_deleted", f"request {request_obj.pk} is already deleted")
    link_before = effective_expense_link(request_obj=request_obj, tenant=tenant)
    has_link = _has_link(link_before) or request_obj.expense_ref_id is not None
    attrs: dict[str, Any] = {"status": Request.STATUS_DELETED}
    if has_link:
        attrs.update(LINK_CLEARED)
    check_request_mutation(request_obj=request_obj, attrs=dict(attrs))
    # Same rule as update_request / unlink_expense: removing a payroll link frees the document
    # for another request (double payout), so such requests are deleted in their module only.
    _ensure_not_payroll_or_investment(request_obj, link_before)

    plan = StatusPlan(
        request_id=request_obj.pk,
        status_before=request_obj.status,
        status_after=Request.STATUS_DELETED,
        link_before=link_before,
    )
    _set_status(plan, request_obj, Request.STATUS_DELETED)
    if has_link:
        _plan_unlink(plan, request_obj)
    plan.approval_changes = [
        _change(a, Approval.DECISION_CANCELED)
        for a in _approvals(request_obj)
        if a.decision == Approval.DECISION_PENDING
    ]
    plan.related = related_entities(tenant=tenant, request_obj=request_obj, link=link_before)
    expense = plan.related.get("expense")
    if expense is not None:
        plan.warnings.append(DELETE_EXPENSE_WARNING.format(label=f"{expense['kind']} #{expense['id']}"))
    items = _related_items({k: v for k, v in plan.related.items() if k != PAYROLL_LINK_KEY})
    if items:
        plan.warnings.append(DELETE_RELATED_WARNING.format(items=items))
    if request_obj.status == Request.STATUS_PAYED:
        plan.warnings.extend(paid_reversal_warnings({}))
    return plan


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------

def apply_status_plan(*, tenant, plan: StatusPlan) -> None:
    """Write the plan (checked under the row lock) with update(); a deferred plan writes nothing."""
    if plan.deferred:
        return
    qs = Request.all_objects.filter(pk=plan.request_id, tenant=tenant)
    if plan.request_updates:
        if not qs.update(**plan.request_updates):
            raise ValueError(f"Request {plan.request_id} not found in this tenant")
    elif not qs.exists():
        raise ValueError(f"Request {plan.request_id} not found in this tenant")
    now = timezone.now()
    for change in plan.approval_changes:
        Approval.objects.filter(pk=change.approval_id, request_id=plan.request_id).update(**change.updates(now))
