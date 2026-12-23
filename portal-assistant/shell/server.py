"""Server of the shell container: runs commands and moves files over a unix socket. Standard library only.

One connection is one operation. A frame is 4 bytes of length and the body; the limit is checked before
the body is read. The request and the answer are JSON frames, bytes of a file are a frame of their own:

  {"op": "ping"}                                  -> {"ok": true}
  {"op": "run", "command": str, "timeout": int}   -> {"ok": true, "output": str, "exit_code": int | null}
  {"op": "put_file", "name": str} + bytes         -> {"ok": true}
  {"op": "get_file", "path": str}                 -> {"ok": true} + bytes
  any failure                                     -> {"ok": false, "error": str}

exit_code null: the time is over. While a command runs, the client only waits: a closed connection
stops the command. The client is portal_assistant/sandbox/shell_client.py.

Commands have the uid of the server. In the container it is PID 1, so they cannot stop or kill it, and
when it exits, everything exits with it.
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import os
import select
import shutil
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any

SOCKET = "/run/portal-assistant-shell/shell.sock"
WORK = "/work"

JSON_LIMIT = 1024 * 1024
FILE_LIMIT = 20 * 1024 * 1024
OUTPUT_LIMIT = 100 * 1024
MAX_SECONDS = 120

_IO_SECONDS = 30
_POLL_MS = 50
_KILL_SECONDS = 5
_CHUNK = 64 * 1024
_PR_SET_DUMPABLE = 4
_PR_SET_CHILD_SUBREAPER = 36


class Refused(Exception):
    """The operation is not done; the text goes to the client."""


# -- Frames --


def read_frame(connection: socket.socket, limit: int) -> bytes:
    size = int.from_bytes(_receive(connection, 4))
    if size > limit:
        raise Refused(f"The frame is too large: {size} bytes, the limit is {limit}.")
    return _receive(connection, size)


def _receive(connection: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = connection.recv(min(_CHUNK, size - len(data)))
        if not chunk:
            raise Refused("The frame is incomplete.")
        data += chunk
    return bytes(data)


def write_frame(connection: socket.socket, data: bytes) -> None:
    connection.sendall(len(data).to_bytes(4) + data)


def read_request(connection: socket.socket) -> dict[str, Any]:
    try:
        request = json.loads(read_frame(connection, JSON_LIMIT))
    except (ValueError, RecursionError):
        raise Refused("The request is not JSON.") from None
    if not isinstance(request, dict):
        raise Refused("The request is not an object.")
    return request


_FIELDS: dict[str, dict[str, type]] = {
    "ping": {},
    "run": {"command": str, "timeout": int},
    "put_file": {"name": str},
    "get_file": {"path": str},
}


def check_request(request: dict[str, Any]) -> str:
    operation = request.get("op")
    if not isinstance(operation, str) or operation not in _FIELDS:
        raise Refused("There is no such operation.")
    fields = _FIELDS[operation]
    # Not isinstance(): True is an int as well.
    if set(request) != {"op", *fields} or any(type(request[name]) is not kind for name, kind in fields.items()):
        raise Refused(f"Wrong fields of {operation}.")
    return operation


# -- Commands --


class Output:
    """The beginning and the end of a long output."""

    def __init__(self) -> None:
        self._head = bytearray()
        self._tail = bytearray()
        self._skipped = 0

    def add(self, chunk: bytes) -> None:
        half = OUTPUT_LIMIT // 2
        room = half - len(self._head)
        self._head += chunk[:room]
        self._tail += chunk[room:]
        extra = len(self._tail) - half
        if extra > 0:
            self._skipped += extra
            del self._tail[:extra]

    def text(self) -> str:
        middle = f"\n[... {self._skipped} bytes are left out here ...]\n" if self._skipped else ""
        return self._head.decode("utf-8", "replace") + middle + self._tail.decode("utf-8", "replace")


def _prctl(option: int, value: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(option, value, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl failed")


def prepare_process() -> None:
    # Processes that leave their group and lose their parent become children of the server, so none is lost.
    _prctl(_PR_SET_CHILD_SUBREAPER, 1)
    # Commands do not get into the memory of the server.
    _prctl(_PR_SET_DUMPABLE, 0)
    # PID 1 ignores a signal without a handler, and `docker stop` would wait in vain.
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))


def _descendants() -> list[int]:
    children: dict[int, list[int]] = {}
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                line = Path("/proc", entry, "stat").read_text("utf-8", "replace")
            except OSError:
                continue
            # The name in brackets may hold anything, the state and the parent follow it.
            children.setdefault(int(line.rpartition(")")[2].split()[1]), []).append(int(entry))
    found: list[int] = []
    waiting = [os.getpid()]
    while waiting:
        own = children.get(waiting.pop(), [])
        found += own
        waiting += own
    return found


def _reap() -> bool:
    """Collect dead children. True: there are no children at all, so no descendants either."""
    try:
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        return True
    return False


def stop_everything(process: subprocess.Popen[bytes]) -> None:
    """Kill the command with all it has started, whatever group or session it is in."""
    give_up_at = time.monotonic() + _KILL_SECONDS
    while True:
        for pid in _descendants():
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        # The command itself is collected by Popen first, or its exit code would be lost.
        if process.poll() is not None and _reap():
            return
        if time.monotonic() > give_up_at:
            # The restart of the container removes what cannot be killed.
            os._exit(1)
        time.sleep(0.01)


def _is_closed(connection: socket.socket) -> bool:
    return bool(select.select([connection], [], [], 0)[0])


class Commands:
    def __init__(self, work: str) -> None:
        self._work = work
        self._one_at_a_time = threading.Lock()

    def run(self, connection: socket.socket, command: str, seconds: int) -> dict[str, Any] | None:
        """None: nobody waits for the answer any more."""
        if not 1 <= seconds <= MAX_SECONDS:
            raise Refused(f"The timeout has to be from 1 to {MAX_SECONDS} seconds.")
        with self._one_at_a_time:
            if _is_closed(connection):
                return None
            with self._temporary_folder() as variables:
                process = subprocess.Popen(
                    ["bash", "-c", command],
                    cwd=self._work,
                    env={**os.environ, "HOME": self._work, **variables},
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                assert process.stdout is not None
                with process.stdout:
                    return self._follow(connection, process, process.stdout.fileno(), time.monotonic() + seconds)

    @contextlib.contextmanager
    def _temporary_folder(self) -> Iterator[dict[str, str]]:
        """/tmp is small, and openpyxl keeps whole sheets in temporary files. A killed command leaves them behind."""
        try:
            path = tempfile.mkdtemp(prefix=".tmp-", dir=self._work)
        except OSError:
            # The command still has to run: it may be the one that makes room.
            yield {}
            return
        try:
            yield {"TMPDIR": path}
        finally:
            # Does not follow links.
            shutil.rmtree(path, ignore_errors=True)

    @staticmethod
    def _follow(
        connection: socket.socket, process: subprocess.Popen[bytes], pipe: int, deadline: float
    ) -> dict[str, Any] | None:
        output = Output()
        is_over = False
        try:
            os.set_blocking(pipe, False)
            poller = select.poll()
            poller.register(connection, select.POLLIN)
            poller.register(pipe, select.POLLIN)
            while process.poll() is None:
                ready = {descriptor for descriptor, _ in poller.poll(_POLL_MS)}
                if connection.fileno() in ready:
                    return None
                if pipe in ready:
                    chunk = os.read(pipe, _CHUNK)
                    output.add(chunk)
                    if not chunk:
                        # The command has closed its output and still works.
                        poller.unregister(pipe)
                if time.monotonic() >= deadline:
                    is_over = True
                    break
        finally:
            stop_everything(process)
        # Nobody writes any more: what is left in the pipe is the end of the output.
        with contextlib.suppress(BlockingIOError):
            while chunk := os.read(pipe, _CHUNK):
                output.add(chunk)
        return {"ok": True, "output": output.text(), "exit_code": None if is_over else process.returncode}


# -- Files --


def _open_directory(path: str, parent: int | None = None) -> int:
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


def put_file(work: str, name: str, data: bytes) -> None:
    if name in ("", ".", "..") or "/" in name:
        raise Refused("A plain file name is needed, without folders.")
    root = _open_directory(work)
    try:
        with contextlib.suppress(FileNotFoundError):
            if not stat.S_ISREG(os.stat(name, dir_fd=root, follow_symlinks=False).st_mode):
                raise Refused("There is something else under this name, not a regular file.")
        # Under its own name first: a file that did not fit does not spoil the previous one.
        temporary = f".{uuid.uuid4().hex}"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=root)
        try:
            with open(descriptor, "wb") as file:
                file.write(data)
            os.replace(temporary, name, src_dir_fd=root, dst_dir_fd=root)
        except BaseException:
            os.unlink(temporary, dir_fd=root)
            raise
    finally:
        os.close(root)


def get_file(work: str, path: str) -> bytes:
    target = PurePosixPath(path)
    if target.is_absolute():
        if not target.is_relative_to(work):
            raise Refused(f"Only files inside {work} can be taken.")
        target = target.relative_to(work)
    if not target.parts or ".." in target.parts:
        raise Refused(f"A path of a file inside {work} is needed, without '..'.")
    # Step by step: O_NOFOLLOW covers only the last part of a path.
    directory = _open_directory(work)
    try:
        for part in target.parts[:-1]:
            following = _open_directory(part, directory)
            os.close(directory)
            directory = following
        # O_NONBLOCK: opening a FIFO does not wait for its other end.
        descriptor = os.open(target.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise Refused("This is not a regular file.")
        with open(descriptor, "rb", closefd=False) as file:
            data = file.read(FILE_LIMIT + 1)
    finally:
        os.close(descriptor)
    if len(data) > FILE_LIMIT:
        raise Refused(f"The file is larger than {FILE_LIMIT // 1024 // 1024} MB.")
    return data


# -- Server --


class Handler(socketserver.BaseRequestHandler):
    server: Server
    request: socket.socket

    def handle(self) -> None:
        self.request.settimeout(_IO_SECONDS)
        data: bytes | None = None
        try:
            answer, data = self._answer()
        except Refused as error:
            answer = {"ok": False, "error": str(error)}
        except (OSError, ValueError) as error:
            answer = {"ok": False, "error": f"{type(error).__name__}: {error}"}
        if answer is None:
            return
        # The client may have gone.
        with contextlib.suppress(OSError):
            write_frame(self.request, json.dumps(answer).encode())
            if data is not None:
                write_frame(self.request, data)

    def _answer(self) -> tuple[dict[str, Any] | None, bytes | None]:
        request = read_request(self.request)
        work = self.server.work
        match check_request(request):
            case "run":
                try:
                    return self.server.commands.run(self.request, request["command"], request["timeout"]), None
                finally:
                    self.server.check_socket()
            case "put_file":
                put_file(work, request["name"], read_frame(self.request, FILE_LIMIT))
            case "get_file":
                return {"ok": True}, get_file(work, request["path"])
        return {"ok": True}, None


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path: str, work: str) -> None:
        # The volume outlives the container: a command could have left anything in place of the socket.
        os.chmod(os.path.dirname(path), 0o755)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
        super().__init__(path, Handler)
        # The brain has another uid. Only the two containers have this volume.
        os.chmod(path, 0o666)
        self._path = path
        self._place = self._look_at_place()
        self.work = work
        self.commands = Commands(work)

    def _look_at_place(self) -> list[tuple[int, int, int]]:
        found = [os.lstat(path) for path in (os.path.dirname(self._path), self._path)]
        return [(status.st_dev, status.st_ino, status.st_mode) for status in found]

    def check_socket(self) -> None:
        """A command could have removed or replaced the socket. The restart of the container puts it back."""
        with contextlib.suppress(OSError):
            if self._look_at_place() == self._place:
                return
        os._exit(1)


def ping(path: str) -> int:
    """Health of the container."""
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(5)
            connection.connect(path)
            write_frame(connection, b'{"op": "ping"}')
            return 0 if read_request(connection) == {"ok": True} else 1
    except (OSError, Refused):
        return 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", default=SOCKET)
    parser.add_argument("--work", default=WORK)
    parser.add_argument("--healthcheck", action="store_true")
    options = parser.parse_args()
    if options.healthcheck:
        return ping(options.socket)
    prepare_process()
    with Server(options.socket, options.work) as server:
        server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
