"""
Tenant admin merges requests into one, bypassing the portal flow (MCP merge_requests:
apps/mcp_server/tools/assistant_request_edits.py).

plan_merge_requests only reads and raises RequestEditRefused (a ValueError whose message starts
with a stable code), ValueError or DRF errors of the mutation guards (check_request_mutation is
never bypassed); apply_merge_plan writes with queryset.update() — no save(), no signals, no
approval routing, no PAYED / REJECTED hooks, nothing is removed or copied.

- Checks: at least one source, the target not among the sources and no duplicates
  (same_request), every request of the tenant, none DELETED (request_deleted), one currency
  (currency_mismatch), none of a payroll document or an investment
  (request_linked_to_payroll_or_investment), the guards for every request.
- Target: amount = the sum of all requests, the description gets one line per source
  ("Объединена с №… (сумма …)"); its status, approvals and expense link stay.
- Sources: what plan_delete_request does — status DELETED, pending approvals cancelled, the
  expense link (expense_id + expense_ref_*) removed.
- Different statuses are allowed with a warning; so are different payment types (canonical),
  categories, payers, vendor / contract / wallet and expense periods. A paid target warns about
  reports of past periods and about unpaid sources; an unpaid target with approvals already
  given warns that the merged amount is not re-approved.
- merge_context (preview only, nothing is written): the expense that fits the merged request
  (by the document numbers of all requests through the portal resolver with the new amount and
  year, then by amount and year), the expenses that become "without a request" (the target's
  too, when its document number no longer finds its expense), attachments of the sources
  (listed by id, never copied) and cash revenues in the same currency that look related by
  amount or the whole request number in their comment, around the payment dates (shown, never
  changed). The link itself is a separate link_expense_to_request call.

This module does not import apps.mcp_server.
"""

from __future__ import annotations

import copy
import datetime
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from django.apps import apps as django_apps
from django.db.models import Q

from apps.modules.requests.admin_request_edit import (
    LINK_BREAK_WARNING,
    PAID_REPORTS_WARNING,
    RequestEditRefused,
    _clean,
    _ensure_not_deleted,
    _ensure_not_payroll_or_investment,
    _resolved_ref,
    linked_expense_summary,
)
from apps.modules.requests.admin_request_state import _json_value, capture_related, effective_expense_link
from apps.modules.requests.admin_request_status import (
    StatusPlan,
    _ensure_tenant,
    _require_reason,
    apply_status_plan,
    plan_delete_request,
)
from apps.modules.requests.expense_reconciliation_adapters import ALL_ADAPTERS
from apps.modules.requests.expense_reconciliation_core import EXPENSE_MATCH_WINDOW_DAYS, payed_at_to_date
from apps.modules.requests.expense_refs import expense_ref_target_for, resolve_request_expense_ref
from apps.modules.requests.models import Approval, Request, RequestAttachment
from apps.modules.requests.payment_type_families import canonical_payment_type
from apps.modules.requests.payment_type_policies import check_request_mutation

MAX_SOURCES = 10
CANDIDATE_LIMIT = 5
CASH_REVENUE_LIMIT = 10

MATCH_DOCUMENT_NUMBER = "document_number"
MATCH_AMOUNT = "amount"
MATCH_COMMENT = "comment"

# Written into the target's description, one line per source.
MERGED_DESCRIPTION_LINE = "Объединена с №{request_id} (сумма {amount} {currency})"

# Records of other modules that carry money on a request (RELATED_LINKS keys). A merge moves the
# amount into the target and deletes the sources, so a request held by any of them is refused
# (owner's decision 19.12): the payout / withdrawal / transfer would stay on a deleted request or
# no longer match the target's new amount. Investments and payroll are refused separately.
MONEY_LINK_KEYS: tuple[str, ...] = ("dividend_payout_link", "cash_withdrawal_receipt", "cash_transfer_target")


def _ensure_no_money_records(request_obj: Request) -> None:
    related = capture_related(request_id=request_obj.pk)
    held = [f"{key} {related[key]}" for key in MONEY_LINK_KEYS if related.get(key)]
    if held:
        raise RequestEditRefused(
            "request_has_money_records",
            f"request #{request_obj.pk} is held by {', '.join(held)}; settle them in their module first",
        )


STATUSES_DIFFER_WARNING = (
    "The requests have different statuses ({statuses}); the merged request keeps the target's status {status}."
)
TARGET_LINK_AMOUNT_WARNING = (
    "The target stays linked to {label} with amount {amount}, the merged amount is {total}: "
    "move the link with link_expense_to_request (replace_existing) if the owner agrees."
)
TARGET_LINK_CHANGES_WARNING = (
    "With the merged amount the target's document number finds {label}: the portal links it on the next read."
)
NO_CANDIDATE_WARNING = (
    "No {kind} expense of {total} fits the merged request; after the merge link it by hand if it exists."
)
SEVERAL_CANDIDATES_WARNING = (
    "Several {kind} expenses fit the merged request ({ids}); choose one with the owner before linking."
)
CASH_REVENUES_WARNING = (
    "Cash revenues that look related are listed in cash_revenues; they are not changed by the merge."
)
ATTRIBUTES_DIFFER_WARNING = (
    "The sources differ from the target in {fields}; the merged amount goes to the target's values "
    "(its P&L, budget, payer and expense type), the sources' values are lost."
)
TARGET_PAID_SOURCES_NOT_WARNING = (
    "The target is paid but sources {ids} are not: their amounts become paid with the target's payment date."
)
APPROVALS_GIVEN_WARNING = (
    "The target already has approvals given for its old amount {amount}; the merged amount {total} is not "
    "re-approved: send it back with set_request_status if the owner wants a new approval."
)
TARGET_LINK_LOST_WARNING = (
    "The target is linked to {label} only by its document number; with the merged amount the number no "
    "longer finds it, so the target becomes without an expense: link it again with link_expense_to_request."
)

# Request attributes whose difference between the target and a source is worth a warning.
_COMPARED_FIELDS = (
    ("payment_type", lambda r: canonical_payment_type(r.payment_type)),
    ("category", lambda r: r.category),
    ("company_payer", lambda r: r.company_payer),
    ("vendor_ref", lambda r: r.vendor_ref_id),
    ("contract_ref", lambda r: r.contract_ref_id),
    ("wallet_ref", lambda r: r.wallet_ref_id),
    ("expense_year", lambda r: r.expense_year),
    ("expense_month", lambda r: r.expense_month),
)


@dataclass
class MergePlan:
    target_id: int
    source_ids: list[int]
    currency: str
    amount_before: Decimal
    amount_after: Decimal
    description_before: str
    description_after: str
    # attname -> value for queryset.update() of the target
    target_updates: dict[str, Any] = field(default_factory=dict)
    sources: list[StatusPlan] = field(default_factory=list)
    target_link: tuple = (None, None, None)
    warnings: list[str] = field(default_factory=list)

    def diff(self) -> dict[str, Any]:
        return {
            "target": {
                "request_id": self.target_id,
                "fields": [
                    {"field": "amount", "before": _json_value(self.amount_before), "after": _json_value(self.amount_after)},
                    {"field": "description", "before": self.description_before, "after": self.description_after},
                ],
            },
            "sources": [p.diff() for p in self.sources],
        }

    def target_lines(self) -> list[tuple[str, Any, Any]]:
        """(field, before, after) for the target's comment (the description is described apart)."""
        return [("amount", self.amount_before, self.amount_after)]


def amount_text(amount) -> str:
    """ "38 000 000.00" """
    return f"{Decimal(amount):,.2f}".replace(",", " ")


def merged_description(description: str, sources: list[Request]) -> str:
    lines = [
        MERGED_DESCRIPTION_LINE.format(request_id=s.pk, amount=amount_text(s.amount), currency=s.currency)
        for s in sources
    ]
    base = (description or "").rstrip()
    return "\n".join([base, *lines]) if base else "\n".join(lines)


def check_merge_ids(target_id: int, source_ids: list[int]) -> None:
    """The checks that need only the ids (callers run them before loading any request)."""
    if not source_ids:
        raise ValueError("source_ids must not be empty")
    if len(source_ids) > MAX_SOURCES:
        raise ValueError(f"At most {MAX_SOURCES} source requests in one merge")
    if int(target_id) in source_ids or len(set(source_ids)) != len(source_ids):
        raise RequestEditRefused(
            "same_request", "the target must not be among the sources and every source must be given once"
        )


def _check_ids(target: Request, sources: list[Request]) -> None:
    check_merge_ids(target.pk, [s.pk for s in sources])


def _merge_warnings(*, target: Request, sources: list[Request], total: Decimal) -> list[str]:
    """Warnings about what the merge changes besides the plan's diff."""
    warnings = []
    statuses = sorted({r.status for r in [target, *sources]})
    if len(statuses) > 1:
        warnings.append(STATUSES_DIFFER_WARNING.format(statuses=", ".join(statuses), status=target.status))
    differing = [
        name for name, value in _COMPARED_FIELDS
        if any(value(s) != value(target) for s in sources)
    ]
    if differing:
        warnings.append(ATTRIBUTES_DIFFER_WARNING.format(fields=", ".join(differing)))
    if target.status == Request.STATUS_PAYED:
        if total != target.amount:
            warnings.append(PAID_REPORTS_WARNING)
        unpaid = [s.pk for s in sources if s.status != Request.STATUS_PAYED]
        if unpaid:
            warnings.append(TARGET_PAID_SOURCES_NOT_WARNING.format(ids=", ".join(f"#{i}" for i in unpaid)))
    elif Approval.objects.filter(request=target, decision=Approval.DECISION_APPROVED).exists():
        warnings.append(APPROVALS_GIVEN_WARNING.format(amount=target.amount, total=total))
    return warnings


def plan_merge_requests(*, tenant, target: Request, sources: list[Request], reason: str) -> MergePlan:
    """What merging the sources into the target would write; raises RequestEditRefused / ValueError / DRF errors."""
    _check_ids(target, sources)
    everything = [target, *sources]
    for r in everything:
        _ensure_tenant(r, tenant)
    _require_reason(reason)
    for r in everything:
        _ensure_not_deleted(r)
    mismatched = sorted({r.currency for r in everything if r.currency != target.currency})
    if mismatched:
        raise RequestEditRefused(
            "currency_mismatch",
            f"the target is in {target.currency}, sources in {', '.join(mismatched)}; only one currency is merged",
        )
    links = {r.pk: effective_expense_link(request_obj=r, tenant=tenant) for r in everything}
    for r in everything:
        # Moving money away from a payroll document or an investment request would break them.
        _ensure_not_payroll_or_investment(r, links[r.pk])
        _ensure_no_money_records(r)

    sources = sorted(sources, key=lambda s: s.pk)
    total = _clean("amount", sum((Decimal(r.amount) for r in everything), Decimal("0")))
    description = merged_description(target.description, sources)
    check_request_mutation(request_obj=target, attrs={"amount": total, "description": description})

    plan = MergePlan(
        target_id=target.pk,
        source_ids=[s.pk for s in sources],
        currency=target.currency,
        amount_before=target.amount,
        amount_after=total,
        description_before=target.description,
        description_after=description,
        target_updates={"amount": total, "description": description},
        target_link=links[target.pk],
    )
    for source in sources:
        source_plan = plan_delete_request(tenant=tenant, request_obj=source, reason=reason)
        plan.sources.append(source_plan)
        plan.warnings.extend(w for w in source_plan.warnings if w not in plan.warnings)
    plan.warnings.extend(_merge_warnings(target=target, sources=sources, total=total))
    return plan


def apply_merge_plan(*, tenant, plan: MergePlan) -> None:
    """Write the plan (checked under the row locks) with update()."""
    if not Request.all_objects.filter(pk=plan.target_id, tenant=tenant).update(**plan.target_updates):
        raise ValueError(f"Request {plan.target_id} not found in this tenant")
    for source_plan in plan.sources:
        apply_status_plan(tenant=tenant, plan=source_plan)


# ---------------------------------------------------------------------------
# Preview context (read only)
# ---------------------------------------------------------------------------

def _adapter_for(target: Request):
    ref_target = expense_ref_target_for(payment_type=target.payment_type, category=target.category)
    return next((a for a in ALL_ADAPTERS.values() if a.ref_target == ref_target), None)


def _has_field(model, name: str) -> bool:
    return any(f.name == name for f in model._meta.concrete_fields)


def expense_candidates(*, tenant, target: Request, requests: list[Request], total: Decimal) -> list[dict[str, Any]]:
    """Expenses that fit the merged request: by the document numbers of all requests (portal
    resolver with the merged amount and the target's year), then by amount and year."""
    adapter = _adapter_for(target)
    if adapter is None:
        return []
    found: dict[int, str] = {}
    numbers = []
    for r in requests:
        raw = str(r.expense_id or "").strip()
        if raw and raw not in numbers:
            numbers.append(raw)
    for raw in numbers:
        ref, _ = resolve_request_expense_ref(
            tenant=tenant,
            payment_type=target.payment_type,
            category=target.category,
            expense_id_raw=raw,
            expense_year=target.expense_year,
            amount=total,
        )
        if ref is not None:
            found.setdefault(ref, MATCH_DOCUMENT_NUMBER)
    qs = adapter.model.objects.filter(tenant=tenant, **{adapter.amount_field: total})
    if target.expense_year is not None:
        if _has_field(adapter.model, "expense_year"):
            qs = qs.filter(expense_year=target.expense_year)
        else:
            qs = qs.filter(**{f"{adapter.date_field}__year": target.expense_year})
    for pk in qs.order_by("-id").values_list("pk", flat=True)[:CANDIDATE_LIMIT]:
        found.setdefault(pk, MATCH_AMOUNT)

    merged_ids = [r.pk for r in requests]
    candidates = []
    for pk, match in found.items():
        summary = linked_expense_summary(tenant, (None, pk, adapter.ref_target)) or {}
        summary["match"] = match
        summary["linked_requests"] = sorted(
            Request.objects.filter(tenant=tenant, expense_ref_target=adapter.ref_target, expense_ref_id=pk)
            .exclude(pk__in=merged_ids)
            .values_list("pk", flat=True)
        )
        candidates.append(summary)
    return candidates


def source_attachments(*, sources: list[Request]) -> list[dict[str, Any]]:
    """Attachments of the sources, by id (they stay on the source requests; nothing is copied)."""
    return list(
        RequestAttachment.objects.filter(request_id__in=[s.pk for s in sources])
        .order_by("request_id", "id")
        .values("id", "request_id", "file_name")
    )


def _day_range(requests: list[Request]) -> tuple[datetime.date, datetime.date] | None:
    days = [d for d in (payed_at_to_date(r.payed_at) for r in requests) if d is not None]
    if not days:
        return None
    window = datetime.timedelta(days=EXPENSE_MATCH_WINDOW_DAYS)
    return min(days) - window, max(days) + window


def _number_pattern(request_id: int) -> str:
    """The request number as a whole number in a text: 954 matches "№954", not "9549"."""
    return rf"(^|[^0-9]){request_id}([^0-9]|$)"


def related_cash_revenues(*, tenant, requests: list[Request], total: Decimal) -> list[dict[str, Any]]:
    """Cash revenues in the requests' currency that look related (the request number in the comment,
    or an amount of the merge), around the payment dates when they are known. Shown only; the merge
    never changes them."""
    try:
        model = django_apps.get_model("cashier", "CashRevenue")
    except LookupError:
        return []
    patterns = [_number_pattern(r.pk) for r in requests]
    condition = Q()
    for pattern in patterns:
        condition |= Q(comment__regex=pattern)
    qs = model.objects.filter(tenant=tenant, currency=requests[0].currency)
    days = _day_range(requests)
    if days is not None:
        amounts = {Decimal(r.amount) for r in requests} | {Decimal(total)}
        condition |= Q(total_sum__in=amounts)
        qs = qs.filter(revenue_at__date__gte=days[0], revenue_at__date__lte=days[1])
    rows = (
        qs.filter(condition)
        .order_by("-revenue_at", "-id")
        .values("id", "revenue_at", "total_sum", "currency", "operation", "comment")[:CASH_REVENUE_LIMIT]
    )
    result = []
    for row in rows:
        comment = row.pop("comment") or ""
        row["match"] = MATCH_COMMENT if any(re.search(p, comment) for p in patterns) else MATCH_AMOUNT
        result.append(row)
    return result


def unlinked_expenses(*, tenant, plan: MergePlan, target_link_after: tuple | None = None) -> list[dict[str, Any]]:
    """Expenses of the sources (and of the target, when the merged amount loses its link) that
    become "without a request"."""
    result = []
    if target_link_after is not None and plan.target_link[1] is not None and target_link_after[1] is None:
        result.append({
            "request_id": plan.target_id,
            "expense_link": list(plan.target_link),
            "expense": linked_expense_summary(tenant, plan.target_link),
        })
    for source_plan in plan.sources:
        if not source_plan.unlink:
            continue
        expense = linked_expense_summary(tenant, source_plan.link_before)
        result.append({
            "request_id": source_plan.request_id,
            "expense_link": list(source_plan.link_before),
            "expense": expense,
        })
    return result


def merge_context(*, tenant, plan: MergePlan, target: Request, sources: list[Request]) -> dict[str, Any]:
    """Everything the preview shows besides the diff, and the warnings that come with it."""
    requests = [target, *sources]
    total = plan.amount_after
    candidates = expense_candidates(tenant=tenant, target=target, requests=requests, total=total)
    cash_revenues = related_cash_revenues(tenant=tenant, requests=requests, total=total)
    warnings: list[str] = []

    edited = copy.copy(target)
    edited.amount = total
    link_after = effective_expense_link(request_obj=edited, tenant=tenant)
    target_expense = linked_expense_summary(tenant, plan.target_link)
    if target_expense is not None:
        label = f"{target_expense['kind']} #{target_expense['id']}"
    else:
        label = f"{plan.target_link[2]} #{plan.target_link[1]}"
    if plan.target_link[1] is not None and link_after[1] is None:
        # Linked only by the document number, which found the expense by the old amount.
        warnings.append(TARGET_LINK_LOST_WARNING.format(label=label))
    elif target_expense is not None and target_expense.get("amount") is not None and target_expense["amount"] != total:
        if _resolved_ref(target, tenant) is not None and _resolved_ref(edited, tenant) is None:
            # The stored link stays now, but the portal drops it on the next save of the form.
            warnings.append(LINK_BREAK_WARNING)
        else:
            warnings.append(TARGET_LINK_AMOUNT_WARNING.format(
                label=label, amount=target_expense["amount"], total=total,
            ))
    if link_after[1] is not None and (link_after[1], link_after[2]) != (plan.target_link[1], plan.target_link[2]):
        warnings.append(TARGET_LINK_CHANGES_WARNING.format(label=f"{link_after[2]} #{link_after[1]}"))

    adapter = _adapter_for(target)
    if adapter is not None:
        if not candidates:
            warnings.append(NO_CANDIDATE_WARNING.format(kind=adapter.key, total=total))
        elif len(candidates) > 1:
            warnings.append(SEVERAL_CANDIDATES_WARNING.format(
                kind=adapter.key, ids=", ".join(f"#{c['id']}" for c in candidates)
            ))
    if cash_revenues:
        warnings.append(CASH_REVENUES_WARNING)
    return {
        "expense_type": adapter.key if adapter is not None else None,
        "expense_candidates": candidates,
        "target_link": {"before": list(plan.target_link), "after": list(link_after)},
        "unlinked_expenses": unlinked_expenses(tenant=tenant, plan=plan, target_link_after=link_after),
        "attachments": source_attachments(sources=sources),
        "cash_revenues": cash_revenues,
        "warnings": warnings,
    }
