"""A digest from the request to the message: limits, failures, form, delivery."""
import asyncio
import json
from datetime import date

import anthropic
import httpx2
import pytest

from assistant import Assistant
from fakes import FakeModel, FakeTools, Interrupted, answer, button_update, message_update, reading, tool_use, writing
from portal_assistant.agent.pricing import MICROS, Tokens
from portal_assistant.digest.format import problems_of, render_digest
from portal_assistant.telegram.render import CHUNK_LIMIT
from portal_assistant.telegram.topics import DIGESTS

MODEL = "claude-opus-5-6"
GOOD = """\
Всё спокойно, один вопрос ждёт вас.
🔴 **Заявки**: возможный дубль
- **Ромашка, №1001**, 1 000 000 — слить?
🟢 Банк и карты, Зарплата
⚪ Договоры
Копаю дальше: просроченные договоры"""
BAD = "🟢 Банк\n🔴 Заявки: дубль"
DOWN = anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))


@pytest.fixture
def make(db, clock, tmp_path):
    def make(*outcomes, telegram=None, tools=None):
        portal = tools or FakeTools(reading("list_requests"), writing("reject_request"))
        return Assistant(db, clock, tmp_path, model=FakeModel(*outcomes), portal=portal, telegram=telegram)

    return make


def spend(assistant, dollars, kind="digest"):
    """Money of the digest belongs to a run: the last one, which has to be there already."""
    tokens = Tokens(output=round(dollars * MICROS / 20))
    turn_id = assistant.db.one("SELECT max(turn_id) AS id FROM digest_runs")["id"] if kind == "digest" else None
    assert (turn_id is not None) == (kind == "digest")
    assistant.budget.record(kind=kind, model=MODEL, tokens=tokens, turn_id=turn_id, epoch_id=None)


def look(call_id, **usage):
    return answer(tool_use(call_id, "list_requests"), stop_reason="tool_use", **usage)


async def automatic(assistant):
    """The scheduler has started the digest of today."""
    with assistant.db.transaction():
        assistant.queue.add_digest(date(2026, 3, 12), "auto")
    await assistant.work()


def runs(db):
    return [(row["trigger"], row["state"]) for row in db.all("SELECT * FROM digest_runs ORDER BY id")]


def last_text(request):
    return request["messages"][-1]["content"][-1]["text"]


def results_of(request):
    return {item["tool_use_id"]: item for item in request["messages"][-1]["content"]}


# -- The run --


async def test_digest_on_request(db, make):
    assistant = make(look("t1"), answer(GOOD))
    await assistant.topics.ensure_main()
    topic = assistant.topics.id_of(DIGESTS)
    await assistant.talk(message_update(1, "/digest", thread_id=assistant.topics.thread_of(topic)))
    assert assistant.telegram.shown[0] == "Готовлю сводку…"
    assert assistant.telegram.shown[-1].startswith("Всё спокойно")
    assert len(assistant.telegram.of("sendMessage")) == 1
    assert assistant.telegram.of("sendMessageDraft") == []
    assert runs(db) == [("manual", "done")]

    first, second = assistant.model.requests
    assert first["cache_control"] == {"type": "ephemeral"}
    assert '<digest_task day="2026-03-12" weekday="Thursday"' in last_text(first)
    assert "Sunday" not in last_text(first)
    assert second["messages"][: len(first["messages"])] == first["messages"]
    saved = db.one("SELECT * FROM messages WHERE direction = 'out'")
    assert (saved["text"], saved["topic_id"]) == (GOOD, topic)
    note = db.one("SELECT * FROM memory_notes")
    assert (note["source"], note["note_date"], note["trusted"], note["text"]) == ("digest", "2026-03-12", 0, GOOD)


async def test_old_notes_are_compressed_on_sunday(make, clock):
    assistant = make(answer(GOOD))
    clock.advance(days=3)
    await assistant.talk(message_update(1, "/digest"))
    assert 'weekday="Sunday"' in last_text(assistant.model.requests[0])
    assert "compress the notes" in last_text(assistant.model.requests[0])
    assert "read each one whole with read_note" in last_text(assistant.model.requests[0])


async def test_second_request_does_not_start_another(db, make):
    assistant = make(answer(GOOD))
    await assistant.receive(message_update(1, "/digest"), message_update(2, "/digest"), button_update(3, "digest:now"))
    assert "Уже готовлю." in assistant.telegram.shown
    assert assistant.telegram.of("answerCallbackQuery")[-1]["text"] == "Уже готовлю"
    await assistant.work()
    assert len(runs(db)) == 1


async def test_request_from_another_topic_tells_where_the_digest_is(make):
    assistant = make(answer(GOOD))
    await assistant.topics.ensure_main()
    await assistant.receive(message_update(1, "/digest", thread_id=77))
    replies = {call["message_thread_id"]: call["text"] for call in assistant.telegram.of("sendMessage")}
    assert "в тему «Сводки»" in replies[77]
    assert replies[assistant.topics.thread_of(assistant.topics.id_of(DIGESTS))] == "Готовлю сводку…"


async def test_actions_are_refused_and_the_memory_works(db, make):
    calls = answer(
        tool_use("t1", "reject_request", company="romashka", request_id=1),
        tool_use("t2", "save_note", text="Проверил заявки"),
        tool_use("t3", "edit_memory_doc", name="open_items", old_text="", new_text="- дубль"),
        stop_reason="tool_use",
    )
    assistant = make(calls, answer(GOOD))
    await assistant.talk(message_update(1, "/digest"))
    offered = {tool["name"] for tool in assistant.model.requests[0]["tools"]}
    assert "reject_request" not in offered
    assert {"list_requests", "save_note"} <= offered
    results = results_of(assistant.model.requests[1])
    assert [results[key]["is_error"] for key in ("t1", "t2", "t3")] == [True, False, False]
    assert assistant.portal.calls == []
    assert db.one("SELECT count(*) AS n FROM actions")["n"] == 0
    assert assistant.memory.document("open_items") == "- дубль"
    # The notes of the run are under the digest.
    blocks = assistant.telegram.of("editMessageText")[-1]["rich_message"]["blocks"]
    assert blocks[-1]["type"] == "details"
    assert "Проверил заявки" in json.dumps(blocks[-1], ensure_ascii=False)


async def test_question_during_a_digest_is_answered_after_it(make):
    release, started = asyncio.Event(), asyncio.Event()

    async def slow():
        started.set()
        await release.wait()
        return answer(GOOD)

    assistant = make(slow, answer("Дубль — это №1001 и №1004."))
    await assistant.receive(message_update(1, "/digest"))
    work = asyncio.create_task(assistant.work())
    await asyncio.wait_for(started.wait(), 5)
    await assistant.receive(message_update(2, "Что за дубль?"))
    assert assistant.turns() == ["running", "queued"]
    release.set()
    await asyncio.wait_for(work, 5)
    assert assistant.turns() == ["done", "done"]
    assert assistant.telegram.shown[-1] == "Дубль — это №1001 и №1004."
    # The dialog knows the digest.
    assert "возможный дубль" in assistant.model.requests[1]["messages"][0]["content"][0]["text"]


async def test_restart_goes_on_from_the_last_step(db, make):
    class Crash(BaseException):
        pass

    async def crash():
        raise Crash

    first = make(look("t1"), crash)
    await first.receive(message_update(1, "/digest"))
    with pytest.raises(Crash):
        await first.loop.run(1)
    second = make(answer(GOOD), telegram=first.telegram)
    await second.work()
    assert second.portal.calls == []
    assert runs(db) == [("manual", "done")]
    assert len(second.telegram.of("sendMessage")) == 1


async def test_stop(db, make):
    assistant = make()
    await assistant.receive(message_update(1, "/digest"))
    await assistant.receive(button_update(2, assistant.buttons()["Стоп"]))
    await assistant.work()
    assert runs(db) == [("manual", "stopped")]
    assert assistant.telegram.shown[-1] == "Остановлено."
    assert not assistant.digests.is_busy()


async def test_stop_of_a_running_automatic_digest(db, make):
    """It has no message of its own yet: the owner gets a new one."""
    started = asyncio.Event()

    async def endless():
        started.set()
        await asyncio.Event().wait()

    assistant = make(endless)
    with assistant.db.transaction():
        assistant.queue.add_digest(date(2026, 3, 12), "auto")
    work = asyncio.create_task(assistant.work())
    await asyncio.wait_for(started.wait(), 5)
    await assistant.receive(message_update(1, "/stop"))
    await asyncio.wait_for(work, 5)
    assert runs(db) == [("auto", "stopped")]
    assert [call["text"] for call in assistant.telegram.of("sendMessage")] == ["Остановлено."]
    assert not assistant.digests.is_busy()


async def test_waiting_digest_is_not_a_question_without_an_answer(make):
    assistant = make()
    await assistant.receive(message_update(1, "/digest"), message_update(2, "/news"))
    assert assistant.turns() == ["queued"]
    assert any("Что нового" in (text or "") for text in assistant.telegram.shown)
    assert not any("Вопросов без ответа" in (text or "") for text in assistant.telegram.shown)


# -- Limits --


async def test_short_of_money_the_digest_is_finished(db, make):
    """0.6 dollars are left, the first answer takes 0.2 of them."""
    late = answer(
        tool_use("t2", "list_requests"), tool_use("t3", "save_note", text="Успел заявки"), stop_reason="tool_use"
    )
    assistant = make(look("t1", output_tokens=10_000), late, answer(GOOD))
    await assistant.receive(message_update(1, "/digest"))
    spend(assistant, 2.4)
    await assistant.work()
    first, second, third = assistant.model.requests
    assert "The checks are over" in last_text(second)
    assert second["tools"] == first["tools"]
    assert third["messages"][: len(second["messages"])] == second["messages"]
    results = results_of(third)
    assert "The checks are over" in results["t2"]["content"]
    assert (results["t2"]["is_error"], results["t3"]["is_error"]) == (True, False)
    assert len(assistant.portal.calls) == 1
    assert runs(db) == [("manual", "done")]
    assert not any("3 $" in (text or "") for text in assistant.telegram.shown)


async def test_calls_after_the_warning_are_limited(db, make, monkeypatch):
    monkeypatch.setattr("portal_assistant.agent.loop.MAX_DIGEST_STEPS", 1)
    assistant = make(*[look(f"t{number}") for number in range(10)])
    await assistant.talk(message_update(1, "/digest"))
    requests = assistant.model.requests
    assert len(requests) == 1 + 3
    assert ["tool_choice" in request for request in requests] == [False, False, False, True]
    assert requests[-1]["tool_choice"] == {"type": "none"}
    assert runs(db) == [("manual", "failed")]
    assert assistant.turns() == ["failed"]
    assert "Сводка сейчас" in assistant.buttons()


async def test_step_limit_ends_with_a_digest(db, make, monkeypatch):
    monkeypatch.setattr("portal_assistant.agent.loop.MAX_DIGEST_STEPS", 2)
    assistant = make(look("t1"), look("t2"), answer(GOOD))
    await assistant.talk(message_update(1, "/digest"))
    assert "The checks are over" in last_text(assistant.model.requests[2])
    assert runs(db) == [("manual", "done")]


def broken_answer(clock):
    """A stream that breaks off after a minute: about 0.12 dollars are billed for it."""

    async def silence():
        clock.advance(seconds=60)
        raise httpx2.ReadTimeout("silence")

    return Interrupted(answer(stop_reason=None, output_tokens=1), silence)


async def test_broken_answer_that_used_up_the_limit_leads_to_the_end(db, make, clock):
    assistant = make(look("t1"), broken_answer(clock), answer(GOOD))
    await assistant.receive(message_update(1, "/digest"))
    spend(assistant, 2.4)
    await assistant.work()
    assert len(assistant.model.requests) == 3
    assert "The checks are over" in last_text(assistant.model.requests[2])
    assert runs(db) == [("manual", "done")]


async def test_broken_first_answer_over_the_limit_is_not_a_pause(db, make, clock):
    assistant = make(broken_answer(clock))
    await assistant.receive(message_update(1, "/digest"))
    spend(assistant, 2.45)
    await assistant.work()
    assert assistant.turns() == ["failed"]
    assert runs(db) == [("manual", "failed")]
    assert assistant.telegram.shown[-1] == "Сегодня сводка больше не помещается в лимит."
    assert assistant.buttons() == {}


async def test_reserve_is_there_after_an_expensive_day(db, make):
    assistant = make(answer(GOOD))
    spend(assistant, 12, kind="dialog")
    await assistant.talk(message_update(1, "/digest"))
    assert runs(db) == [("manual", "done")]
    # Nor does the digest remind of the spending of the dialog.
    assert not any("До остановки" in (text or "") for text in assistant.telegram.shown)


async def test_digest_over_the_daily_ceiling_is_refused_honestly(db, make):
    """The first digest of the day takes 2.6 dollars, all runs of the day count."""
    assistant = make(look("t1", output_tokens=130_000), answer(GOOD))
    await assistant.talk(message_update(1, "/digest"))
    await assistant.talk(message_update(2, "/digest"))
    assert len(assistant.model.requests) == 2
    assert assistant.telegram.shown[-1] == "Сегодня сводка больше не помещается в лимит."
    assert runs(db) == [("manual", "done"), ("manual", "failed")]


async def test_digest_after_midnight_takes_nothing_from_the_next_one(db, make, clock):
    assistant = make(look("t1", output_tokens=130_000), answer(GOOD), answer(GOOD))
    with db.transaction():
        assistant.queue.add_digest(date(2026, 3, 12), "auto")
    clock.advance(hours=10)
    assert assistant.budget.today() == "2026-03-13"
    await assistant.work()
    assert assistant.budget.spending().digest > 2.5 * MICROS
    clock.advance(hours=19)
    assert assistant.budget.today() == "2026-03-13"
    with db.transaction():
        assistant.queue.add_digest(date(2026, 3, 13), "auto")
    await assistant.work()
    assert runs(db) == [("auto", "done"), ("auto", "done")]


async def test_midnight_gives_a_run_no_new_money(db, make, clock):
    assistant = make()
    await assistant.receive(message_update(1, "/digest"))
    spend(assistant, 2.6)
    clock.advance(hours=10)
    await assistant.work()
    assert assistant.model.requests == []
    assert runs(db) == [("manual", "failed")]


# -- The model is out of order --


async def test_outage_is_waited_out_by_itself(db, make, clock):
    assistant = make(*[DOWN] * 50)
    await automatic(assistant)
    assert assistant.turns() == ["paused"]
    assert "Сводку продолжу сам" in assistant.telegram.shown[-1]
    assistant.scheduler.tick()
    assert assistant.turns() == ["paused"]
    clock.advance(minutes=10)
    assistant.model.outcomes = [answer(GOOD)]
    assistant.scheduler.tick()
    await assistant.work()
    assert runs(db) == [("auto", "done")]
    # The digest itself comes as a new message, the old one has no buttons any more.
    assert "Модель снова отвечает, сводка ниже." in assistant.telegram.shown
    assert [call["text"] for call in assistant.telegram.of("sendMessage")][-1] == "Сводка за 12 марта"
    assert assistant.telegram.shown[-1].startswith("Всё спокойно")


async def test_outage_of_three_hours_ends_the_digest(db, make, clock):
    assistant = make(*[DOWN] * 50)
    await assistant.talk(message_update(1, "/digest"))
    clock.advance(hours=3)
    assistant.scheduler.tick()
    await assistant.outbox.flush()
    assert runs(db) == [("manual", "failed")]
    assert assistant.turns() == ["failed"]
    assert "не отвечала три часа" in assistant.telegram.shown[-1]
    assert list(assistant.buttons()) == ["Сводка сейчас"]
    assert len(assistant.telegram.of("sendMessage")) == 1


async def test_paused_digest_goes_on_by_the_button(db, make):
    assistant = make(*[DOWN] * 50)
    await assistant.talk(message_update(1, "/digest"))
    assistant.model.outcomes = [answer(GOOD)]
    await assistant.talk(button_update(2, assistant.buttons()["Продолжить"]))
    assert runs(db) == [("manual", "done")]


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [(answer("часть", stop_reason="refusal"), "отказалась"), (answer(), "не дала ответа")],
)
async def test_failure_is_told_with_a_button(db, make, outcome, expected):
    assistant = make(outcome, answer(GOOD))
    await automatic(assistant)
    assert expected in assistant.telegram.shown[-1]
    assert runs(db) == [("auto", "failed")]
    await assistant.talk(button_update(2, assistant.buttons()["Сводка сейчас"]))
    assert runs(db) == [("auto", "failed"), ("manual", "done")]


async def test_internal_error_closes_the_run(db, make, monkeypatch):
    assistant = make()

    async def broken(turn):
        raise RuntimeError

    monkeypatch.setattr(assistant.epochs, "for_turn", broken)
    await assistant.talk(message_update(1, "/digest"))
    assert "внутренняя ошибка" in assistant.telegram.shown[-1]
    assert runs(db) == [("manual", "failed")]


# -- Delivery of an automatic digest --


async def test_automatic_digest_is_silent_until_it_is_ready(make):
    assistant = make()

    async def ready():
        await assistant.outbox.flush()
        assert assistant.telegram.calls == []
        return answer(GOOD)

    assistant.model.outcomes = [ready]
    await automatic(assistant)
    assert [call["text"] for call in assistant.telegram.of("sendMessage")] == ["Сводка за 12 марта"]
    assert len(assistant.telegram.of("editMessageText")) == 1


async def test_break_at_the_first_sending_gives_no_second_digest(make, clock):
    assistant = make(answer(GOOD))
    assistant.telegram.answer("sendMessage", httpx2.ReadTimeout("silence"))
    await automatic(assistant)
    clock.advance(minutes=1)
    await assistant.outbox.flush()
    shown = assistant.telegram.shown
    assert shown[:2] == ["Сводка за 12 марта"] * 2
    assert len([text for text in shown if text.startswith("Всё спокойно")]) == 1


async def test_digest_and_its_message_are_one_transaction(db, make, monkeypatch):
    first = make(answer(GOOD))

    def broken(*args, **kwargs):
        raise OSError("disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(first.queue, "_reply", broken)
        with pytest.raises(OSError):
            await automatic(first)
    assert runs(db) == [("auto", "active")]
    assert db.one("SELECT count(*) AS n FROM memory_notes")["n"] == 0
    second = make(telegram=first.telegram)
    await second.work()
    assert second.model.requests == []
    assert runs(db) == [("auto", "done")]
    assert db.one("SELECT count(*) AS n FROM memory_notes")["n"] == 1


async def test_later_digest_of_the_day_replaces_the_first_in_the_context(make):
    assistant = make(answer(GOOD), answer(GOOD.replace("Всё спокойно", "Дубль закрыт")))
    await assistant.talk(message_update(1, "/digest"))
    await assistant.talk(message_update(2, "/digest"))
    assert [row["text"][:12] for row in assistant.memory.digests()] == ["Дубль закрыт"]


# -- Form --


async def test_wrong_form_is_corrected_once(db, make):
    assistant = make(answer(BAD), answer(GOOD))
    await assistant.talk(message_update(1, "/digest"))
    request = last_text(assistant.model.requests[1])
    assert "the first line" in request
    assert "the order of sections" in request
    assert assistant.telegram.shown[-1].startswith("Всё спокойно")
    assert db.one("SELECT text FROM memory_notes")["text"] == GOOD


async def test_there_is_no_second_correction(make):
    assistant = make(answer(BAD), answer(BAD + "\nещё"))
    await assistant.talk(message_update(1, "/digest"))
    assert len(assistant.model.requests) == 2
    assert assistant.telegram.shown[-1].endswith("ещё")


@pytest.mark.parametrize("failures", [[DOWN] * 50, [answer("x", stop_reason="refusal")], [look("a"), look("b"), look("c")]])
async def test_failed_correction_sends_the_first_text(db, make, failures):
    assistant = make(answer(BAD), *failures)
    await assistant.talk(message_update(1, "/digest"))
    assert "Заявки: дубль" in assistant.telegram.shown[-1]
    assert runs(db) == [("manual", "done")]
    assert assistant.portal.calls == []


@pytest.mark.parametrize(
    "text",
    [
        GOOD,
        # Other bullets, bold everywhere, an empty line between the parts.
        "**Спокойно.**\n\n**🔴 Заявки**: дубль\n   • №1001 — слить?\n* №1002 — удалить?\n\n🟡 Кассы: 2-й день\n1. Север\n"
        "- 🟢 Банк\n⚪️ Договоры\n\n**Копаю дальше:** склад",
        "Спокойно.\n🟢 Банк\n⚪ Договоры\n- Копаю дальше: склад",
        # Exactly three items and exactly 25 lines.
        "Спокойно.\n🔴 Заявки\n- 1\n- 2\n- 3",
        "Спокойно.\n" + "🟢 Банк\n" * 24,
    ],
)
def test_good_digests_pass(text):
    assert problems_of(text) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "empty"),
        ("Спокойно, всё проверено.", "no sections"),
        ("🟢 Банк", "first line"),
        ("Спокойно.\n🟡 Кассы\n🔴 Заявки", "order"),
        ("Спокойно.\n🟢 Банк\n- выписка есть", "no items"),
        ("Спокойно.\n🔴 Заявки\n- 1\n- 2\n- 3\n- 4", "at most 3"),
        ("Спокойно.\n🔴 Заявки\nКассы: всё сошлось", "traffic light"),
        ("Спокойно.\n" + "🟢 Банк\n" * 25, "26 lines"),
    ],
)
def test_problems_are_named(text, expected):
    assert any(expected in problem for problem in problems_of(text))


def test_details_are_cut_to_one_message():
    (message,) = render_digest(GOOD, ["слово " * 3000])
    assert len(message.plain) <= CHUNK_LIMIT
    assert message.plain.endswith("об остальном спросите.")
    (short,) = render_digest(GOOD, ["Проверил кассу"])
    assert short.plain.endswith("Проверил кассу")
    (alone,) = render_digest(GOOD, [])
    assert "Подробнее" not in alone.plain
