"""MCP assistant tools, confirmed request edits (stage 1): update_request, unlink_expense,
undo_assistant_action. Live tenant admins only (ensure_live_admin, module "requests");
setting, removing or restoring a link to an expense also needs that expense's module.

Every tool takes dry_run (default True):
- dry_run=True: nothing changes; the answer shows the diff, side effects and warnings and
  carries a confirm_token bound to the caller, company, tool, parameters, diff and the stable
  state hash of the request(s) (apps/mcp_server/edit_tokens.py);
- dry_run=False: needs that confirm_token. Inside one transaction (journaled_edit): tenant lock
  and daily ceiling, row locks, token check against the current state, the plan again (its
  diff must equal the previewed one), snapshot before, the edit,
  snapshot after, a comment from "Sistema" (pk=1). Telegram cards are refreshed after commit.
  No approval routing, no PAYED / REJECTED hooks, no new cards.

Order of every tool: resolve_caller -> action_log -> ensure_live_admin, so each call that
reaches the tenant leaves exactly one AssistantActionLog row. Business rules live in
apps/modules/requests/admin_request_edit.py and admin_request_state.py; Russian texts in
apps/mcp_server/request_edit_actions.py.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from django.db import transaction

from apps.mcp_server.assistant_actions import (
    action_log,
    check_under_lock,
    display_name,
    ensure_admin,
    ensure_live_admin,
    expense_label_text,
    expense_number_label_text,
    resolve_caller,
    tenant_lock_key,
)
from apps.mcp_server.edit_tokens import (
    ConfirmTokenError,
    issue_confirm_token,
    verify_confirm_diff,
    verify_confirm_token,
)
from apps.mcp_server.models import AssistantActionLog, AssistantRequestSnapshot
from apps.mcp_server.request_edit_actions import (
    check_edit_tenant_limit,
    journal_text,
    journaled_edit,
    undo_comment_text,
    unlink_comment_text,
    update_comment_text,
)
from apps.mcp_server.request_snapshots import (
    after_hash_of,
    capture_states,
    drafts_before,
    fill_after,
    snapshots_of,
    state_hash,
)
from apps.mcp_server.tools.assistant_writes import EXPENSE_MODULES, _api_error, _request_summary
from apps.mcp_server.utils import json_safe

logger = logging.getLogger(__name__)

REQUESTS_MODULE = "requests"
REASON_MAX_CHARS = 1000
NEXT_STEP = (
    "Show this preview to the owner. Only after their explicit yes call again with the same "
    "arguments, dry_run=false and this confirm_token."
)
COMMON_SIDE_EFFECTS = [
    "A comment from the system user is added to the request.",
    "Existing Telegram cards of the request are refreshed; no new cards, no approval routing, "
    "no payment or rejection hooks.",
]
UNDO_IRREVERSIBLE = [
    "Comments already added stay (a new system comment records the undo).",
    "Telegram messages already sent stay; existing cards are only refreshed.",
    "Approvals created after the action are cancelled, not removed.",
]


def _phase(dry_run: bool) -> str:
    return AssistantActionLog.PHASE_PREVIEW if dry_run else AssistantActionLog.PHASE_EXECUTE


def _clean_reason(reason: str) -> str:
    clean = (reason or "").strip()
    if len(clean) > REASON_MAX_CHARS:
        raise ValueError(f"Reason is too long (max {REASON_MAX_CHARS} characters)")
    return clean


def _changes_dict(changes) -> dict:
    if isinstance(changes, str):
        try:
            changes = json.loads(changes or "{}")
        except ValueError:
            raise ValueError("changes must be a JSON object of field: value") from None
    if changes is None:
        return {}
    if not isinstance(changes, dict):
        raise ValueError("changes must be an object of field: value")
    return changes


def _load_request(tenant, request_id: int):
    """The request of this tenant whatever its status (refusals for DELETED come from the plan)."""
    from apps.modules.requests.admin_request_state import load_request

    r = load_request(tenant=tenant, request_id=int(request_id))
    if r is None:
        raise ValueError(f"Request {request_id} not found in this tenant")
    return r


def _lock_requests(tenant, request_ids) -> list:
    """Row locks of the requests in ascending id order (all statuses), inside the edit transaction."""
    from apps.modules.requests.models import Request

    ids = sorted({int(i) for i in request_ids})
    locked = list(
        Request.all_objects.select_for_update(of=("self",)).filter(pk__in=ids, tenant=tenant).order_by("id")
    )
    if [r.pk for r in locked] != ids:
        raise ValueError("Concurrent update: a request is gone, run the preview again")
    return locked


def _reload(tenant, request_ids) -> list:
    from apps.modules.requests.models import Request

    return list(Request.all_objects.filter(pk__in=list(request_ids), tenant=tenant).order_by("id"))


def _system_comment(request_id: int, body: str) -> None:
    from apps.modules.requests.command_options import system_user
    from apps.modules.requests.models import RequestComment

    author = system_user()
    if author is None:
        logger.warning("mcp assistant: system user pk=1 missing, edit comment skipped request_id=%s", request_id)
        return
    RequestComment.objects.create(request_id=request_id, created_by=author, body=body)


def _refresh_cards_on_commit(tenant, request_ids) -> None:
    """Refresh existing Telegram cards after commit; never part of the edit or its hash."""
    ids = sorted({int(i) for i in request_ids})

    def refresh():
        from apps.modules.telegram_approvals.services import refresh_request_messages

        for r in _reload(tenant, ids):
            try:
                refresh_request_messages(request_obj=r)
            except Exception:
                logger.exception(
                    "mcp assistant: card refresh failed after edit tenant_id=%s request_id=%s", tenant.id, r.pk
                )

    transaction.on_commit(refresh, robust=True)


def _plan_or_error(call):
    from rest_framework.exceptions import APIException

    try:
        return call()
    except APIException as exc:
        raise _api_error(exc) from exc


def _preview(*, tenant, user, tool: str, params: dict, diff: Any, current_hash: str, body: dict) -> dict:
    token, expires_at = issue_confirm_token(
        tenant_id=tenant.id, actor_id=user.id, tool=tool, params=params, diff=diff, state_hash=current_hash
    )
    return json_safe({
        "mode": "preview",
        **body,
        "notify_effects": [],
        "confirm_token": token,
        "expires_at": expires_at,
        "next_step": NEXT_STEP,
    })


def _require_token(confirm_token: str) -> None:
    if not (confirm_token or "").strip():
        raise ConfirmTokenError(ConfirmTokenError.MISSING)


def _ensure_expense_module(user, tenant, link) -> None:
    """Setting or removing a link to an expense needs that expense's module too (as link_expense_to_request).

    link: (expense_id, expense_ref_id, expense_ref_target); a typed number without an expense
    needs nothing more.
    """
    from apps.modules.requests.expense_reconciliation_adapters import ALL_ADAPTERS

    if not link or link[1] is None:
        return
    adapter = next((a for a in ALL_ADAPTERS.values() if a.ref_target == link[2]), None)
    if adapter is not None and adapter.key in EXPENSE_MODULES:
        ensure_admin(user, tenant, EXPENSE_MODULES[adapter.key])


def _expense_label(expense: dict | None, typed_number) -> str:
    if expense is None:
        return expense_number_label_text(str(typed_number or "").strip())
    return expense_label_text(
        kind=expense["kind"],
        expense_id=expense["id"],
        doc_no=expense["doc_no"],
        day=expense["date"],
        amount=expense["amount"],
    )


# ---------------------------------------------------------------------------
# update_request
# ---------------------------------------------------------------------------

def _update_diff(plan) -> dict[str, Any]:
    return {
        "fields": plan.diff,
        "expense_link": {
            "action": plan.link_action,
            "before": list(plan.link_before) if plan.link_before else None,
            "after": list(plan.link_after) if plan.link_after else None,
        },
        "warnings": plan.warnings,
    }


def update_request(
    tenant_id: int,
    request_id: int,
    changes,
    unlink: bool = False,
    allow_mismatch: bool = False,
    reason: str = "",
    dry_run: bool = True,
    confirm_token: str = "",
) -> dict[str, Any]:
    """Edit fields of a request on the owner's command (white list, link kept or removed)."""
    user, tenant = resolve_caller(tenant_id)
    tool = AssistantActionLog.ACTION_UPDATE_REQUEST
    with action_log(
        tenant=tenant,
        user=user,
        action=tool,
        target_type=AssistantActionLog.TARGET_REQUEST,
        target_id=request_id,
    ) as entry:
        entry.phase = _phase(dry_run)
        ensure_live_admin(user, tenant, REQUESTS_MODULE)

        from apps.modules.requests.admin_request_edit import (
            LINK_LINK,
            LINK_UNLINK,
            apply_request_update,
            linked_expense_summary,
            plan_request_update,
        )

        clean_reason = _clean_reason(reason)
        changes = _changes_dict(changes)
        params = {
            "request_id": int(request_id),
            "changes": changes,
            "unlink": bool(unlink),
            "allow_mismatch": bool(allow_mismatch),
            "reason": clean_reason,
        }

        def plan_for(r):
            return _plan_or_error(lambda: plan_request_update(
                tenant=tenant, request_obj=r, changes=changes, unlink=bool(unlink), allow_mismatch=bool(allow_mismatch)
            ))

        r = _load_request(tenant, request_id)
        plan = plan_for(r)
        entry.text = journal_text(details=clean_reason or ", ".join(d["field"] for d in plan.diff))
        if plan.link_action == LINK_UNLINK:
            _ensure_expense_module(user, tenant, plan.link_before)
        elif plan.link_action == LINK_LINK:
            _ensure_expense_module(user, tenant, plan.link_after)

        if dry_run:
            states = capture_states(tenant=tenant, requests=[r])
            return _preview(
                tenant=tenant, user=user, tool=tool, params=params, diff=_update_diff(plan),
                current_hash=state_hash(states),
                body={
                    "request": _request_summary(r),
                    "diff": _update_diff(plan),
                    "side_effects": COMMON_SIDE_EFFECTS,
                    "warnings": plan.warnings,
                },
            )

        _require_token(confirm_token)
        actor_name = display_name(user)
        check_edit_tenant_limit(tenant=tenant)
        with journaled_edit(entry) as journal:
            check_under_lock(lock_key=tenant_lock_key(tenant), check=lambda: check_edit_tenant_limit(tenant=tenant))
            (locked,) = _lock_requests(tenant, [r.pk])
            states = capture_states(tenant=tenant, requests=[locked])
            journal.token_hash = verify_confirm_token(
                confirm_token, tenant_id=tenant.id, actor_id=user.id, tool=tool, params=params,
                state_hash=state_hash(states),
            )
            plan = plan_for(locked)
            verify_confirm_diff(confirm_token, diff=_update_diff(plan))
            journal.snapshots = drafts_before(states)
            unlinked_label = (
                _expense_label(linked_expense_summary(tenant, plan.link_before), plan.link_before[0])
                if plan.unlink else ""
            )
            apply_request_update(tenant=tenant, plan=plan)
            fill_after(journal.snapshots, capture_states(tenant=tenant, requests=_reload(tenant, [locked.pk])))
            _system_comment(
                locked.pk,
                update_comment_text(
                    actor_name=actor_name, lines=plan.lines, reason=clean_reason, unlinked_label=unlinked_label
                ),
            )
            _refresh_cards_on_commit(tenant, [locked.pk])
        return json_safe({
            "ok": True,
            "mode": "execute",
            "action_id": entry.row_id,
            "request_id": locked.pk,
            "diff": _update_diff(plan),
            "warnings": plan.warnings,
            "effects_state": AssistantRequestSnapshot.EFFECTS_NONE,
        })


# ---------------------------------------------------------------------------
# unlink_expense
# ---------------------------------------------------------------------------

def _unlink_diff(plan) -> dict[str, Any]:
    return {
        "expense_link": {"before": list(plan.link_before), "after": [None, None, None]},
        "expense": plan.expense,
    }


def unlink_expense(
    tenant_id: int, request_id: int, reason: str = "", dry_run: bool = True, confirm_token: str = ""
) -> dict[str, Any]:
    """Remove the request's expense link (expense_id and expense_ref_* together)."""
    user, tenant = resolve_caller(tenant_id)
    tool = AssistantActionLog.ACTION_UNLINK_EXPENSE
    with action_log(
        tenant=tenant,
        user=user,
        action=tool,
        target_type=AssistantActionLog.TARGET_REQUEST,
        target_id=request_id,
    ) as entry:
        entry.phase = _phase(dry_run)
        ensure_live_admin(user, tenant, REQUESTS_MODULE)

        from apps.modules.requests.admin_request_edit import apply_unlink_expense, plan_unlink_expense

        clean_reason = _clean_reason(reason)
        params = {"request_id": int(request_id), "reason": clean_reason}

        def plan_for(r):
            return _plan_or_error(lambda: plan_unlink_expense(tenant=tenant, request_obj=r))

        r = _load_request(tenant, request_id)
        plan = plan_for(r)
        _ensure_expense_module(user, tenant, plan.link_before)
        label = _expense_label(plan.expense, plan.link_before[0])
        entry.text = journal_text(details=clean_reason or label)

        if dry_run:
            states = capture_states(tenant=tenant, requests=[r])
            return _preview(
                tenant=tenant, user=user, tool=tool, params=params, diff=_unlink_diff(plan),
                current_hash=state_hash(states),
                body={
                    "request": _request_summary(r),
                    "diff": _unlink_diff(plan),
                    "side_effects": COMMON_SIDE_EFFECTS
                    + ["The expense shows as without a request again (expense_id is cleared too)."],
                    "warnings": [],
                },
            )

        _require_token(confirm_token)
        actor_name = display_name(user)
        check_edit_tenant_limit(tenant=tenant)
        with journaled_edit(entry) as journal:
            check_under_lock(lock_key=tenant_lock_key(tenant), check=lambda: check_edit_tenant_limit(tenant=tenant))
            (locked,) = _lock_requests(tenant, [r.pk])
            states = capture_states(tenant=tenant, requests=[locked])
            journal.token_hash = verify_confirm_token(
                confirm_token, tenant_id=tenant.id, actor_id=user.id, tool=tool, params=params,
                state_hash=state_hash(states),
            )
            plan = plan_for(locked)
            verify_confirm_diff(confirm_token, diff=_unlink_diff(plan))
            journal.snapshots = drafts_before(states)
            apply_unlink_expense(tenant=tenant, plan=plan)
            fill_after(journal.snapshots, capture_states(tenant=tenant, requests=_reload(tenant, [locked.pk])))
            _system_comment(
                locked.pk,
                unlink_comment_text(
                    actor_name=actor_name,
                    expense_label=_expense_label(plan.expense, plan.link_before[0]),
                    reason=clean_reason,
                ),
            )
            _refresh_cards_on_commit(tenant, [locked.pk])
        return json_safe({
            "ok": True,
            "mode": "execute",
            "action_id": entry.row_id,
            "request_id": locked.pk,
            "diff": _unlink_diff(plan),
            "warnings": [],
            "effects_state": AssistantRequestSnapshot.EFFECTS_NONE,
        })


# ---------------------------------------------------------------------------
# undo_assistant_action
# ---------------------------------------------------------------------------

def _undo_refused(code: str, detail: str) -> ValueError:
    return ValueError(f"{code}: {detail}")


def _source_action(tenant, action_id: int) -> AssistantActionLog:
    source = AssistantActionLog.objects.filter(pk=int(action_id), tenant=tenant).first()
    if source is None:
        raise ValueError(f"Action {action_id} not found in this tenant")
    return source


def _check_source(source: AssistantActionLog, snapshots) -> None:
    if (
        source.action not in AssistantActionLog.EDIT_ACTIONS
        or source.phase != AssistantActionLog.PHASE_EXECUTE
        or source.result != AssistantActionLog.RESULT_OK
        or not snapshots
    ):
        raise _undo_refused(
            "undo_not_supported",
            f"action {source.pk} ({source.action}, {source.phase or 'no phase'}, {source.result}) "
            "is not an executed request edit with snapshots",
        )
    if AssistantActionLog.objects.filter(
        tenant_id=source.tenant_id,
        parent_action=source,
        action=AssistantActionLog.ACTION_UNDO_ACTION,
        phase=AssistantActionLog.PHASE_EXECUTE,
        result=AssistantActionLog.RESULT_OK,
    ).exists():
        raise _undo_refused("undo_already_done", f"action {source.pk} was already undone")
    busy = [s.request_id for s in snapshots if s.effects_state in (
        AssistantRequestSnapshot.EFFECTS_PENDING, AssistantRequestSnapshot.EFFECTS_FAILED
    )]
    if busy:
        raise _undo_refused(
            "undo_effects_pending",
            f"external effects of action {source.pk} are pending or failed for request(s) {busy}; check by hand",
        )


def _undo_state(tenant, source, snapshots, requests) -> tuple[list[dict], str]:
    """Current states; refuses when the requests changed after the action or got dependent records."""
    from apps.modules.requests.admin_request_state import expense_claimed_elsewhere, related_added

    current = capture_states(tenant=tenant, requests=requests)
    current_hash = state_hash(current)
    if current_hash != after_hash_of(snapshots):
        raise _undo_refused(
            "undo_state_changed",
            f"the request(s) changed after action {source.pk}; undo only restores an untouched state",
        )
    by_id = {int(s["request_id"]): s for s in current}
    added = []
    restored_ids = [int(s.request_id) for s in snapshots]
    for snap in snapshots:
        now = by_id[int(snap.request_id)]
        for item in related_added(snap.before, now):
            added.append({"request_id": snap.request_id, **item})
        claimed_by = expense_claimed_elsewhere(
            tenant=tenant, before=snap.before, current=now, exclude_ids=restored_ids
        )
        if claimed_by:
            _, ref_id, target = snap.before["effective_link"]
            added.append({
                "request_id": snap.request_id,
                "link": f"expense {target} #{ref_id} is now linked to request(s)",
                "ids": claimed_by,
            })
    if added:
        links = "; ".join(f"request {a['request_id']}: {a['link']} {a['ids']}" for a in added)
        raise _undo_refused(
            "undo_has_external_records",
            f"records of other modules appeared after the request state was saved ({links}); undo by hand",
        )
    return current, current_hash


def _ensure_undo_expense_modules(user, tenant, snapshots, requests) -> None:
    """An undo that changes a request's expense link needs the module of each expense involved."""
    by_id = {int(s["request_id"]): s for s in capture_states(tenant=tenant, requests=requests)}
    for snap in snapshots:
        now = by_id.get(int(snap.request_id))
        before_link = tuple(snap.before["effective_link"])
        now_link = tuple(now["effective_link"]) if now else (None, None, None)
        if (before_link[1], before_link[2]) != (now_link[1], now_link[2]):
            _ensure_expense_module(user, tenant, before_link)
            _ensure_expense_module(user, tenant, now_link)


def _undo_diff(snapshots, current: list[dict]) -> list[dict[str, Any]]:
    """Per request: fields and approvals that undo writes back ("current -> before")."""
    from apps.modules.requests.admin_request_state import RESTORE_FIELDS
    from apps.modules.requests.models import Approval, Request

    by_id = {int(s["request_id"]): s for s in current}
    result = []
    for snap in snapshots:
        now = by_id[int(snap.request_id)]
        fields = []
        for name in RESTORE_FIELDS:
            attname = Request._meta.get_field(name).attname
            before_value = snap.before["fields"].get(attname)
            current_value = now["fields"].get(attname)
            if before_value != current_value:
                fields.append({"field": name, "current": current_value, "before": before_value})
        saved = {row["id"]: row for row in snap.before["approvals"]}
        approvals = []
        for row in now["approvals"]:
            old = saved.get(row["id"])
            target = old["decision"] if old else Approval.DECISION_CANCELED
            if row["decision"] != target:
                approvals.append({"approval_id": row["id"], "current": row["decision"], "before": target})
        result.append({"request_id": snap.request_id, "fields": fields, "approvals": approvals})
    return result


def _undo_lines(item: dict) -> list[tuple[str, Any, Any]]:
    lines = [(f["field"], f["current"], f["before"]) for f in item["fields"]]
    if item["approvals"]:
        lines.append((
            "approvals",
            ", ".join(f"#{a['approval_id']} {a['current']}" for a in item["approvals"]),
            ", ".join(f"#{a['approval_id']} {a['before']}" for a in item["approvals"]),
        ))
    return lines


def undo_assistant_action(
    tenant_id: int, action_id: int, reason: str = "", dry_run: bool = True, confirm_token: str = ""
) -> dict[str, Any]:
    """Return the request(s) of an executed assistant edit to their state before it."""
    user, tenant = resolve_caller(tenant_id)
    tool = AssistantActionLog.ACTION_UNDO_ACTION
    with action_log(
        tenant=tenant,
        user=user,
        action=tool,
        target_type=AssistantActionLog.TARGET_REQUEST,
        target_id=None,
    ) as entry:
        entry.phase = _phase(dry_run)
        ensure_live_admin(user, tenant, REQUESTS_MODULE)

        from apps.modules.requests.admin_request_state import restore_request_state

        clean_reason = _clean_reason(reason)
        params = {"action_id": int(action_id), "reason": clean_reason}
        source = _source_action(tenant, action_id)
        entry.target_id = source.target_id
        entry.text = journal_text(undo_of=source.pk, details=clean_reason)
        snapshots = snapshots_of(source)
        _check_source(source, snapshots)
        request_ids = [s.request_id for s in snapshots]
        _ensure_undo_expense_modules(user, tenant, snapshots, _reload(tenant, request_ids))

        if dry_run:
            current, current_hash = _undo_state(tenant, source, snapshots, _reload(tenant, request_ids))
            diff = _undo_diff(snapshots, current)
            return _preview(
                tenant=tenant, user=user, tool=tool, params=params, diff=diff, current_hash=current_hash,
                body={
                    "undo_of": {"action_id": source.pk, "action": source.action, "created_at": source.created_at},
                    "diff": diff,
                    "side_effects": COMMON_SIDE_EFFECTS,
                    "irreversible": UNDO_IRREVERSIBLE,
                    "warnings": [],
                },
            )

        _require_token(confirm_token)
        actor_name = display_name(user)
        check_edit_tenant_limit(tenant=tenant)
        with journaled_edit(entry) as journal:
            check_under_lock(lock_key=tenant_lock_key(tenant), check=lambda: check_edit_tenant_limit(tenant=tenant))
            locked = _lock_requests(tenant, request_ids)
            journal.token_hash = verify_confirm_token(
                confirm_token, tenant_id=tenant.id, actor_id=user.id, tool=tool, params=params,
                state_hash=state_hash(capture_states(tenant=tenant, requests=locked)),
            )
            _check_source(source, snapshots_of(source))
            current, _ = _undo_state(tenant, source, snapshots, locked)
            diff = _undo_diff(snapshots, current)
            verify_confirm_diff(confirm_token, diff=diff)
            journal.parent_action_id = source.pk
            journal.snapshots = drafts_before(current)
            for snap in snapshots:
                restore_request_state(tenant=tenant, state=snap.before)
            fill_after(journal.snapshots, capture_states(tenant=tenant, requests=_reload(tenant, request_ids)))
            for item in diff:
                _system_comment(
                    item["request_id"],
                    undo_comment_text(
                        actor_name=actor_name, undone_action_id=source.pk, lines=_undo_lines(item), reason=clean_reason
                    ),
                )
            _refresh_cards_on_commit(tenant, request_ids)
        return json_safe({
            "ok": True,
            "mode": "execute",
            "action_id": entry.row_id,
            "undo_of": source.pk,
            "diff": diff,
            "warnings": [],
            "effects_state": AssistantRequestSnapshot.EFFECTS_NONE,
        })
