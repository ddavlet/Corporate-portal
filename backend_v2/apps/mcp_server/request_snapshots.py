"""
Request snapshots of confirmed assistant edits (AssistantRequestSnapshot rows).

The state itself (what is saved, how it is hashed and restored) lives in
apps/modules/requests/admin_request_state.py; this module turns states into the drafts that
journaled_edit (request_edit_actions.py) writes next to the journal row, and reads them back
for undo_assistant_action.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from apps.mcp_server.models import AssistantActionLog, AssistantRequestSnapshot


@dataclass
class SnapshotDraft:
    """One request of an edit: its state before and after the effect."""

    request_id: int
    before: dict[str, Any]
    before_hash: str
    after: dict[str, Any] | None = None
    after_hash: str = ""
    effects_state: str = AssistantRequestSnapshot.EFFECTS_NONE


def capture_states(*, tenant, requests) -> list[dict[str, Any]]:
    """Snapshots of loaded requests (instances fresh from the database), by ascending id."""
    from apps.modules.requests.admin_request_state import capture_request_state

    return [capture_request_state(request_obj=r, tenant=tenant) for r in sorted(requests, key=lambda r: r.pk)]


def state_hash(states: list[dict[str, Any]]) -> str:
    """The hash a confirmation token and an undo compare against (one or several requests)."""
    from apps.modules.requests.admin_request_state import combined_hash

    return combined_hash(states)


def drafts_before(states: list[dict[str, Any]]) -> list[SnapshotDraft]:
    from apps.modules.requests.admin_request_state import hash_state

    return [
        SnapshotDraft(request_id=int(state["request_id"]), before=state, before_hash=hash_state(state))
        for state in states
    ]


def fill_after(drafts: list[SnapshotDraft], states: list[dict[str, Any]]) -> None:
    """Attach the after-states (same requests) and their hashes to the drafts."""
    from apps.modules.requests.admin_request_state import hash_state

    by_id = {int(state["request_id"]): state for state in states}
    for draft in drafts:
        after = by_id[draft.request_id]
        draft.after = after
        draft.after_hash = hash_state(after)


def after_hash_of(snapshots) -> str:
    """Combined after-hash of saved snapshot rows."""
    from apps.modules.requests.admin_request_state import combine_hashes

    return combine_hashes({int(s.request_id): s.after_hash for s in snapshots})


def snapshots_of(action: AssistantActionLog) -> list[AssistantRequestSnapshot]:
    return list(AssistantRequestSnapshot.objects.filter(action_log=action).order_by("request_id"))
