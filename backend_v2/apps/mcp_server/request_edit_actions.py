"""
Plumbing of the confirmed request edits (apps/mcp_server/tools/assistant_request_edits.py).

- check_edit_tenant_limit: one daily ceiling (Asia/Tashkent day) over executed calls of every
  edit tool together (AssistantActionLog.EDIT_ACTIONS, undo included).
- check_delete_merge_tenant_limit: a smaller ceiling over deletes and merges; those tools
  call both checks, so they also count towards the common one.
- journaled_edit: the database effect, its journal row (with parent_action), the request
  snapshots and the used confirmation token in one transaction. If anything fails, all of it
  rolls back and action_log writes an error row instead (like journaled_effect).
- *_comment_text / journal_text: Russian texts of the "Система" comments and the journal text.
- finish_notify_effects: closes phase B of an edit with notify=true (after-snapshots and
  effects_state='done', or 'failed' and the error in the journal row).

Shared helpers of package 1/2 stay in assistant_actions.py and are not changed here.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field

from django.conf import settings
from django.db import IntegrityError, transaction

from apps.mcp_server.assistant_actions import (
    _ERROR_MAX_CHARS,
    COMMENT_MAX_CHARS,
    COMMENT_PREFIX,
    ActionEntry,
    AssistantLimitExceeded,
    _attempts_today,
    _row_fields,
)
from apps.mcp_server.models import AssistantActionLog, AssistantConfirmToken, AssistantRequestSnapshot
from apps.mcp_server.request_snapshots import SnapshotDraft

ACTOR_PHRASE = "по команде владельца через помощника"
EMPTY_VALUE = "—"

# Russian labels of request fields in comments ("было → стало").
FIELD_LABELS = {
    "amount": "Сумма",
    "currency": "Валюта",
    "payment_type": "Тип оплаты",
    "payment_purpose": "Назначение платежа",
    "category": "Категория",
    "company_payer": "Плательщик",
    "description": "Описание",
    "urgency": "Срочность",
    "vendor": "Контрагент",
    "vendor_ref": "Контрагент из справочника",
    "contract_ref": "Договор",
    "wallet_ref": "Касса",
    "requester": "Заявитель",
    "payed_at": "Дата оплаты",
    "expense_year": "Год расхода",
    "expense_month": "Месяц расхода",
    "expense_day": "День расхода",
    "billing_date": "Дата начисления",
    "amortization_months": "Месяцев амортизации",
    "amortization_start_date": "Начало амортизации",
    "created_at": "Дата создания",
    "submitted_at": "Дата подачи",
    "status": "Статус",
    "expense_id": "№ п/п расхода",
    "expense_link": "Привязка к расходу",
    "approvals": "Согласования",
}


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------

def _edit_executed_today(tenant, actions):
    """Executed calls of the given actions today (delivery_attempted rows of phase=execute)."""
    return _attempts_today(tenant).filter(action__in=actions, phase=AssistantActionLog.PHASE_EXECUTE)


def check_edit_tenant_limit(*, tenant) -> None:
    """Daily ceiling on executed request edits per tenant, all edit tools together (0 = off)."""
    if _edit_executed_today(tenant, AssistantActionLog.EDIT_ACTIONS).count() >= (
        settings.MCP_ASSISTANT_EDIT_PER_TENANT_DAY
    ):
        raise AssistantLimitExceeded("Edit limit reached for tenant")


def check_delete_merge_tenant_limit(*, tenant) -> None:
    """Daily ceiling on executed deletes and merges per tenant (they count in the edit ceiling too)."""
    if _edit_executed_today(tenant, AssistantActionLog.DELETE_MERGE_ACTIONS).count() >= (
        settings.MCP_ASSISTANT_DELETE_MERGE_PER_TENANT_DAY
    ):
        raise AssistantLimitExceeded("Delete/merge limit reached for tenant")


# ---------------------------------------------------------------------------
# Journaled edit
# ---------------------------------------------------------------------------

@dataclass
class EditJournal:
    """What the tool hands to journaled_edit while the transaction is open."""

    tool: str
    parent_action_id: int | None = None
    snapshots: list[SnapshotDraft] = field(default_factory=list)
    token_hash: str = ""


@contextmanager
def journaled_edit(entry: ActionEntry):
    """Run an edit and write its journal row, snapshots and used token in one transaction.

    The journal row (result=ok, delivery_attempted=True) is committed with the effect, so the
    daily ceilings count it; action_log then finishes the row. On any failure everything rolls
    back, delivery_attempted stays False and action_log writes a separate error row.
    """
    journal = EditJournal(tool=entry.action)
    try:
        with transaction.atomic():
            yield journal
            entry.delivery_attempted = True
            row = AssistantActionLog.objects.create(
                **_row_fields(entry, result=AssistantActionLog.RESULT_OK, error=""),
                parent_action_id=journal.parent_action_id,
            )
            AssistantRequestSnapshot.objects.bulk_create([
                AssistantRequestSnapshot(
                    tenant=entry.tenant,
                    action_log=row,
                    request_id=draft.request_id,
                    before=draft.before,
                    after=draft.after,
                    before_hash=draft.before_hash,
                    after_hash=draft.after_hash,
                    effects_state=draft.effects_state,
                )
                for draft in journal.snapshots
            ])
            if journal.token_hash:
                _store_used_token(entry, journal, row)
    except Exception:
        entry.delivery_attempted = False
        raise
    entry.row_id = row.pk


def _store_used_token(entry: ActionEntry, journal: EditJournal, row) -> None:
    from apps.mcp_server.edit_tokens import ConfirmTokenError

    try:
        with transaction.atomic():
            AssistantConfirmToken.objects.create(
                tenant=entry.tenant,
                actor_user=entry.user,
                tool=journal.tool,
                token_hash=journal.token_hash,
                action_log=row,
            )
    except IntegrityError as exc:
        # A concurrent execution with the same token committed first.
        raise ConfirmTokenError(ConfirmTokenError.USED) from exc


# ---------------------------------------------------------------------------
# Texts
# ---------------------------------------------------------------------------

def journal_text(*, details: str = "", undo_of: int | None = None, sources=None, notify: bool = False) -> str:
    """Journal text: "undo_of=<id>; ..." / "sources=<ids>; <reason>", "notify=1" when notify."""
    parts = []
    if undo_of is not None:
        parts.append(f"undo_of={int(undo_of)}")
    if sources:
        parts.append("sources=" + ",".join(str(int(s)) for s in sources))
    if notify:
        parts.append("notify=1")
    if details:
        parts.append(details)
    return "; ".join(parts)


def display_value(value) -> str:
    if value is None or value == "":
        return EMPTY_VALUE
    if isinstance(value, bool):
        return "да" if value else "нет"
    return str(value)


def changes_text(lines) -> str:
    """ "Сумма: 100.00 → 200.00; Валюта: UZS → USD" from (field, before, after) triples."""
    return "; ".join(
        f"{FIELD_LABELS.get(name, name)}: {display_value(before)} → {display_value(after)}"
        for name, before, after in lines
    )


def _comment(text: str) -> str:
    return (COMMENT_PREFIX + text)[:COMMENT_MAX_CHARS]


def _reason_suffix(reason: str) -> str:
    clean = (reason or "").strip()
    return f" Причина: {clean}" if clean else ""


def update_comment_text(*, actor_name: str, lines, reason: str = "", unlinked_label: str = "") -> str:
    """Comment from "Система" on a request edited by the assistant."""
    text = f"заявка изменена {ACTOR_PHRASE} ({actor_name})."
    details = changes_text(lines)
    if details:
        text += f" {details}."
    if unlinked_label:
        text += f" Привязка к расходу {unlinked_label} снята."
    return _comment(text + _reason_suffix(reason))


def unlink_comment_text(*, actor_name: str, expense_label: str, reason: str = "") -> str:
    """Comment from "Система" on a request whose expense link the assistant removed."""
    text = (
        f"привязка к расходу {expense_label} снята {ACTOR_PHRASE} ({actor_name}); "
        "расход снова без заявки."
    )
    return _comment(text + _reason_suffix(reason))


def undo_comment_text(*, actor_name: str, undone_action_id: int, lines, reason: str = "") -> str:
    """Comment from "Система" on a request returned to its state before an assistant action."""
    text = f"действие помощника №{int(undone_action_id)} отменено {ACTOR_PHRASE} ({actor_name})."
    details = changes_text(lines)
    if details:
        text += f" Возвращено: {details}."
    return _comment(text + _reason_suffix(reason))


def _notify_suffix(notify: bool) -> str:
    if notify:
        return " Уведомления и обработчики статуса будут запущены после сохранения."
    return " Без уведомлений и обработчиков статуса."


def status_notify_done_comment_text() -> str:
    """Comment from "Система" after phase B of set_request_status went through."""
    return _comment("уведомления и обработчики статуса выполнены.")


def status_notify_failed_comment_text(action_id: int) -> str:
    """Comment from "Система" when phase B of set_request_status failed (details in the journal)."""
    return _comment(
        f"уведомления и обработчики статуса не выполнены: ошибка, см. журнал помощника (действие №{int(action_id)})."
    )


def status_comment_text(
    *, actor_name: str, lines, reason: str = "", unlinked_label: str = "", notify: bool = False
) -> str:
    """Comment from "Система" on a request whose status the assistant set."""
    text = f"статус заявки изменён {ACTOR_PHRASE} ({actor_name})."
    details = changes_text(lines)
    if details:
        text += f" {details}."
    if unlinked_label:
        text += f" Привязка к расходу {unlinked_label} снята."
    return _comment(text + _notify_suffix(notify) + _reason_suffix(reason))


def approval_decision_comment_text(
    *, actor_name: str, step: int, decision: str, lines, comment: str = "", notify: bool = False
) -> str:
    """Comment from "Система" on a request where the assistant set an approval decision."""
    text = (
        f"решение поставлено помощником по команде владельца ({actor_name}): "
        f"этап {int(step)} — {decision}."
    )
    details = changes_text(lines)
    if details:
        text += f" {details}."
    if notify:
        text += " Решение проведено обычным путём согласования (как из Telegram)."
    else:
        text += " Без уведомлений и обработчиков статуса."
    clean = (comment or "").strip()
    if clean:
        text += f" Комментарий: {clean}"
    return _comment(text)


def delete_comment_text(*, actor_name: str, reason: str, unlinked_label: str = "") -> str:
    """Comment from "Система" on a request the assistant deleted (status DELETED, nothing removed)."""
    text = f"заявка удалена {ACTOR_PHRASE} ({actor_name})."
    if unlinked_label:
        text += f" Привязка к расходу {unlinked_label} снята; расход снова без заявки."
    return _comment(text + _reason_suffix(reason))


def merge_source_comment_text(
    *, actor_name: str, target_id: int, amount_label: str, reason: str, unlinked_label: str = ""
) -> str:
    """Comment from "Система" on a request merged into another one (status DELETED, nothing removed)."""
    target = int(target_id)
    text = f"заявка объединена в №{target} {ACTOR_PHRASE} ({actor_name}); сумма {amount_label} перенесена в №{target}."
    if unlinked_label:
        text += f" Привязка к расходу {unlinked_label} снята; расход снова без заявки."
    return _comment(text + _reason_suffix(reason))


def merge_target_comment_text(*, actor_name: str, source_ids, lines, attachments, reason: str) -> str:
    """Comment from "Система" on the request others were merged into (attachments listed, not copied)."""
    numbers = ", ".join(f"№{int(i)}" for i in source_ids)
    text = f"в заявку объединены заявки {numbers} {ACTOR_PHRASE} ({actor_name})."
    details = changes_text(lines)
    if details:
        text += f" {details}."
    text += " Описание дополнено."
    if attachments:
        listed = ", ".join(f"№{int(a['request_id'])}: {a['file_name']} (вложение #{int(a['id'])})" for a in attachments)
        text += f" Вложения остаются в исходных заявках: {listed}."
    return _comment(text + _reason_suffix(reason))


# ---------------------------------------------------------------------------
# Notify effects (phase B)
# ---------------------------------------------------------------------------

def finish_notify_effects(*, action_id: int, states=None, error: str = "", fail_action: bool = False) -> None:
    """Close phase B of an edit with notify=true, in its own transaction.

    Success (states given): the after-snapshots and after-hashes are replaced by the state
    after the effects, effects_state='done'. Failure (error given): effects_state='failed' and
    the error goes to the journal row (fail_action=True also sets result=error: nothing was
    changed by the action itself); an undo is refused until someone checks by hand.
    """
    from apps.modules.requests.admin_request_state import hash_state

    with transaction.atomic():
        snapshots = list(
            AssistantRequestSnapshot.objects.select_for_update().filter(action_log_id=action_id).order_by("request_id")
        )
        if error:
            AssistantRequestSnapshot.objects.filter(action_log_id=action_id).update(
                effects_state=AssistantRequestSnapshot.EFFECTS_FAILED
            )
            fields = {"error": error[:_ERROR_MAX_CHARS]}
            if fail_action:
                fields["result"] = AssistantActionLog.RESULT_ERROR
            AssistantActionLog.objects.filter(pk=action_id).update(**fields)
            return
        by_id = {int(state["request_id"]): state for state in states or []}
        for snapshot in snapshots:
            after = by_id.get(int(snapshot.request_id))
            if after is not None:
                snapshot.after = after
                snapshot.after_hash = hash_state(after)
            snapshot.effects_state = AssistantRequestSnapshot.EFFECTS_DONE
            snapshot.save(update_fields=["after", "after_hash", "effects_state"])
