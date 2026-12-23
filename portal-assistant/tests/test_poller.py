import asyncio
import json

import httpx2
import pytest

from fakes import OWNER, FakeTelegram, button_update, message_update, refusal
from portal_assistant.telegram import poller as poller_module
from portal_assistant.telegram.poller import OFFSET_KEY, LoginReturns, Poller

RETURN_URL = "http://127.0.0.1:8765/callback?code=one-time-code-1234567890&state=state-1234567890abcdef"


@pytest.fixture
def telegram():
    return FakeTelegram()


@pytest.fixture
def returns():
    return LoginReturns()


@pytest.fixture
def woken():
    return []


@pytest.fixture
def poller(db, telegram, returns, woken):
    return Poller(db, telegram.api, OWNER, returns, on_updates=lambda: woken.append(1))


def saved(db):
    return [row["update_id"] for row in db.all("SELECT update_id FROM updates ORDER BY update_id")]


@pytest.mark.parametrize(
    "update",
    [
        message_update(7, "привет", chat=2000, sender=2000),
        message_update(7, "привет", chat=2000, sender=OWNER),
        message_update(7, "привет", sender=2000),
        message_update(7, "привет", chat=-100500, chat_type="supergroup"),
        message_update(7, "привет", chat_type="group"),
        button_update(7, "stop:1", sender=2000),
        button_update(7, "stop:1", chat=2000),
        {"update_id": 7, "stopped_message_generation": {"chat": {"id": 2000, "type": "private"}, "draft_id": 1}},
        {"update_id": 7, "edited_message": message_update(7, "привет")["message"]},
    ],
)
async def test_strangers_are_ignored_silently(db, telegram, poller, woken, update):
    telegram.answer("getUpdates", [update])
    assert await poller.poll_once() == 0
    assert saved(db) == []
    assert woken == []
    # Nothing is answered, and Telegram does not send the update again.
    assert [method for method, _ in telegram.calls] == ["getUpdates"]
    assert db.get_setting(OFFSET_KEY) == "8"


async def test_owner_update_is_saved_with_the_offset(db, telegram, poller, woken):
    telegram.answer("getUpdates", [message_update(7, "привет"), button_update(8, "stop:1")])
    assert await poller.poll_once() == 2
    assert saved(db) == [7, 8]
    assert woken == [1]

    await poller.poll_once()
    assert telegram.of("getUpdates")[1]["offset"] == 9


async def test_failed_save_leaves_the_offset(db, poller, monkeypatch):
    poller.store([message_update(7, "первое")])

    def broken(key, value):
        raise OSError("disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(db, "set_setting", broken)
        with pytest.raises(OSError):
            poller.store([message_update(8, "второе")])
    assert saved(db) == [7]
    assert db.get_setting(OFFSET_KEY) == "8"

    assert poller.store([message_update(8, "второе")]) == 1


async def test_crash_before_handling_keeps_the_update(db, poller):
    poller.store([message_update(7, "привет")])
    # Telegram repeats what was not confirmed: no second row, no second handling.
    assert poller.store([message_update(7, "привет")]) == 0
    assert db.one("SELECT state FROM updates WHERE update_id = 7")["state"] == "new"


async def test_failures_are_repeated_from_the_same_offset(db, telegram, poller, monkeypatch):
    db.set_setting(OFFSET_KEY, "7")
    telegram.answer(
        "getUpdates",
        refusal(429, "Too Many Requests", retry_after=17),
        refusal(502, "Bad Gateway"),
        httpx2.ConnectError("no network"),
        httpx2.ReadTimeout("silence"),
        [message_update(7, "привет")],
    )
    delays = []

    async def sleep(seconds):
        delays.append(seconds)

    def stop_after_success():
        if saved(db):
            raise asyncio.CancelledError

    monkeypatch.setattr(poller_module.asyncio, "sleep", sleep)
    poller._on_contact = stop_after_success
    with pytest.raises(asyncio.CancelledError):
        await poller.run()
    assert delays[0] == 17
    assert len(delays) == 4
    assert {call["offset"] for call in telegram.of("getUpdates")} == {7}
    assert saved(db) == [7]


async def test_login_code_never_reaches_the_database(db, poller, returns):
    update = message_update(
        7,
        f"вот {RETURN_URL}",
        entities=[{"type": "text_link", "offset": 0, "length": 3, "url": RETURN_URL}],
        link_preview_options={"url": RETURN_URL},
    )
    poller.store([update])
    dump = json.dumps([dict(row) for row in db.all("SELECT * FROM updates")])
    assert "one-time-code" not in dump
    assert "state-1234567890abcdef" not in dump
    assert returns.take(7) == RETURN_URL
    assert returns.take(7) is None


@pytest.mark.parametrize(
    ("answers", "contacts"),
    [
        ([refusal(401, "Unauthorized")] * 3, 0),
        ([refusal(502, "Bad Gateway"), httpx2.ConnectError("no network"), httpx2.ReadTimeout("silence")], 3),
        ([{"id": 1}, refusal(401, "Unauthorized"), refusal(401, "Unauthorized")], 1),
    ],
)
async def test_health_needs_a_token_that_works(telegram, poller, monkeypatch, answers, contacts):
    """An outage is not a fault of the release, a refused token is."""
    # getMe is repeated until it succeeds, then the polling starts.
    accepted = isinstance(answers[0], dict)
    telegram.answer("getMe", *(answers[:1] if accepted else answers))
    telegram.answer("getUpdates", *(answers[1:] if accepted else []))
    made, pauses = [], []

    async def sleep(seconds):
        pauses.append(seconds)
        if len(pauses) == len([item for item in answers if not isinstance(item, dict)]):
            raise asyncio.CancelledError

    monkeypatch.setattr(poller_module.asyncio, "sleep", sleep)
    poller._on_contact = lambda: made.append(1)
    with pytest.raises(asyncio.CancelledError):
        await poller.run()
    assert len(made) == contacts
