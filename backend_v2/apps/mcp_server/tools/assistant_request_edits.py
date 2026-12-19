"""MCP assistant tools, confirmed request edits: update_request, unlink_expense,
undo_assistant_action (stage 1); set_request_status, set_approval_decision, delete_request
(stage 2); merge_requests (stage 3: no notify, the expense is linked by a separate
link_expense_to_request call). Live tenant admins only (ensure_live_admin, module "requests");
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

Stage 2 tools take notify (default False). notify=False behaves as above. notify=True is two
phases: phase A (the transaction above) writes the edit (set_approval_decision: nothing, the
decision is made by confirm_approval_by_id), the journal row with "notify=1" and snapshots with
effects_state='pending'; phase B (run_notify_effects) runs once after that commit and after the
journal row is finished: set_request_status routes approvals and runs ONE PAYED or REJECTED
dispatch, set_approval_decision runs only confirm_approval_by_id (its own hooks, no dispatch of
ours). Then a separate transaction stores the after-snapshots and effects_state='done'; on a
failure effects_state='failed', the error goes to the journal and undo is refused.

Order of every tool: resolve_caller -> action_log -> ensure_live_admin, so each call that
reaches the tenant leaves exactly one AssistantActionLog row. Business rules live in
apps/modules/requests/admin_request_edit.py, admin_request_state.py, admin_request_status.py
and admin_request_merge.py; Russian texts in
apps/mcp_server/request_edit_actions.py.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Callable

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
    approval_decision_comment_text,
    check_delete_merge_tenant_limit,
    check_edit_tenant_limit,
    delete_comment_text,
    finish_notify_effects,
    journal_text,
    journaled_edit,
    merge_source_comment_text,
    merge_target_comment_text,
    status_comment_text,
    status_notify_done_comment_text,
    status_notify_failed_comment_text,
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


def _preview(
    *, tenant, user, tool: str, params: dict, diff: Any, current_hash: str, body: dict, notify_effects=None
) -> dict:
    token, expires_at = issue_confirm_token(
        tenant_id=tenant.id, actor_id=user.id, tool=tool, params=params, diff=diff, state_hash=current_hash
    )
    return json_safe({
        "mode": "preview",
        **body,
        "notify_effects": list(notify_effects or []),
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
    # notify=true ran routing, cards, status handlers or confirm_approval_by_id (n8n events,
    # cash, payroll, an expense in 'create' mode): none of it is in the snapshot or undone.
    done = [s.request_id for s in snapshots if s.effects_state == AssistantRequestSnapshot.EFFECTS_DONE]
    if done:
        raise _undo_refused(
            "undo_has_external_records",
            f"action {source.pk} ran notify effects for request(s) {done} (events, handlers, expense records); "
            "undo by hand",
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


# ---------------------------------------------------------------------------
# Stage 2: set_request_status, set_approval_decision, delete_request
# ---------------------------------------------------------------------------

EFFECT_STATUS = "status"
EFFECT_APPROVAL = "approval"
NO_NOTIFY_SIDE_EFFECT = (
    "Existing Telegram cards of the request are refreshed; no new cards, no approval routing, "
    "no payment or rejection hooks (notify=false)."
)
NOTIFY_SIDE_EFFECT = "After commit the notify effects below run once (notify=true)."
UNLINK_SIDE_EFFECT = "The expense shows as without a request again (expense_id is cleared too)."


@dataclass(frozen=True)
class NotifyEffect:
    """What phase B of an edit with notify=true does (built from the plan checked under the lock)."""

    kind: str
    tenant_id: int
    request_id: int
    status: str = ""
    approval_id: int | None = None
    approver_user_id: int | None = None
    decision: str = ""
    approval_comment: str = ""
    # Request comments written after phase B: on success (set_approval_decision: its only
    # comment, written once the decision went through) and on failure.
    system_comment: str = ""
    failure_comment: str = ""


def _run_status_effects(tenant, effect: NotifyEffect) -> None:
    """Route approvals, then one PAYED or REJECTED dispatch; the status must still be the one set."""
    from apps.modules.requests import approval_workflow, status_events
    from apps.modules.requests.models import Request

    with transaction.atomic():
        r = Request.all_objects.select_for_update(of=("self",)).filter(pk=effect.request_id, tenant=tenant).first()
        if r is None or r.status != effect.status:
            raise ValueError(
                f"status of request {effect.request_id} changed before the notify effects ran "
                f"(expected {effect.status}, now {getattr(r, 'status', 'gone')})"
            )
        approval_workflow.route_request_approvals(request_obj=r)
        r.refresh_from_db()
        if effect.status == Request.STATUS_PAYED:
            status_events.dispatch_request_payed_event_handlers(request_obj=r)
        elif effect.status == Request.STATUS_REJECTED:
            status_events.dispatch_request_rejected_event_handlers(request_obj=r)


def _run_approval_effects(tenant, effect: NotifyEffect) -> None:
    """Only the regular path of a decision from Telegram; its hooks run inside it, none of ours."""
    from apps.modules.requests import approval_workflow

    approval_workflow.confirm_approval_by_id(
        tenant=tenant,
        approval_id=effect.approval_id,
        request_id=effect.request_id,
        approver_user_id=effect.approver_user_id,
        decision=effect.decision,
        comment=effect.approval_comment,
    )


def run_notify_effects(action_id: int, effect: NotifyEffect) -> None:
    """Phase B: the external effects of an executed edit with notify=true, then its after-state.

    Registered with transaction.on_commit after the journal row is finished, so it runs once
    and only for a committed edit. Never raises: a failure is logged and recorded.
    """
    from apps.modules.requests.admin_request_status import confirm_refusal_text
    from apps.tenants.models import Tenant

    tenant = Tenant.objects.filter(pk=effect.tenant_id).first()
    try:
        if tenant is None:
            raise ValueError(f"tenant {effect.tenant_id} is gone")
        if effect.kind == EFFECT_APPROVAL:
            _run_approval_effects(tenant, effect)
        else:
            _run_status_effects(tenant, effect)
    except Exception as exc:
        logger.exception(
            "mcp assistant: notify effects failed action_id=%s tenant_id=%s request_id=%s kind=%s",
            action_id, effect.tenant_id, effect.request_id, effect.kind,
        )
        text = confirm_refusal_text(exc) if effect.kind == EFFECT_APPROVAL else (str(exc) or type(exc).__name__)
        try:
            with transaction.atomic():
                if effect.failure_comment:
                    _system_comment(effect.request_id, effect.failure_comment)
                finish_notify_effects(
                    action_id=action_id,
                    error=f"notify effects failed: {text}",
                    fail_action=effect.kind == EFFECT_APPROVAL,
                )
        except Exception:
            logger.exception("mcp assistant: failed to record notify failure action_id=%s", action_id)
        return
    try:
        with transaction.atomic():
            if effect.system_comment:
                _system_comment(effect.request_id, effect.system_comment)
            finish_notify_effects(
                action_id=action_id,
                states=capture_states(tenant=tenant, requests=_reload(tenant, [effect.request_id])),
            )
    except Exception:
        logger.exception(
            "mcp assistant: failed to store the state after notify effects action_id=%s request_id=%s",
            action_id, effect.request_id,
        )


def _schedule_notify(action_id: int | None, effect: NotifyEffect | None) -> None:
    """Phase B after commit. Called after action_log finished the journal row: outside a
    transaction it runs at once (the edit is committed), inside one it waits for the commit."""
    if action_id is None or effect is None:
        return
    transaction.on_commit(lambda: run_notify_effects(action_id, effect), robust=True)


def _effects_state(action_id: int | None) -> str:
    states = set(
        AssistantRequestSnapshot.objects.filter(action_log_id=action_id).values_list("effects_state", flat=True)
    )
    for state in (
        AssistantRequestSnapshot.EFFECTS_FAILED,
        AssistantRequestSnapshot.EFFECTS_PENDING,
        AssistantRequestSnapshot.EFFECTS_DONE,
    ):
        if state in states:
            return state
    return AssistantRequestSnapshot.EFFECTS_NONE


def _status_side_effects(plan, *, notify: bool, extra=()) -> list[str]:
    effects = []
    if not plan.deferred:
        effects.append("A comment from the system user is added to the request.")
    else:
        effects.append(
            "Nothing changes now: after commit the decision goes through the regular approval path; "
            "a comment from the system user is added when it went through."
        )
    effects.append(NOTIFY_SIDE_EFFECT if notify else NO_NOTIFY_SIDE_EFFECT)
    if plan.handlers and not notify:
        effects.append("Skipped status handlers (notify=false): " + ", ".join(plan.handlers))
    if plan.unlink:
        effects.append(UNLINK_SIDE_EFFECT)
    effects.extend(extra)
    return effects


def _unlinked_label(tenant, plan) -> str:
    from apps.modules.requests.admin_request_edit import linked_expense_summary

    if not plan.unlink:
        return ""
    return _expense_label(linked_expense_summary(tenant, plan.link_before), plan.link_before[0])


@dataclass
class _StatusEdit:
    """One stage 2 tool call: how to plan it, comment on it and build its notify effect."""

    tool: str
    params: dict
    request_id: int
    plan_for: Callable
    comment_for: Callable
    notify: bool = False
    delete_limit: bool = False
    effect_for: Callable | None = None
    extra_side_effects: tuple = ()


def _limits(tenant, delete_limit: bool) -> None:
    check_edit_tenant_limit(tenant=tenant)
    if delete_limit:
        check_delete_merge_tenant_limit(tenant=tenant)


def _confirmed_status_edit(
    edit: _StatusEdit, *, entry, user, tenant, dry_run: bool, confirm_token: str
) -> tuple[dict, NotifyEffect | None]:
    """Preview or execute of a stage 2 tool (inside action_log); returns (answer, notify effect)."""
    from apps.modules.requests.admin_request_status import apply_status_plan

    def plan_for(r):
        return _plan_or_error(lambda: edit.plan_for(r))

    r = _load_request(tenant, edit.request_id)
    plan = plan_for(r)
    if plan.unlink:
        _ensure_expense_module(user, tenant, plan.link_before)

    if dry_run:
        states = capture_states(tenant=tenant, requests=[r])
        return _preview(
            tenant=tenant, user=user, tool=edit.tool, params=edit.params, diff=plan.diff(),
            current_hash=state_hash(states),
            body={
                "request": _request_summary(r),
                "diff": plan.diff(),
                "side_effects": _status_side_effects(plan, notify=edit.notify, extra=edit.extra_side_effects),
                "warnings": plan.warnings,
                "related": plan.related,
            },
            notify_effects=plan.notify_effects if edit.notify else [],
        ), None

    _require_token(confirm_token)
    actor_name = display_name(user)
    _limits(tenant, edit.delete_limit)
    with journaled_edit(entry) as journal:
        check_under_lock(lock_key=tenant_lock_key(tenant), check=lambda: _limits(tenant, edit.delete_limit))
        (locked,) = _lock_requests(tenant, [r.pk])
        states = capture_states(tenant=tenant, requests=[locked])
        journal.token_hash = verify_confirm_token(
            confirm_token, tenant_id=tenant.id, actor_id=user.id, tool=edit.tool, params=edit.params,
            state_hash=state_hash(states),
        )
        plan = plan_for(locked)
        verify_confirm_diff(confirm_token, diff=plan.diff())
        journal.snapshots = drafts_before(states)
        if edit.notify:
            for draft in journal.snapshots:
                draft.effects_state = AssistantRequestSnapshot.EFFECTS_PENDING
        comment = "" if plan.deferred else edit.comment_for(plan, actor_name)
        if comment:
            _system_comment(locked.pk, comment)
        apply_status_plan(tenant=tenant, plan=plan)
        fill_after(journal.snapshots, capture_states(tenant=tenant, requests=_reload(tenant, [locked.pk])))
        if not edit.notify:
            _refresh_cards_on_commit(tenant, [locked.pk])
    effect = edit.effect_for(plan, actor_name) if edit.notify and edit.effect_for else None
    return {
        "ok": True,
        "mode": "execute",
        "action_id": entry.row_id,
        "request_id": locked.pk,
        "diff": plan.diff(),
        "warnings": plan.warnings,
        "effects_state": (
            AssistantRequestSnapshot.EFFECTS_PENDING if edit.notify else AssistantRequestSnapshot.EFFECTS_NONE
        ),
    }, effect


def _finish(answer: dict, effect: NotifyEffect | None) -> dict[str, Any]:
    if answer.get("mode") == "execute" and effect is not None:
        _schedule_notify(answer["action_id"], effect)
        answer = {**answer, "effects_state": _effects_state(answer["action_id"])}
    return json_safe(answer)


def set_request_status(
    tenant_id: int,
    request_id: int,
    status: str,
    reason: str,
    unlink: bool = False,
    notify: bool = False,
    dry_run: bool = True,
    confirm_token: str = "",
) -> dict[str, Any]:
    """Set the status of a request on the owner's command (reason required)."""
    user, tenant = resolve_caller(tenant_id)
    tool = AssistantActionLog.ACTION_SET_REQUEST_STATUS
    with action_log(
        tenant=tenant,
        user=user,
        action=tool,
        target_type=AssistantActionLog.TARGET_REQUEST,
        target_id=request_id,
    ) as entry:
        entry.phase = _phase(dry_run)
        ensure_live_admin(user, tenant, REQUESTS_MODULE)

        from apps.modules.requests.admin_request_status import plan_set_status

        clean_reason = _clean_reason(reason)
        clean_status = str(status or "").strip().upper()
        entry.text = journal_text(details=f"status={clean_status}; {clean_reason}", notify=bool(notify))

        def comment_for(plan, actor_name):
            return status_comment_text(
                actor_name=actor_name, lines=plan.lines(), reason=clean_reason,
                unlinked_label=_unlinked_label(tenant, plan), notify=bool(notify),
            )

        def effect_for(plan, actor_name):
            return NotifyEffect(
                kind=EFFECT_STATUS, tenant_id=tenant.id, request_id=plan.request_id, status=plan.status_after,
                system_comment=status_notify_done_comment_text(),
                failure_comment=status_notify_failed_comment_text(entry.row_id),
            )

        answer, effect = _confirmed_status_edit(
            _StatusEdit(
                tool=tool,
                params={
                    "request_id": int(request_id),
                    "status": clean_status,
                    "reason": clean_reason,
                    "unlink": bool(unlink),
                    "notify": bool(notify),
                },
                request_id=int(request_id),
                plan_for=lambda r: plan_set_status(
                    tenant=tenant, request_obj=r, status=clean_status, reason=clean_reason, unlink=bool(unlink),
                    notify=bool(notify),
                ),
                comment_for=comment_for,
                notify=bool(notify),
                effect_for=effect_for,
            ),
            entry=entry, user=user, tenant=tenant, dry_run=dry_run, confirm_token=confirm_token,
        )
    return _finish(answer, effect)


def set_approval_decision(
    tenant_id: int,
    request_id: int,
    step: int,
    decision: str,
    approver_user_id: int | None = None,
    comment: str = "",
    notify: bool = False,
    dry_run: bool = True,
    confirm_token: str = "",
) -> dict[str, Any]:
    """Set the decision of one approval row of a step on the owner's command."""
    user, tenant = resolve_caller(tenant_id)
    tool = AssistantActionLog.ACTION_SET_APPROVAL_DECISION
    with action_log(
        tenant=tenant,
        user=user,
        action=tool,
        target_type=AssistantActionLog.TARGET_REQUEST,
        target_id=request_id,
    ) as entry:
        entry.phase = _phase(dry_run)
        ensure_live_admin(user, tenant, REQUESTS_MODULE)

        from apps.modules.requests.admin_request_status import plan_approval_decision

        clean_comment = _clean_reason(comment)
        clean_decision = str(decision or "").strip().lower()
        approver = int(approver_user_id) if approver_user_id else None
        entry.text = journal_text(
            details=f"step={int(step)}; decision={clean_decision}; {clean_comment}".rstrip("; "),
            notify=bool(notify),
        )

        def comment_for_plan(plan, actor_name):
            return approval_decision_comment_text(
                actor_name=actor_name, step=int(step), decision=clean_decision,
                lines=plan.lines(), comment=clean_comment, notify=bool(notify),
            )

        def plan_for(r):
            plan = plan_approval_decision(
                tenant=tenant, request_obj=r, step=int(step), decision=clean_decision,
                approver_user_id=approver, comment=clean_comment, notify=bool(notify),
            )
            entry.approval_id = plan.approval_id
            return plan

        def effect_for(plan, actor_name):
            return NotifyEffect(
                kind=EFFECT_APPROVAL,
                tenant_id=tenant.id,
                request_id=plan.request_id,
                approval_id=plan.approval_id,
                approver_user_id=plan.approver_user_id,
                decision=plan.decision,
                approval_comment=plan.approval_comment,
                system_comment=comment_for_plan(plan, actor_name),
            )

        answer, effect = _confirmed_status_edit(
            _StatusEdit(
                tool=tool,
                params={
                    "request_id": int(request_id),
                    "step": int(step),
                    "decision": clean_decision,
                    "approver_user_id": approver,
                    "comment": clean_comment,
                    "notify": bool(notify),
                },
                request_id=int(request_id),
                plan_for=plan_for,
                comment_for=comment_for_plan,
                notify=bool(notify),
                effect_for=effect_for,
            ),
            entry=entry, user=user, tenant=tenant, dry_run=dry_run, confirm_token=confirm_token,
        )
    return _finish(answer, effect)


def delete_request(
    tenant_id: int, request_id: int, reason: str, dry_run: bool = True, confirm_token: str = ""
) -> dict[str, Any]:
    """Mark a request DELETED on the owner's command (nothing is removed; reason required)."""
    user, tenant = resolve_caller(tenant_id)
    tool = AssistantActionLog.ACTION_DELETE_REQUEST
    with action_log(
        tenant=tenant,
        user=user,
        action=tool,
        target_type=AssistantActionLog.TARGET_REQUEST,
        target_id=request_id,
    ) as entry:
        entry.phase = _phase(dry_run)
        ensure_live_admin(user, tenant, REQUESTS_MODULE)

        from apps.modules.requests.admin_request_status import plan_delete_request

        clean_reason = _clean_reason(reason)
        entry.text = journal_text(details=clean_reason)

        def comment_for(plan, actor_name):
            return delete_comment_text(
                actor_name=actor_name, reason=clean_reason, unlinked_label=_unlinked_label(tenant, plan)
            )

        answer, _ = _confirmed_status_edit(
            _StatusEdit(
                tool=tool,
                params={"request_id": int(request_id), "reason": clean_reason},
                request_id=int(request_id),
                plan_for=lambda r: plan_delete_request(tenant=tenant, request_obj=r, reason=clean_reason),
                comment_for=comment_for,
                delete_limit=True,
                extra_side_effects=(
                    "Nothing is removed: the request gets status DELETED, pending approvals are cancelled; "
                    "undo_assistant_action can bring it back.",
                ),
            ),
            entry=entry, user=user, tenant=tenant, dry_run=dry_run, confirm_token=confirm_token,
        )
    return json_safe(answer)


# ---------------------------------------------------------------------------
# Stage 3: merge_requests
# ---------------------------------------------------------------------------

MERGE_SIDE_EFFECTS = (
    "The target gets the sum of all requests as its amount and one description line per source; "
    "its status, approvals and expense link stay.",
    "Every source gets status DELETED (nothing is removed), its pending approvals are cancelled and "
    "its expense link is removed; each request gets a comment from the system user.",
    "Attachments stay on the sources; the target's comment lists them by id (nothing is copied).",
    "Existing Telegram cards of all requests are refreshed; no new cards, no approval routing, "
    "no payment or rejection hooks, no notifications.",
    "Cash revenues listed in cash_revenues are not changed.",
    "The expense is not linked here: after the merge call link_expense_to_request for the target.",
)


def _source_ids(source_ids) -> list[int]:
    """source_ids as a list of ids (a list, "1,2" or a JSON list), in the order given."""
    if isinstance(source_ids, str):
        text = source_ids.strip()
        if text.startswith("["):
            try:
                source_ids = json.loads(text)
            except ValueError:
                raise ValueError("source_ids must be a list of request ids") from None
        else:
            source_ids = [part for part in text.split(",") if part.strip()]
    if isinstance(source_ids, int) and not isinstance(source_ids, bool):
        source_ids = [source_ids]
    if not isinstance(source_ids, (list, tuple)):
        raise ValueError("source_ids must be a list of request ids")
    result = []
    for item in source_ids:
        if isinstance(item, bool):
            raise ValueError("source_ids must be a list of request ids")
        try:
            result.append(int(str(item).strip()))
        except (TypeError, ValueError):
            raise ValueError("source_ids must be a list of request ids") from None
    return result


def merge_requests(
    tenant_id: int,
    target_id: int,
    source_ids,
    reason: str,
    dry_run: bool = True,
    confirm_token: str = "",
) -> dict[str, Any]:
    """Merge source requests into the target on the owner's command (sources become DELETED)."""
    user, tenant = resolve_caller(tenant_id)
    tool = AssistantActionLog.ACTION_MERGE_REQUESTS
    with action_log(
        tenant=tenant,
        user=user,
        action=tool,
        target_type=AssistantActionLog.TARGET_REQUEST,
        target_id=target_id,
    ) as entry:
        entry.phase = _phase(dry_run)
        ensure_live_admin(user, tenant, REQUESTS_MODULE)

        from apps.modules.requests.admin_request_merge import (
            amount_text,
            apply_merge_plan,
            check_merge_ids,
            merge_context,
            plan_merge_requests,
            source_attachments,
        )

        clean_reason = _clean_reason(reason)
        ids = _source_ids(source_ids)
        entry.text = journal_text(sources=ids, details=clean_reason)
        params = {"target_id": int(target_id), "source_ids": sorted(ids), "reason": clean_reason}

        def plan_for(target, sources):
            return _plan_or_error(lambda: plan_merge_requests(
                tenant=tenant, target=target, sources=sources, reason=clean_reason
            ))

        # Before any load: a long list must not cost one query per id.
        check_merge_ids(int(target_id), ids)
        target = _load_request(tenant, target_id)
        sources = [_load_request(tenant, i) for i in ids]
        plan = plan_for(target, sources)
        for source_plan in plan.sources:
            if source_plan.unlink:
                _ensure_expense_module(user, tenant, source_plan.link_before)
        all_ids = [plan.target_id, *plan.source_ids]

        if dry_run:
            states = capture_states(tenant=tenant, requests=[target, *sources])
            context = merge_context(tenant=tenant, plan=plan, target=target, sources=sources)
            return _preview(
                tenant=tenant, user=user, tool=tool, params=params, diff=plan.diff(),
                current_hash=state_hash(states),
                body={
                    "target": _request_summary(target),
                    "sources": [_request_summary(s) for s in sorted(sources, key=lambda s: s.pk)],
                    "diff": plan.diff(),
                    "side_effects": list(MERGE_SIDE_EFFECTS),
                    "warnings": plan.warnings + context.pop("warnings"),
                    "related": {str(p.request_id): p.related for p in plan.sources},
                    **context,
                },
            )

        _require_token(confirm_token)
        actor_name = display_name(user)
        _limits(tenant, True)
        with journaled_edit(entry) as journal:
            check_under_lock(lock_key=tenant_lock_key(tenant), check=lambda: _limits(tenant, True))
            # One SELECT ... FOR UPDATE over all requests in ascending id order.
            locked = _lock_requests(tenant, all_ids)
            states = capture_states(tenant=tenant, requests=locked)
            journal.token_hash = verify_confirm_token(
                confirm_token, tenant_id=tenant.id, actor_id=user.id, tool=tool, params=params,
                state_hash=state_hash(states),
            )
            by_id = {r.pk: r for r in locked}
            locked_sources = [by_id[i] for i in plan.source_ids]
            plan = plan_for(by_id[plan.target_id], locked_sources)
            verify_confirm_diff(confirm_token, diff=plan.diff())
            journal.snapshots = drafts_before(states)
            for source_plan in plan.sources:
                source = by_id[source_plan.request_id]
                _system_comment(
                    source.pk,
                    merge_source_comment_text(
                        actor_name=actor_name,
                        target_id=plan.target_id,
                        amount_label=f"{amount_text(source.amount)} {source.currency}",
                        reason=clean_reason,
                        unlinked_label=_unlinked_label(tenant, source_plan),
                    ),
                )
            _system_comment(
                plan.target_id,
                merge_target_comment_text(
                    actor_name=actor_name,
                    source_ids=plan.source_ids,
                    lines=plan.target_lines(),
                    attachments=source_attachments(sources=locked_sources),
                    reason=clean_reason,
                ),
            )
            apply_merge_plan(tenant=tenant, plan=plan)
            fill_after(journal.snapshots, capture_states(tenant=tenant, requests=_reload(tenant, all_ids)))
            _refresh_cards_on_commit(tenant, all_ids)
        return json_safe({
            "ok": True,
            "mode": "execute",
            "action_id": entry.row_id,
            "request_id": plan.target_id,
            "source_ids": plan.source_ids,
            "diff": plan.diff(),
            "warnings": plan.warnings,
            "effects_state": AssistantRequestSnapshot.EFFECTS_NONE,
            "next_step": (
                "To link the expense call link_expense_to_request for the target request "
                "(preview first, then the owner's yes)."
            ),
        })
