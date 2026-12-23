"""What an action is going to change. The portal makes the preview where it can, for the rest it is
built here with reading tools. Nothing here changes the portal.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from ..log_redaction import strip_secrets
from ..portal.mcp_client import ToolResult
from ..portal.tool_registry import ToolRegistry
from .catalog import CATALOG, COMPANY

# Not a part of what the owner agrees to.
_SERVICE_KEYS = frozenset({"mode", "confirm_token", "expires_at", "next_step"})
_REQUEST_KEYS = ("id", "status", "amount", "currency", "payment_type", "vendor", "payment_purpose")
_TASK_KEYS = ("id", "title", "status", "description")

PAYMENT_WITHOUT_EXPENSE = "payment_without_expense"
STEP_UNKNOWN = "step_unknown"

Body = dict[str, Any]


class PreviewError(Exception):
    """No preview. temporary: the portal did not answer, the same call may work later."""

    def __init__(self, text: str, *, temporary: bool = False) -> None:
        super().__init__(text)
        self.text = text
        self.temporary = temporary


@dataclass(frozen=True)
class Preview:
    # For the card and for the model: without the token.
    body: Body
    hash: str
    token: str | None = field(default=None, repr=False)
    expires_at: str | None = None


def _approvals(body: Body) -> list[Body]:
    diff = body.get("diff")
    rows = diff.get("approvals") if isinstance(diff, dict) else None
    return [item for item in rows or [] if isinstance(item, dict)]


def blocked_reason(tool: str, arguments: Body, body: Body) -> str | None:
    """Why the owner gets a link instead of the button."""
    if tool != "set_approval_decision" or str(arguments.get("decision")).strip().lower() != "approved":
        return None
    types = [item.get("step_type") for item in _approvals(body)]
    if not types or not all(types):
        return STEP_UNKNOWN
    if "payment" not in types:
        return None
    request = body.get("request")
    if not isinstance(request, dict) or "expense_id" not in request:
        return STEP_UNKNOWN
    has_number = str(request["expense_id"] or "").strip() or request.get("expense_ref_id") is not None
    return None if has_number else PAYMENT_WITHOUT_EXPENSE


def hash_of(body: Body) -> str:
    text = json.dumps(body, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def _without_token(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_token(item) for key, item in value.items() if key != "confirm_token"}
    return [_without_token(item) for item in value] if isinstance(value, list) else value


def _pick(data: Body, keys: tuple[str, ...]) -> Body:
    return {key: data[key] for key in keys if key in data}


def _change(name: str, before: Any, after: Any) -> Body:
    return {"field": name, "before": before, "after": after}


class Previews:
    def __init__(self, registry: ToolRegistry) -> None:
        self._registry = registry

    async def make(self, tool: str, arguments: Body) -> Preview:
        """Raises PreviewError."""
        action = CATALOG[tool]
        if action.preview == "service":
            body = await self._build(tool, arguments)
            return Preview(body, hash_of(body))
        answer = self._object(await self._registry.call(tool, {**arguments, "dry_run": True}))
        if answer.get("missing_flags"):
            details = {key: answer[key] for key in ("discrepancies", "existing", "claimants") if answer.get(key)}
            raise PreviewError(f"{answer['missing_flags']}. {json.dumps(details, ensure_ascii=False, default=str)}")
        token = answer.get("confirm_token")
        if action.preview == "token" and not token:
            raise PreviewError("The portal gave no confirm_token for this preview.")
        body = _without_token({key: value for key, value in answer.items() if key not in _SERVICE_KEYS})
        digest = hash_of(body)
        if tool == "set_approval_decision":
            # After the hash: a name that could not be read once must not look like a change.
            await self._add_approver(arguments, body)
        return Preview(body, digest, token, answer.get("expires_at"))

    # -- Reading --

    @staticmethod
    def _object(result: ToolResult) -> Body:
        refusal = result.error
        if refusal is not None:
            raise PreviewError(strip_secrets(refusal), temporary=result.is_outage)
        values = result.values
        if len(values) != 1 or not isinstance(values[0], dict):
            raise PreviewError("The portal answered in an unknown form.")
        return values[0]

    async def _read(self, tool: str, arguments: Body, **own: Any) -> Body:
        return self._object(await self._registry.call(tool, {COMPANY: arguments[COMPANY], **own}))

    async def _request(self, arguments: Body) -> Body:
        return _pick(await self._read("get_request", arguments, request_id=arguments.get("request_id")), _REQUEST_KEYS)

    async def _holders(self, arguments: Body) -> list[Body]:
        """People of the current step. Without them the card shows numbers."""
        try:
            answer = await self._read("get_request_holders", arguments, request_id=arguments.get("request_id"))
        except PreviewError as error:
            if error.temporary:
                raise
            return []
        return [item for item in answer.get("holders") or [] if isinstance(item, dict)]

    async def _person(self, arguments: Body, user_id: Any) -> Body:
        result = await self._registry.call("list_active_users", {COMPANY: arguments[COMPANY]})
        if result.is_outage:
            raise PreviewError(strip_secrets(result.text), temporary=True)
        for item in result.values:
            if isinstance(item, dict) and str(item.get("id")) == str(user_id):
                return {"user_id": item["id"], "name": item.get("full_name") or item.get("username") or ""}
        return {"user_id": user_id}

    async def _add_approver(self, arguments: Body, body: Body) -> None:
        try:
            holders = await self._holders(arguments)
        except PreviewError:
            return
        ids = {str(item.get("approval_id")) for item in _approvals(body)}
        for holder in holders:
            if str(holder.get("approval_id")) in ids:
                body["approver"] = _pick(holder, ("user_id", "name"))
                return
        if arguments.get("approver_user_id"):
            body["approver"] = {"user_id": arguments["approver_user_id"]}

    # -- Previews of the service --

    async def _build(self, tool: str, arguments: Body) -> Body:
        if tool == "resend_request_approval_card":
            return await self._resend_request(arguments)
        if tool in ("resend_invest_return_approval_card", "resend_project_investment_approval_card"):
            return {"approval_id": arguments.get("approval_id"), "unresolved": ["approval_id"]}
        if tool == "send_message_to_approver":
            return await self._message_to_approver(arguments)
        if tool == "add_request_comment":
            return {"request": await self._request(arguments), "text": arguments.get("body")}
        return await self._task(tool, arguments)

    async def _resend_request(self, arguments: Body) -> Body:
        body: Body = {"request": await self._request(arguments), "approval_id": arguments.get("approval_id")}
        for holder in await self._holders(arguments):
            if str(holder.get("approval_id")) == str(arguments.get("approval_id")):
                body["recipient"] = _pick(holder, ("user_id", "name"))
                body["step"] = holder.get("step")
                if holder.get("can_resend") is False:
                    body["warnings"] = ["Портал сейчас не разрешает переотправку этой карточки: исчерпан лимит или прошло мало времени."]
                return body
        return {**body, "unresolved": ["approval_id"]}

    async def _message_to_approver(self, arguments: Body) -> Body:
        body: Body = {"request": await self._request(arguments), "text": arguments.get("text")}
        for holder in await self._holders(arguments):
            if str(holder.get("user_id")) == str(arguments.get("user_id")):
                body["recipient"] = _pick(holder, ("user_id", "name"))
                if holder.get("can_message") is False:
                    body["warnings"] = ["У согласующего нет карточки этой заявки в личном чате: портал откажет."]
                return body
        return {**body, "recipient": {"user_id": arguments.get("user_id")}, "unresolved": ["user_id"]}

    async def _task(self, tool: str, arguments: Body) -> Body:
        if tool == "create_task":
            body: Body = {
                "changes": [
                    _change("title", None, arguments.get("title")),
                    *([_change("description", None, arguments["description"])] if arguments.get("description") else []),
                ]
            }
            return await self._with_assignee(arguments, body)
        task = await self._read("get_task", arguments, task_id=arguments.get("task_id"))
        body = {"task": _pick(task, _TASK_KEYS)}
        if tool == "update_task_status":
            return {**body, "changes": [_change("status", task.get("status"), arguments.get("new_status"))]}
        if tool == "add_task_comment":
            return {**body, "text": arguments.get("body")}
        if tool == "delete_task":
            return {**body, "warnings": ["Задача удалится навсегда вместе с комментариями, вернуть её нельзя."]}
        # An empty value leaves the field as it is.
        changes = [
            _change(name, task.get(name), arguments[name]) for name in ("title", "description") if arguments.get(name)
        ]
        if not changes and not arguments.get("assignee_id"):
            raise PreviewError("Nothing to change: pass title, description or assignee_id.")
        body["changes"] = changes
        if not arguments.get("assignee_id"):
            return body
        previous = await self._person(arguments, task.get("assignee_id"))
        return {**await self._with_assignee(arguments, body), "previous_assignee": previous}

    async def _with_assignee(self, arguments: Body, body: Body) -> Body:
        person = await self._person(arguments, arguments.get("assignee_id"))
        body = {**body, "assignee": person}
        return body if person.get("name") else {**body, "unresolved": ["assignee_id"]}
