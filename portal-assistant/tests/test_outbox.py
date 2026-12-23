import httpx2
import pytest

from fakes import OWNER, FakeTelegram, refusal
from portal_assistant.telegram.outbox import MAX_AMBIGUOUS, Outbox
from portal_assistant.telegram.render import Paragraph, Table, compose, note
from portal_assistant.telegram.topics import ASSISTANT, DECISIONS, Topics


@pytest.fixture
def telegram():
    return FakeTelegram()


@pytest.fixture
async def topics(db, telegram):
    topics = Topics(db, telegram.api, OWNER)
    await topics.ensure_main()
    telegram.calls.clear()
    return topics


@pytest.fixture
def outbox(db, telegram, topics, files):
    return Outbox(db, telegram.api, OWNER, topics, files)


def row(db, key):
    return db.one("SELECT * FROM outbox WHERE dedupe_key = ?", (key,))


async def test_message_is_sent_once_without_link_previews(db, telegram, outbox):
    outbox.put("a", note("раз"))
    outbox.put("a", note("два"))
    assert await outbox.flush() is None
    await outbox.flush()
    assert telegram.shown == ["раз"]
    sent = telegram.of("sendMessage")[0]
    assert sent["chat_id"] == OWNER
    assert sent["link_preview_options"] == {"is_disabled": True}
    assert outbox.message_id("a") is not None


async def test_flood_control_pauses_all_topics(telegram, outbox, topics, clock):
    outbox.put("a", note("раз"), topic_id=topics.id_of(ASSISTANT))
    outbox.put("b", note("два"), topic_id=topics.id_of(DECISIONS))
    telegram.answer("sendMessage", refusal(429, "Too Many Requests", retry_after=30))
    assert await outbox.flush() == 30
    clock.advance(seconds=29)
    assert await outbox.flush() == 1
    assert len(telegram.calls) == 1
    clock.advance(seconds=1)
    assert await outbox.flush() is None
    assert telegram.shown == ["раз", "раз", "два"]


@pytest.mark.parametrize("failure", [refusal(502, "Bad Gateway"), httpx2.ConnectError("no network")])
async def test_outage_does_not_lose_the_message(db, telegram, outbox, clock, failure):
    outbox.put("a", note("раз"))
    telegram.answer("sendMessage", *[failure] * 12)
    for _ in range(12):
        assert await outbox.flush() > 0
        assert row(db, "a")["state"] == "queued"
        clock.advance(minutes=1)
    assert await outbox.flush() is None
    assert row(db, "a")["state"] == "sent"


async def test_waiting_message_holds_its_topic_only(telegram, outbox, topics):
    assistant, decisions = topics.id_of(ASSISTANT), topics.id_of(DECISIONS)
    outbox.put("a", note("раз"), topic_id=assistant)
    outbox.put("b", note("два"), topic_id=assistant)
    outbox.put("c", note("три"), topic_id=decisions)
    telegram.answer("sendMessage", refusal(500, "Internal Server Error"))
    await outbox.flush()
    assert telegram.shown == ["раз", "три"]


async def test_unknown_outcome_is_repeated_a_few_times(db, telegram, outbox, clock):
    outbox.put("a", note("раз"))
    telegram.answer("sendMessage", *[httpx2.ReadTimeout("silence")] * MAX_AMBIGUOUS)
    for _ in range(MAX_AMBIGUOUS + 2):
        await outbox.flush()
        clock.advance(minutes=2)
    assert len(telegram.calls) == MAX_AMBIGUOUS
    assert row(db, "a")["state"] == "ambiguous"


async def test_answer_comes_as_new_message_after_a_doubtful_placeholder(db, telegram, outbox):
    outbox.put("placeholder", note("Смотрю…"), resend_ambiguous=False)
    outbox.put("answer", note("ответ"), edit_key="placeholder")
    telegram.answer("sendMessage", httpx2.ReadTimeout("silence"))
    await outbox.flush()
    assert row(db, "placeholder")["state"] == "ambiguous"
    assert telegram.of("editMessageText") == []
    assert telegram.shown == ["Смотрю…", "ответ"]


async def test_edit_is_repeated_and_may_already_be_applied(db, telegram, outbox, clock):
    outbox.put("a", note("раз"))
    await outbox.flush()
    outbox.put("b", note("два"), edit_key="a")
    telegram.answer(
        "editMessageText", httpx2.ReadTimeout("silence"), refusal(400, "Bad Request: message is not modified")
    )
    await outbox.flush()
    clock.advance(minutes=1)
    await outbox.flush()
    assert row(db, "b")["state"] == "sent"
    assert outbox.message_id("b") == outbox.message_id("a")
    assert len(telegram.of("sendMessage")) == 1


async def test_edit_of_a_deleted_message_becomes_a_new_one(telegram, outbox):
    outbox.put("a", note("раз"))
    await outbox.flush()
    outbox.put("b", note("два"), edit_key="a")
    telegram.answer("editMessageText", refusal(400, "Bad Request: message to edit not found"))
    await outbox.flush()
    assert telegram.of("sendMessage")[-1]["text"] == "два"


async def test_restart_in_the_middle_of_a_request(db, telegram, topics, files, clock):
    first = Outbox(db, telegram.api, OWNER, topics, files)
    first.put("answer", note("ответ"))
    first.put("placeholder", note("Смотрю…"), resend_ambiguous=False)
    db.execute("UPDATE outbox SET state = 'sending', attempts = 1")

    second = Outbox(db, telegram.api, OWNER, topics, files)
    second.recover()
    clock.advance(minutes=1)
    await second.flush()
    assert telegram.shown == ["ответ"]
    assert row(db, "placeholder")["state"] == "ambiguous"


async def test_refused_forms_fall_back_to_plain_text(db, telegram, outbox):
    table = Table(("Компания", "Сумма"), (("Ромашка", "100"),))
    outbox.put("a", compose([Paragraph("**Итог**"), table]))
    telegram.answer("sendRichMessage", refusal(400, "Bad Request: rich messages are not supported"))
    telegram.answer("sendMessage", refusal(400, "Bad Request: can't parse entities"))
    await outbox.flush()
    assert [method for method, _ in telegram.calls] == ["sendRichMessage", "sendMessage", "sendMessage"]
    html, plain = telegram.of("sendMessage")
    assert html["parse_mode"] == "HTML"
    assert "parse_mode" not in plain
    assert "Ромашка: Сумма: 100" in plain["text"]
    assert row(db, "a")["state"] == "sent"


async def test_hopeless_message_does_not_stop_the_queue(db, telegram, outbox):
    outbox.put("a", note("раз"))
    outbox.put("b", note("два"))
    telegram.answer("sendMessage", refusal(403, "Forbidden: bot was blocked by the user"))
    await outbox.flush()
    assert row(db, "a")["state"] == "failed"
    assert row(db, "b")["state"] == "sent"
