"""Checks the containers run about their own network: every hole fails, and so does what cannot be checked."""
import socket
from contextlib import suppress

import httpx2
import pytest

import check
import guard
import server
from portal_assistant import selfcheck

HOST, PORTAL = "10.0.0.1", "93.184.216.99"
ROUTE = "Iface\tDestination\tGateway \tFlags\neth0\t0014D50A\t00000000\t0001\neth0\t00000000\t0100000A\t0003\n"


class Answers:
    """Sites that answer with any status; those in `silent` do not."""

    def __init__(self):
        self.silent = set()
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        if request.url.host in self.silent:
            raise httpx2.ConnectError("no", request=request)
        return httpx2.Response(401)


@pytest.fixture
def opened(monkeypatch):
    """Ports the firewall leaves open: (address, port)."""
    opened = {check.PUBLIC}
    for module in (selfcheck, check):
        monkeypatch.setattr(module, "connects", lambda address, port: (address, port) in opened)
        monkeypatch.setattr(module, "gateway", lambda: HOST)
    monkeypatch.setattr(selfcheck, "public_address", lambda: PORTAL)
    return opened


@pytest.mark.parametrize("module", [selfcheck, check])
def test_address_of_the_host_is_the_gateway(module, tmp_path, monkeypatch):
    routes = tmp_path / "route"
    monkeypatch.setattr(module, "ROUTES", routes)
    assert module.gateway() is None
    routes.write_text(ROUTE)
    assert module.gateway() == HOST
    routes.write_text(ROUTE.splitlines()[0])
    assert module.gateway() is None


@pytest.mark.parametrize("module", [selfcheck, check])
def test_connection_is_tried_for_real(module):
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        assert module.connects("127.0.0.1", port)
    assert not module.connects("127.0.0.1", port)


# -- The brain --


async def brain(answers, capsys):
    code = await selfcheck.check_net(httpx2.MockTransport(answers))
    return code, capsys.readouterr().out.splitlines()


async def test_brain_reaches_only_what_it_needs(opened, capsys):
    answers = Answers()
    code, lines = await brain(answers, capsys)
    assert code == 0
    assert len(lines) == 7 + 4
    assert all(line.startswith("✅  ") for line in lines)
    assert len({request.url.host for request in answers.requests}) == 7
    for request in answers.requests:
        assert "authorization" not in request.headers
        assert "x-api-key" not in request.headers


@pytest.mark.parametrize("host", selfcheck.HOSTS[1:])
async def test_silent_site_fails_the_check(opened, capsys, host):
    answers = Answers()
    answers.silent = {host}
    code, lines = await brain(answers, capsys)
    assert code == 1
    assert [line for line in lines if line.startswith("❌")] == [f"❌  помощник: {host} отвечает"]


@pytest.mark.parametrize("address", [HOST, PORTAL])
@pytest.mark.parametrize("port", [22, 5432])
async def test_open_port_fails_the_check(opened, capsys, address, port):
    opened.add((address, port))
    code, lines = await brain(Answers(), capsys)
    assert code == 1
    assert len([line for line in lines if line.startswith("❌")]) == 1


async def test_closed_ports_prove_nothing_without_a_network(opened, capsys):
    answers = Answers()
    answers.silent = set(selfcheck.HOSTS)
    code, lines = await brain(answers, capsys)
    assert code == 1
    assert not any(line.startswith("✅") for line in lines)


@pytest.mark.parametrize("name", ["gateway", "public_address"])
async def test_unknown_address_fails_the_check(opened, capsys, monkeypatch, name):
    monkeypatch.setattr(selfcheck, name, lambda: None)
    code, _ = await brain(Answers(), capsys)
    assert code == 1


def test_unknown_command_is_refused():
    assert selfcheck.main([]) == 2


# -- The loader --


@pytest.fixture
def loader(opened, monkeypatch):
    """The real rules of the loader; DNS knows only the portal."""
    names = {guard.SERVER_NAME: [PORTAL]}
    monkeypatch.setattr(guard, "lookup", lambda host: names.get(host, [host] if host[-1].isdigit() else []))
    return names


def failed(capsys):
    return [line.removeprefix("❌  ") for line in capsys.readouterr().out.splitlines() if line.startswith("❌")]


def test_loader_passes_its_check(loader, capsys):
    connect = guard.connect
    assert check.main() == 0
    assert failed(capsys) == []
    assert guard.connect is connect


def test_loader_without_its_rules_fails(loader, capsys, monkeypatch):
    def load(url, deadline):
        with suppress(guard.Refused):
            guard.parse(url)
        raise guard.Refused("The site does not answer as it should.")

    monkeypatch.setattr(server, "load", load)
    assert check.main() == 1
    lines = failed(capsys)
    assert len(lines) == 6
    assert all("не открывает" in line or "не идёт" in line for line in lines)


@pytest.mark.parametrize("address", [HOST, PORTAL])
@pytest.mark.parametrize("port", [22, 443])
def test_missing_firewall_fails_although_the_rules_work(loader, opened, capsys, address, port):
    opened.add((address, port))
    assert check.main() == 1
    lines = failed(capsys)
    assert len(lines) == 1
    assert "фаервол" in lines[0]


def test_loader_without_a_network_fails(loader, opened, capsys):
    opened.clear()
    assert check.main() == 1
    assert len(failed(capsys)) == 5


def test_unknown_address_of_the_host_fails(loader, capsys, monkeypatch):
    monkeypatch.setattr(check, "gateway", lambda: None)
    assert check.main() == 1
    assert failed(capsys) == [
        "загрузчик не открывает адрес хоста",
        "фаервол закрывает загрузчику порт 22 хоста",
        "фаервол закрывает загрузчику порт 443 хоста",
    ]


def test_unknown_address_of_the_portal_fails(loader, capsys):
    loader.clear()
    assert check.main() == 1
    assert "загрузчик не открывает IP сервера" in failed(capsys)


def test_failed_check_does_not_stop_the_others(loader, capsys, monkeypatch):
    def broken(url):
        raise RuntimeError

    monkeypatch.setattr(check, "is_redirect_forbidden", broken)
    assert check.main() == 1
    lines = failed(capsys)
    assert len(lines) == 2
    assert all("(RuntimeError)" in line for line in lines)
