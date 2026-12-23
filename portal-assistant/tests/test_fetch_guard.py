"""The page loader: its rules, loading from a local site with DNS replaced, the server and its client."""
import asyncio
import gzip
import json
import os
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import guard
import page
import server
from portal_assistant.sandbox import fetch_client, frames, url_policy
from portal_assistant.sandbox.fetch_client import FetchClient, FetchError, FetchUnavailable

FETCH = Path(__file__).parents[1] / "fetch"
SITE, SERVER_IP = "93.184.216.34", "93.184.216.99"
HTML = {"Content-Type": "text/html; charset=utf-8"}


# -- Addresses --


@pytest.mark.parametrize(
    "url",
    [
        "ftp://site.example/",
        "file:///etc/passwd",
        "//site.example/",
        "site.example",
        "http://",
        "http://user@site.example/",
        "http://user:password@site.example/",
        "http://site.example:22/",
        "http://site.example:99999/",
        "http://site.example/a b",
        "http://site.example\\@other.example/",
        "http://site.example/\r\nHost: other.example",
        "http://site%2eexample/",
        "http://[fe80::1%25eth0]/",
        "http://[::1/",
        # Forms of 127.0.0.1 that programs read in different ways.
        "http://2130706433/",
        "http://0177.0.0.1/",
        "http://0x7f.0.0.1/",
        "http://127.1/",
        "http://site.example/" + "a" * 2000,
        # Within the limit only until it is encoded.
        "http://site.example/" + "я" * 500,
    ],
)
def test_wrong_address_is_forbidden(url):
    with pytest.raises(guard.Forbidden):
        guard.parse(url)
    with pytest.raises(url_policy.UrlRefused):
        url_policy.normalize(url)


@pytest.mark.parametrize(
    ("url", "normal"),
    [
        ("HTTP://Site.Example", "http://site.example/"),
        ("https://site.example.:443/a?b=c#d", "https://site.example/a?b=c"),
        ("http://site.example:443/", "http://site.example:443/"),
        ("https://пример.рф/путь?я", "https://xn--e1afmkfd.xn--p1ai/%D0%BF%D1%83%D1%82%D1%8C?%D1%8F"),
        ("http://[2001:4860:4860::8888]/", "http://[2001:4860:4860::8888]/"),
    ],
)
def test_loader_and_policy_read_an_address_alike(url, normal):
    assert guard.parse(url).url == normal
    assert url_policy.normalize(url) == normal


@pytest.mark.parametrize(
    "address",
    [
        "0.0.0.0",
        "10.0.0.1",
        "100.64.0.1",
        "127.0.0.1",
        "169.254.169.254",
        "172.17.0.1",
        "192.0.2.1",
        "192.168.1.1",
        "198.18.0.1",
        "224.0.0.1",
        "240.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "fc00::1",
        "fe80::1",
        "ff02::1",
        "2001:db8::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::127.0.0.1",
        "2002:7f00:1::",
        "2002:a00:1::",
        "64:ff9b::7f00:1",
        "64:ff9b::a00:1",
        "64:ff9b:1::808:808",
    ],
)
def test_closed_networks_are_not_public(address):
    assert not guard.is_public(address)


@pytest.mark.parametrize("address", [SITE, "2606:4700:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808"])
def test_ordinary_addresses_are_public(address):
    assert guard.is_public(address)


class Net:
    """DNS and the connections: every address leads to the local site."""

    def __init__(self, port):
        self.port = port
        self.names = {"site.example": [SITE], guard.SERVER_NAME: [SERVER_IP]}
        self.asked = []
        self.connected = []
        self.dead = set()
        self.connect = guard.connect

    def lookup(self, host):
        self.asked.append(host)
        found = self.names.get(host, [host] if host[-1].isdigit() or ":" in host else [])
        # A function is an answer that changes.
        return found() if callable(found) else found

    def open(self, address, port, seconds):
        self.connected.append((address, port))
        if address in self.dead:
            raise ConnectionRefusedError
        return self.connect("127.0.0.1", self.port, seconds)


class Site:
    """`pages`: path -> (status, headers, body) or a function of the handler."""

    def __init__(self):
        self.pages = {}
        self.requests = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                site.requests.append((self.path, dict(self.headers)))
                answer = site.pages[self.path]
                if callable(answer):
                    with suppress(OSError):
                        answer(self)
                    return
                status, headers, body = answer
                self.send_response(status)
                for name, value in {"Content-Length": str(len(body)), **headers}.items():
                    self.send_header(name, value)
                self.end_headers()
                with suppress(OSError):
                    self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def redirect(self, path, location, status=302):
        self.pages[path] = (status, {"Location": location}, b"")


@pytest.fixture
def site():
    site = Site()
    yield site
    site.http.shutdown()
    site.http.server_close()


@pytest.fixture
def net(site, monkeypatch):
    net = Net(site.http.server_port)
    monkeypatch.setattr(guard, "lookup", net.lookup)
    monkeypatch.setattr(guard, "connect", net.open)
    return net


def load(url, seconds=10):
    return server.load(url, time.monotonic() + seconds)


@pytest.mark.parametrize(
    "found",
    [["127.0.0.1"], [SITE, "10.0.0.1"], [SITE, "::1"], [SERVER_IP], [f"::ffff:{SERVER_IP}"], [SITE, SERVER_IP]],
)
def test_name_with_a_bad_address_is_forbidden(net, found):
    net.names["site.example"] = found
    with pytest.raises(guard.Forbidden, match="closed network"):
        load("http://site.example/")
    assert net.connected == []


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1/", "http://[::1]/", "http://[::ffff:127.0.0.1]/", f"https://{SERVER_IP}/"]
)
def test_bad_address_itself_is_forbidden(net, url):
    with pytest.raises(guard.Forbidden):
        load(url)
    assert net.connected == []


@pytest.mark.parametrize("host", ["kolberg.uz", "app.kolberg.uz", "APP.Kolberg.UZ.", "a.b.kolberg.uz"])
def test_portal_is_forbidden(net, host):
    with pytest.raises(guard.Forbidden, match="portal"):
        load(f"https://{host}/")
    assert net.asked == net.connected == []


def test_nothing_is_loaded_while_the_server_is_unknown(net):
    net.names[guard.SERVER_NAME] = []
    with pytest.raises(guard.Refused, match="cannot be checked"):
        load("http://site.example/")
    assert net.connected == []


def test_connection_goes_to_the_address_that_was_checked(net, site):
    """DNS gives a good address to the check and would give a bad one to a second question."""
    answers = [[SITE], ["127.0.0.1"]]
    net.names["site.example"] = lambda: answers.pop(0)
    site.pages["/"] = (200, HTML, b"text")
    load("http://site.example/")
    assert net.connected == [(SITE, 80)]
    assert net.asked.count("site.example") == 1
    assert site.requests[0][1]["Host"] == "site.example"


def test_next_address_is_tried(net, site):
    net.names["site.example"] = ["2606:4700:4700::1111", SITE, "93.184.216.35"]
    net.dead = {SITE}
    site.pages["/"] = (200, HTML, b"text")
    load("http://site.example/")
    assert net.connected == [(SITE, 80), ("93.184.216.35", 80)]


# -- Loading --


def test_page_becomes_text_with_links(net, site):
    site.pages["/news/"] = (
        200,
        HTML,
        """<html><head><title>Новости &amp; курсы</title><style>p {}</style></head><body>
        <script>steal()</script><h1>Курс</h1><p>Один
        доллар</p><ul><li><a href="../rate?day=1">Курс дня</a></li></ul>
        <a href="javascript:run()">Кнопка</a><a href="https://app.kolberg.uz/x">Портал</a></body></html>""".encode(),
    )
    answer, data = load("http://site.example/news/")
    assert (answer["kind"], answer["type"], answer["status"]) == ("text", "text/html", 200)
    assert answer["title"] == "Новости & курсы"
    assert answer["links"] == ["http://site.example/rate?day=1", "https://app.kolberg.uz/x"]
    text = data.decode()
    assert text.splitlines()[:3] == ["Курс", "Один доллар", "- Курс дня <http://site.example/rate?day=1>"]
    assert "steal" not in text


def test_request_carries_nothing_of_ours(net, site, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    site.pages["/a"] = (200, {**HTML, "Set-Cookie": "id=1", "Location": "/b"}, b"")
    site.redirect("/", "/a")
    site.pages["/"][1]["Set-Cookie"] = "id=2"
    load("http://site.example/")
    for _, headers in site.requests:
        assert set(headers) == {"Host", *server._HEADERS}


@pytest.mark.parametrize(
    ("body", "headers", "text"),
    [
        ("Привет".encode("cp1251"), {"Content-Type": "text/plain; charset=windows-1251"}, "Привет"),
        ("<meta charset=windows-1251>Привет".encode("cp1251"), {"Content-Type": "text/html"}, "Привет"),
        ("Привет".encode(), {"Content-Type": "text/plain; charset=unknown"}, "Привет"),
        (b'{"a": 1}', {"Content-Type": "application/json"}, '{"a": 1}'),
        (gzip.compress(b"one") + gzip.compress(b"two"), {"Content-Type": "text/plain", "Content-Encoding": "gzip"}, "onetwo"),
        (zlib.compress(b"text"), {"Content-Type": "text/plain", "Content-Encoding": "deflate"}, "text"),
    ],
)
def test_text_is_decoded(net, site, body, headers, text):
    site.pages["/"] = (200, headers, body)
    assert load("http://site.example/")[1].decode() == text


def test_file_is_given_as_it_is(net, site):
    site.pages["/files/%D0%B0.pdf"] = (200, {"Content-Type": "application/pdf"}, b"%PDF\0")
    answer, data = load("http://site.example/files/а.pdf")
    assert (answer["kind"], answer["type"], answer["name"], data) == ("file", "application/pdf", "а.pdf", b"%PDF\0")

    site.pages["/get"] = (200, {"Content-Disposition": 'attachment; filename="report.xlsx"'}, b"PK")
    assert load("http://site.example/get")[0]["name"] == "report.xlsx"


def test_large_text_is_not_parsed(net, site, monkeypatch):
    monkeypatch.setattr(server, "TEXT_LIMIT", 10)
    site.pages["/"] = (200, HTML, b"<p>" + b"a" * 20)
    assert load("http://site.example/")[0]["kind"] == "file"


@pytest.mark.parametrize("encoding", ["", "gzip"])
@pytest.mark.parametrize(("size", "is_loaded"), [(1000, True), (1001, False)])
def test_size_has_a_limit_after_unpacking(net, site, monkeypatch, encoding, size, is_loaded):
    monkeypatch.setattr(server, "FILE_LIMIT", 1000)
    body = b"\0" * size
    site.pages["/"] = (200, {"Content-Encoding": encoding}, gzip.compress(body) if encoding else body)
    if is_loaded:
        assert load("http://site.example/")[1] == body
    else:
        with pytest.raises(guard.Refused, match="larger"):
            load("http://site.example/")


def test_limit_of_the_size_is_twenty_megabytes():
    assert server.FILE_LIMIT == frames.FILE_LIMIT == 20 * 1024 * 1024
    assert server.JSON_LIMIT == frames.JSON_LIMIT
    assert server.MAX_SECONDS == fetch_client.MAX_SECONDS == 30
    assert guard.URL_CHARS == url_policy.URL_CHARS == 2000
    assert server.SOCKET == str(fetch_client.SOCKET)


@pytest.mark.parametrize(
    ("headers", "body"),
    [
        ({"Content-Length": "100"}, b"short"),
        ({"Content-Encoding": "gzip"}, gzip.compress(b"text" * 100)[:-10]),
        ({"Content-Encoding": "gzip"}, b"not gzip"),
        ({"Content-Encoding": "br"}, b"text"),
    ],
)
def test_broken_answer_is_refused(net, site, headers, body):
    def send(handler):
        handler.send_response(200)
        for name, value in headers.items():
            handler.send_header(name, value)
        handler.end_headers()
        handler.wfile.write(body)

    site.pages["/"] = send
    with pytest.raises(guard.Refused):
        load("http://site.example/")


def test_slow_site_is_left_in_time(net, site):
    """Bytes keep coming, so no single wait is long."""

    def drip(handler):
        handler.send_response(200)
        handler.end_headers()
        for _ in range(100):
            handler.wfile.write(b"a")
            handler.wfile.flush()
            time.sleep(0.05)

    site.pages["/"] = drip
    started_at = time.monotonic()
    with pytest.raises(guard.Refused, match="30 seconds"):
        load("http://site.example/", seconds=0.5)
    assert time.monotonic() - started_at < 3


# -- Redirects --


def test_redirects_are_followed_and_named(net, site):
    net.names["other.example"] = ["93.184.216.40"]
    site.redirect("/", "/next", 301)
    site.redirect("/next", "http://other.example/end", 307)
    site.pages["/end"] = (200, HTML, b"text")
    answer, _ = load("http://site.example/")
    assert answer["url"] == "http://other.example/end"
    assert answer["hops"] == ["http://site.example/next", "http://other.example/end"]
    assert net.connected == [(SITE, 80), (SITE, 80), ("93.184.216.40", 80)]


@pytest.mark.parametrize(
    "location",
    [
        "http://127.0.0.1/",
        "http://2130706433/",
        "http://[::1]/",
        f"https://{SERVER_IP}/",
        "https://app.kolberg.uz/",
        "http://closed.example/",
        "file:///etc/passwd",
        "http://user@other.example/",
        "http://site.example:22/",
    ],
)
def test_redirect_into_a_forbidden_place_is_refused(net, site, location):
    net.names["closed.example"] = ["10.0.0.1"]
    site.redirect("/", location)
    with pytest.raises(guard.Forbidden):
        load("http://site.example/")
    assert net.connected == [(SITE, 80)]


@pytest.mark.parametrize(("count", "is_loaded"), [(5, True), (6, False)])
def test_number_of_redirects_has_a_limit(net, site, count, is_loaded):
    for number in range(count):
        site.redirect(f"/{number}", f"/{number + 1}")
    site.pages[f"/{count}"] = (200, HTML, b"text")
    if is_loaded:
        assert len(load("http://site.example/0")[0]["hops"]) == 5
    else:
        with pytest.raises(guard.Refused, match="5 redirects"):
            load("http://site.example/0")


# -- TLS --


@pytest.fixture
def tls_site(site, tmp_path):
    """The site with a certificate nobody has signed."""
    key, certificate = tmp_path / "key.pem", tmp_path / "certificate.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=site.example"]
        + ["-addext", "subjectAltName=DNS:site.example", "-keyout", str(key), "-out", str(certificate)],
        check=True,
        capture_output=True,
        timeout=60,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    site.names = []
    context.sni_callback = lambda connection, name, _: site.names.append(name)
    site.http.socket = context.wrap_socket(site.http.socket, server_side=True)
    site.pages["/"] = (200, HTML, b"text")
    return certificate


def test_unknown_certificate_is_refused(net, site, tls_site):
    with pytest.raises(guard.Refused, match="certificate"):
        load("https://site.example/")
    assert site.requests == []


def test_certificate_is_checked_for_the_name_of_the_site(net, site, tls_site, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", str(tls_site))
    load("https://site.example/")
    assert site.names == ["site.example"]
    assert net.connected == [(SITE, 443)]

    net.names["other.example"] = [SITE]
    with pytest.raises(guard.Refused, match="certificate"):
        load("https://other.example/")


# -- Text of a page --


@pytest.mark.parametrize(
    ("html", "text"),
    [
        ("<p>a<br>b</p>", "a\nb"),
        ("<table><tr><td>a</td><td>b</td></tr></table>", "| a | b"),
        ("a<svg/>b", "ab"),
        ("<a href='/x'>a<a href='/y'>b", "a <http://site.example/x> b <http://site.example/y>"),
        ("<template><p>a</template>b", "b"),
        ("&lt;b&gt;", "<b>"),
    ],
)
def test_text_of_a_page(html, text):
    assert page.read(html, "http://site.example/")[1] == text


def test_links_have_a_limit_and_a_base():
    html = "<base href='http://other.example/a/'>" + "".join(f"<a href='{n}'>x</a>" for n in range(page.LINKS + 10))
    links = page.read(html, "http://site.example/")[2]
    assert len(links) == page.LINKS
    assert links[0] == "http://other.example/a/0"


def test_repeated_link_is_written_once():
    base = "http://other.example/" + "a" * 1900
    html = f"<base href='{base}'>" + "<a href=''>x</a>" * 5000
    _, text, links = page.read(html, "http://site.example/")
    assert links == [base]
    assert text.count(base) == 1
    assert len(text) < 20_000


def test_base_changes_the_same_link():
    html = "<a href='x'>a</a><base href='http://other.example/'><a href='x'>b</a>"
    assert page.read(html, "http://site.example/")[2] == ["http://site.example/x", "http://other.example/x"]


# -- Server and client --

# The real server with DNS replaced: `lookup` is its body.
PROGRAM = """
import sys, time
import guard, server
server.MAX_SECONDS, server._KILL_AFTER = {seconds}, 0.5
def lookup(host):
    {lookup}
guard.lookup = lookup
with server.Server(sys.argv[1]) as running:
    running.serve_forever()
"""


@pytest.fixture
def folder():
    """Not tmp_path: a path of a unix socket is at most 108 bytes."""
    with tempfile.TemporaryDirectory() as path:
        yield Path(path)


@pytest.fixture
def start(folder):
    processes = []

    def start(lookup, seconds=5):
        path = folder / "fetch.sock"
        program = PROGRAM.format(lookup=lookup, seconds=seconds)
        env = {**os.environ, "PYTHONPATH": str(FETCH)}
        processes.append(subprocess.Popen([sys.executable, "-c", program, str(path)], env=env))
        give_up_at = time.monotonic() + 10
        while server.ping(str(path)) != 0:
            assert processes[-1].poll() is None
            assert time.monotonic() < give_up_at
            time.sleep(0.05)
        return path

    yield start
    for process in processes:
        process.kill()
        process.wait()


async def test_refusal_reaches_the_client(start):
    path = start("return ['10.0.0.1'] if host == 'site.example' else ['93.184.216.99']")
    assert stat.S_IMODE(path.stat().st_mode) == 0o666
    with pytest.raises(FetchError, match="refused: The address leads into a closed network"):
        await FetchClient(path).open("http://site.example/")
    assert server.ping(str(path)) == 0


@pytest.mark.parametrize(
    ("request_", "error"),
    [
        ({"op": "open", "url": "http://site.example/", "headers": {"Cookie": "a=1"}}, "no such operation"),
        ({"op": "post", "url": "http://site.example/"}, "no such operation"),
        ({"op": "open", "url": ["http://site.example/"]}, "no such operation"),
        (["open", "http://site.example/"], "not an object"),
        (b"open http://site.example/", "not JSON"),
    ],
)
def test_server_does_nothing_but_open_an_address(start, request_, error):
    path = start("return []")
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(5)
        connection.connect(str(path))
        connection.sendall(frame(request_))
        answer = server.read_request(connection)
    assert not answer["ok"]
    assert error in answer["error"]


async def test_stuck_request_is_killed_and_the_server_goes_on(start):
    path = start("time.sleep(60)", seconds=0)
    with pytest.raises(FetchError, match="lost"):
        await asyncio.wait_for(FetchClient(path).open("http://site.example/"), 5)
    assert server.ping(str(path)) == 0


def frame(value):
    data = value if isinstance(value, bytes) else json.dumps(value).encode()
    return len(data).to_bytes(4) + data


@pytest.fixture
async def hostile(folder):
    """A server that answers with the given bytes and closes."""
    path = folder / "fetch.sock"
    answers = []

    async def handle(reader, writer):
        await reader.readexactly(int.from_bytes(await reader.readexactly(4)))
        writer.write(answers[0])
        with suppress(ConnectionError):
            await writer.drain()
        writer.close()

    running = await asyncio.start_unix_server(handle, path)
    yield FetchClient(path), answers
    running.close()


GOOD = {
    "ok": True, "url": "http://site.example/", "status": 200, "kind": "text", "type": "text/html", "name": "",
    "title": "", "hops": [], "links": [],
}  # fmt: skip


async def test_page_of_the_loader(hostile):
    client, answers = hostile
    answers.append(frame({**GOOD, "title": "a\0", "links": ["http://site.example/a"]}) + frame(b"text"))
    result = await client.open("http://site.example/")
    assert (result.title, result.links, result.data, result.is_text) == ("a\ufffd", ("http://site.example/a",), b"text", True)


@pytest.mark.parametrize(
    "answer",
    [
        b"",
        frame(GOOD),
        frame(GOOD) + b"\xff\xff\xff\xff",
        frame({**GOOD, "status": "200"}) + frame(b""),
        frame({**GOOD, "kind": "other"}) + frame(b""),
        frame({**GOOD, "links": [1]}) + frame(b""),
        frame({**GOOD, "hops": None}) + frame(b""),
        frame({**GOOD, "extra": 1}) + frame(b""),
    ],
)
async def test_broken_answer_of_the_loader_is_an_error(hostile, answer):
    client, answers = hostile
    answers.append(answer)
    with pytest.raises(FetchError):
        await asyncio.wait_for(client.open("http://site.example/"), 5)


async def test_missing_loader_is_unavailable(folder):
    with pytest.raises(FetchUnavailable):
        await FetchClient(folder / "missing").open("http://site.example/")
