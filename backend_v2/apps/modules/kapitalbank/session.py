"""Bank session storage and the automatic pause on an authorization error.

ConnectionSessionStore keeps the APILogin sid on KapitalbankConnection, encrypted like the password,
so the statement import and the payroll card sync (separate cron jobs) share one login a day.

pause_on_auth_error is called by every caller of KapitalbankClient when the bank refuses the login:
the connection is paused (paused_at, pause_reason with the bank's code and text, no secrets), its
stored sid is dropped, and the owner gets one Telegram message. Paused connections are skipped by
every run until `make kapitalbank-resume TENANT=...`, so nothing more is sent to the bank.
"""

from __future__ import annotations

import base64
import logging
from datetime import datetime
from typing import Iterable

from django.db import transaction

from apps.tenants.security import decrypt_secret, encrypt_secret

from .client import KapitalbankAuthError
from .models import KapitalbankConnection, SyncEvent

logger = logging.getLogger(__name__)

_REASON_MAX = KapitalbankConnection._meta.get_field("pause_reason").max_length


class ConnectionSessionStore:
    """SessionStore of one connection. The sid belongs to the bank login, and one login may serve
    several tenants (connections), so it is read from any connection with the same login and saved
    on all of them; every call reads the rows again (another run may have renewed or paused them)."""

    def __init__(self, connection: KapitalbankConnection):
        self._pk = connection.pk
        self._login = connection.login

    def _same_login(self):
        return KapitalbankConnection.objects.filter(login=self._login)

    def is_paused(self) -> bool:
        return KapitalbankConnection.objects.filter(pk=self._pk, paused_at__isnull=False).exists()

    def load(self, now: datetime) -> str:
        row = (
            self._same_login()
            .exclude(session_enc="")
            .filter(session_expires_at__gt=now)
            .order_by("-session_expires_at")
            .values("session_enc")
            .first()
        )
        return decrypt_secret(row["session_enc"]) if row else ""  # "" when the key changed: a new login follows

    def save(self, sid: str, expires_at: datetime) -> None:
        self._same_login().update(session_enc=encrypt_secret(sid), session_expires_at=expires_at)

    def discard(self, sid: str) -> None:
        """Forget an expired sid, unless another run has already stored a newer one."""
        with transaction.atomic():
            rows = list(self._same_login().select_for_update().exclude(session_enc="").values("pk", "session_enc"))
            stale = [row["pk"] for row in rows if decrypt_secret(row["session_enc"]) == sid]
            if stale:
                KapitalbankConnection.objects.filter(pk__in=stale).update(session_enc="", session_expires_at=None)


def connection_paused(conn_pk: int) -> bool:
    """Re-read before each day / account: a pause set while a run goes stops it at once."""
    return KapitalbankConnection.objects.filter(pk=conn_pk, paused_at__isnull=False).exists()


def credential_values(conn: KapitalbankConnection, extra: Iterable[str] = ()) -> list[str]:
    """Login, password, their Basic token and the given sids: everything that must never be shown."""
    try:
        password = conn.get_password() if conn.has_password else ""
    except Exception:
        password = ""
    values = [conn.login, password, *extra]
    if password:
        values.append(base64.b64encode(f"{conn.login}:{password}".encode()).decode())
    return [v for v in values if v]


def redact(text: str, secrets: Iterable[str]) -> str:
    for value in sorted(set(secrets), key=len, reverse=True):
        text = text.replace(value, "***")
    return text


def pause_on_auth_error(
    conn: KapitalbankConnection,
    exc: KapitalbankAuthError,
    *,
    now: datetime,
    source: str,
    secrets: Iterable[str] = (),
) -> bool:
    """Pause the connection after the bank refused its login; True when this call paused it.

    Only the call that flips paused_at from NULL records the event and alerts the owner, so parallel
    runs (statement import and payroll sync) send one message. Never raises.
    """
    hidden = credential_values(conn, secrets)
    code = exc.code
    bank_text = redact(str(exc.message), hidden)
    reason = redact(f"Банк отклонил вход (код {code if code is not None else '—'}): {bank_text}", hidden)[:_REASON_MAX]
    try:
        with transaction.atomic():
            # The refusal is about the bank login: every connection sharing it stops (16.12.2026 two
            # tenants on one login added up their wrong attempts). The row that triggered it decides.
            if not KapitalbankConnection.objects.filter(pk=conn.pk, paused_at__isnull=True).update(
                paused_at=now, pause_reason=reason, session_enc="", session_expires_at=None, updated_at=now
            ):
                paused = []
            else:
                KapitalbankConnection.objects.filter(login=conn.login, paused_at__isnull=True).update(
                    paused_at=now, pause_reason=reason, session_enc="", session_expires_at=None, updated_at=now
                )
                paused = list(
                    KapitalbankConnection.objects.filter(login=conn.login, paused_at=now)
                    .select_related("tenant")
                    .order_by("tenant_id")
                )
                for each in paused:
                    SyncEvent.objects.create(
                        tenant_id=each.tenant_id,
                        link=None,
                        kind=SyncEvent.ERROR,
                        message=f"Обмен поставлен на паузу: {reason}",
                        payload={"code": code, "stage": "auth_pause", "source": source, "error_type": type(exc).__name__},
                    )
    except Exception as save_exc:
        logger.error("kapitalbank: tenant_id=%s auth pause not saved: %s", conn.tenant_id, type(save_exc).__name__)
        return False
    if not paused:
        logger.warning("kapitalbank: tenant_id=%s login refused (code %s); already paused", conn.tenant_id, code)
        return False
    conn.paused_at, conn.pause_reason = now, reason
    logger.error(
        "kapitalbank: tenant_ids=%s login refused by the bank (code %s): exchange paused",
        [each.tenant_id for each in paused], code,
    )
    # Local import: alerts pulls in the Telegram dispatcher.
    from . import alerts as kb_alerts

    try:
        kb_alerts.notify_auth_paused(conn, [each.tenant for each in paused], code=code, message=bank_text, now=now)
    except Exception as alert_exc:
        logger.error("kapitalbank: tenant_id=%s auth pause alert failed: %s", conn.tenant_id, type(alert_exc).__name__)
    return True
