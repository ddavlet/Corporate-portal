import asyncio

import pytest

from assistant import Assistant
from fakes import FakeModel, answer, message_update


@pytest.fixture
def make(db, clock, tmp_path):
    def make(*outcomes, telegram=None):
        return Assistant(db, clock, tmp_path, model=FakeModel(*outcomes), telegram=telegram)

    return make


async def test_order_and_topics(make):
    assistant = make(answer("Раз."), answer("Два."), answer("Три."))
    await assistant.talk(
        message_update(1, "первый", thread_id=77),
        message_update(2, "второй", thread_id=88),
        message_update(3, "третий"),
    )
    asked = [request["messages"][-1]["content"][0]["text"] for request in assistant.model.requests]
    assert asked == ["первый", "второй", "третий"]
    placeholders = [call.get("message_thread_id") for call in assistant.telegram.of("sendMessage")]
    assert placeholders == [77, 88, None]
    # Each answer replaces the placeholder of its own topic.
    assert [call["text"] for call in assistant.telegram.of("editMessageText")] == ["Раз.", "Два.", "Три."]


async def test_answer_survives_a_deleted_topic(make):
    assistant = make(answer("Раз."))
    await assistant.receive(message_update(1, "первый", thread_id=77))
    assistant.telegram.deleted_threads.add(77)
    await assistant.work()
    sent = assistant.telegram.of("sendMessage")
    assert [call["message_thread_id"] == 77 for call in sent] == [True, False]
    assert assistant.telegram.shown[-1] == "Раз."


async def test_messages_wait_for_the_running_turn(make):
    release, started = asyncio.Event(), asyncio.Event()

    async def slow():
        started.set()
        await release.wait()
        return answer("Раз.")

    assistant = make(slow, answer("Два."))
    await assistant.receive(message_update(1, "первый"))
    work = asyncio.create_task(assistant.work())
    await asyncio.wait_for(started.wait(), 5)
    await assistant.receive(message_update(2, "второй"))
    assert assistant.turns() == ["running", "queued"]
    release.set()
    await asyncio.wait_for(work, 5)
    assert assistant.turns() == ["done", "done"]


async def test_shutdown_leaves_the_turn_for_the_next_start(make):
    started = asyncio.Event()

    async def endless():
        started.set()
        await asyncio.Event().wait()

    first = make(endless)
    await first.receive(message_update(1, "вопрос"))
    work = asyncio.create_task(first.work())
    await asyncio.wait_for(started.wait(), 5)
    work.cancel()
    with pytest.raises(asyncio.CancelledError):
        await work
    assert first.turns() == ["running"]

    second = make(answer("Готово."), telegram=first.telegram)
    await second.work()
    assert second.turns() == ["done"]
    # The second start goes on in the same message.
    assert [method for method, _ in first.telegram.calls if method == "sendMessage"] == ["sendMessage"]
    assert first.telegram.shown[-1] == "Готово."


async def test_long_answer_comes_in_parts(db, make):
    assistant = make(answer("слово " * 2000))
    await assistant.talk(message_update(1, "вопрос"))
    assert len(assistant.telegram.of("editMessageText")) == 1
    assert len(assistant.telegram.of("sendMessage")) > 2
    assert db.one("SELECT count(*) AS n FROM messages WHERE direction = 'out'")["n"] == 1


async def test_internal_error_is_reported(make, monkeypatch):
    assistant = make(answer("Два."))

    async def broken(turn):
        raise RuntimeError

    await assistant.receive(message_update(1, "первый"))
    with monkeypatch.context() as patch:
        patch.setattr(assistant.epochs, "for_turn", broken)
        await assistant.work()
    assert assistant.turns() == ["failed"]
    assert "Внутренняя ошибка" in assistant.telegram.shown[-1]
    await assistant.talk(message_update(2, "второй"))
    assert assistant.telegram.shown[-1] == "Два."


async def test_stop_of_a_waiting_question(make):
    assistant = make()
    await assistant.receive(message_update(1, "вопрос"), message_update(2, "/stop"))
    await assistant.work()
    assert assistant.turns() == ["stopped"]
    assert assistant.telegram.shown == ["Остановлено."]


async def test_answer_is_not_asked_again_if_the_reply_was_not_saved(db, make, monkeypatch):
    """The turn, its answer and the outgoing message are one transaction."""
    first = make(answer("Раз."))
    await first.receive(message_update(1, "вопрос"))
    put = first.outbox.put

    def broken(key, *args, **kwargs):
        if ":reply:" in key:
            raise OSError("disk is full")
        put(key, *args, **kwargs)

    monkeypatch.setattr(first.outbox, "put", broken)
    with pytest.raises(OSError):
        await first.work()
    assert first.turns() == ["running"]
    assert db.one("SELECT count(*) AS n FROM messages WHERE direction = 'out'")["n"] == 0

    second = make(telegram=first.telegram)
    await second.work()
    assert second.turns() == ["done"]
    assert second.model.requests == []
    assert second.telegram.shown == ["Смотрю…", "Раз."]
