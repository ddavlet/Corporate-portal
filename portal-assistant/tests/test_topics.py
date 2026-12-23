import httpx2
import pytest

from fakes import OWNER, FakeTelegram, message_update, refusal
from portal_assistant.telegram.outbox import Outbox
from portal_assistant.telegram.render import note
from portal_assistant.telegram.topics import ASSISTANT, CASE, DECISIONS, DEFAULT_CASE_TITLE, DIGESTS, Topics


@pytest.fixture
def telegram():
    return FakeTelegram()


@pytest.fixture
def topics(db, telegram):
    return Topics(db, telegram.api, OWNER)


@pytest.fixture
def outbox(db, telegram, topics, files):
    return Outbox(db, telegram.api, OWNER, topics, files)


async def test_main_topics_are_created_once(telegram, topics):
    await topics.ensure_main()
    await topics.ensure_main()
    assert [call["name"] for call in telegram.of("createForumTopic")] == ["Помощник", "На решение", "Сводки"]
    assert None not in [topics.thread_of(topics.id_of(kind)) for kind in (ASSISTANT, DECISIONS, DIGESTS)]


async def test_message_goes_to_its_topic(telegram, topics, outbox):
    await topics.ensure_main()
    topic_id = topics.id_of(DECISIONS)
    outbox.put("a", note("раз"), topic_id=topic_id)
    await outbox.flush()
    assert telegram.of("sendMessage")[0]["message_thread_id"] == topics.thread_of(topic_id)


async def test_without_topics_the_general_chat_gets_a_label(telegram, topics, outbox, clock):
    telegram.answer("createForumTopic", refusal(400, "Bad Request: topics are disabled"))
    await topics.ensure_main()
    outbox.put("a", note("раз"), topic_id=topics.id_of(DIGESTS))
    await outbox.flush()
    sent = telegram.of("sendMessage")[0]
    assert "message_thread_id" not in sent
    assert sent["text"] == "<b>Сводки</b>\nраз"
    # Not repeated every minute. A later attempt repairs the topic, the row stays the same.
    topic_id = topics.id_of(DIGESTS)
    clock.advance(minutes=1)
    await topics.ensure_main()
    assert len(telegram.of("createForumTopic")) == 1
    clock.advance(hours=1)
    await topics.ensure_main()
    assert topics.id_of(DIGESTS) == topic_id
    assert topics.thread_of(topic_id) is not None


async def test_deleted_topic_is_created_again(telegram, topics, outbox):
    await topics.ensure_main()
    topic_id = topics.id_of(ASSISTANT)
    old = topics.thread_of(topic_id)
    telegram.deleted_threads.add(old)
    outbox.put("a", note("раз"), topic_id=topic_id)
    await outbox.flush()
    new = topics.thread_of(topic_id)
    assert new != old
    assert [call["message_thread_id"] for call in telegram.of("sendMessage")] == [old, new]
    assert outbox.message_id("a") is not None


async def test_deleted_topic_that_cannot_be_created(telegram, topics, outbox):
    await topics.ensure_main()
    topic_id = topics.id_of(ASSISTANT)
    telegram.deleted_threads.add(topics.thread_of(topic_id))
    telegram.answer("createForumTopic", refusal(400, "Bad Request: not enough rights"))
    outbox.put("a", note("раз"), topic_id=topic_id)
    await outbox.flush()
    assert telegram.of("sendMessage")[-1]["text"] == "<b>Помощник</b>\nраз"
    assert outbox.message_id("a") is not None


async def test_deleted_topic_during_an_outage(telegram, topics, outbox, clock):
    await topics.ensure_main()
    topic_id = topics.id_of(ASSISTANT)
    telegram.deleted_threads.add(topics.thread_of(topic_id))
    telegram.answer("createForumTopic", httpx2.ConnectError("no network"))
    outbox.put("a", note("раз"), topic_id=topic_id)
    assert await outbox.flush() > 0
    clock.advance(minutes=1)
    await outbox.flush()
    assert outbox.message_id("a") is not None


async def test_topic_of_the_owner_is_a_case(db, topics):
    first = topics.resolve_incoming(message_update(1, "вопрос", thread_id=77)["message"])
    assert (topics.kind_of(first), topics.title_of(first)) == (CASE, DEFAULT_CASE_TITLE)
    named = message_update(2, "вопрос", thread_id=77, reply_to_message={"forum_topic_created": {"name": "Аренда"}})
    assert topics.resolve_incoming(named["message"]) == first
    assert topics.title_of(first) == "Аренда"


async def test_message_outside_topics(topics):
    assert topics.resolve_incoming(message_update(1, "вопрос")["message"]) is None


async def test_flood_control_stops_the_creation_of_topics(telegram, topics, clock):
    telegram.answer("createForumTopic", refusal(429, "Too Many Requests", retry_after=90))
    await topics.ensure_main()
    clock.advance(seconds=89)
    await topics.ensure_main()
    assert len(telegram.of("createForumTopic")) == 1
    clock.advance(seconds=1)
    await topics.ensure_main()
    assert None not in [topics.thread_of(topics.id_of(kind)) for kind in (ASSISTANT, DECISIONS, DIGESTS)]


async def test_topic_that_stays_missing_gives_way_to_the_general_chat(telegram, topics, outbox):
    """Telegram accepts the new topic and then does not find it, again and again."""
    await topics.ensure_main()
    telegram.calls.clear()
    telegram.answer("sendMessage", *[refusal(400, "Bad Request: message thread not found")] * 4)
    outbox.put("a", note("раз"), topic_id=topics.id_of(ASSISTANT))
    assert await outbox.flush() is None
    assert len(telegram.of("createForumTopic")) == 3
    last = telegram.of("sendMessage")[-1]
    assert "message_thread_id" not in last
    assert last["text"] == "<b>Помощник</b>\nраз"
    assert outbox.message_id("a") is not None
