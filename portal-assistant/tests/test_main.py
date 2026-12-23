"""The entry point: parts are wired together, survive failures and report their health."""
import asyncio
import json
import os
import subprocess
import sys
import time
from contextlib import suppress
from itertools import count
from pathlib import Path

import httpx2
import pytest

from assistant import FakePortal
from fakes import OWNER, TOKEN, message_update, voice_update
from portal_actions import UPDATE, category
from portal_assistant import __main__ as main_module
from portal_assistant import healthcheck
from portal_assistant.config import PORTAL_MCP_URL, Config
from portal_assistant.http_client import build_http_client
from portal_assistant.portal.oauth import PortalAuth
from portal_assistant.storage.db import to_iso


@pytest.fixture
def heartbeat(tmp_path, monkeypatch):
    path = tmp_path / "heartbeat"
    monkeypatch.setattr(healthcheck, "HEARTBEAT", path)
    return path


def service_of(db, tmp_path, handler, *, speech_key=""):
    config = Config(
        telegram_token=TOKEN,
        owner_id=OWNER,
        anthropic_api_key="test-key",
        sql_user="reader",
        sql_password="test-password",
        elevenlabs_api_key=speech_key,
        data_dir=tmp_path,
        auth_dir=tmp_path,
    )
    http = build_http_client({"api.telegram.org"}, transport=httpx2.MockTransport(handler))
    model_http = build_http_client({"api.anthropic.com"}, transport=httpx2.MockTransport(handler))
    speech_http = build_http_client({"api.elevenlabs.io"}, transport=httpx2.MockTransport(handler))
    return main_module.Service(config, db, http, model_http, speech_http)


async def test_command_goes_through_the_running_service(db, tmp_path, heartbeat):
    answered = asyncio.Event()
    ids = count(1)
    updates = [[message_update(1, "/news")]]

    async def handler(request):
        method = request.url.path.rsplit("/", 1)[1]
        if method == "getUpdates":
            if not updates:
                await asyncio.Event().wait()
            return httpx2.Response(200, json={"ok": True, "result": updates.pop()})
        if method == "sendMessage" and "Что нового" in json.loads(request.content)["text"]:
            answered.set()
        number = next(ids)
        return httpx2.Response(200, json={"ok": True, "result": {"message_id": number, "message_thread_id": number}})

    task = asyncio.create_task(service_of(db, tmp_path, handler).run())
    try:
        await asyncio.wait_for(answered.wait(), 5)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    assert heartbeat.exists()


async def test_voice_goes_through_the_running_service(db, tmp_path, heartbeat):
    """Recognition and the clean-up at the provider are among the parts that run."""
    heard, deleted = asyncio.Event(), asyncio.Event()
    ids = count(1)
    updates = [[voice_update(1)]]

    async def handler(request):
        if request.url.host == "api.elevenlabs.io":
            if request.method == "DELETE":
                deleted.set()
                return httpx2.Response(200, json={})
            return httpx2.Response(200, json={"text": "Сколько заявок", "transcription_id": "tr1"})
        if request.url.host != "api.telegram.org":
            return httpx2.Response(400, json={})
        if request.url.path.startswith("/file/"):
            return httpx2.Response(200, content=b"recording")
        method = request.url.path.rsplit("/", 1)[1]
        if method == "getUpdates":
            if not updates:
                await asyncio.Event().wait()
            return httpx2.Response(200, json={"ok": True, "result": updates.pop()})
        if "Понял так" in json.dumps(json.loads(request.content), ensure_ascii=False):
            heard.set()
        number = next(ids)
        result = {"message_id": number, "message_thread_id": number, "file_path": "voice/file_1.oga"}
        return httpx2.Response(200, json={"ok": True, "result": result})

    task = asyncio.create_task(service_of(db, tmp_path, handler, speech_key="test-speech-key").run())
    try:
        async with asyncio.timeout(5):
            await heard.wait()
            await deleted.wait()
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def test_each_client_has_its_own_hosts(tmp_path, monkeypatch):
    """The host of speech recognition belongs to the last client only, which the service gets as such."""
    built, given = [], []

    def build(hosts):
        built.append((set(hosts), build_http_client(hosts)))
        return built[-1][1]

    class Fake:
        def __init__(self, config, db, *clients):
            given.extend(clients)

        async def run(self):
            pass

    monkeypatch.setattr(main_module, "build_http_client", build)
    monkeypatch.setattr(main_module, "Service", Fake)
    config = Config(
        telegram_token=TOKEN,
        owner_id=OWNER,
        anthropic_api_key="test-key",
        sql_user="reader",
        sql_password="test-password",
        data_dir=tmp_path,
        auth_dir=tmp_path,
    )
    await main_module.serve(config)
    assert given == [client for _, client in built]
    assert [hosts for hosts, _ in built[1:]] == [{"api.anthropic.com"}, {"api.elevenlabs.io"}]
    assert "api.elevenlabs.io" not in built[0][0]


async def test_running_service_returns_a_card_left_by_a_restart(db, desk, tmp_path, heartbeat):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    await desk.ask("update_request", **UPDATE)
    # The process died after the press and before the request to the portal.
    with db.transaction():
        assert desk.assistant.actions.press(desk.action())
    returned = asyncio.Event()
    ids = count(1000)

    async def handler(request):
        if request.url.path.endswith("/getUpdates"):
            await asyncio.Event().wait()
        if "До портала запрос не дошёл" in json.dumps(json.loads(request.content), ensure_ascii=False):
            returned.set()
        number = next(ids)
        return httpx2.Response(200, json={"ok": True, "result": {"message_id": number, "message_thread_id": number}})

    task = asyncio.create_task(service_of(db, tmp_path, handler).run())
    try:
        await asyncio.wait_for(returned.wait(), 5)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    assert desk.states() == ["pending"]
    assert desk.portal.executed == []


async def test_login_reminder_is_queued_once(db, clock, tmp_path):
    def no_network(request):
        raise AssertionError(request.url.host)

    (tmp_path / "portal.json").write_text(
        json.dumps(
            {
                "refresh_token": "refresh-value",
                "refreshed_at": to_iso(clock()),
                "refresh_expires_at": to_iso(clock.value.replace(day=13)),
            }
        )
    )
    service = service_of(db, tmp_path, no_network)
    service._auth = PortalAuth(PORTAL_MCP_URL, build_http_client(set()), tmp_path, now=clock)
    await service._keep_login()
    await service._keep_login()
    assert [row["dedupe_key"] for row in db.all("SELECT dedupe_key FROM outbox")] == ["login-expiry:2026-03-13:True"]


async def test_refused_login_is_reported_once(db, clock, tmp_path):
    (tmp_path / "portal.json").write_text(
        json.dumps(
            {
                "client_id": "client-1",
                "refresh_token": "refresh-value",
                "refreshed_at": to_iso(clock.value.replace(day=10)),
                "refresh_expires_at": to_iso(clock.value.replace(day=17)),
            }
        )
    )
    portal = FakePortal()
    portal.answers.append(httpx2.Response(400, json={"error": "invalid_grant"}))
    service = service_of(db, tmp_path, portal.handle)
    service._auth = PortalAuth(PORTAL_MCP_URL, portal.client(), tmp_path, now=clock)
    await service._keep_login()
    clock.advance(minutes=1)
    await service._keep_login()
    rows = db.all("SELECT dedupe_key, payload FROM outbox")
    assert len(rows) == 1
    assert rows[0]["dedupe_key"].startswith("login-lost:")
    assert json.loads(rows[0]["payload"])["buttons"][0][0]["data"] == "login"


@pytest.mark.parametrize("failure", [RuntimeError("broken"), None])
async def test_stopped_part_is_started_again(monkeypatch, failure):
    monkeypatch.setattr(main_module, "RESTART_SECONDS", 0)
    runs = []

    async def part():
        runs.append(1)
        if len(runs) == 2:
            raise asyncio.CancelledError
        if failure:
            raise failure

    with pytest.raises(asyncio.CancelledError):
        await main_module.supervise("part", part)
    assert len(runs) == 2


@pytest.mark.parametrize(("age", "code"), [(0, 0), (healthcheck.HEARTBEAT_SECONDS + 60, 1), (None, 1)])
def test_healthcheck_follows_the_heartbeat(heartbeat, age, code):
    if age is not None:
        heartbeat.touch()
        moment = time.time() - age
        os.utime(heartbeat, (moment, moment))
    assert healthcheck.healthcheck() == code


def test_healthcheck_needs_only_the_standard_library(tmp_path):
    """It is a new process every 30 seconds within the limits of the service."""
    (tmp_path / "portal_assistant_heartbeat").touch()
    result = subprocess.run(
        # -S: installed packages cannot be imported.
        [sys.executable, "-S", "-m", "portal_assistant.healthcheck"],
        cwd=Path(__file__).parents[1],
        env={**os.environ, "TMPDIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (result.returncode, result.stderr) == (0, "")
