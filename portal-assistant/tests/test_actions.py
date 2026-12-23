"""Actions: a call of the model only makes a card, a press executes it at most once."""
import ast
import json
import logging
import re
from pathlib import Path

import pytest

from fakes import answer, writing
from portal_actions import DECISION, DOWN, LOST, REQUEST, STATUS, UPDATE, category, decision, status_preview, token
from portal_assistant.actions import catalog, texts
from portal_assistant.actions.catalog import CATALOG
from portal_assistant.actions.service import MAX_PENDING
from portal_assistant.portal.mcp_client import ToolSpec
from portal_assistant.portal.tool_registry import ToolRegistry

PORTAL = Path(__file__).resolve().parents[2] / "backend_v2" / "apps"
DONE = {"ok": True, "mode": "execute", "action_id": 900, "request_id": 101, "effects_state": "none"}


# -- What the model may do --


async def test_snapshot_has_only_actions_of_the_table(db, desk):
    portal = desk.portal
    portal.specs += [writing("notify_me"), writing("drop_company")]
    tools = {tool["name"]: tool for tool in (await ToolRegistry(db, portal, {}).snapshot()).tools}
    assert set(CATALOG) <= set(tools)
    assert not {"notify_me", "drop_company"} & set(tools)
    for name in CATALOG:
        assert not {"dry_run", "confirm_token", "notify"} & set(tools[name]["input_schema"]["properties"])
        assert "company" in tools[name]["input_schema"]["required"]
        assert catalog.CARD_NOTE in tools[name]["description"]


async def test_call_only_makes_a_card(desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    call = await desk.ask("update_request", **UPDATE)
    assert call["state"] == "done"
    result = json.loads(call["result"])
    assert "waits for the owner's button" in result["status"]
    assert result["action"] == 1
    assert not {"confirm_token", "next_step", "expires_at"} & set(result["preview"])
    assert desk.portal.executed == []
    assert desk.states() == ["pending"]
    assert "Категория: Прочее → Канцелярия" in desk.text()


@pytest.mark.parametrize(
    ("tool", "arguments", "extra"),
    [
        ("update_request", UPDATE, {"dry_run": False}),
        ("update_request", UPDATE, {"confirm_token": "x"}),
        ("set_request_status", STATUS, {"notify": False}),
        ("set_approval_decision", DECISION, {"notify": False}),
    ],
)
async def test_model_cannot_choose_the_confirmation(desk, tool, arguments, extra):
    call = await desk.ask(tool, **arguments, **extra)
    assert call["state"] == "failed"
    assert next(iter(extra)) in call["result"]
    assert desk.portal.calls == []
    assert desk.states() == []


async def test_company_has_to_be_a_subdomain(desk):
    for company in ("7", "", "romashka/../x"):
        call = await desk.ask("update_request", **{**UPDATE, "company": company})
        assert "subdomain" in call["result"]
    assert desk.portal.calls == []


async def test_missing_required_parameter_makes_no_card(desk):
    """A preview the service builds itself would not notice it."""
    required = {"required": ["request_id", "body", "company"]}
    desk.portal.specs = [
        ToolSpec(spec.name, spec.description, {**spec.input_schema, **required})
        if spec.name == "add_request_comment"
        else spec
        for spec in desk.portal.specs
    ]
    call = await desk.ask("add_request_comment", company="romashka", request_id=101)
    assert call["state"] == "failed"
    assert "body is required" in call["result"]
    assert desk.portal.calls == []
    assert desk.states() == []


async def test_refused_preview_makes_no_card(desk):
    desk.portal.previews["update_request"] = [{"error": "field_not_editable: status"}]
    call = await desk.ask("update_request", **UPDATE)
    assert call["state"] == "failed"
    assert "field_not_editable" in call["result"]
    assert desk.states() == []
    assert desk.versions() == []


async def test_writing_tool_outside_the_table_is_refused(desk):
    desk.portal.specs.append(writing("drop_company"))
    call = await desk.ask("drop_company", company="romashka")
    assert call["state"] == "rejected"
    assert desk.portal.calls == []


async def test_digest_cannot_make_an_action(db, desk):
    snapshot = await desk.assistant.registry.snapshot(with_actions=False)
    assert not set(CATALOG) & {tool["name"] for tool in snapshot.tools}
    await desk.say()
    db.execute("UPDATE turns SET kind = 'digest'")
    result = await desk.assistant.actions.prepare(turn_id=1, key="k", tool="update_request", arguments=UPDATE)
    assert result.is_error
    assert desk.portal.calls == []
    assert desk.states() == []


async def test_too_many_waiting_cards(desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    for _ in range(MAX_PENDING):
        await desk.ask("update_request", **UPDATE)
    call = await desk.ask("update_request", **UPDATE)
    assert call["state"] == "failed"
    assert "already wait" in call["result"]
    assert len(desk.states()) == MAX_PENDING
    await desk.press("Отмена")
    assert (await desk.ask("update_request", **UPDATE))["state"] == "done"


async def test_token_is_only_in_its_column(db, desk, caplog):
    caplog.set_level(logging.DEBUG)
    desk.portal.previews["update_request"] = [category(desk.clock)]
    desk.portal.outcomes["update_request"] = [{"error": f"refused {token()}"}]
    await desk.ask("update_request", **UPDATE)
    assert desk.action()["confirm_token"] == token()
    await desk.press("Выполнить")
    assert desk.portal.executed[0][1]["confirm_token"] == token()
    assert desk.action()["confirm_token"] is None
    await desk.say()
    stored = [
        str(tuple(row))
        for table in ("steps", "tool_calls", "outbox", "actions", "updates", "messages", "settings")
        for row in db.all(f"SELECT * FROM {table}")
    ]
    sent = [json.dumps(call, ensure_ascii=False) for call in desk.assistant.telegram.calls]
    assert not [text for text in [*stored, *sent, caplog.text] if token() in text]


# -- Restarts and repeats --


async def test_repeated_call_after_a_restart_makes_no_second_card(db, desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    await desk.ask("update_request", **UPDATE)
    # The service died after the card and before the result of the call.
    db.execute("DELETE FROM steps WHERE seq > 1")
    db.execute("UPDATE tool_calls SET state = 'running', result = NULL")
    desk.restart()
    desk.assistant.model.outcomes = [answer("Карточка ждёт.")]
    await desk.assistant.loop.run(1)
    call = db.one("SELECT * FROM tool_calls")
    assert call["state"] == "done"
    assert json.loads(call["result"])["action"] == 1
    assert desk.states() == ["pending"]
    assert len(desk.portal.calls) == 1


async def test_double_press_executes_once(desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    desk.portal.outcomes["update_request"] = [DONE]
    await desk.ask("update_request", **UPDATE)
    data = desk.buttons()["Выполнить"]
    assert await desk.press_data(data) == "Выполняю"
    assert await desk.press_data(data) == "Карточка устарела"
    assert desk.portal.executed == [("update_request", {**UPDATE, "dry_run": False, "confirm_token": token()})]
    action = desk.action()
    assert (action["state"], action["portal_action_id"]) == ("done", 900)


@pytest.mark.parametrize("is_found", [True, False])
async def test_restart_during_the_request_does_not_repeat_it(db, desk, is_found):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    await desk.ask("update_request", **UPDATE)
    with db.transaction():
        assert desk.assistant.actions.press(desk.action())
    db.execute("UPDATE actions SET sent_at = ?", (db.now_iso(),))
    desk.portal.results["list_assistant_actions"] = [desk.journal_row()] if is_found else []
    desk.restart()
    await desk.assistant.actions.settle()
    assert desk.states() == ["done" if is_found else "unknown"]
    await desk.assistant.actions.settle()
    assert desk.portal.executed == []


async def test_restart_before_the_request_returns_the_card(db, desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    desk.portal.outcomes["update_request"] = [DONE]
    await desk.ask("update_request", **UPDATE)
    with db.transaction():
        desk.assistant.actions.press(desk.action())
    desk.restart()
    await desk.assistant.actions.settle()
    assert desk.states() == ["pending"]
    assert desk.portal.executed == []
    await desk.press("Выполнить")
    assert desk.states() == ["done"]


async def test_running_action_is_left_alone(db, desk):
    """The background pass must not touch an action whose request is on its way."""
    desk.portal.previews["update_request"] = [category(desk.clock)]
    await desk.ask("update_request", **UPDATE)
    with db.transaction():
        desk.assistant.actions.press(desk.action())
    work = desk.assistant.actions.execute(1)
    await desk.assistant.actions.settle()
    assert desk.states() == ["executing"]
    work.close()


async def test_action_finished_during_the_pass_is_not_reopened(db, desk):
    """The second action runs when the pass starts and finishes while the first one is looked up."""
    desk.portal.previews["update_request"] = [category(desk.clock)]
    desk.portal.outcomes["update_request"] = [DONE]
    actions, call_tool = desk.assistant.actions, desk.portal.call_tool
    for _ in range(2):
        await desk.ask("update_request", **UPDATE)
    with db.transaction():
        for number in (1, 2):
            assert actions.press(desk.action(number))
        db.execute("UPDATE actions SET sent_at = ? WHERE id = 1", (db.now_iso(),))
    work = actions.execute(2)

    async def finish_the_second(name, arguments):
        if name == "list_assistant_actions":
            await work
        return await call_tool(name, arguments)

    desk.portal.call_tool = finish_the_second
    await actions.settle()
    assert desk.states() == ["unknown", "done"]
    assert "Выполнено" in desk.text(2)
    assert len(desk.portal.executed) == 1


async def test_portal_is_down_after_a_restart(db, desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    await desk.ask("update_request", **UPDATE)
    with db.transaction():
        desk.assistant.actions.press(desk.action())
    db.execute("UPDATE actions SET sent_at = ?", (db.now_iso(),))
    desk.portal.results["list_assistant_actions"] = DOWN
    desk.restart()
    await desk.assistant.actions.settle()
    assert desk.states() == ["executing"]
    assert "Проверяю итог" in desk.text()
    shown = len(desk.versions())
    await desk.assistant.actions.settle()
    assert len(desk.versions()) == shown
    desk.portal.results["list_assistant_actions"] = [desk.journal_row()]
    await desk.assistant.actions.settle()
    assert desk.states() == ["done"]


async def test_crash_after_sending_is_looked_up_not_repeated(desk):
    def crash(arguments):
        raise RuntimeError("boom")

    desk.portal.previews["update_request"] = [category(desk.clock)]
    desk.portal.outcomes["update_request"] = [crash]
    await desk.ask("update_request", **UPDATE)
    await desk.press("Выполнить")
    assert desk.states() == ["executing"]
    desk.portal.results["list_assistant_actions"] = [desk.journal_row()]
    await desk.assistant.actions.settle()
    assert desk.states() == ["done"]
    assert len(desk.portal.executed) == 1


# -- Outcomes --


async def test_failure_before_sending_is_failed(desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    desk.portal.outcomes["update_request"] = [DOWN]
    await desk.ask("update_request", **UPDATE)
    await desk.press("Выполнить")
    assert desk.states() == ["failed"]
    assert "портал недоступен" in desk.text()
    assert "list_assistant_actions" not in [name for name, _ in desk.portal.calls]


@pytest.mark.parametrize("lost", [LOST, {"error": "Unexpected error: boom"}, {"error": "confirm_token_used"}])
async def test_lost_answer_is_looked_up(desk, lost):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    desk.portal.outcomes["update_request"] = [lost]
    desk.portal.results["list_assistant_actions"] = [desk.journal_row()]
    await desk.ask("update_request", **UPDATE)
    await desk.press("Выполнить")
    assert desk.states() == ["done"]
    assert len(desk.portal.executed) == 1


async def test_unknown_is_never_repeated(desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    desk.portal.outcomes["update_request"] = [LOST]
    await desk.ask("update_request", **UPDATE)
    await desk.press("Выполнить")
    assert desk.states() == ["unknown"]
    assert "Проверить ещё раз" in desk.buttons()
    assert "Выполнить" not in desk.buttons()
    await desk.assistant.actions.settle()
    await desk.press("Проверить ещё раз")
    assert desk.states() == ["unknown"]
    desk.portal.results["list_assistant_actions"] = [desk.journal_row()]
    await desk.press("Проверить ещё раз")
    assert desk.states() == ["done"]
    assert len(desk.portal.executed) == 1


async def test_failed_effects_are_a_failure(desk):
    desk.portal.previews["set_approval_decision"] = [decision(desk.clock)]
    desk.portal.outcomes["set_approval_decision"] = [{**DONE, "effects_state": "failed"}]
    desk.portal.results["list_assistant_actions"] = [
        desk.journal_row("set_approval_decision", result="error", error="notify effects failed: boom")
    ]
    await desk.ask("set_approval_decision", **DECISION)
    await desk.press("Выполнить")
    assert (desk.action()["state"], desk.action()["outcome"]) == ("failed", "effects_failed")
    assert "Не выполнено" in desk.text()
    assert "boom" in desk.text()


async def test_failed_effects_of_a_status_are_shown_as_a_failure(desk):
    desk.portal.previews["set_request_status"] = [status_preview(desk.clock, "Existing Telegram cards are refreshed.")]
    desk.portal.outcomes["set_request_status"] = [{**DONE, "effects_state": "failed"}]
    await desk.ask("set_request_status", **STATUS)
    await desk.press("Выполнить с последствиями")
    assert (desk.action()["state"], desk.action()["outcome"]) == ("failed", "effects_failed")
    assert "статус изменён, но последствия не выполнились" in desk.text()
    assert list(desk.buttons()) == ["Открыть заявку"]


async def test_pending_effects_are_named(desk):
    desk.portal.previews["set_approval_decision"] = [decision(desk.clock)]
    desk.portal.outcomes["set_approval_decision"] = [{**DONE, "effects_state": "pending"}]
    await desk.ask("set_approval_decision", **DECISION)
    await desk.press("Выполнить")
    assert "Последствия ещё выполняются" in desk.text()


# -- Preview against the moment of the press --


async def test_expired_token_with_the_same_preview(desk):
    desk.portal.previews["update_request"] = [category(desk.clock), category(desk.clock, mark="b", minutes=60)]
    desk.portal.outcomes["update_request"] = [DONE]
    await desk.ask("update_request", **UPDATE)
    desk.clock.advance(minutes=20)
    await desk.press("Выполнить")
    assert desk.states() == ["done"]
    assert desk.portal.executed[0][1]["confirm_token"] == token("b")


@pytest.mark.parametrize(
    "code", ["confirm_token_expired", "confirm_token_stale", "confirm_token_invalid", "confirm_token_missing"]
)
async def test_token_refused_by_the_portal(desk, code):
    desk.portal.previews["update_request"] = [category(desk.clock), category(desk.clock, mark="b")]
    desk.portal.outcomes["update_request"] = [{"error": f"{code}: preview again"}, DONE]
    await desk.ask("update_request", **UPDATE)
    await desk.press("Выполнить")
    assert desk.states() == ["done"]
    assert [arguments["confirm_token"] for _, arguments in desk.portal.executed] == [token(), token("b")]


async def test_changed_preview_needs_a_new_press(desk):
    desk.portal.previews["update_request"] = [category(desk.clock), category(desk.clock, "Мебель", mark="b", minutes=60)]
    desk.portal.outcomes["update_request"] = [DONE]
    await desk.ask("update_request", **UPDATE)
    old = desk.buttons()["Выполнить"]
    desk.clock.advance(minutes=20)
    await desk.press("Выполнить")
    assert desk.states() == ["pending"]
    assert desk.portal.executed == []
    assert "Мебель" in desk.text()
    assert "Данные изменились" in desk.text()
    assert await desk.press_data(old) == "Карточка устарела"
    await desk.press("Выполнить")
    assert desk.states() == ["done"]


async def test_preview_without_a_token_is_repeated_before_execution(desk):
    arguments = {"company": "romashka", "request_id": 101, "reason": "дубль"}
    first = {"request": {"id": 101}, "step": 2, "comment": "Ассистент: дубль", "effect": "Effect."}
    desk.portal.previews["reject_request"] = [first, {**first, "step": 3}]
    desk.portal.outcomes["reject_request"] = [{"ok": True, "request_id": 101}]
    await desk.ask("reject_request", **arguments)
    await desk.press("Выполнить")
    assert desk.states() == ["pending"]
    await desk.press("Выполнить")
    assert desk.states() == ["done"]
    assert desk.portal.executed == [("reject_request", {**arguments, "dry_run": False})]


async def test_token_close_to_its_end_is_renewed(desk):
    desk.portal.previews["update_request"] = [category(desk.clock), category(desk.clock, mark="b", minutes=60)]
    desk.portal.outcomes["update_request"] = [DONE]
    await desk.ask("update_request", **UPDATE)
    desk.clock.advance(minutes=14, seconds=55)
    await desk.press("Выполнить")
    assert [arguments["confirm_token"] for _, arguments in desk.portal.executed] == [token("b")]


async def test_second_refusal_of_the_token_is_a_failure(desk):
    desk.portal.previews["update_request"] = [category(desk.clock), category(desk.clock, mark="b")]
    desk.portal.outcomes["update_request"] = [{"error": "confirm_token_stale: preview again"}]
    await desk.ask("update_request", **UPDATE)
    await desk.press("Выполнить")
    assert desk.states() == ["failed"]
    assert len(desk.portal.executed) == 2
    assert "заявка изменилась" in desk.text()


async def test_refused_token_with_changed_data_needs_a_new_press(desk):
    desk.portal.previews["update_request"] = [category(desk.clock), category(desk.clock, "Мебель", mark="b")]
    desk.portal.outcomes["update_request"] = [{"error": "confirm_token_stale: preview again"}, DONE]
    await desk.ask("update_request", **UPDATE)
    await desk.press("Выполнить")
    assert desk.states() == ["pending"]
    assert desk.action()["sent_at"] is None
    assert len(desk.portal.executed) == 1
    assert "Данные изменились" in desk.text()
    assert "Мебель" in desk.text()
    await desk.press("Выполнить")
    assert desk.states() == ["done"]
    assert [arguments["confirm_token"] for _, arguments in desk.portal.executed] == [token(), token("b")]


async def test_outage_after_a_refused_token_returns_the_card(desk):
    desk.portal.previews["update_request"] = [category(desk.clock), DOWN]
    desk.portal.outcomes["update_request"] = [{"error": "confirm_token_expired: preview again"}]
    await desk.ask("update_request", **UPDATE)
    await desk.press("Выполнить")
    assert desk.states() == ["pending"]
    assert len(desk.portal.executed) == 1
    assert "Портал не ответил" in desk.text()


async def test_preview_refused_at_the_press_is_a_failure(desk):
    desk.portal.previews["update_request"] = [category(desk.clock), {"error": "request_deleted"}]
    await desk.ask("update_request", **UPDATE)
    desk.clock.advance(minutes=20)
    await desk.press("Выполнить")
    assert desk.states() == ["failed"]
    assert desk.portal.executed == []
    assert "заявка удалена" in desk.text()


@pytest.mark.parametrize("answered", [{"ok": False}, {"mode": "preview"}, "accepted"])
async def test_answer_that_is_not_a_success_is_looked_up(desk, answered):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    desk.portal.outcomes["update_request"] = [answered]
    await desk.ask("update_request", **UPDATE)
    await desk.press("Выполнить")
    # The journal is empty, so nothing confirms the action.
    assert desk.states() == ["unknown"]
    assert len(desk.portal.executed) == 1


async def test_queued_message_is_named(desk):
    desk.portal.previews["send_message_to_user"] = [{"recipient": {"user_id": 5}, "text": "Посмотрите"}]
    desk.portal.outcomes["send_message_to_user"] = [{"ok": True, "status": "queued", "action_id": 900}]
    await desk.ask("send_message_to_user", company="romashka", user_id=5, text="Посмотрите")
    await desk.press("Выполнить")
    assert (desk.action()["state"], desk.action()["outcome"]) == ("done", "queued")
    assert "придёт позже" in desk.text()


async def test_failed_effects_stay_a_failure_without_the_journal(desk):
    desk.portal.previews["set_approval_decision"] = [decision(desk.clock)]
    desk.portal.outcomes["set_approval_decision"] = [{**DONE, "effects_state": "failed"}]
    desk.portal.results["list_assistant_actions"] = DOWN
    await desk.ask("set_approval_decision", **DECISION)
    await desk.press("Выполнить")
    assert (desk.action()["state"], desk.action()["outcome"]) == ("failed", "effects_failed")
    assert "последствия завершились ошибкой" in desk.text()


async def test_check_again_while_the_portal_is_down(desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    desk.portal.outcomes["update_request"] = [LOST]
    await desk.ask("update_request", **UPDATE)
    await desk.press("Выполнить")
    desk.portal.results["list_assistant_actions"] = DOWN
    await desk.press("Проверить ещё раз")
    assert desk.states() == ["unknown"]
    assert "портал сейчас не отвечает" in desk.text()
    assert len(desk.portal.executed) == 1


async def test_restart_before_the_request_returns_both_variants(db, desk):
    desk.portal.previews["set_request_status"] = [status_preview(desk.clock, "Existing Telegram cards are refreshed.")]
    await desk.ask("set_request_status", **STATUS)
    with db.transaction():
        assert desk.assistant.actions.press(desk.action(2))
    desk.restart()
    await desk.assistant.actions.settle()
    assert desk.states() == ["pending", "pending"]
    assert {"Выполнить с последствиями", "Только статус"} <= set(desk.buttons())
    assert desk.portal.executed == []


async def change_without_the_other_preview(desk, button):
    """The data change before the press, and the portal gives no fresh preview of the other variant."""
    make = status_preview(desk.clock, "Existing Telegram cards are refreshed.")

    def changed(arguments):
        return {**make(arguments), "warnings": ["Fresh data."]}

    desk.portal.previews["set_request_status"] = [make, make, changed, DOWN]
    desk.portal.outcomes["set_request_status"] = [DONE]
    await desk.ask("set_request_status", **STATUS)
    desk.clock.advance(minutes=20)
    await desk.press(button)


@pytest.mark.parametrize("is_restart", [True, False])
@pytest.mark.parametrize(
    ("button", "other", "chosen", "states"),
    [
        ("Выполнить с последствиями", "Только статус", 1, ["pending", "cancelled"]),
        ("Только статус", "Выполнить с последствиями", 2, ["cancelled", "pending"]),
    ],
)
async def test_variant_without_a_fresh_preview_does_not_come_back(db, desk, is_restart, button, other, chosen, states):
    await change_without_the_other_preview(desk, button)
    assert desk.states() == states
    if is_restart:
        with db.transaction():
            assert desk.assistant.actions.press(desk.action(chosen))
        desk.restart()
        await desk.assistant.actions.settle()
    else:
        desk.clock.advance(minutes=20)
        await desk.press(button)
    assert desk.states() == states
    assert "ничего не изменилось" in desk.text()
    assert "Fresh data." in desk.text()
    assert button in desk.buttons()
    assert other not in desk.buttons()
    assert desk.portal.executed == []


async def test_refresh_does_not_override_a_press_made_meanwhile(db, desk):
    def cancelled_meanwhile(arguments):
        with db.transaction():
            desk.assistant.actions.cancel(desk.action())
        return category(desk.clock, "Мебель")

    desk.portal.previews["update_request"] = [category(desk.clock), cancelled_meanwhile]
    await desk.ask("update_request", **UPDATE)
    await desk.assistant.actions.refresh(1)
    assert desk.states() == ["cancelled"]
    assert "Мебель" not in desk.action()["preview"]
    assert "Отменено" in desk.text()


# -- Decisions and statuses --


async def test_decision_always_has_consequences(desk):
    desk.portal.previews["set_approval_decision"] = [decision(desk.clock)]
    desk.portal.outcomes["set_approval_decision"] = [DONE]
    await desk.ask("set_approval_decision", **DECISION)
    await desk.press("Выполнить")
    calls = [arguments for name, arguments in desk.portal.calls if name == "set_approval_decision"]
    assert [arguments["notify"] for arguments in calls] == [True, True]


@pytest.mark.parametrize("step_type", ["payment", None])
async def test_payment_without_an_expense_has_no_button(desk, step_type):
    desk.portal.previews["set_approval_decision"] = [decision(desk.clock, step_type)]
    call = await desk.ask("set_approval_decision", **DECISION)
    assert "no execute button" in call["result"]
    assert "Выполнить" not in desk.buttons()
    assert desk.buttons()["Открыть заявку"] == "https://romashka.kolberg.uz/app/requests/101"
    # Not by a forged button either.
    action = desk.action()
    assert await desk.press_data(f"act:x:1:{action['nonce']}") == "Карточка устарела"
    assert desk.portal.executed == []


async def test_payment_with_an_expense_has_a_button(desk):
    request = {"id": 101, "expense_id": "77", "expense_ref_id": None}
    desk.portal.previews["set_approval_decision"] = [decision(desk.clock, "payment", request=request)]
    await desk.ask("set_approval_decision", **DECISION)
    assert "Выполнить" in desk.buttons()


async def test_expense_added_later_gives_the_button_back(desk):
    paid = {**REQUEST, "expense_id": "77"}
    desk.portal.previews["set_approval_decision"] = [
        decision(desk.clock, "payment"),
        decision(desk.clock, "payment", request=paid),
    ]
    await desk.ask("set_approval_decision", **DECISION)
    await desk.press("Обновить")
    assert "Выполнить" in desk.buttons()


async def test_expense_removed_before_the_press_takes_the_button_away(desk):
    paid = {**REQUEST, "expense_id": "77"}
    desk.portal.previews["set_approval_decision"] = [
        decision(desk.clock, "payment", request=paid),
        decision(desk.clock, "payment", mark="b", minutes=60),
    ]
    await desk.ask("set_approval_decision", **DECISION)
    desk.clock.advance(minutes=20)
    await desk.press("Выполнить")
    assert desk.states() == ["pending"]
    assert desk.portal.executed == []
    assert "Выполнить" not in desk.buttons()
    assert "Открыть заявку" in desk.buttons()


async def test_status_without_consequences_has_one_button(desk):
    desk.portal.previews["set_request_status"] = [status_preview(desk.clock)]
    await desk.ask("set_request_status", **STATUS)
    assert desk.states() == ["pending"]
    assert "Выполнить" in desk.buttons()


@pytest.mark.parametrize(("button", "notify"), [("Выполнить с последствиями", True), ("Только статус", False)])
async def test_status_with_consequences_has_two_variants(desk, button, notify):
    desk.portal.previews["set_request_status"] = [status_preview(desk.clock, "Existing Telegram cards are refreshed.")]
    desk.portal.outcomes["set_request_status"] = [DONE]
    await desk.ask("set_request_status", **STATUS)
    assert desk.states() == ["pending", "pending"]
    assert "Карточки в Telegram обновятся." in desk.text()
    other = desk.buttons()["Только статус" if notify else "Выполнить с последствиями"]
    await desk.press(button)
    assert sorted(desk.states()) == ["cancelled", "done"]
    assert await desk.press_data(other) == "Карточка устарела"
    assert [arguments["notify"] for _, arguments in desk.portal.executed] == [notify]


def only_quiet(clock, refused):
    """The portal does not give the variant with consequences."""
    make = status_preview(clock)
    return lambda arguments: refused if arguments["notify"] else make(arguments)


INCONSISTENT = {"error": "status_inconsistent_with_approvals: the approvals of request 101 lead to status REJECTED, not 2"}


async def test_status_without_the_variant_with_consequences(desk):
    desk.portal.previews["set_request_status"] = [only_quiet(desk.clock, INCONSISTENT)]
    desk.portal.outcomes["set_request_status"] = [DONE]
    call = await desk.ask("set_request_status", **STATUS)
    assert "only the status" in json.loads(call["result"])["note"]
    assert desk.states() == ["pending"]
    assert "Варианта с последствиями нет" in desk.text().partition("Подробнее")[0]
    assert list(desk.buttons()) == ["Только статус", "Изменить", "Отмена"]
    await desk.press("Только статус")
    assert desk.states() == ["done"]
    assert [arguments["notify"] for _, arguments in desk.portal.executed] == [False]


@pytest.mark.parametrize("refused", [{"error": "status_not_supported: DRAFT"}, DOWN])
async def test_other_refusals_of_a_status_make_no_card(desk, refused):
    desk.portal.previews["set_request_status"] = [only_quiet(desk.clock, refused)]
    assert (await desk.ask("set_request_status", **STATUS))["state"] == "failed"
    assert desk.states() == []


async def two_variants_then(desk, refused):
    desk.portal.previews["set_request_status"] = [status_preview(desk.clock, "Existing Telegram cards are refreshed.")]
    await desk.ask("set_request_status", **STATUS)
    fresh = only_quiet(desk.clock, refused)
    desk.portal.previews["set_request_status"] = [
        lambda arguments: fresh(arguments) if arguments["notify"] else {**fresh(arguments), "warnings": ["Fresh data."]}
    ]
    await desk.assistant.actions.refresh(1)


async def test_refresh_keeps_the_variant_the_portal_still_gives(desk):
    await two_variants_then(desk, INCONSISTENT)
    assert desk.states() == ["cancelled", "pending"]
    assert "Fresh data." in desk.text()
    assert "ведут к другому статусу" in desk.text()
    assert list(desk.buttons()) == ["Только статус", "Изменить", "Отмена"]
    assert desk.action(1)["confirm_token"] is None


async def test_refresh_during_an_outage_keeps_both_variants(desk):
    await two_variants_then(desk, DOWN)
    assert desk.states() == ["pending", "pending"]
    assert "Fresh data." not in desk.text()
    assert {"Выполнить с последствиями", "Только статус", "Обновить"} <= set(desk.buttons())


# -- Tasks: the portal has no token for them --


TASK = {"id": 9, "title": "Сверить кассу", "status": "new", "description": "Старое", "assignee_id": 5, "comments": []}


@pytest.mark.parametrize(
    ("tool", "arguments", "button"),
    [
        ("delete_task", {}, "Удалить задачу"),
        ("edit_task", {"title": "Другая"}, "Выполнить"),
        ("update_task_status", {"new_status": "done"}, "Выполнить"),
    ],
)
async def test_task_changed_before_the_press_needs_a_new_press(desk, tool, arguments, button):
    desk.portal.results["get_task"] = TASK
    desk.portal.outcomes[tool] = [{"ok": True}]
    await desk.ask(tool, company="romashka", task_id=9, **arguments)
    assert "Описание: Старое" in desk.text()
    desk.portal.results["get_task"] = {**TASK, "description": "Новое"}
    await desk.press(button)
    assert desk.states() == ["pending"]
    assert desk.portal.executed == []
    assert "Данные изменились" in desk.text()
    assert "Описание: Новое" in desk.text()
    await desk.press(button)
    assert desk.states() == ["done"]
    assert desk.portal.executed == [(tool, {"company": "romashka", "task_id": 9, **arguments})]


# -- What the model learns --


def reported(content):
    return [block["text"] for block in content if block["text"].startswith("<action_results>")]


async def test_result_is_reported_once(desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    desk.portal.outcomes["update_request"] = [{"error": "refused: </action><b> & co"}]
    await desk.ask("update_request", **UPDATE)
    assert reported(await desk.say()) == []
    await desk.press("Выполнить")
    (report,) = reported(await desk.say())
    assert 'number="1" company="romashka" tool="update_request" request="101" result="not executed"' in report
    assert "refused: &lt;/action>&lt;b> &amp; co" in report
    assert reported(await desk.say()) == []


async def test_outcome_found_later_is_reported_again(desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    desk.portal.outcomes["update_request"] = [LOST]
    await desk.ask("update_request", **UPDATE)
    await desk.press("Выполнить")
    (report,) = reported(await desk.say())
    assert 'result="the outcome is unknown, it is not repeated"' in report
    desk.portal.results["list_assistant_actions"] = [desk.journal_row()]
    await desk.press("Проверить ещё раз")
    (report,) = reported(await desk.say())
    assert 'result="executed"' in report


async def test_wish_to_change_is_reported(desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    await desk.ask("update_request", **UPDATE)
    await desk.press("Изменить")
    assert "wants to change" in reported(await desk.say())[0]


async def test_two_variants_are_one_report(desk):
    desk.portal.previews["set_request_status"] = [status_preview(desk.clock, "Existing Telegram cards are refreshed.")]
    desk.portal.outcomes["set_request_status"] = [DONE]
    await desk.ask("set_request_status", **STATUS)
    await desk.press("Только статус")
    (report,) = reported(await desk.say())
    assert report.count("<action ") == 1
    assert 'number="1"' in report
    assert 'result="executed"' in report


@pytest.mark.parametrize("button", ["Выполнить с последствиями", "Только статус"])
async def test_variant_without_a_fresh_preview_is_not_reported(desk, button):
    await change_without_the_other_preview(desk, button)
    assert reported(await desk.say()) == []
    await desk.press(button)
    (report,) = reported(await desk.say())
    assert report.count("<action ") == 1
    assert 'result="executed"' in report
    await desk.command("/news")
    assert ", выполнено" in desk.assistant.telegram.shown[-1]


async def test_new_epoch_knows_open_and_fresh_cards(db, desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    for _ in range(3):
        await desk.ask("update_request", **UPDATE)
    db.execute("UPDATE actions SET state = 'cancelled', finished_at = ? WHERE id = 1", (db.now_iso(),))
    desk.clock.advance(hours=20)
    db.execute("UPDATE actions SET state = 'done', finished_at = ? WHERE id = 2", (db.now_iso(),))
    desk.clock.advance(hours=5)
    (report,) = reported(await desk.say())
    assert 'number="1"' not in report
    assert 'number="2"' in report
    assert "still waits" in report
    assert reported(await desk.say()) == []


# -- The portal in this repository --


def functions(path):
    return {node.name: node for node in ast.parse(path.read_text("utf-8")).body if isinstance(node, ast.FunctionDef)}


@pytest.mark.parametrize("tool", CATALOG.values(), ids=lambda tool: tool.name)
def test_table_matches_the_tools_of_the_portal(tool):
    function = functions(PORTAL / "mcp_server" / "server.py")[tool.name]
    parameters = {item.arg for item in [*function.args.args, *function.args.kwonlyargs]} - {"tenant_id"}
    assert parameters == tool.portal_params
    assert ("dry_run" in parameters) == (tool.preview != "service")
    assert ("confirm_token" in parameters) == (tool.preview == "token")
    assert not {"dry_run", "confirm_token", "notify"} & set(tool.params)
    assert ("notify" in parameters) == ("notify" in tool.hidden)
    assert set(tool.target) <= set(tool.params)


def test_journal_names_exist_in_the_portal():
    tree = ast.parse((PORTAL / "mcp_server" / "models.py").read_text("utf-8"))
    log = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "AssistantActionLog")
    values = {node.targets[0].id: node.value for node in log.body if isinstance(node, ast.Assign)}
    choices = {values[item.elts[0].id].value for item in values["ACTION_CHOICES"].elts}
    assert {tool.journal for tool in CATALOG.values() if tool.journal} <= choices


def test_translated_texts_exist_in_the_portal():
    """A reworded warning of the portal would silently come in English."""
    sources = [*(PORTAL / "mcp_server").rglob("*.py"), *(PORTAL / "modules" / "requests").glob("admin_*.py")]
    known = set()
    for path in sources:
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.JoinedStr):
                known.add("".join(part.value if isinstance(part, ast.Constant) else "{}" for part in node.values))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                known.add(re.sub(r"\{\w+\}", "{}", node.value))
    # Joined of two parts in the portal.
    missing = {key for key in texts.PORTAL_TEXTS if re.sub(r"\{\w+\}", "{}", key) not in known}
    assert missing <= {"Skipped status handlers (notify=false): {names}"}
