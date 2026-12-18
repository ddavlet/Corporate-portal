"""
Tenant admin edits a request field by field, bypassing the portal form (MCP update_request,
unlink_expense: apps/mcp_server/tools/assistant_request_edits.py).

plan_* functions only read and raise RequestEditRefused (a ValueError whose message starts
with a stable code) or DRF errors of the mutation guards; apply_* write with
Request.all_objects...update() — no save(), no signals, no approval routing, no status hooks.

- EDITABLE_FIELDS: the white list. status, title, tenant, created_by, the raw expense link
  (expense_id, expense_ref_*) and unknown names are refused with field_not_editable.
- Every FK must belong to the tenant (vendor_ref, contract_ref, wallet_ref; requester must
  be an active member and not a technical account): foreign_tenant_reference, the same answer
  for an unknown id and an id of another company.
- Portal form rules on the final values (admin_request_rules): portal_rule_violation.
- Requests of a payroll document or an investment are refused by update and unlink alike
  (request_linked_to_payroll_or_investment).
- The expense link must survive the edit. The portal re-resolves the document number on
  read (effective_expense_link) and on save; an edit that makes the number resolve to another
  expense is refused (expense_link_would_change: unlink first), an edit after which the number
  no longer resolves is refused without allow_mismatch (expense_link_would_break). An edit
  after which a number that found nothing finds an expense links it (link_action "link").
- unlink clears expense_id together with expense_ref_*: otherwise the next read of the request
  would resolve the number again and restore the link. expense_year/month/day stay.

This module does not import apps.mcp_server.
"""

from __future__ import annotations

import copy
import datetime
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone

from apps.modules.requests.admin_request_state import (
    RELATED_LINKS,
    _json_value,
    _related_model,
    effective_expense_link,
)
from apps.modules.requests.admin_request_rules import portal_rule_error
from apps.modules.requests.expense_refs import resolve_request_expense_ref
from apps.modules.requests.models import Request
from apps.modules.requests.payment_type_families import INVEST_PAYMENT_TYPES
from apps.modules.requests.payment_type_policies import check_request_mutation

SYSTEM_USER_PK = 1  # "Система" (command_options.system_user)
TECHNICAL_USERNAMES = frozenset({"app"})

FK_FIELDS = ("vendor_ref", "contract_ref", "wallet_ref", "requester")
TEXT_FIELDS = ("company_payer", "category", "vendor", "description", "payment_purpose")
CHOICE_FIELDS = ("currency", "payment_type", "urgency")
DATE_FIELDS = ("billing_date", "amortization_start_date")
DATETIME_FIELDS = ("created_at", "submitted_at")
EXPENSE_DATE_FIELDS = ("expense_year", "expense_month", "expense_day")

EDITABLE_FIELDS: tuple[str, ...] = (
    "amount",
    *CHOICE_FIELDS,
    *TEXT_FIELDS,
    *FK_FIELDS,
    "payed_at",
    *EXPENSE_DATE_FIELDS,
    *DATE_FIELDS,
    "amortization_months",
    *DATETIME_FIELDS,
)
# Fields whose change at a PAYED request rewrites reports of past periods.
REPORT_FIELDS = frozenset({"amount", "currency", "payed_at", "billing_date", *EXPENSE_DATE_FIELDS})
_EXPENSE_DATE_RANGES = {"expense_year": (2000, 2100), "expense_month": (1, 12), "expense_day": (1, 31)}

PAID_REPORTS_WARNING = (
    "The request is paid: changing its amount, currency or dates rewrites reports of past periods."
)
PAID_WALLET_WARNING = (
    "The request is paid: the cash expense already created stays in the old cash register; "
    "it is not moved to the new wallet_ref."
)
PAID_PAYED_AT_WARNING = (
    "The request is paid: bank and cash records keep their own dates; only the request's payment date changes."
)
CREATED_SUBMITTED_WARNING = (
    "created_at / submitted_at move the request in lists, filters and period reports."
)
LINK_BREAK_WARNING = (
    "After this edit the request's document number no longer finds its expense: the link stays "
    "for now, but it will be dropped silently if anyone edits and saves the request in the portal."
)

LINK_NONE = "none"
LINK_KEEP = "keep"
LINK_BREAK = "break"
LINK_UNLINK = "unlink"
LINK_LINK = "link"


class RequestEditRefused(ValueError):
    """An edit that is never allowed; the message starts with a stable code."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass
class EditPlan:
    request_id: int
    # model field name -> new value (instances for FKs), as passed to the mutation guards
    attrs: dict[str, Any] = field(default_factory=dict)
    # attname -> new value for queryset.update()
    updates: dict[str, Any] = field(default_factory=dict)
    # [{"field", "before", "after"}] in EDITABLE_FIELDS order (JSON-safe)
    diff: list[dict[str, Any]] = field(default_factory=list)
    # (field, before label, after label) for the comment
    lines: list[tuple[str, Any, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    link_action: str = LINK_NONE
    link_before: tuple | None = None
    link_after: tuple | None = None
    unlink: bool = False


@dataclass
class UnlinkPlan:
    request_id: int
    link_before: tuple
    # {"kind", "id", "doc_no", "date", "amount"} of the linked expense, or None when only a typed number
    expense: dict[str, Any] | None
    updates: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Common checks
# ---------------------------------------------------------------------------

def _ensure_not_deleted(request_obj: Request) -> None:
    if request_obj.status == Request.STATUS_DELETED:
        raise RequestEditRefused("request_deleted", f"request {request_obj.pk} is deleted")


def _has_investment_links(request_obj: Request) -> bool:
    link = next(item for item in RELATED_LINKS if item.key == "investment_links")
    model = _related_model(link)
    return model is not None and model.objects.filter(request_id=request_obj.pk).exists()


def _ensure_not_payroll_or_investment(request_obj: Request, link: tuple) -> None:
    """Requests of a payroll document or an investment are changed in their module only.

    Removing the payroll link would lift the payment-step suppression and free the document
    for another request (double payout).
    """
    if link[2] == Request.EXPENSE_REF_TARGET_PAYROLL or (
        request_obj.expense_ref_target == Request.EXPENSE_REF_TARGET_PAYROLL
    ) or _has_investment_links(request_obj):
        raise RequestEditRefused(
            "request_linked_to_payroll_or_investment",
            "requests of a payroll document or an investment are edited in their module",
        )


def _has_link(link: tuple) -> bool:
    expense_id, ref_id, _ = link
    return ref_id is not None or bool(str(expense_id or "").strip())


def _resolved_ref(request_obj: Request, tenant) -> int | None:
    """What the portal resolver finds from the request's document number now (None = nothing)."""
    raw = str(request_obj.expense_id or "").strip()
    if not raw:
        return None
    ref, _ = resolve_request_expense_ref(
        tenant=tenant,
        payment_type=request_obj.payment_type,
        category=request_obj.category,
        expense_id_raw=raw,
        expense_year=request_obj.expense_year,
        amount=request_obj.amount,
    )
    return ref


# ---------------------------------------------------------------------------
# Field values
# ---------------------------------------------------------------------------

def _field(name: str):
    return Request._meta.get_field(name)


def _clean(name: str, value: Any) -> Any:
    try:
        return _field(name).clean(value, None)
    except DjangoValidationError as exc:
        raise ValueError(f"{name}: {'; '.join(exc.messages)}") from None


def _int_value(name: str, value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name}: an integer is required")
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{name}: an integer is required") from None


def _payed_at(value: Any, request_obj: Request) -> int | None:
    if value in (None, ""):
        if request_obj.status == Request.STATUS_PAYED:
            raise ValueError("payed_at: a paid request must keep its payment date")
        return None
    number = _int_value("payed_at", value)
    try:
        datetime.datetime.strptime(str(number), "%Y%m%d")
    except ValueError:
        raise ValueError("payed_at: a date as YYYYMMDD is required") from None
    return number


def _datetime(name: str, value: Any) -> datetime.datetime:
    parsed = _clean(name, value)
    if parsed is None:
        raise ValueError(f"{name}: a date and time is required")
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed


def _active_requester(tenant, value: Any):
    from apps.tenants.models import TenantMembership

    user_id = _int_value("requester", value)
    user = get_user_model().objects.filter(pk=user_id).first()
    username = (getattr(user, "username", "") or "").strip().lower()
    if (
        user is None
        or not user.is_active
        or user.pk == SYSTEM_USER_PK
        or username in TECHNICAL_USERNAMES
        or not TenantMembership.objects.filter(user=user, tenant=tenant, is_active=True).exists()
    ):
        raise RequestEditRefused(
            "foreign_tenant_reference", f"requester: user {user_id} is not an active member of this company"
        )
    return user


def _tenant_fk(tenant, name: str, value: Any):
    if value in (None, "", 0):
        return None
    pk = _int_value(name, value)
    model = _field(name).related_model
    # One answer for "no such id" and "id of another company": no oracle of other tenants' ids.
    obj = model.objects.filter(pk=pk, tenant=tenant).first()
    if obj is None:
        raise RequestEditRefused("foreign_tenant_reference", f"{name}: {pk} not found in this company")
    return obj


def _parse_value(*, tenant, request_obj: Request, name: str, value: Any) -> Any:
    if name == "requester":
        if value in (None, "", 0):
            raise ValueError("requester: a requester is required")
        return _active_requester(tenant, value)
    if name in FK_FIELDS:
        return _tenant_fk(tenant, name, value)
    if name == "amount":
        amount = _clean(name, value)
        if amount is None or Decimal(amount) <= 0:
            raise ValueError("amount: must be greater than 0")
        return amount
    if name == "payed_at":
        return _payed_at(value, request_obj)
    if name in EXPENSE_DATE_FIELDS:
        if value in (None, ""):
            return None
        number = _int_value(name, value)
        low, high = _EXPENSE_DATE_RANGES[name]
        if not low <= number <= high:
            raise ValueError(f"{name}: must be between {low} and {high}")
        return number
    if name == "amortization_months":
        number = _int_value(name, value)
        if number < 1:
            raise ValueError("amortization_months: must be at least 1")
        return number
    if name in DATETIME_FIELDS:
        return _datetime(name, value)
    if name == "billing_date" and value in (None, ""):
        raise ValueError("billing_date: a date is required")
    if name in TEXT_FIELDS:
        return _text(name, value)
    return _clean(name, value)


def _text(name: str, value: Any) -> str:
    """Free text as the portal stores it; empty is allowed (the columns default to "")."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{name}: a string is required")
    text = value.strip()
    max_length = _field(name).max_length
    if max_length and len(text) > max_length:
        raise ValueError(f"{name}: at most {max_length} characters")
    return text


def _current(request_obj: Request, name: str) -> Any:
    f = _field(name)
    if f.is_relation:
        return getattr(request_obj, f.attname)
    return getattr(request_obj, name)


def _comparable(name: str, value: Any) -> Any:
    f = _field(name)
    if f.is_relation:
        return value.pk if value is not None else None
    return value


def fk_label(name: str, obj) -> str:
    """Human label of an FK value for the comment (names only, no ids of people's chats)."""
    if obj is None:
        return ""
    if name == "requester":
        full = (getattr(obj, "full_name", "") or "").strip()
        return full or obj.get_full_name() or obj.username
    if name == "contract_ref":
        return (getattr(obj, "contract_number", "") or "").strip() or f"#{obj.pk}"
    label = (getattr(obj, "name", "") or "").strip() or (getattr(obj, "label", "") or "").strip()
    return label or f"#{obj.pk}"


def _label(name: str, value: Any) -> Any:
    if _field(name).is_relation:
        return fk_label(name, value)
    if isinstance(value, datetime.datetime):
        return timezone.localtime(value).strftime("%d.%m.%Y %H:%M")
    if isinstance(value, datetime.date):
        return value.strftime("%d.%m.%Y")
    return value


def _current_object(request_obj: Request, name: str):
    return getattr(request_obj, name) if _current(request_obj, name) is not None else None


# ---------------------------------------------------------------------------
# update_request
# ---------------------------------------------------------------------------

def plan_request_update(
    *, tenant, request_obj: Request, changes: dict, unlink: bool = False, allow_mismatch: bool = False
) -> EditPlan:
    """What an admin edit would write; raises RequestEditRefused / ValueError / DRF ValidationError."""
    _ensure_not_deleted(request_obj)
    if request_obj.tenant_id != tenant.id:
        raise ValueError(f"Request {request_obj.pk} not found in this tenant")
    if not isinstance(changes, dict):
        raise ValueError("changes must be an object of field: value")
    changes = dict(changes)
    if not changes and not unlink:
        raise ValueError("changes must not be empty")
    refused = sorted(name for name in changes if name not in EDITABLE_FIELDS)
    if refused:
        raise RequestEditRefused(
            "field_not_editable", f"{', '.join(refused)} (editable: {', '.join(EDITABLE_FIELDS)})"
        )

    link_before = effective_expense_link(request_obj=request_obj, tenant=tenant)
    _ensure_not_payroll_or_investment(request_obj, link_before)

    parsed = {
        name: _parse_value(tenant=tenant, request_obj=request_obj, name=name, value=changes[name])
        for name in EDITABLE_FIELDS
        if name in changes
    }

    vendor_ref = parsed.get("vendor_ref", _current_object(request_obj, "vendor_ref"))
    if "vendor" in parsed and vendor_ref is not None:
        raise RequestEditRefused(
            "field_not_editable", "vendor: the name follows vendor_ref while a directory vendor is set"
        )
    if "vendor_ref" in parsed and vendor_ref is not None:
        parsed["vendor"] = (vendor_ref.name or "")[: _field("vendor").max_length]

    if "payment_type" in parsed and parsed["payment_type"] != request_obj.payment_type and (
        parsed["payment_type"] in INVEST_PAYMENT_TYPES or request_obj.payment_type in INVEST_PAYMENT_TYPES
    ):
        raise RequestEditRefused(
            "invest_payment_type_change", "investment payment types are changed in the investments module"
        )

    plan = EditPlan(request_id=request_obj.pk, unlink=bool(unlink), link_before=link_before)
    for name in EDITABLE_FIELDS:
        if name not in parsed:
            continue
        new = parsed[name]
        old = _current(request_obj, name)
        if _comparable(name, new) == old:
            continue
        plan.attrs[name] = new
        plan.updates[_field(name).attname] = _comparable(name, new)
        old_obj = _current_object(request_obj, name) if _field(name).is_relation else old
        plan.diff.append({"field": name, "before": _json_value(old), "after": _json_value(_comparable(name, new))})
        plan.lines.append((name, _label(name, old_obj), _label(name, new)))
    if not plan.attrs and not unlink:
        raise ValueError("Nothing to change: every value equals the current one")

    if plan.attrs:
        rule_error = portal_rule_error(tenant=tenant, request_obj=request_obj, attrs=dict(plan.attrs))
        if rule_error:
            raise RequestEditRefused("portal_rule_violation", rule_error)
        check_request_mutation(request_obj=request_obj, attrs=dict(plan.attrs))
    _plan_link(plan, tenant=tenant, request_obj=request_obj, allow_mismatch=allow_mismatch)
    _add_warnings(plan, request_obj=request_obj)
    return plan


def _plan_link(plan: EditPlan, *, tenant, request_obj: Request, allow_mismatch: bool) -> None:
    link_before = plan.link_before
    if plan.unlink:
        if not _has_link(link_before) and request_obj.expense_ref_id is None:
            raise RequestEditRefused("no_expense_link", f"request {request_obj.pk} has no expense link")
        plan.link_action = LINK_UNLINK
        plan.link_after = (None, None, None)
        plan.updates.update({"expense_id": None, "expense_ref_id": None, "expense_ref_target": None})
        plan.diff.append({
            "field": "expense_link",
            "before": list(link_before),
            "after": [None, None, None],
        })
        return

    edited = copy.copy(request_obj)
    for name, value in plan.attrs.items():
        setattr(edited, _field(name).attname, _comparable(name, value))
    link_after = effective_expense_link(request_obj=edited, tenant=tenant)
    plan.link_after = link_after
    if not _has_link(link_before) and not _has_link(link_after):
        plan.link_action = LINK_NONE
        return

    resolved_after = _resolved_ref(edited, tenant)
    if resolved_after is not None and link_before[1] is None:
        # The number finds an expense for the first time: the portal links it on the next read.
        plan.link_action = LINK_LINK
        plan.diff.append({"field": "expense_link", "before": list(link_before), "after": list(link_after)})
        return
    if resolved_after is not None and (link_after[1], link_after[2]) != (link_before[1], link_before[2]):
        raise RequestEditRefused(
            "expense_link_would_change",
            f"after the edit the document number finds another expense ({link_after[2]} #{link_after[1]}); "
            "remove the current link first with unlink",
        )
    if link_before[1] is not None and _resolved_ref(request_obj, tenant) is not None and resolved_after is None:
        if not allow_mismatch:
            raise RequestEditRefused(
                "expense_link_would_break",
                "after the edit the document number no longer finds the linked expense; "
                "pass allow_mismatch=true only if the owner agreed, or unlink",
            )
        plan.link_action = LINK_BREAK
        plan.warnings.append(LINK_BREAK_WARNING)
        return
    plan.link_action = LINK_KEEP


def _add_warnings(plan: EditPlan, *, request_obj: Request) -> None:
    changed = set(plan.attrs)
    if request_obj.status == Request.STATUS_PAYED:
        if changed & REPORT_FIELDS:
            plan.warnings.append(PAID_REPORTS_WARNING)
        if "wallet_ref" in changed:
            plan.warnings.append(PAID_WALLET_WARNING)
        if "payed_at" in changed:
            plan.warnings.append(PAID_PAYED_AT_WARNING)
    if changed & set(DATETIME_FIELDS):
        plan.warnings.append(CREATED_SUBMITTED_WARNING)


def apply_request_update(*, tenant, plan: EditPlan) -> None:
    """Write the plan (checked under the row lock) with update(); raises if the row is gone."""
    if not plan.updates:
        return
    if not Request.all_objects.filter(pk=plan.request_id, tenant=tenant).update(**plan.updates):
        raise ValueError(f"Request {plan.request_id} not found in this tenant")


# ---------------------------------------------------------------------------
# unlink_expense
# ---------------------------------------------------------------------------

def linked_expense_summary(tenant, link: tuple) -> dict[str, Any] | None:
    from apps.modules.requests.expense_reconciliation_adapters import ALL_ADAPTERS

    _, ref_id, target = link
    if ref_id is None:
        return None
    adapter = next((a for a in ALL_ADAPTERS.values() if a.ref_target == target), None)
    if adapter is None:
        return {"kind": target or "", "id": ref_id, "doc_no": "", "date": None, "amount": None}
    expense = adapter.model.objects.filter(pk=ref_id, tenant=tenant).first()
    if expense is None:
        return {"kind": adapter.key, "id": ref_id, "doc_no": "", "date": None, "amount": None}
    day = getattr(expense, adapter.date_field)
    if isinstance(day, datetime.datetime):
        day = timezone.localtime(day).date() if timezone.is_aware(day) else day.date()
    doc_no = (expense.doc_no if adapter.key == "bank" else expense.external_id) or ""
    return {
        "kind": adapter.key,
        "id": expense.id,
        "doc_no": doc_no,
        "date": day,
        "amount": getattr(expense, adapter.amount_field),
    }


def plan_unlink_expense(*, tenant, request_obj: Request) -> UnlinkPlan:
    """Read-only checks of removing the request's expense link (document number included)."""
    _ensure_not_deleted(request_obj)
    if request_obj.tenant_id != tenant.id:
        raise ValueError(f"Request {request_obj.pk} not found in this tenant")
    link = effective_expense_link(request_obj=request_obj, tenant=tenant)
    _ensure_not_payroll_or_investment(request_obj, link)
    if not _has_link(link) and request_obj.expense_ref_id is None:
        raise RequestEditRefused("no_expense_link", f"request {request_obj.pk} has no expense link")
    attrs = {"expense_id": None, "expense_ref_id": None, "expense_ref_target": None}
    check_request_mutation(request_obj=request_obj, attrs=dict(attrs))
    return UnlinkPlan(
        request_id=request_obj.pk,
        link_before=link,
        expense=linked_expense_summary(tenant, link),
        updates=attrs,
    )


def apply_unlink_expense(*, tenant, plan: UnlinkPlan) -> None:
    if not Request.all_objects.filter(pk=plan.request_id, tenant=tenant).update(**plan.updates):
        raise ValueError(f"Request {plan.request_id} not found in this tenant")
