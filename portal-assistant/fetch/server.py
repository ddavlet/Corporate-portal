"""Server of the page loader: opens public web pages, GET only. Standard library only.

One connection is one operation. The frames are those of shell/server.py: 4 bytes of length and the body.

  {"op": "ping"}               -> {"ok": true}
  {"op": "open", "url": str}   -> {"ok": true, "url": str, "status": int, "kind": "text" | "file", "type": str,
                                   "name": str, "title": str, "hops": [str], "links": [str]} + bytes
  any failure                  -> {"ok": false, "error": str}

`url` is the last address, `hops` are the addresses of the redirects. The bytes of a text are UTF-8, of a
page its readable text. The client is portal_assistant/sandbox/fetch_client.py.

Every request has a process of its own: a hostile page cannot hold it longer than the whole time allows,
whatever it is stuck in.
"""
from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import signal
import socket
import socketserver
import ssl
import sys
import time
import zlib
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

import guard
import page
from guard import Refused, Target

SOCKET = "/run/portal-assistant-fetch/fetch.sock"

JSON_LIMIT = 1024 * 1024
FILE_LIMIT = 20 * 1024 * 1024
# A larger text is given as a file: its parsing would not fit into the memory and the time.
TEXT_LIMIT = 3 * 1024 * 1024
MAX_SECONDS = 30
MAX_REDIRECTS = 5
# The client asks for two pages at most; one more place is for the check of health.
MAX_PROCESSES = 3

_IO_SECONDS = 30
# A dead address leaves time for the next one.
_CONNECT_SECONDS = 10
# Blocking calls look at the clock themselves; what is still busy after that is killed.
_KILL_AFTER = 2
_CHUNK = 64 * 1024
_REDIRECTS = (301, 302, 303, 307, 308)
_HTML = ("text/html", "application/xhtml+xml")
_TEXTS = ("application/json", "application/xml", "application/javascript")
_TOO_LONG = f"The page did not load in {MAX_SECONDS} seconds."
_TOO_LARGE = f"The page is larger than {FILE_LIMIT // 1024 // 1024} MB."
_CUT_OFF = "The site broke the connection in the middle of the page."
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; page-loader/1.0)",
    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
    "Accept-Language": "ru,en;q=0.8",
    "Accept-Encoding": "gzip",
    "Connection": "close",
}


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


def write_frame(connection: socket.socket, data: bytes | bytearray) -> None:
    # Apart: joined, a large file would be in the memory twice.
    connection.sendall(len(data).to_bytes(4))
    connection.sendall(data)


def read_request(connection: socket.socket) -> dict[str, Any]:
    try:
        request = json.loads(read_frame(connection, JSON_LIMIT))
    except (ValueError, RecursionError):
        raise Refused("The request is not JSON.") from None
    if not isinstance(request, dict):
        raise Refused("The request is not an object.")
    return request


# -- Loading --


def _left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise Refused(_TOO_LONG)
    return left


def _connect(target: Target, deadline: float) -> socket.socket:
    for address in guard.resolve(target):
        try:
            connection = guard.connect(address, target.port, min(_left(deadline), _CONNECT_SECONDS))
        except OSError:
            continue
        if target.scheme == "http":
            return connection
        try:
            connection.settimeout(_left(deadline))
            return ssl.create_default_context().wrap_socket(connection, server_hostname=target.host)
        except BaseException:
            connection.close()
            raise
    raise Refused(f"There is no connection to {target.host}.")


def _get(connection: socket.socket, target: Target) -> http.client.HTTPResponse:
    client = http.client.HTTPConnection(target.host, target.port)
    # Already connected to a checked address: the client itself never opens anything.
    client.auto_open = 0
    client.sock = connection
    client.putrequest("GET", target.path, skip_host=True, skip_accept_encoding=True)
    for name, value in {"Host": target.host_header, **_HEADERS}.items():
        client.putheader(name, value)
    client.endheaders()
    return client.getresponse()


class _Body:
    """What has come so far, unpacked and within the limit."""

    def __init__(self, encoding: str) -> None:
        if encoding not in ("", "identity", "gzip", "x-gzip", "deflate"):
            raise Refused("The site sent the page in an unknown compression.")
        self.data = bytearray()
        self._is_packed = encoding not in ("", "identity")
        self._unpacker: Any = None

    def add(self, chunk: bytes) -> None:
        while chunk:
            piece = self._unpack(chunk) if self._is_packed else chunk
            if len(self.data) + len(piece) > FILE_LIMIT:
                raise Refused(_TOO_LARGE)
            self.data += piece
            # A file of gzip may have several parts.
            chunk = self._unpacker.unused_data if self._is_packed and self._unpacker.eof else b""

    def _unpack(self, chunk: bytes) -> bytes:
        if self._unpacker is None or self._unpacker.eof:
            # The headers of gzip and zlib are told apart.
            self._unpacker = zlib.decompressobj(zlib.MAX_WBITS | 32)
        # One byte over the limit is enough to refuse: the rest is never unpacked.
        return self._unpacker.decompress(chunk, FILE_LIMIT - len(self.data) + 1)

    @property
    def is_whole(self) -> bool:
        return self._unpacker is None or self._unpacker.eof


def _read(response: http.client.HTTPResponse, connection: socket.socket, deadline: float) -> bytearray:
    body = _Body((response.getheader("Content-Encoding") or "").strip().lower())
    # A response that is read to its end has closed the connection.
    while not response.isclosed():
        connection.settimeout(_left(deadline))
        # At most one wait for the network, unlike read().
        chunk = response.read1(_CHUNK)
        if not chunk:
            break
        body.add(chunk)
    if response.length or not body.is_whole:
        raise Refused(_CUT_OFF)
    return body.data


def _utf8(text: str) -> str:
    """Headers are read as latin-1; what sites write there is mostly UTF-8."""
    try:
        return text.encode("latin-1").decode("utf-8")
    except UnicodeError:
        return text


def _name(response: http.client.HTTPResponse, target: Target) -> str:
    name = response.headers.get_filename() or unquote(PurePosixPath(urlsplit(target.url).path).name)
    return _utf8(name)[-200:]


def _answer(
    target: Target, hops: list[str], response: http.client.HTTPResponse, body: bytearray
) -> tuple[dict[str, Any], bytes | bytearray]:
    headers = response.headers
    # Without the header get_content_type() would answer text/plain.
    kind = headers.get_content_type() if "Content-Type" in headers else "application/octet-stream"
    is_text = kind.startswith("text/") or kind in (*_HTML, *_TEXTS) or kind.endswith(("+json", "+xml"))
    is_text = is_text and len(body) <= TEXT_LIMIT
    answer = {
        "ok": True,
        "url": target.url,
        "status": response.status,
        "kind": "text" if is_text else "file",
        "type": kind[:100],
        "name": _name(response, target),
        "title": "",
        "hops": hops,
        "links": [],
    }
    if not is_text:
        return answer, body
    text = page.decode(bytes(body), headers.get_content_charset())
    if kind in _HTML:
        answer["title"], text, answer["links"] = page.read(text, target.url)
    return answer, text.encode("utf-8", "replace")


def load(url: str, deadline: float) -> tuple[dict[str, Any], bytes | bytearray]:
    """The page with its description, or Refused."""
    target = guard.parse(url)
    hops: list[str] = []
    try:
        while True:
            connection = _connect(target, deadline)
            with connection:
                connection.settimeout(_left(deadline))
                response = _get(connection, target)
                with response:
                    location = response.getheader("Location")
                    if response.status not in _REDIRECTS or not location:
                        return _answer(target, hops, response, _read(response, connection, deadline))
            if len(hops) >= MAX_REDIRECTS:
                raise Refused(f"There are more than {MAX_REDIRECTS} redirects.")
            target = _follow(target, _utf8(location))
            hops.append(target.url)
    except TimeoutError:
        raise Refused(_TOO_LONG) from None
    except ssl.SSLCertVerificationError as error:
        raise Refused(f"The certificate of the site is not valid: {error.verify_message}.") from None
    except (http.client.HTTPException, zlib.error, OSError) as error:
        raise Refused(f"The site does not answer as it should: {type(error).__name__}.") from None


def _follow(target: Target, location: str) -> Target:
    try:
        return guard.parse(urljoin(target.url, location.strip()))
    except ValueError:
        raise Refused("The site redirects to a wrong address.") from None


# -- Server --


class Handler(socketserver.BaseRequestHandler):
    request: socket.socket

    def handle(self) -> None:
        """Runs in a process of its own. The default action of SIGALRM ends it, also inside a call that
        does not look at the clock, such as a question to DNS."""
        signal.setitimer(signal.ITIMER_REAL, MAX_SECONDS + _KILL_AFTER)
        deadline = time.monotonic() + MAX_SECONDS
        self.request.settimeout(_IO_SECONDS)
        data: bytes | bytearray | None = None
        answer: dict[str, Any]
        try:
            request = read_request(self.request)
            if request == {"op": "ping"}:
                answer = {"ok": True}
            elif set(request) == {"op", "url"} and request["op"] == "open" and isinstance(request["url"], str):
                answer, data = load(request["url"], deadline)
            else:
                raise Refused("There is no such operation.")
        except (Refused, OSError, ValueError) as error:
            text = str(error) if isinstance(error, Refused) else type(error).__name__
            answer, data = {"ok": False, "error": text}, None
        # The page is ready: the way to the client has its own time.
        signal.setitimer(signal.ITIMER_REAL, _IO_SECONDS)
        # The client may have gone.
        with contextlib.suppress(OSError):
            write_frame(self.request, json.dumps(answer).encode())
            if data is not None:
                write_frame(self.request, data)


class Server(socketserver.ForkingMixIn, socketserver.UnixStreamServer):
    max_children = MAX_PROCESSES

    def __init__(self, path: str) -> None:
        # The volume outlives the container.
        os.chmod(os.path.dirname(path), 0o755)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
        super().__init__(path, Handler)
        # The brain has another uid. Only the two containers have this volume.
        os.chmod(path, 0o666)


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
    parser.add_argument("--healthcheck", action="store_true")
    options = parser.parse_args()
    if options.healthcheck:
        return ping(options.socket)
    with Server(options.socket) as server:
        server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
