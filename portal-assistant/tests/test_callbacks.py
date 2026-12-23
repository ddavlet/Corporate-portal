"""Buttons of the cards: who presses, which version, and what follows."""
import asyncio

import pytest

from fakes import button_update
from portal_actions import DOWN, STATUS, UPDATE, category, preview, status_preview
from portal_assistant.actions.callbacks import FOREIGN, STALE, CardButtons
from portal_assistant.actions.cards import CALLBACK, button_data, new_nonce

DONE = {"ok": True, "mode": "execute", "action_id": 900, "effects_state": "none"}
LINK = {"company": "romashka", "request_id": 101, "expense_type": "bank", "expense_id": 55}


@pytest.fixture
async def card(desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    desk.portal.outcomes["update_request"] = [DONE]
    await desk.ask("update_request", **UPDATE)
    return desk


@pytest.mark.parametrize("stranger", [{"sender": 2000}, {"chat": 2000}])
async def test_stranger_is_refused(card, stranger):
    """The poller drops such updates; the handler does not rely on it."""
    query = button_update(1, card.buttons()["Выполнить"], **stranger)["callback_query"]
    argument = query["data"].partition(":")[2]
    assert CardButtons(card.assistant.actions, card.assistant.pages, 1000).handle(query, argument) == (FOREIGN, None)
    assert card.states() == ["pending"]


async def test_old_and_broken_buttons(card):
    old = card.buttons()["Выполнить"]
    await card.assistant.actions.refresh(1)
    broken = ("act", "act:x", "act:x:1", "act:x:1:", "act:x:one:n", f"act:x:{'9' * 30}:n", f"act:z:{card.action()['id']}:n")
    for data in (old, *broken):
        assert await card.press_data(data) == STALE
    assert card.states() == ["pending"]
    assert card.portal.executed == []


def test_data_fits_into_64_bytes():
    data = button_data("x", {"id": 2**63 - 1, "nonce": new_nonce()})
    assert data.startswith(f"{CALLBACK}:")
    assert len(data.encode()) <= 64


async def test_every_press_is_answered(card):
    await card.press("Отмена")
    await card.press_data("act:x:1:old")
    assert len(card.assistant.telegram.of("answerCallbackQuery")) == 2


async def test_cancel_and_change_close_the_card(db, card):
    assert await card.press("Отмена") == "Отменено"
    assert "ничего не изменилось" in card.text()
    await card.ask("update_request", **UPDATE)
    assert await card.press("Изменить") == "Напишите, что поправить"
    assert "Напишите, что поправить" in card.text()
    assert card.states() == ["cancelled", "cancelled"]
    assert card.buttons() == {}
    assert db.one("SELECT count(*) AS n FROM cards WHERE closed_at IS NULL")["n"] == 0
    assert card.portal.executed == []


async def test_refresh_after_an_outage(card):
    card.clock.advance(minutes=20)
    card.portal.previews["update_request"] = [DOWN]
    await card.press("Выполнить")
    # Nothing was sent, so the card waits again.
    assert card.states() == ["pending"]
    assert "Портал не ответил" in card.text()
    await card.press("Обновить")
    assert "Обновить не получилось" in card.text()
    card.portal.previews["update_request"] = [category(card.clock, "Мебель", mark="b")]
    await card.press("Обновить")
    assert "Мебель" in card.text()
    assert "Обновить" not in card.buttons()
    await card.press("Выполнить")
    assert card.states() == ["done"]
    assert len(card.portal.executed) == 1


async def test_undo_makes_a_new_card(card):
    await card.press("Выполнить")
    undone = {"undo_of": {"action_id": 900, "action": "update_request", "created_at": "2026-03-12T10:00:00+00:00"}}
    card.portal.previews["undo_assistant_action"] = [preview(card.clock, **undone, diff=[])]
    card.portal.outcomes["undo_assistant_action"] = [{**DONE, "action_id": 901}]
    data = card.buttons()["Отменить действие"]
    await card.press("Отменить действие")
    assert card.states() == ["done", "pending"]
    assert "Отменяется действие №900: Изменить заявку" in card.text(2)
    assert await card.press_data(data) == "Карточка отмены уже есть ниже"
    assert len(card.portal.executed) == 1

    await card.press_data(card.buttons(2)["Выполнить"])
    assert card.states() == ["done", "done"]
    name, arguments = card.portal.executed[-1]
    assert (name, arguments["action_id"]) == ("undo_assistant_action", 900)
    assert "Позже это действие отменено" in card.text(1)
    assert "Отменить действие" not in card.buttons(1)
    assert "Отменить действие" not in card.buttons(2)


async def test_two_presses_of_undo_make_one_card(card):
    """Both pass the check of the button while the portal is still making the preview."""
    await card.press("Выполнить")
    card.portal.previews["undo_assistant_action"] = [preview(card.clock, diff=[])]
    call_tool = card.portal.call_tool

    async def slow(name, arguments):
        await asyncio.sleep(0)
        return await call_tool(name, arguments)

    card.portal.call_tool = slow
    await asyncio.gather(card.assistant.actions.prepare_undo(1), card.assistant.actions.prepare_undo(1))
    assert card.states() == ["done", "pending"]


async def test_cancelled_undo_can_be_asked_again(card):
    await card.press("Выполнить")
    card.portal.previews["undo_assistant_action"] = [preview(card.clock, diff=[])]
    await card.press("Отменить действие")
    await card.press("Отмена")
    await card.press_data(card.buttons(1)["Отменить действие"])
    assert card.states() == ["done", "cancelled", "pending"]


async def test_refused_undo_is_explained(card):
    await card.press("Выполнить")
    card.portal.previews["undo_assistant_action"] = [{"error": "undo_state_changed: status"}]
    await card.press("Отменить действие")
    assert card.states() == ["done"]
    assert "заявку с тех пор изменили" in card.text()


async def test_link_is_undone_by_unlinking(desk):
    desk.portal.previews["link_expense_to_request"] = [{"request": {"id": 101}, "expense": {"type": "bank", "id": 55}}]
    desk.portal.outcomes["link_expense_to_request"] = [{"ok": True, "request_id": 101}]
    desk.portal.previews["unlink_expense"] = [preview(desk.clock, diff={})]
    await desk.ask("link_expense_to_request", **LINK)
    await desk.press("Выполнить")
    await desk.press("Отменить действие")
    assert desk.action(2)["tool"] == "unlink_expense"
    assert desk.portal.calls[-1][1]["request_id"] == 101


@pytest.mark.parametrize(("button", "has_undo"), [("Выполнить с последствиями", False), ("Только статус", True)])
async def test_undo_only_without_consequences(desk, button, has_undo):
    desk.portal.previews["set_request_status"] = [status_preview(desk.clock, "Existing Telegram cards are refreshed.")]
    desk.portal.outcomes["set_request_status"] = [DONE]
    await desk.ask("set_request_status", **STATUS)
    await desk.press(button)
    assert ("Отменить действие" in desk.buttons()) == has_undo


async def test_action_without_undo(desk):
    desk.portal.results["get_request"] = {"id": 101}
    desk.portal.outcomes["add_request_comment"] = [{"id": 1, "request_id": 101}]
    await desk.ask("add_request_comment", company="romashka", request_id=101, body="текст")
    await desk.press("Выполнить")
    assert desk.states() == ["done"]
    assert desk.buttons() == {}
    # The tool has no preview in the portal: it gets the arguments of the card and nothing else.
    assert desk.portal.executed == [("add_request_comment", {"company": "romashka", "request_id": 101, "body": "текст"})]


async def test_changed_data_returns_both_variants(desk):
    first = status_preview(desk.clock, "Existing Telegram cards are refreshed.")
    desk.portal.previews["set_request_status"] = [first]
    desk.portal.outcomes["set_request_status"] = [DONE]
    await desk.ask("set_request_status", **STATUS)
    desk.clock.advance(minutes=20)
    desk.portal.previews["set_request_status"] = [
        lambda arguments: {**status_preview(desk.clock, "Unheard of effect.")(arguments), "warnings": ["New warning."]}
    ]
    await desk.press("Только статус")
    assert desk.states() == ["pending", "pending"]
    assert "New warning." in desk.text()
    await desk.press("Только статус")
    assert desk.states() == ["cancelled", "done"]
    assert [arguments["notify"] for _, arguments in desk.portal.executed] == [False]
