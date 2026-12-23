"""Tools of the shell in a conversation, files for the owner and the room they take."""
import asyncio
import errno
import json
from types import SimpleNamespace

import httpx2
import pytest

from assistant import Assistant
from fakes import OWNER, FakeModel, FakeShell, FakeTools, answer, message_update, reading, refusal, tool_use
from portal_assistant.portal.mcp_client import RESULT_LIMIT, ToolResult, cut
from portal_assistant.sandbox import files as files_module
from portal_assistant.sandbox.files import FilesError, clean_name
from portal_assistant.sandbox.shell_client import CommandResult
from portal_assistant.telegram.render import CAPTION_LIMIT, document
from portal_assistant.telegram.topics import ASSISTANT

DIGEST = "Всё спокойно.\n🟢 Заявки, Банк и карты\nКопаю дальше: сверка."


@pytest.fixture
def make(db, clock, tmp_path):
    def make(*outcomes, shell=None, tools=None):
        portal = tools or FakeTools(reading("list_requests"))
        return Assistant(db, clock, tmp_path, model=FakeModel(*outcomes), portal=portal, shell=shell)

    return make


def calls(*blocks):
    return answer(*blocks, stop_reason="tool_use")


def result_of(assistant, call_id="t1", request=-1):
    return next(item for item in assistant.model.requests[request]["messages"][-1]["content"] if item["tool_use_id"] == call_id)


def on_disk(tmp_path):
    return {path.name for path in (tmp_path / "files").iterdir()}


# -- Tools --


async def test_command_and_its_result(make):
    shell = FakeShell(CommandResult("42\n", 0))
    assistant = make(calls(tool_use("t1", "run_shell", command="python3 sum.py")), answer("Сорок два."), shell=shell)
    await assistant.talk(message_update(1, "Посчитай"))
    assert shell.commands == ["python3 sum.py"]
    result = result_of(assistant)
    assert (result["content"], result["is_error"]) == ("exit code: 0\n42\n", False)


async def test_command_over_time_is_an_error(make):
    shell = FakeShell(CommandResult("part", None))
    assistant = make(calls(tool_use("t1", "run_shell", command="sleep 999")), answer("Не успел."), shell=shell)
    await assistant.talk(message_update(1, "Посчитай"))
    result = result_of(assistant)
    assert result["is_error"]
    assert "120 seconds" in result["content"]
    assert "part" in result["content"]


@pytest.mark.parametrize("exit_code", [1, None])
async def test_long_output_is_shortened_in_the_middle(make, exit_code):
    output = "begin" + "x" * (2 * RESULT_LIMIT) + "end"
    assistant = make(shell=FakeShell(CommandResult(output, exit_code)))
    result = await assistant.sandbox.call("run_shell", {"command": "cat big"}, key="t1", turn_id=1)
    assert len(result.text) < RESULT_LIMIT + 200
    assert "\nbegin" in result.text
    assert result.text.endswith("end")
    assert f"at least {len(output) - RESULT_LIMIT} characters" in result.text


async def test_output_within_the_limit_is_whole(make):
    assistant = make(shell=FakeShell(CommandResult("x" * RESULT_LIMIT, 0)))
    result = await assistant.sandbox.call("run_shell", {"command": "cat"}, key="t1", turn_id=1)
    assert result.text == "exit code: 0\n" + "x" * RESULT_LIMIT


async def test_text_is_written_as_it_is(make):
    text = "строка 'с кавычками' $(и командой)\n"
    assistant = make(calls(tool_use("t1", "write_file", name="data.csv", content=text)), answer("Готово."))
    await assistant.talk(message_update(1, "Сохрани"))
    assert assistant.shell.files == {"data.csv": text.encode()}
    assert "/work/data.csv" in result_of(assistant)["content"]


@pytest.mark.parametrize(
    "call",
    [
        tool_use("t1", "run_shell", command="echo"),
        tool_use("t1", "write_file", name="a", content="b"),
        tool_use("t1", "send_file", path="a"),
    ],
    ids=lambda call: call["name"],
)
async def test_dialog_goes_on_without_the_shell(make, call):
    first = make(answer("Да."))
    await first.talk(message_update(1, "вопрос"))
    shell = FakeShell()
    shell.is_down = True
    assistant = make(calls(call), answer("Без расчёта."), shell=shell)
    await assistant.talk(message_update(2, "Посчитай"))
    assert assistant.telegram.shown[-1] == "Без расчёта."
    result = result_of(assistant)
    assert result["is_error"]
    assert "not available" in result["content"]
    # The tools do not depend on the shell: the cached beginning stays the same.
    assert assistant.model.requests[0]["tools"] == first.model.requests[0]["tools"]


@pytest.mark.parametrize("arguments", [{}, {"command": 1}, {"command": "echo", "timeout": 600}])
async def test_wrong_arguments_are_explained(make, arguments):
    assistant = make()
    result = await assistant.sandbox.call("run_shell", arguments, key="t1", turn_id=1)
    assert result.is_error
    assert "not executed" in result.text
    assert assistant.shell.commands == []


async def test_interrupted_command_is_not_repeated(db, make):
    class Crash(BaseException):
        pass

    async def crash():
        raise Crash

    call = calls(tool_use("t1", "run_shell", command="long"), tool_use("t2", "save_note", text="заметка"))
    first = make(call, shell=FakeShell(crash))
    await first.receive(message_update(1, "Посчитай"))
    with pytest.raises(Crash):
        await first.loop.run(1)
    # As if the note was interrupted as well: the memory may repeat.
    db.execute("UPDATE tool_calls SET state = 'running', result = NULL")

    second = make(answer("Прервалось."))
    await second.work()
    assert second.shell.commands == []
    assert "run it again" in result_of(second)["content"]
    assert not result_of(second, "t2")["is_error"]
    assert db.one("SELECT count(*) AS n FROM memory_notes")["n"] == 1


async def test_stop_interrupts_the_command(make):
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def endless():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    assistant = make(calls(tool_use("t1", "run_shell", command="sleep 100")), shell=FakeShell(endless))
    await assistant.receive(message_update(1, "Посчитай"))
    work = asyncio.create_task(assistant.work())
    await asyncio.wait_for(started.wait(), 5)
    await assistant.receive(message_update(2, "/stop"))
    await asyncio.wait_for(work, 5)
    assert cancelled.is_set()
    assert assistant.turns() == ["stopped"]


async def test_digest_calculates_but_sends_no_files(make):
    assistant = make(
        calls(
            tool_use("t1", "run_shell", command="echo"),
            tool_use("t2", "write_file", name="a", content="b"),
            tool_use("t3", "send_file", path="a"),
        ),
        answer(DIGEST),
    )
    await assistant.talk(message_update(1, "/digest"))
    offered = {tool["name"] for tool in assistant.model.requests[0]["tools"]}
    assert {"run_shell", "write_file"} <= offered
    assert "send_file" not in offered
    errors = [result_of(assistant, key, request=1)["is_error"] for key in ("t1", "t2", "t3")]
    assert errors == [False, False, True]
    assert assistant.telegram.of("sendDocument") == []


async def test_cut_result_is_kept_as_a_whole(db, make):
    text = "x" * (RESULT_LIMIT + 1)
    tools = FakeTools(
        reading("list_requests"),
        reading("get_request"),
        results={"list_requests": ToolResult(cut(text), full_text=text), "get_request": ToolResult("short", full_text="short")},
    )
    call = calls(tool_use("t1", "list_requests"), tool_use("t2", "get_request"))
    assistant = make(call, answer("Готово."), tools=tools)
    await assistant.talk(message_update(1, "Все заявки"))
    number = db.one("SELECT id FROM tool_calls WHERE tool_use_id = 't1'")["id"]
    assert assistant.shell.files == {f"result_{number}.txt": text.encode()}
    assert f"/work/result_{number}.txt" in result_of(assistant)["content"]
    assert result_of(assistant, "t2")["content"] == "short"


async def test_cut_result_without_the_shell(make):
    whole = ToolResult(cut("x" * (RESULT_LIMIT + 1)), full_text="x" * (RESULT_LIMIT + 1))
    assistant = make()
    assistant.shell.is_down = True
    assert await assistant.sandbox.keep_whole(whole, 1) == whole


# -- A file for the owner --


async def test_file_comes_to_the_topic_once(db, make):
    first = make(calls(tool_use("t1", "send_file", path="out/отчёт.csv", caption="Отчёт")), answer("Отправил."))
    first.shell.files["out/отчёт.csv"] = b"a;b"
    await first.talk(message_update(1, "Пришли файл", thread_id=77))
    expected = {
        "chat_id": OWNER,
        "message_thread_id": 77,
        "caption": "Отчёт",
        "parse_mode": "HTML",
        "document": ("отчёт.csv", b"a;b"),
    }
    assert first.telegram.of("sendDocument") == [expected]
    row = db.one("SELECT * FROM files")
    assert (row["name"], row["size"]) == ("отчёт.csv", 3)

    # The service restarted before the result of the call was saved; /work may be empty by then.
    second = make()
    result = await second.sandbox.call("send_file", {"path": "out/отчёт.csv"}, key="t1", turn_id=1)
    await second.outbox.flush()
    assert not result.is_error
    assert second.telegram.of("sendDocument") == []
    assert db.one("SELECT count(*) AS n FROM files")["n"] == 1


async def test_file_with_an_unknown_outcome_follows_the_outbox(make, clock):
    assistant = make()
    assistant.shell.files["a.txt"] = b"text"
    await assistant.sandbox.call("send_file", {"path": "a.txt"}, key="t1", turn_id=1)
    assistant.telegram.answer("sendDocument", httpx2.ReadTimeout("silence"))
    await assistant.outbox.flush()
    clock.advance(minutes=1)
    await assistant.outbox.flush()
    assert [call["document"] for call in assistant.telegram.of("sendDocument")] == [("a.txt", b"text")] * 2


async def test_owner_is_told_about_a_refused_file(make):
    assistant = make()
    assistant.shell.files["a.txt"] = b"text"
    await assistant.sandbox.call("send_file", {"path": "a.txt"}, key="t1", turn_id=1)
    assistant.telegram.answer("sendDocument", refusal(413, "Request Entity Too Large"))
    await assistant.outbox.flush()
    assert len(assistant.telegram.of("sendDocument")) == 1
    assert "не отправился" in assistant.telegram.shown[-1]


async def test_interrupted_sending_is_repeated_after_a_restart(make):
    class Crash(BaseException):
        pass

    async def crash(path):
        raise Crash

    shell = FakeShell()
    shell.get_file = crash
    first = make(calls(tool_use("t1", "send_file", path="a.txt")), shell=shell)
    await first.receive(message_update(1, "Пришли файл"))
    with pytest.raises(Crash):
        await first.loop.run(1)

    second = make(answer("Отправил."))
    second.shell.files["a.txt"] = b"text"
    await second.work()
    assert not result_of(second)["is_error"]
    assert [call["document"] for call in second.telegram.of("sendDocument")] == [("a.txt", b"text")]


async def test_file_with_a_refused_caption_goes_in_plain_form(make):
    assistant = make()
    assistant.shell.files["a.txt"] = b"text"
    await assistant.sandbox.call("send_file", {"path": "a.txt", "caption": "Отчёт"}, key="t1", turn_id=1)
    assistant.telegram.answer("sendDocument", refusal(400, "Bad Request: can't parse entities"))
    await assistant.outbox.flush()
    sent = assistant.telegram.of("sendDocument")
    assert [(call.get("parse_mode"), call["caption"], call["document"]) for call in sent] == [
        ("HTML", "Отчёт", ("a.txt", b"text")),
        (None, "Отчёт", ("a.txt", b"text")),
    ]


async def test_owner_is_told_when_the_copy_of_the_file_is_gone(make, tmp_path):
    assistant = make()
    assistant.shell.files["a.txt"] = b"text"
    await assistant.sandbox.call("send_file", {"path": "a.txt"}, key="t1", turn_id=1)
    for path in (tmp_path / "files").iterdir():
        path.unlink()
    await assistant.outbox.flush()
    assert assistant.telegram.of("sendDocument") == []
    assert "не отправился" in assistant.telegram.shown[-1]


@pytest.mark.parametrize("content", [None, b""], ids=["missing", "empty"])
async def test_nothing_is_sent_without_content(db, make, content):
    assistant = make()
    if content is not None:
        assistant.shell.files["a.txt"] = content
    assert (await assistant.sandbox.call("send_file", {"path": "a.txt"}, key="t1", turn_id=1)).is_error
    assert db.one("SELECT 1 FROM outbox") is None


def test_caption_is_shortened():
    message = document("stored", "a.txt", "слово " * 500)
    assert len(message.html) <= CAPTION_LIMIT
    assert json.loads(json.dumps(message.to_dict()))["document"] == {"stored_as": "stored", "name": "a.txt"}


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("/work/out/отчёт за март.xlsx", "отчёт за март.xlsx"),
        ("../../etc/passwd", "passwd"),
        ('a"b<c>:d\n.txt', "abcd.txt"),
        ("evil\u202excod.exe", "evilxcod.exe"),
        (".env", "env"),
        ("", "file"),
        ("..", "file"),
        ("a" * 300 + ".csv", "a" * 96 + ".csv"),
    ],
)
def test_name_is_cleaned(path, name):
    assert clean_name(path) == name


async def test_file_of_a_missing_topic_names_it_under_the_file(queue, assistant):
    """Telegram does not find the topic again and again: the general chat, with the label in the caption."""
    await assistant.topics.ensure_main()
    assistant.telegram.calls.clear()
    assistant.telegram.answer("sendDocument", *[refusal(400, "Bad Request: message thread not found")] * 4)
    queue("a", 4, topic_id=assistant.topics.id_of(ASSISTANT), caption="Отчёт")
    await assistant.outbox.flush()
    last = assistant.telegram.of("sendDocument")[-1]
    assert "message_thread_id" not in last
    assert (last["caption"], last["document"]) == ("<b>Помощник</b>\nОтчёт", ("a.txt", b"xxxx"))


async def test_refused_file_is_reported_in_its_topic(queue, assistant):
    await assistant.topics.ensure_main()
    topic = assistant.topics.id_of(ASSISTANT)
    assistant.telegram.answer("sendDocument", refusal(413, "Request Entity Too Large"))
    queue("a", 4, topic_id=topic)
    await assistant.outbox.flush()
    report = assistant.telegram.of("sendMessage")[-1]
    assert "a.txt" in report["text"]
    assert report["message_thread_id"] == assistant.topics.thread_of(topic)


# -- Room for files --


@pytest.fixture
def queue(db, files, outbox):
    def queue(source, size, *, topic_id=None, caption=""):
        with db.transaction():
            stored_as = files.save(f"{source}.txt", b"x" * size, source)
            outbox.put(source, document(stored_as, f"{source}.txt", caption), topic_id=topic_id)
        return stored_as

    return queue


@pytest.fixture
def outbox(assistant):
    return assistant.outbox


async def test_sent_files_make_room_for_new_ones(db, queue, outbox, tmp_path, monkeypatch):
    monkeypatch.setattr(files_module, "QUOTA", 100)
    first, second = queue("first", 40), queue("second", 40)
    await outbox.flush()
    third = queue("third", 50)
    assert on_disk(tmp_path) == {second, third}
    assert first not in on_disk(tmp_path)
    # The record of the removed file stays.
    assert [row["name"] for row in db.all("SELECT name FROM files ORDER BY id")] == ["first.txt", "second.txt", "third.txt"]


async def test_waiting_files_are_not_removed(db, queue, tmp_path, monkeypatch):
    monkeypatch.setattr(files_module, "QUOTA", 100)
    kept = {queue("first", 40), queue("second", 40)}
    with pytest.raises(FilesError):
        queue("third", 50)
    assert on_disk(tmp_path) == kept
    assert db.one("SELECT count(*) AS n FROM outbox")["n"] == 2


async def test_file_without_a_record_is_removed_first(queue, tmp_path, monkeypatch):
    monkeypatch.setattr(files_module, "QUOTA", 100)
    stored_as = queue("first", 40)
    (tmp_path / "files" / "orphan").write_bytes(b"x" * 40)
    second = queue("second", 40)
    assert on_disk(tmp_path) == {stored_as, second}


async def test_full_disk_is_an_error_of_the_tool(db, make, tmp_path, monkeypatch):
    usage = SimpleNamespace(free=files_module.MIN_FREE)
    monkeypatch.setattr(files_module.shutil, "disk_usage", lambda path: usage)
    assistant = make(calls(tool_use("t1", "send_file", path="a.txt")), answer("Нет места."))
    assistant.shell.files["a.txt"] = b"text"
    await assistant.talk(message_update(1, "Пришли файл"))
    assert "no room" in result_of(assistant)["content"]
    assert assistant.telegram.shown[-1] == "Нет места."
    assert on_disk(tmp_path) == set()
    assert db.one("SELECT 1 FROM files") is None


async def test_failed_write_leaves_nothing_behind(db, make, tmp_path, monkeypatch):
    """The disk has filled up after the check of the room."""

    def no_room(descriptor):
        raise OSError(errno.ENOSPC, "No space left on device")

    assistant = make()
    assistant.shell.files["a.txt"] = b"text"
    monkeypatch.setattr(files_module.os, "fsync", no_room)
    result = await assistant.sandbox.call("send_file", {"path": "a.txt"}, key="t1", turn_id=1)
    assert result.is_error
    assert "No space left" in result.text
    assert on_disk(tmp_path) == set()
    assert db.one("SELECT 1 FROM files") is None
    assert db.one("SELECT 1 FROM outbox") is None
