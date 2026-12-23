import base64
import json
import logging
import stat
from datetime import timedelta
from urllib.parse import parse_qs

import httpx2
import pytest

from assistant import FakePortal
from portal_assistant.log_redaction import RedactingFilter
from portal_assistant.portal import oauth as oauth_module
from portal_assistant.portal.oauth import LoginError, LoginRequired, PortalAuth, PortalUnreachable

BASE = "https://app.kolberg.uz/mcp"


def jwt(expires_at, mark):
    payload = base64.urlsafe_b64encode(json.dumps({"exp": int(expires_at.timestamp())}).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJub25l.{payload}.{mark}"


def tokens(clock, mark):
    return httpx2.Response(
        200,
        json={"access_token": f"access-{mark}", "refresh_token": jwt(clock() + timedelta(days=7), mark), "expires_in": 3600},
    )


def refused():
    return httpx2.Response(400, json={"error": "invalid_grant"})


@pytest.fixture
def portal():
    return FakePortal()


@pytest.fixture
def auth(portal, tmp_path, clock):
    return PortalAuth(BASE, portal.client(), tmp_path, now=clock)


def returned(url, code="the-code"):
    return f"http://127.0.0.1:8765/callback?code={code}&state={httpx2.URL(url).params['state']}"


async def log_in(auth, portal, clock, mark="first"):
    portal.answers.append(tokens(clock, mark))
    await auth.complete(returned(await auth.begin()))


async def test_login_with_pkce(auth, portal, clock):
    url = await auth.begin()
    params = httpx2.URL(url).params
    assert url.startswith(f"{BASE}/authorize?")
    assert params["code_challenge_method"] == "S256"
    portal.answers.append(tokens(clock, "first"))
    await auth.complete(returned(url))
    form = parse_qs(portal.requests[-1][1])
    assert form["code"] == ["the-code"]
    assert form["code_verifier"][0] not in url
    assert await auth.access_token() == "access-first"


async def test_foreign_state_is_refused(auth, portal):
    await auth.begin()
    with pytest.raises(LoginError):
        await auth.complete("http://127.0.0.1:8765/callback?code=the-code&state=other")
    with pytest.raises(LoginError):
        await auth.complete("http://127.0.0.1:8765/callback?code=the-code")
    assert [path for path, _ in portal.requests] == ["/mcp/register"]


async def test_new_link_cancels_the_old_one(auth):
    old = await auth.begin()
    await auth.begin()
    with pytest.raises(LoginError):
        await auth.complete(returned(old))


async def test_return_without_a_login(auth):
    with pytest.raises(LoginError):
        await auth.complete("http://127.0.0.1:8765/callback?code=the-code&state=x")


async def test_late_return_is_refused(auth, portal, clock):
    url = await auth.begin()
    clock.advance(minutes=11)
    with pytest.raises(LoginError):
        await auth.complete(returned(url))
    assert len(portal.requests) == 1


async def test_expired_code(auth, portal):
    url = await auth.begin()
    portal.answers.append(refused())
    with pytest.raises(LoginError):
        await auth.complete(returned(url))
    assert not auth.is_logged_in


async def test_code_can_be_sent_again_after_an_outage(auth, portal, clock):
    url = await auth.begin()
    portal.answers += [httpx2.ConnectError("no network"), tokens(clock, "first")]
    with pytest.raises(LoginError):
        await auth.complete(returned(url))
    await auth.complete(returned(url))
    assert auth.is_logged_in


async def test_access_token_is_refreshed_and_rotated(auth, portal, clock, tmp_path):
    await log_in(auth, portal, clock)
    clock.advance(minutes=59)
    portal.answers.append(tokens(clock, "second"))
    assert await auth.access_token() == "access-second"
    assert "first" in parse_qs(portal.requests[-1][1])["refresh_token"][0]

    restarted = PortalAuth(BASE, portal.client(), tmp_path, now=clock)
    clock.advance(hours=2)
    portal.answers.append(tokens(clock, "third"))
    assert await restarted.access_token() == "access-third"
    assert "second" in parse_qs(portal.requests[-1][1])["refresh_token"][0]


async def test_daily_refresh(auth, portal, clock):
    await auth.refresh_if_due()
    await log_in(auth, portal, clock)
    count = len(portal.requests)
    clock.advance(hours=23)
    await auth.refresh_if_due()
    assert len(portal.requests) == count
    clock.advance(hours=1)
    portal.answers.append(tokens(clock, "second"))
    await auth.refresh_if_due()
    assert auth.expires_at == clock() + timedelta(days=7)


async def test_warning_two_days_before_the_end(auth, portal, clock):
    assert not auth.expires_soon()
    await log_in(auth, portal, clock)
    clock.advance(days=4, hours=23)
    assert not auth.expires_soon()
    clock.advance(hours=1)
    assert auth.expires_soon()


async def test_refused_refresh_needs_a_new_login(auth, portal, clock):
    await log_in(auth, portal, clock)
    clock.advance(hours=2)
    portal.answers.append(refused())
    with pytest.raises(LoginRequired):
        await auth.access_token()
    assert not auth.is_logged_in


@pytest.mark.parametrize("answer", [httpx2.Response(502), httpx2.Response(403, text="<html>"), httpx2.ReadTimeout("silence")])
async def test_outage_keeps_the_login(auth, portal, clock, answer):
    await log_in(auth, portal, clock)
    clock.advance(hours=2)
    portal.answers.append(answer)
    with pytest.raises(PortalUnreachable):
        await auth.access_token()
    assert auth.is_logged_in


async def test_failed_write_keeps_the_token_in_memory(auth, portal, clock, tmp_path, monkeypatch):
    url = await auth.begin()

    def broken(source, target):
        raise OSError("disk is full")

    portal.answers.append(tokens(clock, "first"))
    with monkeypatch.context() as patch:
        patch.setattr(oauth_module.os, "replace", broken)
        await auth.complete(returned(url))
    assert not auth.is_saved
    # The file still has the previous state, not a half of the new one.
    assert "access_token" not in json.loads((tmp_path / "portal.json").read_text())

    assert await auth.access_token() == "access-first"
    assert auth.is_saved
    assert json.loads((tmp_path / "portal.json").read_text())["access_token"] == "access-first"


async def test_file_is_private_and_logs_are_clean(auth, portal, clock, tmp_path):
    await log_in(auth, portal, clock)
    assert stat.S_IMODE((tmp_path / "portal.json").stat().st_mode) == 0o600
    record = logging.LogRecord("any", logging.ERROR, "", 1, "token %s", ("access-first",), None)
    RedactingFilter().filter(record)
    assert "access-first" not in record.getMessage()


async def test_unreadable_file_means_a_new_login(portal, clock, tmp_path):
    (tmp_path / "portal.json").write_text("{broken")
    auth = PortalAuth(BASE, portal.client(), tmp_path, now=clock)
    with pytest.raises(LoginRequired):
        await auth.access_token()


async def test_refused_second_login_keeps_the_present_one(auth, portal, clock):
    await log_in(auth, portal, clock)
    url = await auth.begin()
    portal.answers.append(refused())
    with pytest.raises(LoginError):
        await auth.complete(returned(url))
    clock.advance(hours=2)
    portal.answers.append(tokens(clock, "second"))
    assert await auth.access_token() == "access-second"
    assert parse_qs(portal.requests[-1][1])["client_id"] == ["client-1"]


@pytest.mark.parametrize("lost_by", ["code", "refresh"])
async def test_refusal_registers_a_new_client(auth, portal, clock, lost_by):
    if lost_by == "code":
        url = await auth.begin()
        portal.answers.append(refused())
        with pytest.raises(LoginError):
            await auth.complete(returned(url))
    else:
        await log_in(auth, portal, clock)
        clock.advance(hours=2)
        portal.answers.append(refused())
        with pytest.raises(LoginRequired):
            await auth.access_token()
    await auth.begin()
    await auth.begin()
    assert [path for path, _ in portal.requests].count("/mcp/register") == 2


async def test_loss_of_the_login_is_remembered_until_a_new_one(auth, portal, clock, tmp_path):
    await log_in(auth, portal, clock)
    assert auth.lost_at is None
    clock.advance(hours=2)
    portal.answers.append(refused())
    with pytest.raises(LoginRequired):
        await auth.access_token()
    assert auth.lost_at is not None
    restarted = PortalAuth(BASE, portal.client(), tmp_path, now=clock)
    assert restarted.lost_at == auth.lost_at
    await log_in(restarted, portal, clock, "second")
    assert restarted.lost_at is None
