"""Login to the portal MCP as the owner: authorization code with PKCE, daily refresh.

The browser returns to a loopback address nobody listens on; the owner pastes that address into the
chat. Everything secret lives in one file of the auth volume, never in the database or in logs.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2

from ..log_redaction import register_secrets
from ..storage.db import from_iso, to_iso, utcnow

logger = logging.getLogger(__name__)

REDIRECT_URI = "http://127.0.0.1:8765/callback"
CLIENT_NAME = "Помощник по порталу"
SCOPE = "mcp"

# The portal accepts the login page and the code for 10 minutes.
LOGIN_TTL = timedelta(minutes=10)
ACCESS_MARGIN = timedelta(seconds=90)
REFRESH_EVERY = timedelta(hours=24)
WARN_BEFORE = timedelta(days=2)
# Used only if the refresh token does not say when it expires (portal default: 7 days).
DEFAULT_REFRESH_LIFETIME = timedelta(days=7)


class LoginError(Exception):
    """The login did not work; the text is shown to the owner."""


class LoginRequired(Exception):
    """There is no valid token: the owner has to log in."""


class PortalUnreachable(Exception):
    """The portal does not answer; the token may still be good."""


def _jwt_expiry(token: str) -> datetime | None:
    """`exp` of a JWT. The signature is not checked: the token came from the portal over TLS."""
    try:
        payload = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return datetime.fromtimestamp(int(data["exp"]), tz=utcnow().tzinfo)
    except (IndexError, KeyError, TypeError, ValueError):
        return None


class AuthFile:
    """The state of the login in one 0600 file, replaced atomically."""

    def __init__(self, directory: Path) -> None:
        self._path = directory / "portal.json"

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self._path.read_text("utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            logger.exception("the portal login file is unreadable, a new login is needed")
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, data: dict[str, Any]) -> None:
        temporary = self._path.with_suffix(".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(data, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, self._path)


class PortalAuth:
    def __init__(
        self, base_url: str, http: httpx2.AsyncClient, directory: Path, *, now: Callable[[], datetime] = utcnow
    ) -> None:
        self._base = base_url.rstrip("/")
        self._http = http
        self._file = AuthFile(directory)
        self._now = now
        self._lock = asyncio.Lock()
        self._data = self._file.load()
        self._unsaved = False
        self._remember_secrets()

    # -- State --

    @property
    def expires_at(self) -> datetime | None:
        """When the login ends if it is not refreshed; None without a login."""
        value = self._data.get("refresh_expires_at")
        return from_iso(value) if value and self._data.get("refresh_token") else None

    @property
    def is_logged_in(self) -> bool:
        expires_at = self.expires_at
        return expires_at is not None and expires_at > self._now()

    def expires_soon(self) -> bool:
        expires_at = self.expires_at
        return expires_at is not None and expires_at - self._now() <= WARN_BEFORE

    @property
    def lost_at(self) -> str | None:
        """When the portal refused the refresh token; None after a new login."""
        return self._data.get("lost_at")

    # -- Login --

    async def begin(self) -> str:
        """Address of the login page. A new call cancels the previous attempt."""
        async with self._lock:
            client_id = self._data.get("client_id")
            if not client_id or self._data.get("client_refused"):
                client_id = await self._register()
            verifier = secrets.token_urlsafe(64)
            state = secrets.token_urlsafe(32)
            register_secrets([verifier, state])
            self._data = {
                **self._data,
                "client_id": client_id,
                "client_refused": False,
                "pending": {"verifier": verifier, "state": state, "created_at": to_iso(self._now())},
            }
            self._save()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "scope": SCOPE,
        }
        return f"{self._base}/authorize?{urlencode(query)}"

    async def complete(self, returned_url: str) -> None:
        """Exchange the code from the address the owner pasted."""
        query = parse_qs(urlsplit(returned_url).query)
        async with self._lock:
            pending = self._data.get("pending")
            if not pending:
                raise LoginError("Этот вход не начат. Нажмите /login и пройдите его заново.")
            state = (query.get("state") or [""])[0]
            if not hmac.compare_digest(state.encode(), pending["state"].encode()):
                raise LoginError("Адрес не от последней ссылки для входа. Нажмите /login и откройте новую ссылку.")
            if self._now() - from_iso(pending["created_at"]) > LOGIN_TTL:
                raise LoginError("Ссылка для входа устарела. Нажмите /login ещё раз.")
            code = (query.get("code") or [""])[0]
            if not code:
                raise LoginError("Портал не выдал код входа. Нажмите /login ещё раз.")
            register_secrets([code])
            try:
                tokens = await self._token_request(
                    grant_type="authorization_code",
                    code=code,
                    redirect_uri=REDIRECT_URI,
                    code_verifier=pending["verifier"],
                )
            except LoginRequired:
                # The portal may have lost the client: the next login registers a new one. The present
                # login still needs this one for its refresh.
                self._data["client_refused"] = True
                raise LoginError("Портал не принял код: он устарел или уже использован. Нажмите /login ещё раз.") from None
            except PortalUnreachable:
                raise LoginError("Портал не отвечает. Отправьте этот же адрес ещё раз через минуту.") from None
            self._accept(tokens)

    # -- Tokens --

    async def access_token(self) -> str:
        """A token valid for at least the next minute."""
        async with self._lock:
            if self._unsaved:
                self._save()
            token = self._data.get("access_token")
            expires_at = self._data.get("access_expires_at")
            if token and expires_at and from_iso(expires_at) - self._now() > ACCESS_MARGIN:
                return token
            await self._refresh()
            return self._data["access_token"]

    async def refresh_if_due(self) -> None:
        """Once a day even without requests: the refresh token lives 7 days from its issue."""
        async with self._lock:
            if self._unsaved:
                self._save()
            refreshed_at = self._data.get("refreshed_at")
            if not self._data.get("refresh_token") or not refreshed_at:
                return
            if self._now() - from_iso(refreshed_at) >= REFRESH_EVERY:
                await self._refresh()

    async def _refresh(self) -> None:
        refresh_token = self._data.get("refresh_token")
        if not refresh_token or not self.is_logged_in:
            raise LoginRequired
        try:
            tokens = await self._token_request(grant_type="refresh_token", refresh_token=refresh_token)
        except LoginRequired:
            logger.warning("the portal refused the refresh token, a new login is needed")
            self._data = {
                **{key: self._data[key] for key in ("client_id", "pending") if key in self._data},
                "client_refused": True,
                "lost_at": to_iso(self._now()),
            }
            self._save()
            raise
        self._accept(tokens, pending=self._data.get("pending"))

    def _accept(self, tokens: dict[str, Any], *, pending: dict[str, str] | None = None) -> None:
        now = self._now()
        refresh_token = tokens.get("refresh_token") or self._data.get("refresh_token") or ""
        refresh_expires_at = _jwt_expiry(refresh_token) or now + DEFAULT_REFRESH_LIFETIME
        self._data = {
            "client_id": self._data.get("client_id"),
            "access_token": tokens["access_token"],
            "access_expires_at": to_iso(now + timedelta(seconds=int(tokens.get("expires_in") or 300))),
            "refresh_token": refresh_token,
            "refresh_expires_at": to_iso(refresh_expires_at),
            "refreshed_at": to_iso(now),
            **({"pending": pending} if pending else {}),
        }
        self._remember_secrets()
        self._save()

    def _save(self) -> None:
        """A failed write does not cancel the login: the token stays in memory, the write is repeated."""
        try:
            self._file.save(self._data)
            self._unsaved = False
        except OSError:
            self._unsaved = True
            logger.exception("the portal login is not saved, it will be lost on restart")

    @property
    def is_saved(self) -> bool:
        return not self._unsaved

    def _remember_secrets(self) -> None:
        register_secrets(str(self._data.get(key) or "") for key in ("access_token", "refresh_token"))

    # -- Requests --

    async def _register(self) -> str:
        """Dynamic client registration: a public client, PKCE instead of a secret."""
        try:
            response = await self._http.post(
                f"{self._base}/register",
                json={
                    "client_name": CLIENT_NAME,
                    "redirect_uris": [REDIRECT_URI],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "none",
                    "scope": SCOPE,
                },
            )
        except httpx2.RequestError as error:
            raise LoginError("Портал не отвечает, вход пока невозможен. Попробуйте /login позже.") from error
        client_id = _json(response).get("client_id")
        if response.status_code not in (200, 201) or not client_id:
            logger.error("client registration refused: HTTP %s", response.status_code)
            raise LoginError("Портал не разрешил подключение помощника. Попробуйте /login позже.")
        return str(client_id)

    async def _token_request(self, **form: str) -> dict[str, Any]:
        client_id = self._data.get("client_id")
        try:
            response = await self._http.post(f"{self._base}/token", data={"client_id": client_id, **form})
        except httpx2.RequestError as error:
            raise PortalUnreachable(type(error).__name__) from None
        data = _json(response)
        # Only an OAuth error ends the login: a proxy in front of the portal answers 4xx without one.
        if response.status_code in (400, 401) and data.get("error"):
            logger.warning("token request refused: %s", data["error"])
            raise LoginRequired
        if response.status_code != 200 or not data.get("access_token"):
            raise PortalUnreachable(f"HTTP {response.status_code}")
        return data


def _json(response: httpx2.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}
