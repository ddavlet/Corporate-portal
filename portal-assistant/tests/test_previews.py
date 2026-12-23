"""Previews: what the portal answers and what the service builds itself."""
import json

import pytest

from portal_actions import DOWN, REQUEST, UPDATE, category, token
from portal_assistant.actions.previews import (
    PAYMENT_WITHOUT_EXPENSE,
    STEP_UNKNOWN,
    PreviewError,
    Previews,
    blocked_reason,
)

HOLDER = {"approval_id": 7, "user_id": 5, "name": "Иван Петров", "step": 2, "can_resend": True, "can_message": True}
TASK = {"id": 9, "title": "Сверить кассу", "status": "new", "description": "", "assignee_id": 5, "comments": []}
USERS = [{"id": 5, "full_name": "Иван Петров"}, {"id": 6, "full_name": "Анна Ким"}]


@pytest.fixture
def previews(desk):
    desk.portal.results |= {
        "get_request": REQUEST,
        "get_request_holders": {"request_id": 101, "holders": [HOLDER]},
        "list_active_users": USERS,
        "get_task": TASK,
    }
    return Previews(desk.assistant.registry)


async def test_hash_ignores_the_token_and_service_marks(desk, previews):
    desk.portal.previews["update_request"] = [
        category(desk.clock),
        {**category(desk.clock, mark="b", minutes=99), "next_step": "other"},
        category(desk.clock, "Мебель"),
    ]
    first, same, other = [await previews.make("update_request", UPDATE) for _ in range(3)]
    assert first.hash == same.hash != other.hash
    assert (first.token, same.token) == (token(), token("b"))
    assert token() not in json.dumps(first.body)
    assert token() not in repr(first)
    assert all(arguments["dry_run"] is True for _, arguments in desk.portal.calls)


async def test_refusal_and_outage_differ(desk, previews):
    desk.portal.previews["update_request"] = [{"error": "Edit limit reached for tenant"}, DOWN]
    with pytest.raises(PreviewError) as refusal:
        await previews.make("update_request", UPDATE)
    assert not refusal.value.temporary
    with pytest.raises(PreviewError) as outage:
        await previews.make("update_request", UPDATE)
    assert outage.value.temporary


async def test_link_that_needs_a_flag_is_refused(desk, previews):
    desk.portal.previews["link_expense_to_request"] = [
        {"missing_flags": "allow_mismatch=true is required", "discrepancies": [{"kind": "amount", "request": "1", "expense": "2"}]}
    ]
    with pytest.raises(PreviewError, match="allow_mismatch") as error:
        await previews.make("link_expense_to_request", {"company": "romashka", "request_id": 101})
    assert "discrepancies" in error.value.text


async def test_messages_and_cards_show_the_person(previews):
    arguments = {"company": "romashka", "request_id": 101, "approval_id": 7}
    card = await previews.make("resend_request_approval_card", arguments)
    assert card.body["recipient"] == {"user_id": 5, "name": "Иван Петров"}
    message = await previews.make(
        "send_message_to_approver", {"company": "romashka", "request_id": 101, "user_id": 5, "text": "Посмотрите"}
    )
    assert (message.body["recipient"]["name"], message.body["text"]) == ("Иван Петров", "Посмотрите")


async def test_what_cannot_be_read_is_marked(desk, previews):
    desk.portal.results["get_request_holders"] = {"holders": []}
    arguments = {"company": "romashka", "request_id": 101, "approval_id": 8}
    assert (await previews.make("resend_request_approval_card", arguments)).body["unresolved"] == ["approval_id"]
    invest = await previews.make("resend_invest_return_approval_card", {"company": "romashka", "approval_id": 3})
    assert invest.body == {"approval_id": 3, "unresolved": ["approval_id"]}


async def test_missing_request_is_a_refusal(desk, previews):
    desk.portal.results["get_request"] = {"error": "Request 101 not found"}
    with pytest.raises(PreviewError, match="not found"):
        await previews.make("add_request_comment", {"company": "romashka", "request_id": 101, "body": "текст"})


async def test_tasks(previews):
    base = {"company": "romashka", "task_id": 9}
    created = await previews.make("create_task", {"company": "romashka", "assignee_id": 6, "title": "Новая"})
    assert created.body["assignee"] == {"user_id": 6, "name": "Анна Ким"}
    moved = await previews.make("update_task_status", {**base, "new_status": "done"})
    assert moved.body["changes"] == [{"field": "status", "before": "new", "after": "done"}]
    edited = await previews.make("edit_task", {**base, "title": "Другая", "assignee_id": 6})
    assert edited.body["changes"] == [{"field": "title", "before": "Сверить кассу", "after": "Другая"}]
    assert (edited.body["previous_assignee"]["name"], edited.body["assignee"]["name"]) == ("Иван Петров", "Анна Ким")
    assert (await previews.make("delete_task", base)).body["warnings"]
    with pytest.raises(PreviewError, match="Nothing to change"):
        await previews.make("edit_task", base)


def approvals(*types, **request):
    body = {"diff": {"approvals": [{"step_type": step_type} for step_type in types]}}
    return {**body, "request": request} if request else body


@pytest.mark.parametrize(
    ("decision", "body", "reason"),
    [
        ("approved", approvals("approval"), None),
        ("approved", approvals("payment", expense_id="77"), None),
        ("approved", approvals("payment", expense_id=None, expense_ref_id=0), None),
        ("approved", approvals("payment", expense_id="  ", expense_ref_id=None), PAYMENT_WITHOUT_EXPENSE),
        (" Approved ", approvals("approval", "payment", expense_id=None), PAYMENT_WITHOUT_EXPENSE),
        ("approved", approvals("payment"), STEP_UNKNOWN),
        ("approved", approvals("payment", id=101), STEP_UNKNOWN),
        ("approved", approvals("approval", None), STEP_UNKNOWN),
        ("approved", {}, STEP_UNKNOWN),
        ("rejected", approvals("payment", expense_id=None), None),
    ],
)
def test_when_a_decision_has_no_button(decision, body, reason):
    assert blocked_reason("set_approval_decision", {"decision": decision}, body) == reason
