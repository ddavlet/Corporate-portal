"""Writing tools of the portal the assistant may prepare. A tool that is not here is never offered.

The names, the parameters and the journal names are checked against the sources of the portal in
tests/test_actions.py.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

# token: dry_run returns a confirm_token; dry_run: only a preview; service: built here by reading tools.
PreviewKind = Literal["token", "dry_run", "service"]

COMPANY = "company"
# A tool of the service with a card of its own, see pages.py. It is not in the table: the portal has no part in it.
OPEN_PAGE = "open_page"
_PREVIEW_PARAMS = frozenset({"dry_run", "confirm_token"})


@dataclass(frozen=True)
class ActionTool:
    name: str
    title: str
    preview: PreviewKind
    # What the model may pass besides the company.
    params: tuple[str, ...]
    # Name in the journal of the portal; tasks are not written there.
    journal: str | None = None
    # Argument -> column of the journal row with the same value: the target of the action.
    target: Mapping[str, str] = field(default_factory=dict)
    # Chosen by the service and the owner, hidden from the model.
    hidden: tuple[str, ...] = ()
    # Tool that takes the action back; the arguments are made in service.py.
    undo: Literal["undo_assistant_action", "unlink_expense"] | None = None
    # The record can change while the card waits and the portal has no token to notice it: a preview
    # built by the service is made again before the execution.
    is_rechecked: bool = False
    # A dangerous action: a red button with its name.
    danger: str | None = None

    @property
    def portal_params(self) -> frozenset[str]:
        """All parameters the portal has for this tool, except the company."""
        extra = {"token": _PREVIEW_PARAMS, "dry_run": frozenset({"dry_run"}), "service": frozenset()}[self.preview]
        return frozenset(self.params) | frozenset(self.hidden) | extra


_REQUEST = {"request_id": "target_id"}
_UNDO = "undo_assistant_action"

CATALOG: dict[str, ActionTool] = {
    tool.name: tool
    for tool in (
        ActionTool(
            "resend_request_approval_card",
            "Переотправить карточку согласования",
            "service",
            ("request_id", "approval_id"),
            "resend_request_card",
            {"approval_id": "approval_id"},
        ),
        ActionTool(
            "resend_invest_return_approval_card",
            "Переотправить карточку выплаты инвестору",
            "service",
            ("approval_id",),
            "resend_invest_return_card",
            {"approval_id": "approval_id"},
        ),
        ActionTool(
            "resend_project_investment_approval_card",
            "Переотправить карточку вложения в проект",
            "service",
            ("approval_id",),
            "resend_project_investment_card",
            {"approval_id": "approval_id"},
        ),
        ActionTool(
            "send_message_to_approver",
            "Написать согласующему",
            "service",
            ("request_id", "user_id", "text"),
            "send_message",
            {"request_id": "target_id", "user_id": "recipient_user_id"},
        ),
        ActionTool(
            "send_message_to_user",
            "Написать сотруднику",
            "dry_run",
            ("user_id", "text"),
            "send_user_message",
            # The recipient is the target itself, also in the row of a refused call.
            {"user_id": "target_id"},
        ),
        ActionTool(
            "add_request_comment",
            "Добавить комментарий к заявке",
            "service",
            ("request_id", "body"),
            "add_comment",
            _REQUEST,
        ),
        ActionTool(
            "link_expense_to_request",
            "Привязать расход к заявке",
            "dry_run",
            ("request_id", "expense_type", "expense_id", "allow_mismatch", "replace_existing"),
            "link_expense",
            _REQUEST,
            undo="unlink_expense",
        ),
        ActionTool("reject_request", "Отклонить заявку", "dry_run", ("request_id", "reason"), "reject_request", _REQUEST),
        ActionTool(
            "update_request",
            "Изменить заявку",
            "token",
            ("request_id", "changes", "unlink", "allow_mismatch", "reason"),
            "update_request",
            _REQUEST,
            undo=_UNDO,
        ),
        ActionTool(
            "unlink_expense",
            "Отвязать расход от заявки",
            "token",
            ("request_id", "reason"),
            "unlink_expense",
            _REQUEST,
            undo=_UNDO,
        ),
        # Its target in the journal is the request of the undone action: reconcile.py reads the text of the row.
        ActionTool(_UNDO, "Отменить действие помощника", "token", ("action_id", "reason"), "undo_action"),
        ActionTool(
            "set_request_status",
            "Изменить статус заявки",
            "token",
            ("request_id", "status", "reason", "unlink"),
            "set_request_status",
            _REQUEST,
            hidden=("notify",),
            undo=_UNDO,
        ),
        ActionTool(
            "set_approval_decision",
            "Решение по согласованию",
            "token",
            ("request_id", "step", "decision", "approver_user_id", "comment"),
            "set_approval_decision",
            _REQUEST,
            hidden=("notify",),
        ),
        ActionTool(
            "delete_request",
            "Удалить заявку",
            "token",
            ("request_id", "reason"),
            "delete_request",
            _REQUEST,
            undo=_UNDO,
            danger="Удалить заявку",
        ),
        ActionTool(
            "merge_requests",
            "Объединить заявки",
            "token",
            ("target_id", "source_ids", "reason"),
            "merge_requests",
            {"target_id": "target_id"},
            undo=_UNDO,
            danger="Объединить заявки",
        ),
        ActionTool("create_task", "Создать задачу", "service", ("assignee_id", "title", "description")),
        ActionTool("update_task_status", "Изменить статус задачи", "service", ("task_id", "new_status"), is_rechecked=True),
        ActionTool("add_task_comment", "Добавить комментарий к задаче", "service", ("task_id", "body")),
        ActionTool(
            "edit_task",
            "Изменить задачу",
            "service",
            ("task_id", "title", "description", "assignee_id"),
            is_rechecked=True,
        ),
        ActionTool("delete_task", "Удалить задачу", "service", ("task_id",), is_rechecked=True, danger="Удалить задачу"),
    )
}

CARD_NOTE = (
    "In this chat the call changes nothing by itself: it only prepares a card, and the owner executes it with a "
    "button, so dry_run, confirm_token and notify are not available here."
)


def title_of(tool: str) -> str:
    if tool == OPEN_PAGE:
        return "Открыть страницу"
    known = CATALOG.get(tool)
    return known.title if known else tool


def request_id_of(arguments: Mapping[str, Any]) -> Any:
    """The request an action is about, for the header and the link."""
    return arguments.get("request_id") or arguments.get("target_id")


def model_schema(tool: ActionTool, schema: dict[str, Any]) -> dict[str, Any]:
    """The schema without what the model may not choose. The company is required: it is on the card."""
    allowed = {*tool.params, COMPANY}
    properties = {name: value for name, value in (schema.get("properties") or {}).items() if name in allowed}
    required = [name for name in schema.get("required") or [] if name in allowed and name != COMPANY]
    return {**schema, "properties": properties, "required": [*required, COMPANY] if COMPANY in properties else required}
