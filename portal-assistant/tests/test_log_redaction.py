import io
import logging

import pytest

from portal_assistant import log_redaction
from portal_assistant.log_redaction import RedactingFilter, install_log_redaction, redact, strip_secrets

# Every value is fake.
BOT = "AAHfakeTokenForTests_abcdefghijklmnop"
ANTHROPIC = "api03-fakeFakeFake_1234567890"
ELEVEN = "0123456789abcdef0123456789abcdef0123456789abcdef"
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJmYWtlIjoxfQ.c2lnbmF0dXJlLWZha2U"
CODE = "kq3fakeOauthCode_abcdefghijklmnopqrstuvwxyz"

# Payload and three sha256 marks, the form of a token of a portal preview.
CONFIRM = ".".join(["cGF5bG9hZC1wYXlsb2FkLXBheWxvYWQ", *["0f" * 32] * 3])

CASES = {
    "confirm_token": (f"confirm {CONFIRM} rejected", CONFIRM),
    "telegram": (f"https://api.telegram.org/bot7123456789:{BOT}/sendMessage", BOT),
    "anthropic": (f"key sk-ant-{ANTHROPIC} rejected", ANTHROPIC),
    "elevenlabs": (f"key sk_{ELEVEN} rejected", ELEVEN),
    "elevenlabs_header": ("{'xi-api-key': 'oldStyleKey123'}", "oldStyleKey123"),
    "bearer": ("Authorization: Bearer abc.DEF-123", "abc.DEF-123"),
    "basic": ("authorization: basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
    "jwt": (f"token {JWT} expired", JWT),
    "code_in_url": (f"http://127.0.0.1:8765/callback?code={CODE}&state=xyz", CODE),
    "short_state_in_url": ("http://127.0.0.1:8765/callback?code=a1b2&state=st4te", "st4te"),
    "code_in_form": (f"code={CODE}&grant_type=authorization_code", CODE),
    "refresh_in_json": ('{"refresh_token": "opaque-refresh-token-value"}', "opaque-refresh-token-value"),
    "password_in_url": ("https://user:hunter22@postgres-mcp.kolberg.uz/sse", "hunter22"),
}


@pytest.fixture
def log():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(RedactingFilter())
    logger = logging.getLogger("test.redaction")
    logger.addHandler(handler)
    logger.propagate = False
    yield logger, stream
    logger.removeHandler(handler)


@pytest.mark.parametrize("text,secret", CASES.values(), ids=CASES)
def test_secret_masked_in_message_args_and_exception(log, text, secret):
    logger, stream = log
    logger.warning(text)
    logger.warning("failed: %s", text)
    logger.warning("failed: %(error)s", {"error": ValueError(text)})
    try:
        raise RuntimeError(text)
    except RuntimeError as error:
        logger.exception("request failed: %s", error)
    output = stream.getvalue()
    assert secret not in output
    assert "RuntimeError" in output
    assert "***" in output


def test_secret_split_between_format_and_args(log):
    logger, stream = log
    logger.warning("Authorization: Bearer %s", "opaque-token-value")
    assert "opaque-token-value" not in stream.getvalue()


def test_known_secret_masked_anywhere(monkeypatch):
    monkeypatch.setattr(log_redaction, "_known_secrets", set())
    log_redaction.register_secrets(["fake-sql-password", "short"])
    assert redact("auth=fake-sql-password short") == "auth=*** short"


def test_ordinary_text_is_kept():
    text = "Basic accounting: оплата 1 000 000, code 42, state done, #1001:12"
    assert strip_secrets(text) == text
    assert strip_secrets(f"http://127.0.0.1:8765/callback?code={CODE}&state=xyz") == (
        "http://127.0.0.1:8765/callback?code=***&state=***"
    )


def test_install_covers_root_handlers_and_quiets_transport():
    root = logging.getLogger()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root.addHandler(handler)
    try:
        install_log_redaction()
        install_log_redaction()
        logging.getLogger("some.library").error(CASES["telegram"][0])
        logging.getLogger("httpx2").info("HTTP Request: POST https://api.telegram.org/x")
        assert len(handler.filters) == 1
    finally:
        root.removeHandler(handler)
    assert BOT not in stream.getvalue()
    assert "7123456789:***" in stream.getvalue()
    assert "HTTP Request" not in stream.getvalue()
