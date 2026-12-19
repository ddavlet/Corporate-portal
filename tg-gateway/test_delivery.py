"""
Unit tests for Telegram outcome classification (delivery.py) and the retry rule
of main._tg_post / main._tg_call. No network: httpx.AsyncClient is mocked.

Run:
    pytest test_delivery.py -v
"""
import asyncio
import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

os.environ.setdefault("DATABASE_URL", "")  # disables DB — log_event is a no-op

import main  # noqa: E402
from delivery import TgResult, classify_exception, classify_tg_response  # noqa: E402

BOT = "110201543:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"  # fake — never reaches Telegram
SECRET = BOT.split(":", 1)[1]


# ── Mock factories ────────────────────────────────────────────────────────────

def _resp(status: int, data: dict | None = None, text: str = ""):
    r = MagicMock()
    r.status_code = status
    r.text = text
    if data is None:
        r.json.side_effect = json.JSONDecodeError("Expecting value", text, 0)
    else:
        r.json.return_value = data
    return r


def _json_resp(status: int, body, text: str = ""):
    """Response whose JSON body is any value (list, string, null), not only an object."""
    r = MagicMock()
    r.status_code = status
    r.text = text
    r.json.return_value = body
    return r


def _client(*effects):
    """AsyncClient mock whose successive post() calls return/raise the given items."""
    m = AsyncMock()
    m.__aenter__ = AsyncMock(return_value=m)
    m.__aexit__ = AsyncMock(return_value=False)
    m.post = AsyncMock(side_effect=list(effects))
    return m


@pytest.fixture(autouse=True)
def _no_retry_delay():
    with patch("main._CONNECT_RETRY_DELAY", 0):
        yield


# ── classify_tg_response ──────────────────────────────────────────────────────

def test_ok_response_carries_message_id():
    data = {"ok": True, "result": {"message_id": 101}}
    r = classify_tg_response(200, data)
    assert r == TgResult(ok=True, outcome="ok", data=data, message_id=101)


def test_ok_response_without_message_id():
    r = classify_tg_response(200, {"ok": True, "result": True})
    assert r.ok is True
    assert r.outcome == "ok"
    assert r.message_id is None


def test_429_is_temporary_with_retry_after():
    data = {
        "ok": False, "error_code": 429,
        "description": "Too Many Requests: retry after 7",
        "parameters": {"retry_after": 7},
    }
    r = classify_tg_response(429, data)
    assert r.ok is False
    assert r.outcome == "temporary"
    assert r.error_code == 429
    assert r.retry_after == 7
    assert r.description == "Too Many Requests: retry after 7"


def test_429_without_parameters_has_no_retry_after():
    r = classify_tg_response(429, {"ok": False, "error_code": 429, "parameters": {"retry_after": "7"}})
    assert r.outcome == "temporary"
    assert r.retry_after is None


@pytest.mark.parametrize("status", [500, 502, 503])
def test_5xx_is_temporary(status):
    r = classify_tg_response(status, {"ok": False, "error_code": status, "description": "Bad Gateway"})
    assert r.outcome == "temporary"
    assert r.error_code == status
    assert r.retry_after is None


def test_status_code_used_when_body_has_no_error_code():
    r = classify_tg_response(502, {"ok": False, "description": "<html>bad gateway</html>"})
    assert r.outcome == "temporary"
    assert r.error_code == 502


@pytest.mark.parametrize("code,description", [
    (400, "Bad Request: chat not found"),
    (403, "Forbidden: bot was blocked by the user"),
    (404, "Not Found"),
    (401, "Unauthorized"),
])
def test_client_errors_are_permanent(code, description):
    r = classify_tg_response(code, {"ok": False, "error_code": code, "description": description})
    assert r.ok is False
    assert r.outcome == "permanent"
    assert r.error_code == code
    assert r.description == description
    assert r.retry_after is None


def test_error_code_in_body_wins_over_http_status():
    r = classify_tg_response(200, {"ok": False, "error_code": 403, "description": "Forbidden"})
    assert r.outcome == "permanent"
    assert r.error_code == 403


def test_other_codes_are_permanent():
    r = classify_tg_response(409, {"ok": False, "error_code": 409, "description": "Conflict"})
    assert r.outcome == "permanent"


@pytest.mark.parametrize("code", [200, 204, 302])
def test_not_ok_with_non_error_status_is_ambiguous(code):
    r = classify_tg_response(code, {"ok": False, "error_code": code, "description": "<html>proxy</html>"})
    assert r.ok is False
    assert r.outcome == "ambiguous"
    assert r.error_code == code


# ── classify_exception ────────────────────────────────────────────────────────

@pytest.mark.parametrize("exc_type", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout])
def test_connect_errors_are_temporary(exc_type):
    r = classify_exception(exc_type("boom"))
    assert r.ok is False
    assert r.outcome == "temporary"
    assert r.description == f"{exc_type.__name__}: boom"


@pytest.mark.parametrize("exc_type", [
    httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError, httpx.ReadError,
])
def test_post_send_errors_are_ambiguous(exc_type):
    r = classify_exception(exc_type("boom"))
    assert r.ok is False
    assert r.outcome == "ambiguous"


def test_exception_description_has_no_token():
    exc = httpx.ReadTimeout(f"timed out POST https://api.telegram.org/bot{BOT}/sendMessage")
    r = classify_exception(exc, BOT)
    assert SECRET not in r.description
    assert SECRET not in str(r.data)
    assert r.description.startswith("ReadTimeout: ")


def test_exception_description_masks_short_token_literally():
    short = "123:TEST"
    r = classify_exception(httpx.ConnectError(f"failed bot{short}/sendMessage"), short)
    assert short not in r.description


# ── _tg_post: retry only on connection errors ─────────────────────────────────

def test_tg_post_read_timeout_not_retried():
    m = _client(httpx.ReadTimeout("read timed out"))
    with patch("httpx.AsyncClient", return_value=m):
        with pytest.raises(httpx.ReadTimeout):
            asyncio.run(main._tg_post(BOT, "sendMessage", {"chat_id": 1, "text": "x"}))
    assert m.post.await_count == 1


def test_tg_post_write_timeout_not_retried():
    m = _client(httpx.WriteTimeout("write timed out"))
    with patch("httpx.AsyncClient", return_value=m):
        with pytest.raises(httpx.WriteTimeout):
            asyncio.run(main._tg_post(BOT, "sendMessage", {"chat_id": 1, "text": "x"}))
    assert m.post.await_count == 1


def test_tg_post_connect_error_then_success_retries_once():
    ok = {"ok": True, "result": {"message_id": 7}}
    m = _client(httpx.ConnectError("refused"), _resp(200, ok))
    with patch("httpx.AsyncClient", return_value=m):
        data = asyncio.run(main._tg_post(BOT, "sendMessage", {"chat_id": 1, "text": "x"}))
    assert data == ok
    assert m.post.await_count == 2


def test_tg_post_two_connect_errors_raise_after_two_calls():
    m = _client(httpx.ConnectError("refused"), httpx.ConnectTimeout("connect timed out"))
    with patch("httpx.AsyncClient", return_value=m):
        with pytest.raises(httpx.ConnectTimeout):
            asyncio.run(main._tg_post(BOT, "sendMessage", {"chat_id": 1, "text": "x"}))
    assert m.post.await_count == 2


def test_tg_post_non_json_502_returns_error_dict():
    html = "<html><body>502 Bad Gateway</body></html>" * 20
    m = _client(_resp(502, None, text=html))
    with patch("httpx.AsyncClient", return_value=m):
        data = asyncio.run(main._tg_post(BOT, "sendMessage", {"chat_id": 1, "text": "x"}))
    assert data == {"ok": False, "error_code": 502, "description": html[:300]}
    assert m.post.await_count == 1


@pytest.mark.parametrize("body,text", [([], "[]"), (None, "null"), ("oops", '"oops"')])
def test_tg_post_non_object_json_returns_error_dict(body, text):
    m = _client(_json_resp(502, body, text=text))
    with patch("httpx.AsyncClient", return_value=m):
        data = asyncio.run(main._tg_post(BOT, "sendMessage", {"chat_id": 1, "text": "x"}))
    assert data == {"ok": False, "error_code": 502, "description": text}


def test_tg_post_json_error_without_error_code_gets_http_status():
    m = _client(_resp(503, {"ok": False, "description": "Service Unavailable"}))
    with patch("httpx.AsyncClient", return_value=m):
        data = asyncio.run(main._tg_post(BOT, "sendMessage", {"chat_id": 1, "text": "x"}))
    assert data["error_code"] == 503
    # dispatch classifies with status_code=0, so the body alone must give "temporary"
    assert classify_tg_response(0, data).outcome == "temporary"


def test_tg_post_error_code_in_body_is_kept():
    m = _client(_resp(200, {"ok": False, "error_code": 403, "description": "Forbidden"}))
    with patch("httpx.AsyncClient", return_value=m):
        data = asyncio.run(main._tg_post(BOT, "sendMessage", {"chat_id": 1, "text": "x"}))
    assert data["error_code"] == 403


# ── _tg_call: classified result, never raises ─────────────────────────────────

def test_tg_call_read_timeout_is_ambiguous_without_exception():
    m = _client(httpx.ReadTimeout(f"timed out bot{BOT}/sendMessage"))
    with patch("httpx.AsyncClient", return_value=m):
        r = asyncio.run(main._tg_call(BOT, "sendMessage", {"chat_id": 1, "text": "x"}))
    assert isinstance(r, TgResult)
    assert r.ok is False
    assert r.outcome == "ambiguous"
    assert SECRET not in r.description
    assert m.post.await_count == 1


def test_tg_call_two_connect_errors_are_temporary():
    m = _client(httpx.ConnectError("refused"), httpx.ConnectError("refused"))
    with patch("httpx.AsyncClient", return_value=m):
        r = asyncio.run(main._tg_call(BOT, "sendMessage", {"chat_id": 1, "text": "x"}))
    assert r.outcome == "temporary"
    assert m.post.await_count == 2


def test_tg_call_429_is_temporary_with_retry_after():
    data = {"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 7}}
    m = _client(_resp(429, data))
    with patch("httpx.AsyncClient", return_value=m):
        r = asyncio.run(main._tg_call(BOT, "sendMessage", {"chat_id": 1, "text": "x"}))
    assert r.outcome == "temporary"
    assert r.retry_after == 7
    assert r.error_code == 429
    assert m.post.await_count == 1


def test_tg_call_ok_returns_message_id():
    m = _client(_resp(200, {"ok": True, "result": {"message_id": 42}}))
    with patch("httpx.AsyncClient", return_value=m):
        r = asyncio.run(main._tg_call(BOT, "sendMessage", {"chat_id": 1, "text": "x"}))
    assert r.ok is True
    assert r.outcome == "ok"
    assert r.message_id == 42


def test_tg_call_non_json_502_is_temporary():
    m = _client(_resp(502, None, text="<html>502</html>"))
    with patch("httpx.AsyncClient", return_value=m):
        r = asyncio.run(main._tg_call(BOT, "sendMessage", {"chat_id": 1, "text": "x"}))
    assert r.outcome == "temporary"
    assert r.error_code == 502


@pytest.mark.parametrize("status,body,outcome", [
    (502, [], "temporary"),
    (502, None, "temporary"),
    (200, [], "ambiguous"),
    (200, "oops", "ambiguous"),
])
def test_tg_call_non_object_json_never_raises(status, body, outcome):
    m = _client(_json_resp(status, body))
    with patch("httpx.AsyncClient", return_value=m):
        r = asyncio.run(main._tg_call(BOT, "sendMessage", {"chat_id": 1, "text": "x"}))
    assert isinstance(r, TgResult)
    assert r.ok is False
    assert r.outcome == outcome
    assert r.error_code == status


def test_tg_call_non_json_200_is_ambiguous():
    m = _client(_resp(200, None, text="<html>proxy</html>"))
    with patch("httpx.AsyncClient", return_value=m):
        r = asyncio.run(main._tg_call(BOT, "sendMessage", {"chat_id": 1, "text": "x"}))
    assert r.outcome == "ambiguous"
    assert r.error_code == 200
