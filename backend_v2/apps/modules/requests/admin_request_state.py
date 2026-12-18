"""
Request state for confirmed admin edits: snapshot, stable hash, restore, dependent records.

Used by the MCP assistant edit tools (apps/mcp_server/request_snapshots.py and
apps/mcp_server/tools/assistant_request_edits.py); this module does not import apps.mcp_server.

- effective_expense_link: the expense link a request has once the portal reads it. The portal
  serializer calls maybe_persist_request_expense_ref on every read (expense_refs.py), which may
  normalise expense_id and rewrite expense_ref_*; this is the same computation without writing,
  so a state taken before a read and after it is the same.
- capture_request_state: everything needed to put the request back (concrete fields,
  approvals, ids of dependent records). Loads through Request.all_objects, DELETED included.
- hash_state: SHA-256 over STABLE_HASH_FIELDS only — raw expense_id / expense_ref_* are
  replaced by the effective link, approvals lose card bookkeeping (telegram_message_id,
  decided_at, recipient ids), comments and attachments are not part of the state.
- restore_request_state: writes the saved fields back with queryset.update() (no save(), no
  signals, nothing deleted); approvals added after the snapshot are cancelled.
- related_added: dependent records created after a snapshot (RELATED_LINKS + payroll link);
  an undo must not run over them.
- expense_claimed_elsewhere: requests that took over the expense a snapshot was linked to;
  an undo must not link that expense to a second request.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.apps import apps as django_apps

from apps.modules.requests.expense_refs import (
    _normalize_expense_id_on_match,
    expense_ref_target_for,
    resolve_request_expense_ref,
)
from apps.modules.requests.models import Approval, Request

# Request fields written back by restore_request_state. Not restored: id, tenant, created_by,
# title (derived from the tenant name on save).
RESTORE_FIELDS: tuple[str, ...] = (
    "company_payer",
    "category",
    "vendor",
    "vendor_ref",
    "contract_ref",
    "wallet_ref",
    "description",
    "amount",
    "currency",
    "payment_type",
    "urgency",
    "requester",
    "payment_purpose",
    "submitted_at",
    "created_at",
    "status",
    "payed_at",
    "expense_id",
    "expense_ref_id",
    "expense_ref_target",
    "file_link",
    "expense_year",
    "expense_month",
    "expense_day",
    "billing_date",
    "amortization_months",
    "amortization_start_date",
)

# Raw link fields: the portal rewrites them on read, so the hash uses effective_expense_link instead.
LINK_FIELDS: tuple[str, ...] = ("expense_id", "expense_ref_id", "expense_ref_target")

# Approval fields saved in a snapshot and written back on restore (telegram_message_id is
# saved for reference but never written back: the card stays where it is).
APPROVAL_SNAPSHOT_FIELDS: tuple[str, ...] = (
    "id",
    "step",
    "step_type",
    "decision",
    "comment",
    "approver_user_id",
    "approver_recipient_id",
    "decided_at",
    "telegram_message_id",
)
APPROVAL_RESTORE_FIELDS: tuple[str, ...] = (
    "step",
    "step_type",
    "decision",
    "comment",
    "approver_user_id",
    "approver_recipient_id",
    "decided_at",
)
# Approval fields that define the state; card bookkeeping is left out.
APPROVAL_HASH_FIELDS: tuple[str, ...] = ("id", "step", "step_type", "decision", "comment", "approver_user_id")


def _request_hash_fields() -> tuple[str, ...]:
    return tuple(
        f.attname for f in Request._meta.concrete_fields if f.name not in LINK_FIELDS
    )


STABLE_HASH_FIELDS: tuple[str, ...] = _request_hash_fields()


@dataclass(frozen=True)
class RelatedLink:
    """A record of another module that hangs on a request (looked up lazily by app label)."""

    key: str
    app_label: str
    model_name: str
    # PROTECT: the request cannot be deleted while the record exists.
    protected: bool = False


RELATED_LINKS: tuple[RelatedLink, ...] = (
    RelatedLink("dividend_payout_link", "dividend_payouts", "DividendPayoutLink"),
    RelatedLink("cash_transfer_target", "cash_desk", "CashRegisterTransferTarget"),
    RelatedLink("cash_desk_message", "cash_desk", "CashDeskMessage"),
    RelatedLink("card_topup_notifications", "cash_desk", "CardTopupNotification"),
    RelatedLink("cash_withdrawal_receipt", "cash_withdrawals", "CashWithdrawalReceipt", protected=True),
    RelatedLink("investment_links", "investments", "ProjectInvestmentRequestLink", protected=True),
)
# Not a table: a request linked to a payroll document (expense_ref_target='payroll').
PAYROLL_LINK_KEY = "payroll"


# ---------------------------------------------------------------------------
# Effective expense link
# ---------------------------------------------------------------------------

def effective_expense_link(*, request_obj: Request, tenant) -> tuple[str | None, int | None, str | None]:
    """(expense_id, expense_ref_id, expense_ref_target) as maybe_persist_request_expense_ref leaves them.

    Mirrors expense_refs.maybe_persist_request_expense_ref without writing: the document
    number resolves to an expense -> that expense (and, for cash / payroll, the normalised
    number); otherwise the stored ref stays as it is.
    """
    expense_id = request_obj.expense_id
    raw = str(expense_id or "").strip()
    resolved = None
    if raw:
        resolved, normalized = resolve_request_expense_ref(
            tenant=tenant,
            payment_type=request_obj.payment_type,
            category=request_obj.category,
            expense_id_raw=raw,
            expense_year=request_obj.expense_year,
            amount=request_obj.amount,
        )
        if (
            normalized
            and _normalize_expense_id_on_match(payment_type=request_obj.payment_type)
            and expense_id != normalized
        ):
            expense_id = normalized
    target = expense_ref_target_for(payment_type=request_obj.payment_type, category=request_obj.category)
    if resolved is not None and target:
        return expense_id, resolved, target
    return expense_id, request_obj.expense_ref_id, request_obj.expense_ref_target


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------

def _json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    return value


def _related_model(link: RelatedLink):
    try:
        return django_apps.get_model(link.app_label, link.model_name)
    except LookupError:
        # Module not installed: it cannot hold records of this request.
        return None


def capture_related(*, request_id: int) -> dict[str, list[int]]:
    """Ids of dependent records per RELATED_LINKS key (keys of missing modules are left out)."""
    related: dict[str, list[int]] = {}
    for link in RELATED_LINKS:
        model = _related_model(link)
        if model is None:
            continue
        related[link.key] = sorted(model.objects.filter(request_id=request_id).values_list("pk", flat=True))
    return related


def load_request(*, tenant, request_id: int, for_update: bool = False) -> Request | None:
    """The request of this tenant whatever its status (DELETED included)."""
    qs = Request.all_objects.filter(pk=request_id, tenant=tenant)
    if for_update:
        qs = qs.select_for_update(of=("self",))
    return qs.first()


def capture_request_state(*, request_obj: Request, tenant) -> dict[str, Any]:
    """A JSON-safe snapshot of the request as stored (pass an instance loaded from the database)."""
    fields = {
        f.attname: _json_value(f.value_from_object(request_obj)) for f in Request._meta.concrete_fields
    }
    approvals = [
        {key: _json_value(value) for key, value in row.items()}
        for row in Approval.objects.filter(request_id=request_obj.pk).order_by("id").values(*APPROVAL_SNAPSHOT_FIELDS)
    ]
    link = effective_expense_link(request_obj=request_obj, tenant=tenant)
    return {
        "request_id": request_obj.pk,
        "fields": fields,
        "effective_link": [link[0], link[1], link[2]],
        "approvals": approvals,
        "related": capture_related(request_id=request_obj.pk),
        PAYROLL_LINK_KEY: link[2] == Request.EXPENSE_REF_TARGET_PAYROLL
        or request_obj.expense_ref_target == Request.EXPENSE_REF_TARGET_PAYROLL,
    }


# ---------------------------------------------------------------------------
# Hash
# ---------------------------------------------------------------------------

def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def hash_state(state: dict[str, Any]) -> str:
    """SHA-256 of the stable part of a snapshot (unchanged by reading the request or its cards)."""
    fields = state["fields"]
    stable = {
        "fields": {name: fields.get(name) for name in STABLE_HASH_FIELDS},
        "effective_link": list(state["effective_link"]),
        "approvals": [{key: row.get(key) for key in APPROVAL_HASH_FIELDS} for row in state["approvals"]],
    }
    return hashlib.sha256(_canonical(stable).encode("utf-8")).hexdigest()


def combine_hashes(hashes: dict[int, str]) -> str:
    """One hash over several requests' hashes, in ascending request id order."""
    joined = "|".join(f"{int(request_id)}:{hashes[request_id]}" for request_id in sorted(hashes, key=int))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def combined_hash(states: list[dict[str, Any]]) -> str:
    """combine_hashes over hash_state of each snapshot."""
    return combine_hashes({int(state["request_id"]): hash_state(state) for state in states})


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------

def _field_value(model, attname: str, value: Any) -> Any:
    field = next(f for f in model._meta.concrete_fields if f.attname == attname)
    if value is None:
        return None
    target = field.target_field if field.is_relation else field
    return target.to_python(value)


def restore_request_state(*, tenant, state: dict[str, Any]) -> int:
    """Write a snapshot back; returns the number of approvals cancelled.

    Request fields of RESTORE_FIELDS (status and the raw expense link included) are written
    with update(); approvals of the snapshot get their decision fields back (their cards stay);
    approvals created after the snapshot are cancelled, never deleted.
    """
    request_id = int(state["request_id"])
    saved = state["fields"]
    values = {}
    for name in RESTORE_FIELDS:
        attname = Request._meta.get_field(name).attname
        values[attname] = _field_value(Request, attname, saved.get(attname))
    updated = Request.all_objects.filter(pk=request_id, tenant=tenant).update(**values)
    if not updated:
        raise ValueError(f"Request {request_id} not found in this tenant")

    saved_ids = []
    for row in state["approvals"]:
        saved_ids.append(row["id"])
        Approval.objects.filter(pk=row["id"], request_id=request_id).update(
            **{name: _field_value(Approval, name, row.get(name)) for name in APPROVAL_RESTORE_FIELDS}
        )
    return (
        Approval.objects.filter(request_id=request_id)
        .exclude(pk__in=saved_ids)
        .exclude(decision=Approval.DECISION_CANCELED)
        .update(decision=Approval.DECISION_CANCELED)
    )


# ---------------------------------------------------------------------------
# Dependent records
# ---------------------------------------------------------------------------

def related_added(before: dict[str, Any], current: dict[str, Any]) -> list[dict[str, Any]]:
    """Dependent records present now but not in `before` (and a payroll link that appeared)."""
    added: list[dict[str, Any]] = []
    before_related = before.get("related") or {}
    for link in RELATED_LINKS:
        now_ids = (current.get("related") or {}).get(link.key)
        if now_ids is None:
            continue
        new_ids = sorted(set(now_ids) - set(before_related.get(link.key) or []))
        if new_ids:
            added.append({"link": link.key, "ids": new_ids, "protected": link.protected})
    if current.get(PAYROLL_LINK_KEY) and not before.get(PAYROLL_LINK_KEY):
        added.append({"link": PAYROLL_LINK_KEY, "ids": [], "protected": False})
    return added


def expense_claimed_elsewhere(
    *, tenant, before: dict[str, Any], current: dict[str, Any], exclude_ids=()
) -> list[int]:
    """Other requests of the tenant that hold the expense `before` was linked to and `current` is not.

    A restore writes the raw expense link back without asking whether the expense was linked
    to another request meanwhile (one expense, two requests). Requests of exclude_ids (the
    ones restored together) are not counted: they go back to their own saved states.
    """
    _, ref_id, target = before.get("effective_link") or (None, None, None)
    if ref_id is None or not target:
        return []
    now = current.get("effective_link") or (None, None, None)
    if (now[1], now[2]) == (ref_id, target):
        return []
    skip = {int(before["request_id"]), *(int(i) for i in exclude_ids)}
    return sorted(
        Request.all_objects.filter(tenant=tenant, expense_ref_target=target, expense_ref_id=ref_id)
        .exclude(pk__in=skip)
        .values_list("pk", flat=True)
    )
