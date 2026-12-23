"""Log redaction: keep tokens, keys, passwords and OAuth codes out of logs and stored updates.

install_log_redaction() puts a filter on the root handlers, so records of every library
(httpx2, mcp, anthropic, asyncio) pass through it, tracebacks included.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable

MASK = "***"

_OAUTH_NAMES = r"code|state|code_verifier|access_token|refresh_token|client_secret"

# Safe to apply to any text, the owner's messages included: these never match ordinary words.
_SECRET_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # Telegram bot token: "<numeric bot id>:<35-char secret>".
    (re.compile(r"(\d{5,}):[A-Za-z0-9_-]{30,}"), rf"\1:{MASK}"),
    (re.compile(r"sk-ant-[A-Za-z0-9_-]{8,}"), f"sk-ant-{MASK}"),
    # ElevenLabs key.
    (re.compile(r"\bsk_[0-9a-fA-F]{32,}"), f"sk_{MASK}"),
    # JWT: the portal's access and refresh tokens.
    (re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"), MASK),
    # Confirmation token of a portal preview: payload and three sha256 marks.
    (re.compile(r"[A-Za-z0-9_-]{16,}(?:\.[0-9a-f]{64}){3}"), MASK),
    # OAuth parameters of a URL or a form body.
    (re.compile(rf"([?&](?:{_OAUTH_NAMES})=)[^&\s\"'<>#]+"), rf"\1{MASK}"),
    (re.compile(rf"(\b(?:{_OAUTH_NAMES})=)[A-Za-z0-9._~%+/-]{{16,}}"), rf"\1{MASK}"),
)

_LOG_RULES: tuple[tuple[re.Pattern[str], str], ...] = _SECRET_RULES + (
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}"), rf"\1 {MASK}"),
    (re.compile(r"(?i)((?:xi-api-key|x-api-key)[\"']?\s*[:=,]\s*b?[\"']?)[^\s\"',)]+"), rf"\1{MASK}"),
    (re.compile(rf"([\"'](?:{_OAUTH_NAMES})[\"']\s*:\s*[\"'])[^\"']{{16,}}"), rf"\1{MASK}"),
    # user:password@ in a URL.
    (re.compile(r"(://[^/\s:@]+:)[^/\s@]+@"), rf"\1{MASK}@"),
)

# Transport loggers print request URLs at INFO: drop those lines.
QUIET_LOGGERS = ("httpx2", "httpcore2", "mcp", "client", "anthropic")

_known_secrets: set[str] = set()


def register_secrets(values: Iterable[str]) -> None:
    """Exact values to mask wherever they appear (short ones are skipped: they would mask words)."""
    _known_secrets.update(value for value in values if value and len(value) >= 8)


def _apply(text: str, rules: tuple[tuple[re.Pattern[str], str], ...]) -> str:
    for secret in _known_secrets:
        text = text.replace(secret, MASK)
    for pattern, replacement in rules:
        text = pattern.sub(replacement, text)
    return text


def redact(text: str) -> str:
    """For logs and error texts."""
    return _apply(text, _LOG_RULES)


def strip_secrets(text: str) -> str:
    """For texts that are stored: masks real secrets and OAuth parameters, leaves words alone."""
    return _apply(text, _SECRET_RULES)


class RedactingFilter(logging.Filter):
    """Masks secrets in the formatted message, the traceback and the stack; never drops records."""

    _formatter = logging.Formatter()

    def filter(self, record: logging.LogRecord) -> bool:
        # Formatted first: "Bearer %s" with a token in args is a secret only as a whole.
        try:
            message = record.getMessage()
        except (TypeError, ValueError, KeyError):
            message = f"{record.msg} {record.args}"
        record.msg = redact(message)
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = self._formatter.formatException(record.exc_info)
        if record.exc_text:
            # Formatter prints exc_text as is when it is set.
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True


_FILTER = RedactingFilter()


def install_log_redaction(secrets: Iterable[str] = ()) -> None:
    register_secrets(secrets)
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    for handler in logging.getLogger().handlers:
        if _FILTER not in handler.filters:
            handler.addFilter(_FILTER)
