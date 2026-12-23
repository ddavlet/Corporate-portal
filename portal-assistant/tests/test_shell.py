"""The server of the shell as a real process on a unix socket, and the client against a hostile one."""
import asyncio
import errno
import importlib.util
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path

import pytest

from assistant import Assistant
from fakes import FakeModel, FakeTools, answer, message_update, tool_use
from portal_assistant.sandbox import shell_client
from portal_assistant.sandbox.shell_client import CommandResult, ShellClient, ShellError, ShellUnavailable

SERVER = Path(__file__).parents[1] / "shell" / "server.py"
# The server looks for processes in /proc.
linux = pytest.mark.skipif(sys.platform != "linux", reason="the shell works on Linux only")


@pytest.fixture
def folder():
    """Not tmp_path: a path of a unix socket is at most 108 bytes."""
    with tempfile.TemporaryDirectory() as path:
        yield Path(path)


class Shell:
    def __init__(self, folder):
        self.work = folder / "work"
        self.work.mkdir()
        self.socket = folder / "shell.sock"
        self.client = ShellClient(self.socket)
        self.start()

    def _command(self, *options):
        return [sys.executable, str(SERVER), "--socket", str(self.socket), "--work", str(self.work), *options]

    def start(self):
        self.process = subprocess.Popen(self._command())
        give_up_at = time.monotonic() + 10
        while self.health() != 0:
            assert self.process.poll() is None
            assert time.monotonic() < give_up_at
            time.sleep(0.05)

    def stop(self):
        self.process.kill()
        self.process.wait()

    def health(self):
        return subprocess.run(self._command("--healthcheck"), timeout=10, check=False).returncode

    def ask(self, data):
        """What the server answers to raw bytes."""
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(10)
            connection.connect(str(self.socket))
            connection.sendall(data)
            connection.shutdown(socket.SHUT_WR)
            answer = b""
            while chunk := connection.recv(65536):
                answer += chunk
        assert int.from_bytes(answer[:4]) == len(answer) - 4
        return json.loads(answer[4:])

    def pids(self):
        file = self.work / "pids"
        return [int(line) for line in file.read_text().split()] if file.exists() else []

    async def wait_for_pids(self, count):
        async with asyncio.timeout(10):
            while len(self.pids()) < count:
                await asyncio.sleep(0.02)


@pytest.fixture
def shell(folder):
    shell = Shell(folder)
    yield shell
    shell.stop()


def frame(value):
    body = value if isinstance(value, bytes) else json.dumps(value).encode()
    return len(body).to_bytes(4) + body


def alive(pids):
    found = []
    for pid in pids:
        with suppress(ProcessLookupError):
            os.kill(pid, 0)
            found.append(pid)
    return found


def server_module():
    """The server is not a part of the package: it is loaded from its file."""
    spec = importlib.util.spec_from_file_location("shell_server", SERVER)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    return server


def test_limits_of_both_sides_are_equal():
    server = server_module()
    for name in ("JSON_LIMIT", "FILE_LIMIT", "OUTPUT_LIMIT", "MAX_SECONDS"):
        assert getattr(server, name) == getattr(shell_client, name), name
    assert str(shell_client.SOCKET) == server.SOCKET


# -- Commands --


@linux
async def test_command_returns_its_output_and_code(shell):
    result = await shell.client.run("pwd; echo problem >&2; exit 3")
    assert result == CommandResult(f"{shell.work}\nproblem\n", 3)


@linux
async def test_long_output_keeps_its_beginning_and_end(shell):
    half = shell_client.OUTPUT_LIMIT // 2
    code = f"print('a' * {half} + 'x' * 1234 + 'b' * {half}, end='')"
    output = (await shell.client.run(f'"{sys.executable}" -c "{code}"')).output
    assert output == "a" * half + "\n[... 1234 bytes are left out here ...]\n" + "b" * half


@linux
async def test_output_that_is_not_text(shell):
    assert (await shell.client.run(r"printf '\377\000ok'")).output == "\ufffd\ufffdok"


# A neighbour in the group, one in a session of its own and an orphan.
MANY = (
    "sleep 300 & echo $! >> pids; setsid sleep 300 & echo $! >> pids; "
    "(setsid sleep 300 > /dev/null 2>&1 & echo $! >> pids); echo $$ >> pids; "
)


@linux
async def test_timeout_stops_every_process(shell):
    result = await shell.client.run(MANY + "echo started; wait", 1)
    assert result == CommandResult("started\n", None)
    assert len(shell.pids()) == 4
    assert alive(shell.pids()) == []
    assert (await shell.client.run("echo next")).output == "next\n"


@linux
async def test_nothing_stays_after_a_finished_command(shell):
    result = await asyncio.wait_for(shell.client.run(MANY + "echo done"), 10)
    assert result == CommandResult("done\n", 0)
    assert len(shell.pids()) == 4
    assert alive(shell.pids()) == []


@linux
async def test_cancelled_call_stops_every_process(shell):
    call = asyncio.create_task(shell.client.run(MANY + "wait"))
    await shell.wait_for_pids(4)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    # The next command waits until the previous one is gone.
    assert (await asyncio.wait_for(shell.client.run("echo next"), 10)).output == "next\n"
    assert alive(shell.pids()) == []


@linux
async def test_one_command_at_a_time(shell):
    command = "[ ! -e busy ] || echo overlap; touch busy; sleep 0.2; rm busy"
    # Two clients: the order is kept by the server itself.
    results = await asyncio.gather(*(ShellClient(shell.socket).run(command) for _ in range(3)))
    assert [result.output for result in results] == ["", "", ""]


@linux
async def test_command_that_kills_the_server(shell):
    with pytest.raises(ShellError):
        await shell.client.run("kill -9 $PPID; sleep 5")
    shell.process.wait()
    with pytest.raises(ShellUnavailable):
        await shell.client.run("echo next")
    # The new process takes the place of the socket that is left.
    shell.start()
    assert (await shell.client.run("echo next")).output == "next\n"


@linux
@pytest.mark.parametrize(
    "command",
    [
        "rm {0}",
        "rm {0}; mkdir -p {0}/inner",
        "rm {0}; ln -s /dev/null {0}",
        "chmod 600 {0}",
        # A socket of its own in the same place.
        "rm {0}; '{1}' -c 'import socket; socket.socket(socket.AF_UNIX).bind(\"{0}\")'",
    ],
)
async def test_server_without_its_socket_gives_way_to_a_new_one(shell, command):
    with pytest.raises(ShellError):
        await shell.client.run(command.format(shell.socket, sys.executable))
    assert shell.process.wait(10) == 1
    shell.start()
    assert (await shell.client.run("echo next")).output == "next\n"


@linux
async def test_memory_of_the_server_is_closed_to_commands(shell):
    result = await shell.client.run("cat /proc/$PPID/environ")
    assert result.exit_code != 0
    assert "denied" in result.output


@linux
def test_server_stops_by_a_signal(shell):
    """Its own handler: PID 1 ignores a signal without one."""
    shell.process.terminate()
    assert shell.process.wait(10) == 0


TEMPORARY = f"'{sys.executable}' -c 'import tempfile; print(tempfile.mkstemp()[1])'"


@linux
@pytest.mark.parametrize("ending", ["", "; echo; sleep 300"], ids=["finished", "killed"])
async def test_temporary_files_are_in_the_work_folder_and_do_not_stay(shell, ending):
    result = await shell.client.run(TEMPORARY + ending, 5)
    path = Path(result.output.split()[0])
    assert path.is_relative_to(shell.work)
    assert list(shell.work.iterdir()) == []


@linux
async def test_cleaning_does_not_follow_links(shell, folder):
    (folder / "outside").mkdir()
    (folder / "outside" / "file").touch()
    await shell.client.run(f"ln -s {folder}/outside $TMPDIR/link")
    await shell.client.run(f"rmdir $TMPDIR; ln -s {folder}/outside $TMPDIR")
    assert (folder / "outside" / "file").exists()


@linux
def test_command_runs_without_a_temporary_folder(folder, monkeypatch):
    """No room for it: the command may be the one that makes room."""
    server = server_module()

    def no_room(**kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(server.tempfile, "mkdtemp", no_room)
    # It would stop the other children of the test process.
    monkeypatch.setattr(server, "stop_everything", lambda process: process.wait())
    connection, client = socket.socketpair()
    with connection, client:
        assert server.Commands(str(folder)).run(connection, "echo ok", 5) == {"ok": True, "output": "ok\n", "exit_code": 0}


def test_command_of_a_client_that_has_gone_is_not_started(folder, monkeypatch):
    """It has waited for the previous command, and nobody needs it any more."""
    server = server_module()
    started = []
    monkeypatch.setattr(server.subprocess, "Popen", lambda *args, **kwargs: started.append(args))
    connection, client = socket.socketpair()
    client.close()
    with connection:
        assert server.Commands(str(folder)).run(connection, "echo", 5) is None
    assert started == []


async def test_too_long_command_is_not_sent(folder):
    with pytest.raises(ShellError, match="write_file"):
        await ShellClient(folder / "none").run("x" * shell_client.JSON_LIMIT)


# -- Files --


def test_file_that_did_not_fit_leaves_the_previous_one(folder, monkeypatch):
    server = server_module()
    (folder / "data").write_bytes(b"old")

    def no_room(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(server.os, "replace", no_room)
    with pytest.raises(OSError, match="No space"):
        server.put_file(str(folder), "data", b"new")
    assert (folder / "data").read_bytes() == b"old"
    assert [path.name for path in folder.iterdir()] == ["data"]


@linux
async def test_files_go_both_ways(shell):
    data = bytes(range(256)) * 1000
    await shell.client.put_file("отчёт.xlsx", data)
    await shell.client.run("mkdir -p a/b; cp отчёт.xlsx a/b/copy")
    assert await shell.client.get_file("a/b/copy") == data
    assert await shell.client.get_file(f"{shell.work}/a/b/copy") == data
    await shell.client.put_file("отчёт.xlsx", b"")
    assert await shell.client.get_file("отчёт.xlsx") == b""
    assert sorted(path.name for path in shell.work.iterdir()) == ["a", "отчёт.xlsx"]


@linux
async def test_file_of_a_neighbour_command_is_taken_when_it_is_ready(shell, db, clock, tmp_path):
    (shell.work / "a.txt").write_text("old")
    calls = answer(
        tool_use("t1", "run_shell", command="printf half > a.txt; sleep 0.5; printf new > a.txt"),
        tool_use("t2", "send_file", path="a.txt"),
        stop_reason="tool_use",
    )
    model = FakeModel(calls, answer("Отправил."))
    assistant = Assistant(db, clock, tmp_path, model=model, portal=FakeTools(), shell=shell.client)
    await assistant.talk(message_update(1, "Посчитай и пришли файл"))
    assert [call["document"] for call in assistant.telegram.of("sendDocument")] == [("a.txt", b"new")]


@linux
async def test_operations_go_in_the_order_of_the_calls(shell):
    first, _, second = await asyncio.gather(
        shell.client.run("sleep 0.5; cat a.txt"),
        shell.client.put_file("a.txt", b"new"),
        shell.client.run("cat a.txt"),
    )
    assert first.exit_code == 1
    assert second.output == "new"


@linux
async def test_only_regular_files_of_the_folder_are_given(shell, folder):
    (folder / "secret").write_text("secret")
    (shell.work / "folder").mkdir()
    (shell.work / "link").symlink_to(folder / "secret")
    (shell.work / "inner").symlink_to(shell.work / "folder")
    (shell.work / "folder" / "file").write_text("text")
    (shell.work / "outer").symlink_to(folder)
    os.mkfifo(shell.work / "fifo")
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(shell.work / "socket"))
    with open(shell.work / "large", "wb") as file:
        file.truncate(shell_client.FILE_LIMIT + 1)
    refused = [
        "../secret",
        "folder/../../secret",
        str(folder / "secret"),
        f"{shell.work}/../secret",
        "/dev/zero",
        "link",
        "outer/secret",
        "inner/file",
        "fifo",
        "socket",
        "large",
        "folder",
        "missing",
        "",
        ".",
        "a\0b",
    ]
    for path in refused:
        with pytest.raises(ShellError, match="refused"):
            await asyncio.wait_for(shell.client.get_file(path), 5)
    assert await shell.client.get_file("folder/file") == b"text"


@linux
async def test_file_of_the_largest_size_is_given(shell):
    with open(shell.work / "large", "wb") as file:
        file.truncate(shell_client.FILE_LIMIT)
    assert len(await shell.client.get_file("large")) == shell_client.FILE_LIMIT


@linux
async def test_file_is_put_only_into_the_folder(shell, folder):
    (folder / "secret").write_text("secret")
    (shell.work / "link").symlink_to(folder / "secret")
    os.mkfifo(shell.work / "fifo")
    (shell.work / "folder").mkdir()
    for name in ("../secret", "folder/file", "/tmp/file", "", "..", "link", "fifo", "folder"):
        with pytest.raises(ShellError, match="refused"):
            await asyncio.wait_for(shell.client.put_file(name, b"new"), 5)
    assert (folder / "secret").read_text() == "secret"
    assert sorted(path.name for path in shell.work.iterdir()) == ["fifo", "folder", "link"]


async def test_large_file_is_not_sent(folder):
    with pytest.raises(ShellError, match="larger"):
        await ShellClient(folder / "none").put_file("a", b"x" * (shell_client.FILE_LIMIT + 1))


# -- Broken frames --


@linux
async def test_server_survives_broken_requests(shell):
    broken = [
        b"",
        b"\0\0",
        b"\xff\xff\xff\xff",
        (100).to_bytes(4) + b"{}",
        frame(b"{no"),
        frame(b"\xff\xfe"),
        frame(b"[" * 200_000),
        frame([]),
        frame({}),
        frame({"op": "format"}),
        frame({"op": ["run"]}),
        frame({"op": "run", "command": "echo"}),
        frame({"op": "run", "command": 1, "timeout": 5}),
        frame({"op": "run", "command": "echo", "timeout": True}),
        frame({"op": "run", "command": "echo", "timeout": 5, "user": "root"}),
        frame({"op": "put_file", "name": "a"}),
        frame({"op": "put_file", "name": "a"}) + b"\xff\xff\xff\xff",
        frame({"op": "put_file", "name": "a"}) + (10).to_bytes(4) + b"half",
    ]
    for data in broken:
        answer = shell.ask(data)
        assert answer["ok"] is False, data[:50]
        assert isinstance(answer["error"], str)
    assert list(shell.work.iterdir()) == []
    assert (await shell.client.run("echo next")).output == "next\n"


@linux
@pytest.mark.parametrize("seconds", [0, -1, shell_client.MAX_SECONDS + 1])
async def test_timeout_has_limits(shell, seconds):
    with pytest.raises(ShellError, match="timeout"):
        await shell.client.run("echo", seconds)


@linux
async def test_socket_is_open_to_the_brain_and_healthcheck_uses_it(shell):
    assert stat.S_IMODE(shell.socket.stat().st_mode) == 0o666
    assert shell.health() == 0
    shell.stop()
    assert shell.health() == 1


@pytest.fixture
async def hostile(folder):
    """A server that answers with the given bytes and closes, or with None: is silent."""
    path = folder / "shell.sock"
    answers = []

    async def handle(reader, writer):
        await reader.readexactly(int.from_bytes(await reader.readexactly(4)))
        if answers[0] is None:
            await reader.read()
        else:
            writer.write(answers[0])
        with suppress(ConnectionError):
            await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(handle, path)
    yield ShellClient(path), answers
    server.close()


GOOD = {"ok": True, "output": "", "exit_code": 0}


@pytest.mark.parametrize(
    "answer",
    [
        b"",
        b"\0",
        b"\xff\xff\xff\xff",
        (100).to_bytes(4) + b"{}",
        frame(b"{no"),
        frame(b"[" * 200_000),
        frame([]),
        frame({"ok": True}),
        frame({"ok": 1, "output": "", "exit_code": 0}),
        frame({**GOOD, "extra": 1}),
        frame({**GOOD, "output": ["a"]}),
        frame({**GOOD, "exit_code": "0"}),
        frame({**GOOD, "exit_code": True}),
        frame({**GOOD, "output": "x" * (shell_client.OUTPUT_LIMIT + 1000)}),
        frame({"ok": False, "error": {"text": "a"}}),
    ],
    ids=lambda value: str(value[:24]),
)
async def test_broken_answer_is_an_error(hostile, answer):
    client, answers = hostile
    answers.append(answer)
    with pytest.raises(ShellError):
        await asyncio.wait_for(client.run("echo"), 5)


@pytest.mark.parametrize("rest", [b"", b"\xff\xff\xff\xff", (10).to_bytes(4) + b"half"])
async def test_broken_file_is_an_error(hostile, rest):
    client, answers = hostile
    answers.append(frame({"ok": True}) + rest)
    with pytest.raises(ShellError):
        await asyncio.wait_for(client.get_file("a"), 5)


async def test_text_of_the_shell_can_be_stored(hostile):
    client, answers = hostile
    answers.append(frame({**GOOD, "output": "a\ud800\0b"}))
    assert (await client.run("echo")).output == "a?\ufffdb"


async def test_silent_shell_does_not_hold_the_turn(hostile, monkeypatch):
    monkeypatch.setattr(shell_client, "_IO_SECONDS", 0)
    client, answers = hostile
    answers.append(None)
    with pytest.raises(ShellError, match="in time"):
        await asyncio.wait_for(client.run("echo", 1), 5)


async def test_only_a_socket_is_connected_to(hostile, folder):
    _, answers = hostile
    answers.append(frame(GOOD))
    (folder / "file").touch()
    (folder / "link").symlink_to(folder / "shell.sock")
    for name in ("missing", "file", "link"):
        with pytest.raises(ShellUnavailable):
            await ShellClient(folder / name).run("echo")
