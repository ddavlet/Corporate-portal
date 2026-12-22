"""Kapitalbank (KapitalAPI, docs V.4) HTTP client: GetDoc1C statements, APILogin account and client lists,
GetWorkers1C / GetZP1C payroll directories (parsed by a whitelist: no passport, INN or birth date).

Authorization (docs V.4, 1.1 APILogin): the login and password (Basic auth) are sent only to APILogin,
which returns a session id ``sid`` that lives 24 hours; every other method gets ``sid`` in its JSON body.
The sid is kept in a SessionStore (encrypted on the connection) and reused by later runs until it
expires, so the bank checks the password about once a day per login instead of in every request.
60101 "Сессия истекла" logs in again, at most once per client.

Login is fail-closed, so one bad password never turns into a series of attempts (16.12.2026 the bank
locked all logins after 5 wrong attempts sent within a second):
- any refusal of the login (an error code or HTTP 4xx from APILogin; AUTH_ERROR_CODES anywhere, but a
  60600 on a request with a sid only when its text names the login or password) raises
  KapitalbankAuthError: the callers pause the connection;
- a login that failed without the bank's verdict (network, HTTP 5xx, no sid) raises KapitalbankLoginError;
- either kills the client: every later call raises the same error without a request; a client never
  sends more than MAX_LOGINS APILogin requests, and none while its connection is paused.
"""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal
from typing import Callable, Protocol

import requests

logger = logging.getLogger(__name__)

# Main production URL since KapitalAPI docs V.4; the former m.bank24.uz:2713 host has no DNS record since 2026-12-10.
BASE_URL = "https://b2b-open-api.kapitalbank.uz/Mobile.svc"
TIMEOUT_SECONDS = 30
NETWORK_RETRIES = 2

# The bank keeps a sid for 24 h; it is renewed an hour earlier so a long run never meets the edge.
SESSION_TTL = timedelta(hours=23)
SESSION_EXPIRED_CODE = 60101  # "Сессия истекла": log in again
MAX_LOGINS = 2  # per client (one run): the first login and one renewal after 60101
# Errors of the login itself: retrying them only adds wrong attempts (5 lock the account).
# 60600 / 61003 "Не верный логин или пароль" (61003 counts attempts), 60103 "Учетная запись
# заблокирована" (seen in production, not in the docs); 61002 IP not in the bank's white list,
# 61004 SMS code required (each such call sends an SMS to the owner's phone).
AUTH_ERROR_CODES = frozenset({60600, 61003, 60103, 61002, 61004})
# 60600 is also the bank's catch-all "Что-то пошло не так": on a request with a sid (no password in
# it) only a text about the login or password is a refusal, anything else is a failure of that request.
_AMBIGUOUS_CODE = 60600
_CREDENTIAL_WORDS = ("логин", "парол")
_LOGIN_METHOD = "APILogin"
# HTTP answers of APILogin that say nothing about the credentials (no such path, timeout, rate limit):
# the client is dead for the run, but the connection is not paused.
_LOGIN_NOT_A_VERDICT = frozenset({404, 408, 429})
_JSON_HEADERS = {"Content-Type": "application/json"}

_TIYIN = Decimal(100)
_CENTS = Decimal("0.01")


class KapitalbankError(Exception):
    """Bank/API failure. Never carries credentials."""

    def __init__(self, code: int | None, message: str):
        self.code = code
        self.message = message
        super().__init__(f"Kapitalbank error {code}: {message}" if code is not None else message)


class KapitalbankStop(KapitalbankError):
    """The client is dead: no further request of this connection in this run."""


class KapitalbankAuthError(KapitalbankStop):
    """The bank refused the login (see _is_login_refusal; any error code or HTTP 4xx of APILogin):
    stop every request of this login until the owner checks the password and lifts the pause."""


class KapitalbankPausedError(KapitalbankAuthError):
    """The connection was paused (by the owner or by another run) before this client logged in."""


class KapitalbankLoginError(KapitalbankStop):
    """APILogin failed without the bank's verdict (network, HTTP 5xx, no sid): no new login this run."""


class SessionStore(Protocol):
    """Where the sid lives between runs (session.ConnectionSessionStore keeps it per bank login)."""

    def is_paused(self) -> bool: ...

    def load(self, now: datetime) -> str: ...

    def save(self, sid: str, expires_at: datetime) -> None: ...

    def discard(self, sid: str) -> None: ...


@dataclass(frozen=True)
class StatementDoc:
    general_id: str
    b2_id: str
    num: str
    ddate: date
    vdate: date
    acc_dt: str
    acc_ct: str
    name_dt: str
    name_ct: str
    inn_dt: str
    inn_ct: str
    mfo_dt: str
    mfo_ct: str
    purpose: str
    dtype: str
    amount: Decimal
    state: int
    dir: int


@dataclass(frozen=True)
class Statement:
    docs: list[StatementDoc]
    saldo_in: Decimal
    saldo_out: Decimal | None  # None when the bank omits it or sends null: never compare as 0
    total_debit: Decimal
    total_credit: Decimal
    fin: bool
    oper_day: date | None


@dataclass(frozen=True)
class BankListedAccount:
    account_no: str
    branch: str
    name: str
    currency: str
    state_name: str
    balance: Decimal


@dataclass(frozen=True)
class BankClient:
    """An organisation of the bank login (APILogin ``clients[]``) and its payroll transit accounts."""

    client_id: str
    branch: str
    payroll_accounts: tuple[tuple[str, str], ...]  # (account_no, branch) from zp_accs / zp_humo_accs / zp_upi_accs


@dataclass(frozen=True)
class BankWorker:
    """GetWorkers1C row: only the fields the portal keeps (passport, INN, birth date are dropped)."""

    employee_id: str
    account_no: str
    full_name: str
    masked_card: str
    branch: str


@dataclass(frozen=True)
class BankPayrollSheetRow:
    """GetZP1C ``documents[]`` row flattened with its sheet (ведомость)."""

    sheet_name: str
    sheet_date: date | None
    employee_id: str
    account_no: str
    full_name: str
    amount: Decimal


_PAYROLL_ACCOUNT_FIELDS = ("zp_accs", "zp_humo_accs", "zp_upi_accs")
_CARD_DIGITS_RE = re.compile(r"\d")


def mask_card(value) -> str:
    """Keep a bank-masked card (8600********7777) as is; mask a full card number the same way."""
    raw = _s(value).strip()
    if not raw or "*" in raw:
        return raw[:32]
    digits = "".join(_CARD_DIGITS_RE.findall(raw))
    if len(digits) < 12:
        return ""
    return (digits[:4] + "*" * (len(digits) - 8) + digits[-4:])[:32]


def _money(tiyin) -> Decimal:
    return (Decimal(int(tiyin or 0)) / _TIYIN).quantize(_CENTS)


def _parse_date(value) -> date | None:
    if not value:
        return None
    return datetime.strptime(str(value), "%d.%m.%Y").date()


def _parse_date_loose(value) -> date | None:
    """GetZP1C ``date_oper`` may carry a time part; an unparsable value is dropped, not raised."""
    try:
        return _parse_date(_s(value).strip()[:10])
    except ValueError:
        return None


def _s(value) -> str:
    return "" if value is None else str(value)


def _code(value, width: int) -> str:
    """APILogin returns branch (МФО) and currency as numbers (1158, 0); restore the leading zeros
    ("01158", "000") the statement API, n8n and the portal accounts use."""
    raw = _s(value).strip()
    return raw.zfill(width) if raw.isdigit() else raw


def _client_id_param(client_id: str):
    """The bank expects client_id as a number (APILogin returns it as one)."""
    return int(client_id) if str(client_id).isdigit() else client_id


def _result_list(payload: dict) -> list[dict]:
    result = payload.get("result") if isinstance(payload, dict) else None
    return [row for row in result if isinstance(row, dict)] if isinstance(result, list) else []


def _is_login_refusal(method: str, code: object, message: str) -> bool:
    if code not in AUTH_ERROR_CODES:
        return False
    if method == _LOGIN_METHOD or code != _AMBIGUOUS_CODE:
        return True
    return any(word in message.lower() for word in _CREDENTIAL_WORDS)


class KapitalbankClient:
    def __init__(
        self,
        login: str,
        password: str,
        *,
        session: requests.Session | None = None,
        session_store: SessionStore | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        token = base64.b64encode(f"{login}:{password}".encode()).decode()
        self._login_headers = {**_JSON_HEADERS, "Authorization": f"Basic {token}"}
        self._session = session or requests.Session()
        self._store = session_store
        self._clock = clock or (lambda: datetime.now(dt_timezone.utc))
        self._sid = ""
        self._login_result: dict | None = None
        self._relogged = False
        self._stop: KapitalbankStop | None = None
        self.logins = 0  # APILogin requests sent by this client (each one is a password check)
        self.sids: set[str] = set()  # every sid seen, for redaction by the callers

    @property
    def stopped(self) -> KapitalbankStop | None:
        return self._stop

    # ── transport ──────────────────────────────────────────────────────────────────────────

    def _post(self, method: str, body: dict, headers: dict, *, retries: int, log_ctx: str = "") -> dict:
        url = f"{BASE_URL}/{method}"
        last: KapitalbankError | None = None
        for attempt in range(retries + 1):
            try:
                resp = self._session.post(url, json=body, headers=headers, timeout=TIMEOUT_SECONDS)
            except (requests.ConnectionError, requests.Timeout) as exc:
                last = KapitalbankError(None, f"Network error: {type(exc).__name__}")
                logger.warning("kapitalbank %s %s network error (attempt %s)", method, log_ctx, attempt + 1)
                continue
            status = resp.status_code
            if status >= 500:
                last = KapitalbankError(None, f"HTTP {status}")
                logger.warning("kapitalbank %s %s HTTP %s (attempt %s)", method, log_ctx, status, attempt + 1)
                continue
            if status >= 400:
                logger.warning("kapitalbank %s %s HTTP %s", method, log_ctx, status)
                if method == _LOGIN_METHOD:
                    if status in _LOGIN_NOT_A_VERDICT:
                        raise self._dead(KapitalbankLoginError(None, f"Вход в банк не удался: HTTP {status}"))
                    raise self._dead(KapitalbankAuthError(None, f"HTTP {status}"))
                raise KapitalbankError(None, f"HTTP {status}")
            try:
                payload = resp.json()
            except ValueError:
                raise KapitalbankError(None, "Invalid JSON in response") from None
            error = payload.get("error") if isinstance(payload, dict) else None
            if error:
                code = error.get("code")
                if code != 0:
                    logger.warning("kapitalbank %s %s error code %s", method, log_ctx, code)
                    message = _s(error.get("message"))
                    if _is_login_refusal(method, code, message):
                        raise self._dead(KapitalbankAuthError(code, message))
                    raise KapitalbankError(code, message)
            return payload
        assert last is not None
        raise last

    def _dead(self, exc: KapitalbankStop) -> KapitalbankStop:
        if self._stop is None:
            self._stop = exc
            self._sid = ""
        return exc

    def _check_alive(self) -> None:
        if self._stop is not None:
            raise self._stop

    # ── session ────────────────────────────────────────────────────────────────────────────

    def _login(self) -> dict:
        """One APILogin: the only request with the password. No retry: a repeated wrong login is
        exactly what locks the account, and the next scheduled run tries again anyway."""
        self._check_alive()
        if self._store is not None and self._store.is_paused():
            raise self._dead(KapitalbankPausedError(None, "Обмен по подключению на паузе"))
        if self.logins >= MAX_LOGINS:
            raise self._dead(KapitalbankLoginError(None, "Лимит входов в банк за прогон исчерпан"))
        self.logins += 1
        try:
            payload = self._post(_LOGIN_METHOD, {}, self._login_headers, retries=0, log_ctx="login")
        except KapitalbankStop:
            raise
        except KapitalbankError as exc:
            if exc.code is not None:
                # Any error code of the login itself is the bank's verdict on it: never try it again.
                raise self._dead(KapitalbankAuthError(exc.code, exc.message)) from None
            raise self._dead(KapitalbankLoginError(None, f"Вход в банк не удался: {exc.message}")) from None
        result = payload.get("result") if isinstance(payload, dict) else None
        result = result if isinstance(result, dict) else {}
        sid = _s(result.get("sid")).strip()
        if not sid:
            raise self._dead(KapitalbankLoginError(None, "Банк не вернул сессию (sid) на вход"))
        self._sid = sid
        self.sids.add(sid)
        self._login_result = result
        if self._store is not None:
            self._store.save(sid, self._clock() + SESSION_TTL)
        return result

    def _ensure_sid(self) -> None:
        if self._sid:
            return
        if self._store is not None:
            stored = self._store.load(self._clock())
            if stored:
                self._sid = stored
                self.sids.add(stored)
                return
        self._login()

    def _renew_sid(self) -> None:
        """After 60101: a sid another run has just saved is taken first; otherwise one new login."""
        expired, self._sid = self._sid, ""
        if self._store is not None:
            self._store.discard(expired)
            stored = self._store.load(self._clock())
            if stored and stored != expired:
                self._sid = stored
                self.sids.add(stored)
                return
        if self._relogged:
            raise KapitalbankError(SESSION_EXPIRED_CODE, "Сессия банка истекла повторно: вход в этом прогоне уже был")
        self._relogged = True
        self._login()

    def _call(self, method: str, body: dict, *, log_ctx: str = "") -> dict:
        self._check_alive()
        self._ensure_sid()
        try:
            return self._post(method, {**body, "sid": self._sid}, _JSON_HEADERS, retries=NETWORK_RETRIES, log_ctx=log_ctx)
        except KapitalbankError as exc:
            if exc.code != SESSION_EXPIRED_CODE or isinstance(exc, KapitalbankStop):
                raise
        self._renew_sid()
        return self._post(method, {**body, "sid": self._sid}, _JSON_HEADERS, retries=NETWORK_RETRIES, log_ctx=log_ctx)

    def _login_data(self) -> dict:
        """APILogin result (organisations and accounts) of this client's login; logs in when the
        client works on a stored sid, since only APILogin returns the lists."""
        self._check_alive()
        return self._login_result if self._login_result is not None else self._login()

    def get_statement(self, *, account_no: str, branch: str, day: date) -> Statement:
        body = {"branch": branch, "account": account_no, "date": day.strftime("%d.%m.%Y")}
        payload = self._call("GetDoc1C", body, log_ctx=f"account={account_no}")
        result = payload.get("result") or {}
        docs = [
            StatementDoc(
                general_id=_s(d.get("general_id")),
                b2_id=_s(d.get("b2_id")),
                num=_s(d.get("num")),
                ddate=_parse_date(d.get("ddate")),
                vdate=_parse_date(d.get("vdate")),
                acc_dt=_s(d.get("acc_dt")),
                acc_ct=_s(d.get("acc_ct")),
                name_dt=_s(d.get("name_dt")),
                name_ct=_s(d.get("name_ct")),
                inn_dt=_s(d.get("inn_dt")),
                inn_ct=_s(d.get("inn_ct")),
                mfo_dt=_s(d.get("mfo_dt")),
                mfo_ct=_s(d.get("mfo_ct")),
                purpose=_s(d.get("purpose")),
                dtype=_s(d.get("dtype")),
                amount=_money(d.get("amount")),
                state=int(d.get("state") or 0),
                dir=int(d.get("dir") or 0),
            )
            for d in (result.get("content") or [])
        ]
        return Statement(
            docs=docs,
            saldo_in=_money(result.get("saldo_in")),
            saldo_out=None if result.get("saldo_out") is None else _money(result.get("saldo_out")),
            total_debit=_money(result.get("total_debit")),
            total_credit=_money(result.get("total_credit")),
            fin=bool(int(result.get("fin") or 0)),
            oper_day=_parse_date(result.get("oper_day")),
        )

    def list_accounts(self) -> list[BankListedAccount]:
        result = self._login_data()
        accounts: list[BankListedAccount] = []
        for client in result.get("clients") or []:
            for a in client.get("accounts") or []:
                accounts.append(
                    BankListedAccount(
                        account_no=_s(a.get("account")),
                        branch=_code(a.get("branch"), 5),
                        name=_s(a.get("name")),
                        currency=_code(a.get("val"), 3),
                        state_name=_s(a.get("stateName")),
                        balance=_money(a.get("s_out")),
                    )
                )
        return accounts

    def list_clients(self) -> list[BankClient]:
        result = self._login_data()
        clients: list[BankClient] = []
        for client in result.get("clients") or []:
            branch = _code(client.get("branch"), 5)
            accounts: list[tuple[str, str]] = []
            for field in _PAYROLL_ACCOUNT_FIELDS:
                for acc in client.get(field) or []:
                    account_no = _s(acc.get("account")).strip()
                    if account_no:
                        accounts.append((account_no, _code(acc.get("branch"), 5) or branch))
            clients.append(BankClient(client_id=_s(client.get("id")).strip(), branch=branch, payroll_accounts=tuple(accounts)))
        return clients

    def list_payroll_workers(self, *, client_id: str) -> list[BankWorker]:
        payload = self._call("GetWorkers1C", {"client_id": _client_id_param(client_id)}, log_ctx=f"client_id={client_id}")
        return [
            BankWorker(
                employee_id=_s(row.get("employee_id")).strip(),
                account_no=_s(row.get("acc")).strip(),
                full_name=_s(row.get("fio")).strip(),
                masked_card=mask_card(row.get("masked_card")),
                branch=_code(row.get("branch"), 5),
            )
            for row in _result_list(payload)
        ]

    def get_payroll_sheets(self, *, client_id: str, day: date) -> list[BankPayrollSheetRow]:
        body = {"client_id": _client_id_param(client_id), "date": day.strftime("%d.%m.%Y")}
        payload = self._call("GetZP1C", body, log_ctx=f"client_id={client_id}")
        rows: list[BankPayrollSheetRow] = []
        for sheet in _result_list(payload):
            sheet_name = _s(sheet.get("name")).strip()
            sheet_date = _parse_date_loose(sheet.get("date_oper"))
            for doc in sheet.get("documents") or []:
                if not isinstance(doc, dict):
                    continue
                rows.append(
                    BankPayrollSheetRow(
                        sheet_name=sheet_name,
                        sheet_date=sheet_date,
                        employee_id=_s(doc.get("employee_id")).strip(),
                        account_no=_s(doc.get("acc")).strip(),
                        full_name=_s(doc.get("fio")).strip(),
                        amount=_money(doc.get("amount")),
                    )
                )
        return rows
