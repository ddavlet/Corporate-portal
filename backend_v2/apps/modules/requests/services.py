from __future__ import annotations

from django.db.models import CharField, Q
from django.db.models.functions import Cast
import os

from django.core.files.storage import default_storage
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.modules.bank_expenses.models import BankExpense
from apps.modules.cashier.models import CashExpense
from apps.modules.corporate_card.models import CardExpense
from apps.modules.payroll.models import PayrollDocument
from apps.modules.requests.models import (
    Approval,
    Request,
    RequestAttachment,
    RequestFormConfig,
    RequestFormPaymentTypeConfig,
    RequestPaymentPurposeConfig,
    UserRequestApproval,
)
from apps.modules.requests.payment_step_guards import payment_step_suppression_reason
from apps.modules.requests.payment_type_families import bank_like_payment_types, canonical_payment_type
from apps.modules.wallets.serializer_integration import (
    assign_wallet_for_bank_movement,
    assign_wallet_for_cash_movement,
    assign_wallet_for_corporate_movement,
)
from apps.tenants.models import TenantModuleConfig

ALLOWED_ATTACHMENT_EXTENSIONS = {"pdf", "jpg", "jpeg", "png", "doc", "docx", "xls", "xlsx"}
MAX_ATTACHMENT_SIZE_BYTES = 10 * 1024 * 1024
MAX_ATTACHMENTS_PER_REQUEST = 5


def sanitize_attachment_filename(upload) -> str:
    filename = os.path.basename(getattr(upload, "name", "") or "file") or "file"
    filename = filename.replace("\x00", "").replace("/", "_").replace("\\", "_")
    return filename.strip() or "file"


def validate_request_attachment_uploads(uploads, *, existing_count: int = 0) -> None:
    """Raise ValidationError({"file": ...}) if any upload breaks the type/size/count limits."""
    if existing_count + len(uploads) > MAX_ATTACHMENTS_PER_REQUEST:
        raise ValidationError(
            {"file": f"Attachments limit reached (max {MAX_ATTACHMENTS_PER_REQUEST} files per request)."}
        )
    for upload in uploads:
        filename = sanitize_attachment_filename(upload)
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in ALLOWED_ATTACHMENT_EXTENSIONS:
            raise ValidationError(
                {"file": f"Unsupported file type. Allowed: {', '.join(sorted(ALLOWED_ATTACHMENT_EXTENSIONS))}."}
            )
        if int(getattr(upload, "size", 0) or 0) > MAX_ATTACHMENT_SIZE_BYTES:
            raise ValidationError({"file": "File is too large. Max allowed size is 10 MB."})


def request_attachment_storage_path(*, request_obj: Request, filename: str) -> str:
    """Storage-relative path for a request attachment: requests/<tenant_id>/<request_id>/<filename>."""
    if not request_obj.tenant_id or not request_obj.id:
        raise ValidationError({"detail": "Cannot resolve tenant_id/request_id for storage."})
    return f"requests/{request_obj.tenant_id}/{request_obj.id}/{filename}"


def store_request_attachment(*, request_obj: Request, upload, user) -> RequestAttachment:
    """
    Save an already-validated upload under requests/<tenant_id>/<request_id>/<filename>,
    create its RequestAttachment row and fill Request.file_link if it is still empty.
    """
    filename = sanitize_attachment_filename(upload)
    saved_name = default_storage.save(
        request_attachment_storage_path(request_obj=request_obj, filename=filename), upload
    )
    attachment = RequestAttachment.objects.create(
        request=request_obj,
        tenant_id=request_obj.tenant_id,
        created_by=user,
        file_path=saved_name,
        file_name=filename,
        content_type=str(getattr(upload, "content_type", "") or ""),
        size_bytes=int(getattr(upload, "size", 0) or 0),
    )
    if not request_obj.file_link:
        request_obj.file_link = saved_name
        request_obj.save(update_fields=["file_link"])
    return attachment


def resolve_payment_type_form_defaults(*, tenant, payment_type: str, payment_purpose: str) -> dict:
    """Looks up the tenant's adaptive request-form config (RequestFormConfig ->
    RequestFormPaymentTypeConfig -> RequestPaymentPurposeConfig) to derive
    company_payer/category/vendor_ref defaults for a given payment_type +
    payment_purpose combination — the same three-table lookup
    apps.modules.requests.auto_requests._create_request_for_template already
    uses for recurring templates. Returns "" / None for anything not
    configured; callers apply their own fallback (e.g. tenant.name)."""
    defaults = {"company_payer": "", "category": "", "vendor_ref": None}
    cfg = RequestFormConfig.objects.filter(tenant=tenant).first()
    if not cfg:
        return defaults
    pt_cfg = RequestFormPaymentTypeConfig.objects.filter(config=cfg, payment_type=payment_type).first()
    if not pt_cfg:
        return defaults
    defaults["company_payer"] = (pt_cfg.default_company_payer or "").strip()
    defaults["vendor_ref"] = pt_cfg.default_vendor
    purpose_value = (payment_purpose or "").strip()
    if purpose_value:
        matched = RequestPaymentPurposeConfig.objects.filter(
            payment_type_config=pt_cfg, name=purpose_value, is_active=True
        ).first()
        if matched:
            defaults["category"] = (matched.category or "").strip()
    return defaults


def _create_module_key_for_payment_type(payment_type: str) -> str | None:
    if canonical_payment_type(payment_type) == Request.PAYMENT_TYPE_CASH:
        return "cash"
    if payment_type in bank_like_payment_types():
        return "bank"
    if payment_type == Request.PAYMENT_TYPE_CARD:
        return "corporate_card"
    return None


def _is_module_enabled(*, tenant, module_key: str | None) -> bool:
    if not module_key:
        return False
    return TenantModuleConfig.objects.filter(
        tenant=tenant,
        module_key=module_key,
        is_enabled=True,
    ).exists()


def _already_linked(request_obj: Request) -> bool:
    ref_id = request_obj.expense_ref_id
    target = request_obj.expense_ref_target
    if not ref_id or not target:
        return False
    if target == Request.EXPENSE_REF_TARGET_CASH:
        return CashExpense.objects.filter(tenant=request_obj.tenant, id=ref_id).exists()
    if target == Request.EXPENSE_REF_TARGET_BANK:
        return BankExpense.objects.filter(tenant=request_obj.tenant, id=ref_id).exists()
    if target == Request.EXPENSE_REF_TARGET_CARD:
        return CardExpense.objects.filter(tenant=request_obj.tenant, id=ref_id).exists()
    if target == Request.EXPENSE_REF_TARGET_PAYROLL:
        return PayrollDocument.objects.filter(tenant=request_obj.tenant, id=ref_id).exists()
    return False


def create_expense_for_request_payment(*, request_obj: Request, actor_user):
    if _already_linked(request_obj):
        return request_obj.expense_ref_target, request_obj.expense_ref_id

    module_key = _create_module_key_for_payment_type(request_obj.payment_type)
    if not _is_module_enabled(tenant=request_obj.tenant, module_key=module_key):
        raise ValidationError(
            {
                "detail": (
                    f"Create payment action is unavailable: module '{module_key}' is disabled "
                    "for this tenant."
                )
            }
        )

    now_dt = timezone.now()
    created_id = None
    created_target = None

    if canonical_payment_type(request_obj.payment_type) == Request.PAYMENT_TYPE_CASH:
        attrs = {
            "currency": request_obj.currency,
            "wallet": request_obj.wallet_ref,
        }
        attrs = assign_wallet_for_cash_movement(
            instance=None,
            tenant=request_obj.tenant,
            attrs=attrs,
        )
        expense = CashExpense.objects.create(
            tenant=request_obj.tenant,
            external_id=f"req-{request_obj.id}",
            confirmed=True,
            title=request_obj.title or "",
            amount=request_obj.amount,
            currency=request_obj.currency or Request.CURRENCY_UZS,
            expense_at=now_dt,
            expense_year=request_obj.expense_year or now_dt.year,
            expense_month=request_obj.expense_month or now_dt.month,
            expense_day=request_obj.expense_day or now_dt.day,
            note=request_obj.description or "",
            payload={"request_id": request_obj.id, "source": "request_payment_create"},
            vendor=request_obj.vendor_ref,
            created_by=actor_user,
            wallet=attrs["wallet"],
        )
        created_target = Request.EXPENSE_REF_TARGET_CASH
        created_id = expense.id
    elif request_obj.payment_type in bank_like_payment_types():
        # «Инвест. перечисление» платится со счёта, выбранного в заявке; прочие — дефолтный.
        attrs = {
            "wallet": request_obj.wallet_ref
            if request_obj.payment_type == Request.PAYMENT_TYPE_INVEST_TRANSFER
            else None
        }
        attrs = assign_wallet_for_bank_movement(
            instance=None,
            tenant=request_obj.tenant,
            attrs=attrs,
        )
        doc_date = request_obj.billing_date or timezone.localdate()
        expense = BankExpense.objects.create(
            tenant=request_obj.tenant,
            created_by=actor_user,
            row_no=0,
            doc_date=doc_date,
            process_date=doc_date,
            expense_year=request_obj.expense_year or doc_date.year,
            expense_month=request_obj.expense_month or doc_date.month,
            expense_day=request_obj.expense_day or doc_date.day,
            doc_no=f"REQ-{request_obj.id}",
            debit_turnover=request_obj.amount,
            payment_purpose=request_obj.payment_purpose or request_obj.description or request_obj.title or "-",
            vendor=request_obj.vendor_ref,
            wallet=attrs["wallet"],
        )
        created_target = Request.EXPENSE_REF_TARGET_BANK
        created_id = expense.id
    elif request_obj.payment_type == Request.PAYMENT_TYPE_CARD:
        attrs = {
            "currency": request_obj.currency,
            "wallet": None,
        }
        attrs = assign_wallet_for_corporate_movement(
            instance=None,
            tenant=request_obj.tenant,
            attrs=attrs,
        )
        expense = CardExpense.objects.create(
            tenant=request_obj.tenant,
            title=request_obj.title or "",
            amount=request_obj.amount,
            currency=request_obj.currency or Request.CURRENCY_UZS,
            expense_at=now_dt,
            note=request_obj.description or "",
            payload={"request_id": request_obj.id, "source": "request_payment_create"},
            created_by=actor_user,
            wallet=attrs["wallet"],
        )
        created_target = Request.EXPENSE_REF_TARGET_CARD
        created_id = expense.id
    else:
        raise ValidationError({"payment_type": "Unsupported payment type for create mode."})

    # Set expense_id to the value the resolver uses for lookups, not the raw PK.
    # Cash: resolver matches by external_id; Bank: by doc_no; Card: by PK (str).
    if canonical_payment_type(request_obj.payment_type) == Request.PAYMENT_TYPE_CASH:
        created_expense_id = expense.external_id
    elif request_obj.payment_type in bank_like_payment_types():
        created_expense_id = expense.doc_no
    else:
        created_expense_id = str(created_id)

    request_obj.expense_id = created_expense_id
    request_obj.expense_ref_id = created_id
    request_obj.expense_ref_target = created_target
    request_obj.save(update_fields=["expense_id", "expense_ref_id", "expense_ref_target"])
    return created_target, created_id


def list_payment_purposes_by_payment_type(*, tenant_id: int) -> dict[str, list[str]]:
    """Distinct payment purpose names per payment_type (form config + request history)."""

    result: dict[str, list[str]] = {pt: [] for pt, _ in Request.PAYMENT_TYPE_CHOICES}
    seen: dict[str, set[str]] = {pt: set() for pt in result}

    def _append(pt: str, name: str) -> None:
        if pt not in result:
            return
        if name not in seen[pt]:
            seen[pt].add(name)
            result[pt].append(name)

    for pt, name in (
        RequestPaymentPurposeConfig.objects.filter(
            payment_type_config__config__tenant_id=tenant_id,
            is_active=True,
        )
        .values_list("payment_type_config__payment_type", "name")
        .order_by("name", "id")
    ):
        name_s = str(name).strip()
        if name_s:
            _append(str(pt).strip(), name_s)

    for row in (
        Request.objects.filter(tenant_id=tenant_id)
        .exclude(payment_purpose="")
        .values("payment_type", "payment_purpose")
        .distinct()
        .order_by("payment_type", "payment_purpose")
    ):
        name_s = str(row["payment_purpose"]).strip()
        if name_s:
            _append(str(row["payment_type"]).strip(), name_s)

    return result


_ACTION_ITEM_DETAIL_MAX = 80


def _action_item_request_title(request_obj) -> str:
    """"Заявка #N · <назначение платежа или первая строка описания>".

    Request.title is not used: Request.save() overwrites it with the tenant name.
    """
    detail = (request_obj.payment_purpose or "").strip()
    if not detail:
        detail = next((line.strip() for line in (request_obj.description or "").splitlines() if line.strip()), "")
    if len(detail) > _ACTION_ITEM_DETAIL_MAX:
        detail = detail[: _ACTION_ITEM_DETAIL_MAX - 1].rstrip() + "…"
    head = f"Заявка #{request_obj.id}"
    return f"{head} · {detail}" if detail else head


def list_request_action_items(*, tenant, user) -> list[dict]:
    """Requests whose currently active approval step is waiting on `user`.

    Mirrors the dashboard rule in frontend_v2/src/ui/dashboard/widgets/adapters.ts
    (toPendingApprovals): a pending, non-notification row is active when the request
    status equals its step number, or when it is a payment step and the request is
    APPROVED. One item per request (lowest step, then id).

    Unlike the dashboard, a payment step taken out of the manual flow by
    payment_step_suppression_reason (e.g. payroll portal payouts) is skipped: the user
    cannot act on it, the owning module closes it.
    """
    rows = (
        UserRequestApproval.objects.filter(
            request__tenant=tenant,
            approver_user=user,
            decision=Approval.DECISION_PENDING,
        )
        .exclude(step_type=Approval.STEP_TYPE_NOTIFICATION)
        .exclude(
            request__status__in=[
                Request.STATUS_DELETED,
                Request.STATUS_REJECTED,
                Request.STATUS_PAYED,
            ]
        )
        .filter(
            Q(request__status=Cast("step", output_field=CharField()))
            | Q(step_type=Approval.STEP_TYPE_PAYMENT, request__status=Request.STATUS_APPROVED)
        )
        .select_related("request", "request__tenant")
        .order_by("request_id", "step", "id")
    )

    items: list[dict] = []
    seen_request_ids: set[int] = set()
    for row in rows:
        request_obj = row.request
        if request_obj.id in seen_request_ids:
            continue
        if row.step_type == Approval.STEP_TYPE_PAYMENT and payment_step_suppression_reason(
            request_obj=request_obj
        ):
            continue
        seen_request_ids.add(request_obj.id)
        items.append(
            {
                "kind": "request",
                "id": request_obj.id,
                "approval_id": row.id,
                "step": row.step,
                "step_type": row.step_type,
                "title": _action_item_request_title(request_obj),
                "amount": request_obj.amount,
                "currency": request_obj.currency or "",
                "type_code": request_obj.payment_type or "",
                "type_label": request_obj.get_payment_type_display() or "",
                "created_at": request_obj.created_at,
                "link": f"/requests/{request_obj.id}",
            }
        )
    return items
