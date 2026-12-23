"""When a digest starts by itself and what the owner can set."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from assistant import Assistant
from fakes import FakeModel, answer, button_update, message_update
from test_digest import GOOD, runs


@pytest.fixture
def assistant(db, clock, tmp_path):
    return Assistant(db, clock, tmp_path, model=FakeModel(*[answer(GOOD) for _ in range(8)]))


@pytest.fixture
def on(assistant):
    """Switched on 12 March in the afternoon."""
    assert assistant.settings.set_auto(True, 0)
    return assistant


def at(clock, day, hour, minute=0):
    clock.value = datetime(2026, 3, day, hour, minute, tzinfo=ZoneInfo("Asia/Tashkent")).astimezone(timezone.utc)


def days(db):
    return [(row["day"], row["state"]) for row in db.all("SELECT * FROM digest_runs WHERE trigger = 'auto' ORDER BY id")]


async def tick(assistant):
    assistant.scheduler.tick()
    await assistant.outbox.flush()


# -- The clock --


async def test_nothing_comes_until_the_owner_asks(db, assistant, clock):
    for day in (12, 13, 14):
        at(clock, day, 21)
        await tick(assistant)
    assert days(db) == []
    assert assistant.telegram.calls == []


async def test_automatic_digest_begins_tomorrow(db, on, clock):
    at(clock, 12, 21, 30)
    await tick(on)
    at(clock, 13, 20, 59)
    await tick(on)
    assert days(db) == []
    at(clock, 13, 21)
    await tick(on)
    assert days(db) == [("2026-03-13", "active")]


async def test_day_has_one_automatic_digest(db, on, clock, tmp_path):
    at(clock, 13, 21)
    await tick(on)
    await tick(on)
    # A restart before the digest is made.
    second = Assistant(db, clock, tmp_path, model=FakeModel(answer(GOOD)))
    await tick(second)
    await second.work()
    await tick(second)
    assert days(db) == [("2026-03-13", "done")]
    # Nor does a later hour give another one.
    assert second.settings.set_hour(22, second.settings.revision)
    at(clock, 13, 22)
    await tick(second)
    assert len(days(db)) == 1
    at(clock, 14, 22)
    await tick(second)
    assert days(db)[-1] == ("2026-03-14", "active")


async def test_digest_on_request_does_not_replace_the_automatic_one(db, on, clock):
    at(clock, 13, 20)
    await on.talk(message_update(1, "/digest"))
    at(clock, 13, 21)
    await tick(on)
    await on.work()
    assert runs(db) == [("manual", "done"), ("auto", "done")]


@pytest.mark.parametrize(("hour", "moment"), [(21, (13, 23, 59)), (21, (14, 0, 0)), (23, (14, 1, 59))])
async def test_missed_evening_is_made_up_for(db, on, clock, hour, moment):
    assert on.settings.set_hour(hour, on.settings.revision)
    at(clock, *moment)
    await tick(on)
    assert days(db) == [("2026-03-13", "active")]


async def test_long_downtime_is_reported_once(db, on, clock):
    # Three evenings are missed, only the last one is told about.
    at(clock, 16, 0, 1)
    for _ in range(2):
        await tick(on)
    assert days(db) == [("2026-03-15", "skipped")]
    assert on.telegram.shown == ["Вечером я не работал, сводки за 15 марта не было."]
    await on.talk(button_update(1, on.buttons()["Сводка сейчас"]))
    assert runs(db)[-1] == ("manual", "done")


async def test_days_before_the_switch_are_not_missed(db, on, clock):
    at(clock, 13, 10)
    await tick(on)
    assert days(db) == []
    assert on.telegram.calls == []


async def test_hour_moved_into_the_past_is_not_a_missed_evening(db, on, clock):
    assert on.settings.set_hour(23, on.settings.revision)
    at(clock, 13, 22, 30)
    assert on.settings.set_hour(18, on.settings.revision)
    await tick(on)
    assert days(db) == []
    assert on.telegram.calls == []
    at(clock, 14, 18)
    await tick(on)
    assert days(db) == [("2026-03-14", "active")]


async def test_pause(db, on, clock):
    assert on.settings.set_auto(False, on.settings.revision)
    at(clock, 13, 21)
    await tick(on)
    assert days(db) == []


# -- Settings in the chat --


async def test_settings_show_the_mode(assistant, clock):
    await assistant.receive(message_update(1, "/settings"))
    assert "Сводка: по запросу" in assistant.telegram.shown[-1]
    await assistant.receive(button_update(2, assistant.buttons()["Включить с завтра"]))
    assert "Сводка: каждый день в 21:00, автоматически с 13 марта" in assistant.telegram.shown[-1]
    clock.advance(days=1)
    await assistant.receive(message_update(3, "/settings"))
    assert "Сводка: каждый день в 21:00, автоматически\n" in assistant.telegram.shown[-1]
    await assistant.receive(button_update(4, assistant.buttons()["Приостановить"]))
    assert "Сводка: по запросу" in assistant.telegram.shown[-1]


async def test_hour_is_chosen_from_a_list(assistant):
    await assistant.receive(message_update(1, "/settings"))
    await assistant.receive(button_update(2, assistant.buttons()["Время сводки"]))
    buttons = assistant.buttons()
    assert list(buttons) == ["18:00", "19:00", "20:00", "21:00", "22:00", "23:00", "Назад"]
    await assistant.receive(button_update(3, buttons["19:00"]))
    assert assistant.settings.hour == 19
    # The mode is not touched.
    assert assistant.settings.auto_from is None
    await assistant.receive(button_update(4, buttons["22:00"]))
    assert assistant.settings.hour == 19
    assert "устарела" in assistant.telegram.of("answerCallbackQuery")[-1]["text"]


async def test_old_button_does_not_change_the_mode(assistant, clock):
    await assistant.receive(message_update(1, "/settings"))
    switch_on = assistant.buttons()["Включить с завтра"]
    await assistant.receive(button_update(2, switch_on))
    first = assistant.settings.auto_from
    clock.advance(days=2)
    # The same button again would move the first day.
    await assistant.receive(button_update(3, switch_on))
    assert assistant.settings.auto_from == first
    await assistant.receive(button_update(4, assistant.buttons()["Приостановить"]))
    await assistant.receive(button_update(5, switch_on))
    assert assistant.settings.auto_from is None


@pytest.mark.parametrize("data", ["digest:", "digest:on", "digest:time:99:0", "digest:time:21", "digest:other:1"])
async def test_broken_button_changes_nothing(assistant, data):
    await assistant.receive(button_update(1, data))
    assert (assistant.settings.hour, assistant.settings.auto_from, assistant.settings.revision) == (21, None, 0)
    assert "устарела" in assistant.telegram.of("answerCallbackQuery")[-1]["text"]


async def test_button_changes_its_own_message(db, assistant):
    await assistant.receive(message_update(1, "/settings"))
    sent = db.one("SELECT tg_message_id FROM outbox")["tg_message_id"]
    update = button_update(2, assistant.buttons()["Время сводки"])
    update["callback_query"]["message"]["message_id"] = sent
    await assistant.receive(update)
    assert len(assistant.telegram.of("sendMessage")) == 1
    assert assistant.telegram.of("editMessageText")[-1]["message_id"] == sent
