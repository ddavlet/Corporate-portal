from __future__ import annotations

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from apps.modules.requests.approval_config_resolver import resolve_effective_payment_step_config_for_request
from apps.modules.requests.approval_events import notifies_approvals_changed, request_ref
from apps.modules.requests.models import Approval, Request, RequestApprovalStepConfig
from apps.modules.requests.payment_step_guards import payment_step_suppression_reason
from apps.modules.requests.payment_type_policies import check_request_mutation
from apps.modules.requests.services import create_expense_for_request_payment
from apps.tenants.actor_access import ensure_active_tenant_actor
from apps.modules.requests.status_events import (
    dispatch_request_payed_event_handlers,
    dispatch_request_rejected_event_handlers,
)
# Set on remaining pending rows when another step already rejected the request.
_STOPPED_BY_OTHER_STEP_COMMENT = "Автоматически: заявка отклонена на другом этапе."


class ApprovalDecisionAlreadyMade(APIException):
    status_code = 409
    default_detail = "Решение по согласованию уже принято."
    default_code = "approval_decision_already_made"


def _status_for_progress_step(step: int) -> str | None:
    mapping = {
        1: Request.STATUS_PROGRESS_1,
        2: Request.STATUS_PROGRESS_2,
        3: Request.STATUS_PROGRESS_3,
        4: Request.STATUS_PROGRESS_4,
        5: Request.STATUS_PROGRESS_5,
    }
    return mapping.get(step)


def _progress_step_from_status(status: str) -> int | None:
    mapping = {
        Request.STATUS_PROGRESS_1: 1,
        Request.STATUS_PROGRESS_2: 2,
        Request.STATUS_PROGRESS_3: 3,
        Request.STATUS_PROGRESS_4: 4,
        Request.STATUS_PROGRESS_5: 5,
    }
    return mapping.get(status)


def find_approvals(
    *,
    request_obj: Request,
    step: int | None = None,
    decision: str | None = None,
    step_type: str | None = None,
):
    qs = Approval.objects.filter(request=request_obj)
    if step is not None:
        qs = qs.filter(step=step)
    if decision is not None:
        qs = qs.filter(decision=decision)
    if step_type is not None:
        qs = qs.filter(step_type=step_type)
    return qs


def min_pending_approval_step(*, request_id: int) -> int | None:
    """
    Smallest `step` among pending approvals for the request.

    All approval rows are created up front; only rows at this step may be acted on
    until earlier steps are fully resolved (matches Request.status / workflow).
    """
    steps = list(
        Approval.objects.filter(
            request_id=request_id,
            decision=Approval.DECISION_PENDING,
        ).values_list("step", flat=True)
    )
    return min(steps) if steps else None


def _recalculate_request_status(request_obj: Request) -> str:
    """
    Derive Request.status from Approval rows.

    If any step is rejected, the request becomes REJECTED and every remaining pending
    approval is closed so nothing is routed further (Telegram / resend / next step).
    """
    if request_obj.status == Request.STATUS_DELETED:
        return request_obj.status

    approvals_qs = Approval.objects.filter(request=request_obj)
    if not approvals_qs.exists():
        return request_obj.status

    if approvals_qs.filter(decision=Approval.DECISION_REJECTED).exists():
        next_status = Request.STATUS_REJECTED
        # Close out every still-pending row so nothing (Telegram, resend, n8n) can treat
        # downstream steps as active. Also avoids stale FK caches on approval.request.status.
        Approval.objects.filter(request=request_obj, decision=Approval.DECISION_PENDING).update(
            decision=Approval.DECISION_CANCELED,
            decided_at=timezone.now(),
            comment=_STOPPED_BY_OTHER_STEP_COMMENT,
        )
    else:
        pending_steps = list(
            approvals_qs.filter(decision=Approval.DECISION_PENDING).values_list("step", flat=True)
        )
        if pending_steps:
            pending_qs = approvals_qs.filter(decision=Approval.DECISION_PENDING)
            only_payment_pending = pending_qs.exists() and not pending_qs.exclude(
                step_type=Approval.STEP_TYPE_PAYMENT
            ).exists()
            if only_payment_pending:
                next_status = Request.STATUS_APPROVED
            else:
                next_status = _status_for_progress_step(min(pending_steps)) or request_obj.status
        else:
            has_payment_steps = approvals_qs.filter(step_type=Approval.STEP_TYPE_PAYMENT).exists()
            next_status = Request.STATUS_PAYED if has_payment_steps else Request.STATUS_APPROVED

    if request_obj.status != next_status:
        request_obj.status = next_status
        update_fields = ["status"]
        if next_status == Request.STATUS_PAYED:
            now = timezone.localdate()
            if request_obj.payed_at is None:
                request_obj.payed_at = now.year * 10000 + now.month * 100 + now.day
                update_fields.append("payed_at")
            if request_obj.expense_year is None:
                request_obj.expense_year = now.year
                request_obj.expense_month = now.month
                request_obj.expense_day = now.day
                update_fields.extend(["expense_year", "expense_month", "expense_day"])
        request_obj.save(update_fields=update_fields)
        if next_status == Request.STATUS_PAYED:
            dispatch_request_payed_event_handlers(request_obj=request_obj)
        if next_status == Request.STATUS_REJECTED:
            dispatch_request_rejected_event_handlers(request_obj=request_obj)
    return request_obj.status


@notifies_approvals_changed(request_ref)
def route_request_approvals(*, request_obj: Request) -> None:
    """
    Status-driven orchestration:
    - work only on approvals for current request.status step,
    - send only pending + unsent rows for that step (after commit, outside the transaction),
    - move status forward when the current step has no pending rows.

    A notification step stays pending until its card is delivered: `bind_approval_card` approves
    it and calls this function again after commit, which sends the next step.
    """
    from apps.modules.telegram_approvals.services import refresh_request_messages, schedule_pending_approvals_dispatch

    with transaction.atomic():
        locked = Request.objects.select_for_update().get(pk=request_obj.pk)
        refresh_request_messages(request_obj=locked)

        while True:
            locked.refresh_from_db()
            if locked.status in {Request.STATUS_REJECTED, Request.STATUS_PAYED}:
                return

            if locked.status == Request.STATUS_APPROVED:
                schedule_pending_approvals_dispatch(
                    request_obj=locked,
                    step_type=Approval.STEP_TYPE_PAYMENT,
                )
                return

            current_step = _progress_step_from_status(locked.status)
            if current_step is None:
                return

            has_pending_on_step = find_approvals(
                request_obj=locked,
                step=current_step,
                decision=Approval.DECISION_PENDING,
            ).exists()
            if has_pending_on_step:
                schedule_pending_approvals_dispatch(request_obj=locked, step=current_step)
                return

            next_status = _status_for_progress_step(current_step + 1) or Request.STATUS_APPROVED
            if locked.status == next_status:
                return
            locked.status = next_status
            locked.save(update_fields=["status"])


def _approval_match_queryset(
    *,
    approval_id: int,
    approver_user_id: int | None,
    approver_recipient_id: str | None,
    approver_external_user_id: int | None,
    require_pending: bool,
):
    qs = Approval.objects.filter(id=approval_id)
    if require_pending:
        qs = qs.filter(decision=Approval.DECISION_PENDING)
    if approver_user_id is not None:
        qs = qs.filter(approver_user_id=approver_user_id)
    if approver_recipient_id is not None:
        qs = qs.filter(approver_recipient_id=approver_recipient_id)
    if approver_external_user_id is not None:
        qs = qs.filter(approver_external_user_id=approver_external_user_id)
    return qs.select_related("approver_user")


def get_approval_full_context(*, request_obj: Request, trigger_approval: Approval | None = None) -> dict:
    approvals = list(
        Approval.objects.filter(request=request_obj).select_related("approver_user").order_by("step", "id")
    )
    if trigger_approval is None and approvals:
        trigger_approval = approvals[0]
    return {
        "request": request_obj,
        "trigger_approval": trigger_approval,
        "approvals": approvals,
    }


def lookup_approval_by_message_id(*, tenant, message_id: int, requests) -> dict:
    """`requests` is the queryset of requests the caller may see; anything else is not found."""
    approval = (
        Approval.objects.filter(
            request__tenant=tenant, telegram_message__message_id=message_id, request__in=requests
        )
        .select_related("approver_user", "request", "request__requester", "request__contract_ref", "request__vendor_ref")
        .first()
    )
    if approval is None:
        raise NotFound("Approval with this message_id was not found.")
    return get_approval_full_context(request_obj=approval.request, trigger_approval=approval)


def confirm_approval_by_id(
    *,
    tenant,
    approval_id: int,
    request_id: int | None = None,
    approver_user_id: int | None = None,
    approver_recipient_id: int | None = None,
    approver_external_user_id: int | None = None,
    decision: str = Approval.DECISION_APPROVED,
    comment: str | None = None,
    decided_at=None,
) -> dict:
    if approver_user_id is None and approver_recipient_id is None and approver_external_user_id is None:
        raise ValidationError({"detail": "Approver identity is required."})
    if decision not in {Approval.DECISION_APPROVED, Approval.DECISION_REJECTED}:
        raise ValidationError({"decision": "Unsupported decision value."})

    with transaction.atomic():
        matching = _approval_match_queryset(
            approval_id=approval_id,
            approver_user_id=approver_user_id,
            approver_recipient_id=approver_recipient_id,
            approver_external_user_id=approver_external_user_id,
            require_pending=False,
        )
        # Lock the request, then the approval (the order of the card binders), and only then read
        # the decision: a decision read before the lock may be stale, and with another approver
        # pending on the step the step check below would not catch it.
        request_obj = None
        matched_request_id = matching.values_list("request_id", flat=True).first()
        if matched_request_id is not None:
            # all_objects: a decided card of a deleted request still answers 409, which removes its buttons.
            request_obj = Request.all_objects.select_for_update(of=("self",)).select_related("contract_ref", "vendor_ref").filter(id=matched_request_id, tenant=tenant).first()
        approval = matching.select_for_update(of=("self",)).select_related("request", "approver_user").first()

        if approval is None:
            if Approval.objects.filter(id=approval_id, request__tenant=tenant).exists():
                raise PermissionDenied("Approver is not assigned to this approval.")
            raise NotFound("Approval not found.")
        # Отключённый или исключённый из компании согласующий не решает, даже если его
        # Telegram-ID ещё записаны в строке согласования (карточки остаются в чатах).
        ensure_active_tenant_actor(user=approval.approver_user, tenant=tenant)
        if approval.decision != Approval.DECISION_PENDING:
            raise ApprovalDecisionAlreadyMade()

        if request_obj is None or request_obj.status == Request.STATUS_DELETED:
            raise NotFound("Request not found.")
        if request_id is not None and request_obj.id != request_id:
            raise ValidationError({"approval_id": "Approval does not belong to this request."})

        active_step = min_pending_approval_step(request_id=request_obj.id)
        if active_step is None or approval.step != active_step:
            raise ValidationError(
                {"detail": "Этот этап согласования ещё не активен. Сначала завершите предыдущие шаги."}
            )

        if approval.step_type == Approval.STEP_TYPE_NOTIFICATION:
            raise ValidationError(
                {"detail": "Этап notification подтверждается автоматически после отправки сообщения."}
            )

        if approval.step_type == Approval.STEP_TYPE_PAYMENT:
            # Suppression is checked before looking at `decision`, so this intentionally
            # blocks REJECTED on a suppressed payment step too (not just APPROVED) — a
            # module that tracks payment itself (e.g. payroll portal payouts) owns
            # closing this step via complete_request_payment_by_system; letting a manual
            # REJECTED through here would fire REJECTED-status side effects (including
            # payroll's own revert-to-draft handler) for a payment the portal, not this
            # approval, is responsible for resolving.
            suppression_reason = payment_step_suppression_reason(request_obj=request_obj)
            if suppression_reason:
                raise ValidationError({"detail": suppression_reason})

        if decision == Approval.DECISION_REJECTED:
            # Отказ переводит заявку в REJECTED — та же мутация статуса, что и через API заявки:
            # зарегистрированные охранники (например, собранная во вложение заявка) могут её запретить.
            # ValidationError -> 400 в портале и в callback Telegram, решение не сохраняется.
            check_request_mutation(request_obj=request_obj, attrs={"status": Request.STATUS_REJECTED})

        if (
            decision == Approval.DECISION_APPROVED
            and approval.step_type == Approval.STEP_TYPE_PAYMENT
        ):
            step_cfg = resolve_effective_payment_step_config_for_request(
                request_obj=request_obj,
                step=approval.step,
                step_type=approval.step_type,
            )
            mode = (
                step_cfg.payment_action_mode
                if step_cfg
                else RequestApprovalStepConfig.PAYMENT_ACTION_MODE_CALLBACK
            )
            if mode == RequestApprovalStepConfig.PAYMENT_ACTION_MODE_CREATE:
                actor_user = approval.approver_user
                if actor_user is None:
                    raise ValidationError({"detail": "Approver user is required for create mode."})
                create_expense_for_request_payment(
                    request_obj=request_obj,
                    actor_user=actor_user,
                )

        approval.decision = decision
        approval.comment = comment
        approval.decided_at = decided_at or timezone.now()
        approval.save(update_fields=["decision", "comment", "decided_at"])

        _recalculate_request_status(request_obj)
        request_obj.refresh_from_db()
        # Warm FK caches after refresh_from_db clears them.
        _ = request_obj.contract_ref
        _ = request_obj.vendor_ref
        route_request_approvals(request_obj=request_obj)
        return get_approval_full_context(request_obj=request_obj, trigger_approval=approval)


def _set_status_payed_by_system(request_obj: Request) -> None:
    """PAYED for a request that has no payment step; mirrors the PAYED branch of
    _recalculate_request_status."""
    now = timezone.localdate()
    request_obj.status = Request.STATUS_PAYED
    update_fields = ["status"]
    if request_obj.payed_at is None:
        request_obj.payed_at = now.year * 10000 + now.month * 100 + now.day
        update_fields.append("payed_at")
    if request_obj.expense_year is None:
        request_obj.expense_year = now.year
        request_obj.expense_month = now.month
        request_obj.expense_day = now.day
        update_fields.extend(["expense_year", "expense_month", "expense_day"])
    request_obj.save(update_fields=update_fields)
    dispatch_request_payed_event_handlers(request_obj=request_obj)


def complete_request_payment_by_system(*, request_obj: Request, comment: str) -> str:
    """
    Close the payment step on behalf of the system (bypassing payment_step_guards)
    and move the request to PAYED. Used by modules that track the actual payment
    themselves. Requires the request to be APPROVED.
    """
    with transaction.atomic():
        locked = Request.objects.select_for_update(of=("self",)).get(pk=request_obj.pk)
        if locked.status != Request.STATUS_APPROVED:
            raise ValidationError({"detail": f"Заявка должна быть согласована (статус {locked.status})."})
        Approval.objects.filter(
            request=locked,
            step_type=Approval.STEP_TYPE_PAYMENT,
            decision=Approval.DECISION_PENDING,
        ).update(decision=Approval.DECISION_APPROVED, decided_at=timezone.now(), comment=comment)
        _recalculate_request_status(locked)
        locked.refresh_from_db()
        if locked.status == Request.STATUS_APPROVED:
            _set_status_payed_by_system(locked)
    route_request_approvals(request_obj=locked)
    return locked.status
