"""Every outcome of the search for a lost answer."""
import json
from datetime import timedelta

import pytest

from portal_actions import DECISION, DOWN, LOST, UPDATE, category
from portal_assistant.actions.reconcile import UNFINISHED, PortalUnreadable, Reconciler
from portal_assistant.portal.mcp_client import ToolResult
from portal_assistant.storage.db import to_iso


@pytest.fixture
def find(desk):
    async def find(tool, arguments, *rows):
        action = {
            "id": 0,
            "company": "romashka",
            "tool": tool,
            "arguments": json.dumps({"company": "romashka", **arguments}),
            "state": "executing",
            "sent_at": to_iso(desk.clock()),
            "finished_at": None,
            "portal_action_id": None,
        }
        desk.portal.results["list_assistant_actions"] = list(rows)
        return await Reconciler(desk.assistant.registry, desk.db).find(action, desk.clock())

    return find


async def test_one_finished_row_is_the_outcome(desk, find):
    done = await find("update_request", UPDATE, desk.journal_row())
    assert (done.state, done.portal_action_id) == ("done", 900)
    name, arguments = desk.portal.calls[-1]
    assert name == "list_assistant_actions"
    assert (arguments["company"], arguments["action"]) == ("romashka", "update_request")
    failed = await find("update_request", UPDATE, desk.journal_row(result="error", error="refused"))
    assert (failed.state, failed.text) == ("failed", "refused")
    limited = await find("update_request", UPDATE, desk.journal_row(result="limited", error="Edit limit reached"))
    assert limited.state == "failed"
    effects = await find("update_request", UPDATE, desk.journal_row(error="notify effects failed: x"))
    assert (effects.state, effects.outcome) == ("failed", "effects_failed")


async def test_unclear_rows_are_no_outcome(desk, find):
    row = desk.journal_row
    early = to_iso(desk.clock() - timedelta(minutes=1))
    late = to_iso(desk.clock() + timedelta(minutes=10))
    for rows in (
        [],
        [row(), row(id=901)],
        [row(result="error", error=UNFINISHED)],
        [row(phase="preview")],
        [row(target_id=102)],
        [row(created_at=early)],
        [row(created_at=late)],
    ):
        assert (await find("update_request", UPDATE, *rows)).state == "unknown"


@pytest.mark.parametrize(
    ("tool", "arguments", "mine", "foreign"),
    [
        ("resend_request_approval_card", {"request_id": 101, "approval_id": 7}, {"approval_id": 7}, {"approval_id": 8}),
        (
            "send_message_to_approver",
            {"request_id": 101, "user_id": 5, "text": "a"},
            {"recipient_user_id": 5},
            {"recipient_user_id": 6},
        ),
        ("add_request_comment", {"request_id": 101, "body": "a"}, {}, {"target_id": 5}),
    ],
)
async def test_tools_without_a_phase(desk, find, tool, arguments, mine, foreign):
    assert (await find(tool, arguments, desk.journal_row(phase="", **mine))).state == "done"
    assert (await find(tool, arguments, desk.journal_row(phase="", **foreign))).state == "unknown"


async def test_targets_of_messages_merges_and_undo(desk, find):
    row = desk.journal_row
    message = {"user_id": 5, "text": "a"}
    assert (await find("send_message_to_user", message, row(target_id=5))).state == "done"
    assert (await find("merge_requests", {"target_id": 101, "source_ids": [102]}, row())).state == "done"
    assert (await find("undo_assistant_action", {"action_id": 90}, row(text="undo_of=90; reason"))).state == "done"
    assert (await find("undo_assistant_action", {"action_id": 9}, row(text="undo_of=90; reason"))).state == "unknown"


@pytest.mark.parametrize(("decided", "state"), [("approved", "done"), ("pending", "unknown")])
async def test_decision_is_checked_in_the_request(desk, find, decided, state):
    """Its row is written before the decision goes through."""
    desk.portal.results["get_request"] = {"id": 101, "approvals": [{"id": 7, "decision": decided}]}
    finding = await find("set_approval_decision", {**DECISION, "notify": True}, desk.journal_row(approval_id=7))
    assert finding.state == state


async def test_status_with_consequences_is_not_presented_as_clean(desk, find):
    finding = await find("set_request_status", {"request_id": 101, "status": "DRAFT", "notify": True}, desk.journal_row())
    assert (finding.state, finding.outcome) == ("done", "effects_unknown")


async def test_unreadable_journal_is_not_an_answer(desk, find):
    desk.portal.results["get_task"] = DOWN
    with pytest.raises(PortalUnreadable):
        await find("delete_task", {"task_id": 9})


async def test_tasks_are_looked_at_themselves(desk, find):
    now = to_iso(desk.clock())
    task = {"id": 9, "title": "Новая", "status": "done", "assignee_id": 6, "created_at": now}
    comment = {"id": 1, "body": "текст", "created_at": now}
    desk.portal.results["get_task"] = {**task, "comments": [comment]}
    assert (await find("update_task_status", {"task_id": 9, "new_status": "done"})).state == "done"
    assert (await find("update_task_status", {"task_id": 9, "new_status": "new"})).state == "unknown"
    assert (await find("edit_task", {"task_id": 9, "title": "Новая"})).state == "done"
    assert (await find("edit_task", {"task_id": 9, "title": "Старая"})).state == "unknown"
    assert (await find("add_task_comment", {"task_id": 9, "body": "текст"})).state == "done"
    assert (await find("delete_task", {"task_id": 9})).state == "unknown"
    desk.portal.results["get_task"] = {**task, "comments": [comment, comment]}
    assert (await find("add_task_comment", {"task_id": 9, "body": "текст"})).state == "unknown"
    desk.portal.results["get_task"] = {"error": "Task 9 not found or not accessible"}
    assert (await find("delete_task", {"task_id": 9})).state == "done"
    created = {"assignee_id": 6, "title": "Новая"}
    desk.portal.results["list_my_tasks"] = [task]
    assert (await find("create_task", created)).state == "done"
    desk.portal.results["list_my_tasks"] = [task, task]
    assert (await find("create_task", created)).state == "unknown"


async def test_refused_reading_is_unknown(desk, find):
    desk.portal.results["get_task"] = ToolResult("Unknown tool", True)
    assert (await find("update_task_status", {"task_id": 9, "new_status": "done"})).state == "unknown"


async def test_text_of_a_message_tells_calls_apart(desk, find):
    """The portal adds its mark and escapes messages; comments stay as they are."""
    message, comment = {"user_id": 5, "text": "Сумма < 5"}, {"request_id": 101, "body": "a < b"}
    row = desk.journal_row
    assert (await find("send_message_to_user", message, row(target_id=5, text="Ассистент:\n\nСумма &lt; 5"))).state == "done"
    assert (await find("send_message_to_user", message, row(target_id=5, text="Ассистент:\n\nДругое"))).state == "unknown"
    assert (await find("add_request_comment", comment, row(phase="", text="Ассистент: a < b"))).state == "done"
    assert (await find("add_request_comment", comment, row(phase="", text="Ассистент: b"))).state == "unknown"


async def lost_then_repeated(desk, tool, arguments, second):
    """The first call has not reached the portal; the owner asks for the same again and it is executed."""
    desk.portal.outcomes[tool] = [LOST, second]
    await desk.ask(tool, **arguments)
    await desk.press("Выполнить")
    assert desk.states() == ["unknown"]
    desk.clock.advance(minutes=1)
    await desk.ask(tool, **arguments)
    await desk.press("Выполнить")
    assert desk.states() == ["unknown", "done"]


async def test_row_of_another_action_is_not_an_answer(desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    await lost_then_repeated(desk, "update_request", UPDATE, {"ok": True, "mode": "execute", "action_id": 900})
    desk.portal.results["list_assistant_actions"] = [desk.journal_row()]
    await desk.press_data(desk.buttons(1)["Проверить ещё раз"])
    assert desk.states() == ["unknown", "done"]
    # The row of the first call itself is still found next to the row of the second one.
    own = desk.journal_row(id=899, created_at=desk.action(1)["sent_at"])
    desk.portal.results["list_assistant_actions"] = [desk.journal_row(), own]
    await desk.press_data(desk.buttons(1)["Проверить ещё раз"])
    assert (desk.action(1)["state"], desk.action(1)["portal_action_id"]) == ("done", 899)


async def test_row_that_may_be_of_two_actions_is_not_an_answer(desk):
    """The answer of a comment has no number of its row."""
    desk.portal.results["get_request"] = {"id": 101}
    comment = {"company": "romashka", "request_id": 101, "body": "текст"}
    await lost_then_repeated(desk, "add_request_comment", comment, {"id": 1, "request_id": 101})
    desk.portal.results["list_assistant_actions"] = [desk.journal_row("add_comment", phase="", text="Ассистент: текст")]
    await desk.press_data(desk.buttons(1)["Проверить ещё раз"])
    assert desk.states() == ["unknown", "done"]


async def test_created_task_that_may_be_of_two_actions_is_not_an_answer(desk):
    desk.portal.results |= {"list_active_users": [], "list_my_tasks": []}
    task = {"company": "romashka", "assignee_id": 6, "title": "Новая"}
    await lost_then_repeated(desk, "create_task", task, {"id": 9})
    created = {"id": 9, "title": "Новая", "assignee_id": 6, "created_at": to_iso(desk.clock())}
    desk.portal.results["list_my_tasks"] = [created]
    await desk.press_data(desk.buttons(1)["Проверить ещё раз"])
    assert desk.states() == ["unknown", "done"]
