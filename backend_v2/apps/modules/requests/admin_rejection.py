"""
Tenant admin rejects any request in work, even without an approval row of their own.

The portal rejects only through the caller's own pending Approval on the active step
(views.approvals_decision -> confirm_approval_by_id). Here the admin's own pending row on
that step is used when it exists; otherwise a new Approval of the admin is added on the
active step with the step's type, and the regular confirm_approval_by_id(REJECTED) runs:
the same checks, status recalculation, REJECTED hooks and card refresh as in the portal.
The approval workflow itself is not changed.

Used by the MCP assistant tool reject_request (apps/mcp_server/tools/assistant_writes.py).
"""

from __future__ import annotations

from dataclasses import dataclass

from django.db import transaction
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.modules.requests.approval_workflow import confirm_approval_by_id, min_pending_approval_step
from apps.modules.requests.models import Approval, Request
from apps.modules.requests.payment_step_guards import payment_step_suppression_reason
from apps.modules.requests.payment_type_policies import check_request_mutation
from apps.tenants.actor_access import ensure_active_tenant_actor
from apps.tenants.models import TenantUserRole

REJECTABLE_STATUSES = frozenset(
    {
        Request.STATUS_PROGRESS_1,
        Request.STATUS_PROGRESS_2,
        Request.STATUS_PROGRESS_3,
        Request.STATUS_PROGRESS_4,
        Request.STATUS_PROGRESS_5,
        Request.STATUS_APPROVED,
    }
)


@dataclass(frozen=True)
class AdminRejectionPlan:
    request_id: int
    status: str
    step: int
    step_type: str
    own_approval_id: int | None

    @property
    def will_create_admin_approval(self) -> bool:
        return self.own_approval_id is None


def admin_rejection_plan(*, tenant, request_obj: Request, admin_user) -> AdminRejectionPlan:
    """Read-only checks of an admin rejection; raises DRF errors with the reason."""
    if not TenantUserRole.objects.filter(
        tenant=tenant, user=admin_user, role=TenantUserRole.ROLE_ADMIN
    ).exists():
        raise PermissionDenied("Отклонить любую заявку может только администратор компании.")
    ensure_active_tenant_actor(user=admin_user, tenant=tenant)
    if request_obj.tenant_id != tenant.id:
        raise NotFound("Request not found.")
    if request_obj.status not in REJECTABLE_STATUSES:
        raise ValidationError({"detail": f"Заявку в статусе {request_obj.status} отклонить нельзя."})

    step = min_pending_approval_step(request_id=request_obj.id)
    if step is None:
        raise ValidationError({"detail": "У заявки нет активного этапа согласования."})
    pending = list(
        Approval.objects.filter(request=request_obj, step=step, decision=Approval.DECISION_PENDING)
        .order_by("id")
        .values_list("id", "approver_user_id", "step_type")
    )
    decidable = [row for row in pending if row[2] != Approval.STEP_TYPE_NOTIFICATION]
    if not decidable:
        raise ValidationError(
            {"detail": "Этап notification подтверждается автоматически после отправки сообщения."}
        )
    step_type = decidable[0][2]
    own_approval_id = next((row[0] for row in decidable if row[1] == admin_user.id), None)

    if step_type == Approval.STEP_TYPE_PAYMENT:
        reason = payment_step_suppression_reason(request_obj=request_obj)
        if reason:
            raise ValidationError({"detail": reason})
    check_request_mutation(request_obj=request_obj, attrs={"status": Request.STATUS_REJECTED})

    return AdminRejectionPlan(
        request_id=request_obj.id,
        status=request_obj.status,
        step=step,
        step_type=step_type,
        own_approval_id=own_approval_id,
    )


def reject_request_as_admin(*, tenant, request_id: int, admin_user, comment: str) -> tuple[Request, int, AdminRejectionPlan]:
    """Reject the request on behalf of the admin; everything rolls back on any refusal.

    Returns (request, id of the admin's rejecting approval, plan checked under the lock).
    """
    with transaction.atomic():
        locked = (
            Request.objects.select_for_update(of=("self",))
            .filter(pk=request_id, tenant=tenant)
            .first()
        )
        if locked is None:
            raise NotFound("Request not found.")
        plan = admin_rejection_plan(tenant=tenant, request_obj=locked, admin_user=admin_user)

        approval_id = plan.own_approval_id
        if approval_id is None:
            chat_id = getattr(admin_user, "telegram_chat_id", None)
            approval_id = Approval.objects.create(
                request=locked,
                approver_user=admin_user,
                approver_recipient_id=str(chat_id) if chat_id else None,
                step=plan.step,
                step_type=plan.step_type,
            ).id

        confirm_approval_by_id(
            tenant=tenant,
            approval_id=approval_id,
            request_id=locked.id,
            approver_user_id=admin_user.id,
            decision=Approval.DECISION_REJECTED,
            comment=comment,
        )
        locked.refresh_from_db()
    return locked, approval_id, plan
