import httpx2
import pytest

from assistant import Assistant
from fakes import FakeModel, Interrupted, answer, button_update, message_update, tool_use
from portal_assistant.agent.budget import DIGEST_RESERVE, Budget
from portal_assistant.agent.pricing import HIGHEST, MICROS, PRICES, Tokens, cost_micros, tokens_of

MODEL = "claude-opus-5-6"


def spend(budget, dollars, kind="dialog"):
    """20 dollars per million output tokens."""
    tokens = Tokens(output=round(dollars * MICROS / 20))
    budget.record(kind=kind, model=MODEL, tokens=tokens, turn_id=None, epoch_id=None)


# -- Prices --


def test_cost_of_a_call():
    tokens = Tokens(input=1000, output=2000, cache_read=100_000, cache_write_5m=1000, cache_write_1h=1000)
    assert cost_micros(MODEL, tokens) == 4000 + 40_000 + 20_000 + 5000 + 8000


def test_part_of_a_micro_dollar_is_rounded_up():
    assert cost_micros(MODEL, Tokens(cache_read=1)) == 1


def test_unknown_model_costs_the_maximum():
    tokens = Tokens(input=1000, output=1000, cache_read=1000, cache_write_5m=1000, cache_write_1h=1000)
    assert cost_micros("claude-next", tokens) == max(cost_micros(model, tokens) for model in PRICES)
    assert HIGHEST.output == 50


def test_dated_name_is_a_known_model():
    assert cost_micros(f"{MODEL}-20261021", Tokens(input=10)) == cost_micros(MODEL, Tokens(input=10))


def test_usage_of_a_response():
    split = {"ephemeral_1h_input_tokens": 30, "ephemeral_5m_input_tokens": 20}
    usage = answer("a", cache_creation_input_tokens=50, cache_read_input_tokens=7, cache_creation=split).usage
    assert tokens_of(usage) == Tokens(input=100, output=10, cache_read=7, cache_write_5m=20, cache_write_1h=30)
    # Without the split the write is not cheaper than it can be.
    assert tokens_of(answer("a", cache_creation_input_tokens=50).usage).cache_write_1h == 50


# -- Limits --


def test_dialog_stops_before_the_reserve(db):
    budget = Budget(db)
    spend(budget, 9.99)
    assert budget.allows("dialog")
    spend(budget, 0.01)
    assert not budget.allows("dialog")
    assert budget.allows("digest")


def test_reserve_is_kept_after_an_expensive_last_call(db):
    budget = Budget(db)
    spend(budget, 13)
    assert budget.spending().digest_left == DIGEST_RESERVE


def test_digest_takes_the_rest_of_the_day_but_not_more_than_three_dollars(db):
    budget = Budget(db)
    assert budget.spending().digest_left == 3 * MICROS
    spend(budget, 2.5, kind="digest")
    assert budget.spending().digest_left == MICROS // 2
    spend(budget, 0.5, kind="digest")
    assert not budget.allows("digest")
    # It went over its reserve, the dialog has less.
    assert budget.spending().dialog_left == 9 * MICROS


def test_raise_works_once_per_button(db):
    budget = Budget(db)
    day = budget.today()
    assert budget.raise_once(day, 0)
    assert not budget.raise_once(day, 0)
    assert budget.raise_once(day, 1)
    assert budget.spending().dialog_left == 16 * MICROS


def test_day_is_a_day_in_tashkent(db, clock):
    budget = Budget(db)
    spend(budget, 10)
    day = budget.today()
    clock.advance(hours=8, minutes=59)
    assert budget.today() == day == "2026-03-12"
    clock.advance(minutes=1)
    assert budget.today() == "2026-03-13"
    assert budget.allows("dialog")
    assert not budget.raise_once(day, 0)


# -- In the chat --


@pytest.fixture
def assistant(db, clock, tmp_path):
    return Assistant(db, clock, tmp_path, model=FakeModel(answer("Готово.")))


async def test_limit_pauses_the_question_until_the_raise(assistant):
    spend(assistant.budget, 10)
    await assistant.talk(message_update(1, "вопрос"))
    assert assistant.model.requests == []
    assert assistant.turns() == ["paused"]
    assert "10,00 из 12,00 $" in assistant.telegram.shown[-1]

    await assistant.talk(button_update(2, assistant.buttons()["Добавить 3 $ на сегодня"]))
    assert assistant.turns() == ["done"]
    assert "Готово." in assistant.telegram.shown


async def test_question_can_go_on_the_next_day(assistant, clock):
    spend(assistant.budget, 10)
    await assistant.talk(message_update(1, "вопрос"))
    button = assistant.buttons()["Добавить 3 $ на сегодня"]
    clock.advance(days=1)
    await assistant.talk(button_update(2, button))
    assert assistant.turns() == ["done"]
    assert assistant.budget.spending().extra == 0


async def test_limit_is_checked_before_every_call(assistant):
    spend(assistant.budget, 9.99)
    assistant.model.outcomes = [
        answer(tool_use("t1", "list_requests"), stop_reason="tool_use", output_tokens=1000),
        answer("Готово."),
    ]
    await assistant.talk(message_update(1, "вопрос"))
    assert len(assistant.model.requests) == 1
    assert assistant.turns() == ["paused"]


async def test_warning_comes_once_a_day(assistant):
    assistant.model.outcomes = [answer("Раз."), answer("Два.")]
    spend(assistant.budget, 8)
    await assistant.talk(message_update(1, "первый"), message_update(2, "второй"))
    assert len([text for text in assistant.telegram.shown if "До остановки" in text]) == 1


async def test_usage_is_saved_with_the_answer(db, assistant):
    await assistant.talk(message_update(1, "вопрос"))
    row = db.one("SELECT * FROM usage")
    assert (row["kind"], row["model"], row["input_tokens"], row["output_tokens"]) == ("dialog", MODEL, 100, 10)
    assert row["cost_micros"] == 100 * 4 + 10 * 20


async def test_paused_questions_are_answered_each_in_its_turn(assistant):
    assistant.model.outcomes = [answer("Раз."), answer("Два.")]
    spend(assistant.budget, 10)
    await assistant.talk(message_update(1, "первый вопрос"), message_update(2, "второй вопрос"))
    assert assistant.turns() == ["paused", "paused"]
    await assistant.talk(button_update(3, assistant.buttons()["Добавить 3 $ на сегодня"]))
    assert assistant.turns() == ["done", "done"]
    asked = [request["messages"][-1]["content"][0]["text"] for request in assistant.model.requests]
    assert "первый вопрос" in asked[0]
    assert "второй вопрос" not in asked[0]
    assert "второй вопрос" in asked[1]


@pytest.mark.parametrize(("text", "seconds", "output"), [("", 60, 6000), ("слово " * 2000, 0, 6000), ("", 3600, 32_000)])
async def test_interrupted_answer_costs_more_than_its_input(db, assistant, clock, text, seconds, output):
    """The stream broke before its final usage: by then only the first count of output is known."""

    async def broken():
        clock.advance(seconds=seconds)
        raise httpx2.ReadTimeout("silence")

    assistant.model.outcomes = [Interrupted(answer(text, stop_reason=None, output_tokens=1), broken), answer("Готово.")]
    await assistant.talk(message_update(1, "вопрос"))
    row = db.one("SELECT * FROM usage ORDER BY id")
    assert row["input_tokens"] == 100
    assert output <= row["output_tokens"] <= output * 1.1
    assert row["cost_micros"] == 100 * 4 + row["output_tokens"] * 20


async def test_limit_stops_the_retries_of_broken_answers(assistant, clock):
    """An interrupted answer is billed, so the next attempt is checked against the limit too."""

    async def broken():
        clock.advance(seconds=60)
        raise httpx2.ReadTimeout("silence")

    spend(assistant.budget, 9.99)
    assistant.model.outcomes = [Interrupted(answer(stop_reason=None, output_tokens=1), broken), answer("Готово.")]
    await assistant.talk(message_update(1, "вопрос"))
    assert len(assistant.model.requests) == 1
    assert assistant.turns() == ["paused"]
    assert "Добавить 3 $ на сегодня" in assistant.buttons()
