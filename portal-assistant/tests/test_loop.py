import asyncio
import json

import anthropic
import httpx2
import pytest

from assistant import MEMORY_TOOLS, Assistant
from fakes import FakeModel, FakeTools, answer, button_update, message_update, reading, tool_use, writing
from portal_assistant.agent.pricing import Tokens
from portal_assistant.portal.mcp_client import ToolResult

REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def api_error(status, kind, headers=None):
    response = httpx2.Response(status, request=REQUEST, headers=headers)
    body = {"type": "error", "error": {"type": kind, "message": kind}}
    return anthropic.APIStatusError(kind, response=response, body=body)


@pytest.fixture
def make(db, clock, tmp_path):
    def make(*outcomes, tools=None, telegram=None):
        portal = tools or FakeTools(reading("list_requests"), reading("get_request"), writing("drop_company"))
        return Assistant(db, clock, tmp_path, model=FakeModel(*outcomes), portal=portal, telegram=telegram)

    return make


def results_of(request):
    return {item["tool_use_id"]: item for item in request["messages"][-1]["content"]}


async def test_answer_after_tools(make):
    assistant = make(
        answer("Смотрю.", tool_use("t1", "list_requests", company="romashka"), tool_use("t2", "get_request"), stop_reason="tool_use"),
        answer("Три заявки."),
    )
    assistant.portal.results = {"list_requests": ToolResult("3 rows"), "get_request": ToolResult("no access", True)}
    await assistant.talk(message_update(1, "Сколько заявок?"))
    assert assistant.telegram.shown == ["Смотрю…", "Три заявки."]

    first, second = assistant.model.requests
    assert first["thinking"] == {"type": "adaptive"}
    assert first["output_config"] == {"effort": "medium"}
    assert "tool_choice" not in first
    assert [tool["name"] for tool in first["tools"]] == sorted(["get_request", "list_requests", *MEMORY_TOOLS])
    # The history only grows, and all results come back in one message.
    assert second["messages"][: len(first["messages"])] == first["messages"]
    assert second["messages"][-1]["role"] == "user"
    results = results_of(second)
    assert results["t1"]["content"] == "3 rows"
    assert (results["t1"]["is_error"], results["t2"]["is_error"]) == (False, True)


async def test_thinking_blocks_return_unchanged(make):
    thinking = {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"}
    assistant = make(
        answer(thinking, tool_use("t1", "list_requests"), stop_reason="tool_use"), answer("Готово.")
    )
    await assistant.talk(message_update(1, "вопрос"))
    assert assistant.model.requests[1]["messages"][1]["content"][0] == thinking


@pytest.mark.parametrize("name", ["drop_company", "notify_me", "invented"])
async def test_writing_tool_is_refused_by_code(db, make, name):
    assistant = make(answer(tool_use("t1", name), stop_reason="tool_use"), answer("Не могу."))
    await assistant.talk(message_update(1, "Отклони заявку"))
    assert assistant.portal.calls == []
    result = results_of(assistant.model.requests[1])["t1"]
    assert result["is_error"]
    assert "not available" in result["content"]
    assert db.one("SELECT state FROM tool_calls")["state"] == "rejected"


async def test_restart_after_every_step(db, make):
    """The service dies before each network call in turn; the next one continues from the saved step."""

    class Crash(BaseException):
        pass

    async def crash():
        raise Crash

    first = make(crash)
    await first.receive(message_update(1, "вопрос"))
    with pytest.raises(Crash):
        await first.loop.run(1)

    tools = FakeTools(reading("list_requests"), results={"list_requests": crash})
    second = make(answer(tool_use("t1", "list_requests"), stop_reason="tool_use"), tools=tools)
    with pytest.raises(Crash):
        await second.loop.run(1)
    assert db.one("SELECT state FROM tool_calls")["state"] == "running"

    third = make(crash, tools=FakeTools(reading("list_requests"), results={"list_requests": ToolResult("3 rows")}))
    with pytest.raises(Crash):
        await third.loop.run(1)
    # The reading call was repeated, the answer of the model was not asked again.
    assert len(third.portal.calls) == 1
    assert results_of(third.model.requests[0])["t1"]["content"] == "3 rows"

    fourth = make(answer("Готово."))
    outcome = await fourth.loop.run(1)
    assert outcome.text == "Готово."
    assert fourth.portal.calls == []

    # A crash between the answer and its delivery: nothing is asked again.
    fifth = make()
    await fifth.work()
    assert fifth.telegram.shown[-1] == "Готово."
    assert [row["kind"] for row in db.all("SELECT kind FROM steps ORDER BY id")] == [
        "user",
        "assistant",
        "tool_results",
        "assistant",
    ]


async def test_interrupted_writing_call_is_not_repeated(db, make):
    first = make(answer(tool_use("t1", "list_requests"), stop_reason="tool_use"), answer("Проверьте сами."))
    await first.receive(message_update(1, "вопрос"))
    turn = db.one("SELECT * FROM turns")
    epoch = await first.epochs.for_turn(turn)
    first.loop._begin(turn, epoch)
    first.loop._save_answer(turn, epoch, first.model.outcomes.pop(0))
    db.execute("UPDATE tool_calls SET state = 'running', read_only = 0")
    await first.work()
    assert first.portal.calls == []
    assert "unknown" in results_of(first.model.requests[0])["t1"]["content"]


@pytest.mark.parametrize(
    "error",
    [
        api_error(429, "rate_limit_error"),
        api_error(529, "overloaded_error"),
        api_error(500, "api_error"),
        api_error(200, "overloaded_error"),
        anthropic.APIConnectionError(request=REQUEST),
        httpx2.RemoteProtocolError("connection closed"),
    ],
)
async def test_temporary_failures_are_repeated(make, error):
    assistant = make(error, error, answer("Готово."))
    await assistant.talk(message_update(1, "вопрос"))
    assert assistant.telegram.shown[-1] == "Готово."
    requests = assistant.model.requests
    assert requests[0] == requests[1] == requests[2]


async def test_retry_after_is_respected(make, clock):
    started = clock()
    assistant = make(api_error(429, "rate_limit_error", {"retry-after": "45"}), answer("Готово."))
    await assistant.talk(message_update(1, "вопрос"))
    assert (clock() - started).total_seconds() == 45


async def test_long_outage_pauses_and_continues(make):
    assistant = make(*[api_error(529, "overloaded_error")] * 50)
    await assistant.talk(message_update(1, "вопрос"))
    assert assistant.turns() == ["paused"]
    assert "не отвечает уже 10 минут" in assistant.telegram.shown[-1]

    assistant.model.outcomes = [answer("Готово.")]
    await assistant.talk(button_update(2, assistant.buttons()["Продолжить"]))
    assert assistant.turns() == ["done"]
    assert assistant.telegram.shown[-1] == "Готово."
    # The whole story is one message.
    assert len(assistant.telegram.of("sendMessage")) == 1


@pytest.mark.parametrize("resumes", [0, 1])
async def test_stop_of_a_paused_question(make, resumes):
    assistant = make(*[api_error(529, "overloaded_error")] * 100)
    await assistant.talk(message_update(1, "вопрос"))
    for number in range(resumes):
        await assistant.talk(button_update(2 + number, assistant.buttons()["Продолжить"]))
    assert assistant.turns() == ["paused"]
    await assistant.talk(button_update(10, assistant.buttons()["Стоп"]))
    assert assistant.turns() == ["stopped"]
    # The message about the pause itself changes and has no buttons any more.
    assert assistant.telegram.of("sendMessage", "editMessageText")[-1]["text"] == "Остановлено."
    assert len(assistant.telegram.of("sendMessage")) == 1
    assert assistant.buttons() == {}


async def test_stop_of_a_resumed_question_that_still_waits(make):
    assistant = make(*[api_error(529, "overloaded_error")] * 50)
    await assistant.talk(message_update(1, "вопрос"))
    buttons = assistant.buttons()
    # Both buttons are pressed before the turn gets its place in the queue.
    await assistant.receive(button_update(2, buttons["Продолжить"]), button_update(3, buttons["Стоп"]))
    await assistant.work()
    assert assistant.turns() == ["stopped"]
    assert assistant.telegram.shown[-1] == "Остановлено."
    assert len(assistant.telegram.of("sendMessage")) == 1
    assert assistant.buttons() == {}


async def test_continue_after_other_turns(make):
    assistant = make(*[api_error(529, "overloaded_error")] * 50)
    await assistant.talk(message_update(1, "первый вопрос"))
    go_on = assistant.buttons()["Продолжить"]
    assistant.model.outcomes = [answer("Второй ответ."), answer("Первый ответ.")]
    await assistant.talk(message_update(2, "второй вопрос"))
    await assistant.talk(button_update(3, go_on))
    assert assistant.turns() == ["done", "done"]
    last = assistant.model.requests[-1]["messages"][-1]
    assert last["role"] == "user"
    assert "первый вопрос" in last["content"][0]["text"]


async def test_rejected_request_starts_a_new_epoch(db, make):
    assistant = make(api_error(400, "invalid_request_error"), answer("Готово."))
    await assistant.talk(message_update(1, "вопрос"))
    assert assistant.turns() == ["failed"]
    await assistant.talk(message_update(2, "ещё раз"))
    assert assistant.telegram.shown[-1] == "Готово."
    assert db.one("SELECT count(*) AS n FROM epochs")["n"] == 2


async def test_refusal_is_not_sent_back(make):
    """Neither the question nor what the tools returned before the refusal."""
    assistant = make(
        answer("Первый ответ."),
        answer(tool_use("t1", "list_requests"), stop_reason="tool_use"),
        answer("часть", stop_reason="refusal"),
        answer("Готово."),
    )
    assistant.portal.results = {"list_requests": ToolResult("refused rows")}
    await assistant.talk(message_update(1, "обычный вопрос"), message_update(2, "отклонённый вопрос"))
    assert "отказалась" in assistant.telegram.shown[-1]
    await assistant.talk(message_update(3, "другой"))
    assert assistant.telegram.shown[-1] == "Готово."
    history = json.dumps(assistant.model.requests[-1]["messages"], ensure_ascii=False)
    assert "отклонённый вопрос" not in history
    assert "refused rows" not in history
    # The rest of the conversation is remembered.
    assert "обычный вопрос" in history


@pytest.mark.parametrize(
    ("failure", "state"),
    [(answer("часть", stop_reason="refusal"), "done"), (api_error(400, "invalid_request_error"), "failed")],
)
async def test_refused_question_does_not_spoil_the_next_paused_one(make, failure, state):
    assistant = make(failure, answer("Второй ответ."))
    # Ten dollars: the whole share of the dialog.
    assistant.budget.record(
        kind="dialog", model="claude-opus-5-6", tokens=Tokens(output=500_000), turn_id=None, epoch_id=None
    )
    await assistant.talk(message_update(1, "первый вопрос"), message_update(2, "второй вопрос"))
    assert assistant.turns() == ["paused", "paused"]
    await assistant.talk(button_update(3, f"raise:{assistant.budget.today()}:0"))
    assert assistant.turns() == [state, "done"]
    assert assistant.telegram.shown[-1] == "Второй ответ."
    last = assistant.model.requests[-1]["messages"][-1]
    assert "второй вопрос" in last["content"][0]["text"]
    if state == "done":
        assert "первый вопрос" not in json.dumps(assistant.model.requests[-1]["messages"], ensure_ascii=False)


async def test_schema_failure_is_not_sent_back(make):
    assistant = make(answer("негодный ответ", stop_reason="schema_enforcement_failed"), answer("Готово."))
    await assistant.talk(message_update(1, "вопрос"))
    assert assistant.turns() == ["failed"]
    await assistant.talk(message_update(2, "ещё раз"))
    assert assistant.telegram.shown[-1] == "Готово."
    assert "негодный ответ" not in json.dumps(assistant.model.requests[-1]["messages"], ensure_ascii=False)


async def test_cut_off_call_is_not_executed(make):
    assistant = make(answer(tool_use("t1", "list_requests"), stop_reason="max_tokens"), answer("Готово."))
    await assistant.talk(message_update(1, "вопрос"))
    assert assistant.portal.calls == []
    assert results_of(assistant.model.requests[1])["t1"]["is_error"]


async def test_cut_off_text_is_marked(make):
    assistant = make(answer("Начало", stop_reason="max_tokens"))
    await assistant.talk(message_update(1, "вопрос"))
    assert "Ответ обрезан" in assistant.telegram.shown[-1]


async def test_unavailable_mcp_does_not_stop_the_dialog(make):
    tools = FakeTools(reading("list_requests"))
    tools.is_down = True
    assistant = make(answer("Портал недоступен."), tools=tools)
    await assistant.talk(message_update(1, "вопрос"))
    assert assistant.telegram.shown[-1] == "Портал недоступен."
    # The memory belongs to the service and is always there.
    assert [tool["name"] for tool in assistant.model.requests[0]["tools"]] == MEMORY_TOOLS


async def test_crashed_tool_is_an_error_result(make):
    tools = FakeTools(reading("list_requests"), results={"list_requests": RuntimeError("secret detail")})
    assistant = make(answer(tool_use("t1", "list_requests"), stop_reason="tool_use"), answer("Готово."), tools=tools)
    await assistant.talk(message_update(1, "вопрос"))
    result = results_of(assistant.model.requests[1])["t1"]
    assert result["is_error"]
    assert "secret detail" not in result["content"]


async def test_stop_closes_open_calls(db, make):
    started = asyncio.Event()

    async def endless():
        started.set()
        await asyncio.Event().wait()

    tools = FakeTools(reading("list_requests"), reading("get_request"), results={"list_requests": endless})
    assistant = make(
        answer(tool_use("t1", "get_request"), tool_use("t2", "list_requests"), stop_reason="tool_use"),
        answer("Готово."),
        tools=tools,
    )
    await assistant.receive(message_update(1, "вопрос"))
    work = asyncio.create_task(assistant.work())
    await asyncio.wait_for(started.wait(), 5)
    await assistant.receive(message_update(2, "/stop"))
    await asyncio.wait_for(work, 5)
    assert assistant.turns() == ["stopped"]
    assert assistant.telegram.shown[-1] == "Остановлено."

    await assistant.talk(message_update(3, "другой вопрос"))
    history = assistant.model.requests[1]["messages"]
    assert [item["tool_use_id"] for item in history[2]["content"]] == ["t1", "t2"]
    assert history[2]["content"][1]["is_error"]
    assert assistant.telegram.shown[-1] == "Готово."


async def test_step_limit_asks_the_owner(make, monkeypatch):
    monkeypatch.setattr("portal_assistant.agent.loop.MAX_STEPS", 2)
    calls = [answer(tool_use(f"t{number}", "list_requests"), stop_reason="tool_use") for number in range(3)]
    assistant = make(*calls, answer("Готово."))
    await assistant.talk(message_update(1, "вопрос"))
    assert assistant.turns() == ["paused"]
    await assistant.talk(button_update(2, assistant.buttons()["Продолжить"]))
    assert assistant.telegram.shown[-1] == "Готово."


async def test_database_keeps_the_exact_blocks(db, make):
    block = {"type": "text", "text": "Ответ «как есть»"}
    assistant = make(answer(block))
    await assistant.talk(message_update(1, "вопрос"))
    saved = json.loads(db.one("SELECT content FROM steps WHERE kind = 'assistant'")["content"])
    assert saved == [block]


@pytest.mark.parametrize(("failures", "state", "seconds"), [(13, "done", 557), (14, "paused", 557)])
async def test_outage_of_ten_minutes_is_waited_out(make, clock, failures, state, seconds):
    """Up to the limit the answer comes by itself, past it the owner is asked."""
    started = clock()
    down = anthropic.APIConnectionError(request=REQUEST)
    assistant = make(*[down] * failures, answer("Готово."))
    await assistant.talk(message_update(1, "вопрос"))
    assert assistant.turns() == [state]
    assert (clock() - started).total_seconds() == seconds


async def test_restart_repeats_only_the_unfinished_call(make):
    class Crash(BaseException):
        pass

    async def crash():
        raise Crash

    specs = (reading("list_requests"), reading("get_request"))
    first = make(
        answer(tool_use("t1", "get_request"), tool_use("t2", "list_requests"), stop_reason="tool_use"),
        tools=FakeTools(*specs, results={"get_request": ToolResult("one row"), "list_requests": crash}),
    )
    await first.receive(message_update(1, "вопрос"))
    with pytest.raises(Crash):
        await first.loop.run(1)

    second = make(answer("Готово."), tools=FakeTools(*specs, results={"list_requests": ToolResult("3 rows")}))
    await second.work()
    assert [name for name, _ in second.portal.calls] == ["list_requests"]
    results = results_of(second.model.requests[0])
    assert (results["t1"]["content"], results["t2"]["content"]) == ("one row", "3 rows")
