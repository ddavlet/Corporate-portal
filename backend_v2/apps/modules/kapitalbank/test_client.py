import base64
from dataclasses import asdict
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal
from unittest import mock

import requests
from django.test import SimpleTestCase

from apps.modules.kapitalbank.client import (
    MAX_LOGINS,
    NETWORK_RETRIES,
    SESSION_TTL,
    KapitalbankAuthError,
    KapitalbankClient,
    KapitalbankError,
    KapitalbankLoginError,
    KapitalbankPausedError,
    mask_card,
)
from apps.modules.kapitalbank.fixtures import (
    ACCOUNT_1,
    ACCOUNT_2,
    APILOGIN_JSON,
    APILOGIN_WITH_ZP_JSON,
    CARD_ACCOUNTS,
    CARD_NAMES,
    MFO,
    PAYROLL_CLIENT_ID,
    PII_MARKERS,
    STATEMENT_JSON,
    TRANSIT_ACCOUNT,
    WORKERS_JSON,
    ZP_JSON,
)


SID = APILOGIN_JSON["result"]["sid"]


def _resp(payload, status=200):
    r = mock.Mock()
    r.status_code = status
    r.json.return_value = payload
    return r


class _BankSession:
    """requests.Session stand-in: APILogin answers ``login`` (a sid by default), every other method
    answers from ``replies`` (a list is a queue whose last item repeats; an exception is raised)."""

    def __init__(self, reply=None, *, login=APILOGIN_JSON):
        self.login = login
        self.replies = {}
        self.default = reply
        self.calls = []

    def post(self, url, json=None, headers=None, timeout=None):
        method = url.rsplit("/", 1)[1]
        self.calls.append((method, json, headers))
        reply = self.login if method == "APILogin" else self.replies.get(method, self.default)
        if isinstance(reply, list):
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, mock.Mock) else _resp(reply)

    def methods(self):
        return [m for m, _, _ in self.calls]

    @property
    def call_args(self):
        method, body, headers = self.calls[-1]
        return ((f"https://b2b-open-api.kapitalbank.uz/Mobile.svc/{method}",), {"json": body, "headers": headers})

    @property
    def call_count(self):
        return len(self.calls)


class _MemoryStore:
    def __init__(self, sid="", expires_at=None, paused=False):
        self.sid, self.expires_at = sid, expires_at
        self.paused = paused
        self.saved = []

    def is_paused(self):
        return self.paused

    def load(self, now):
        return self.sid if self.sid and self.expires_at and self.expires_at > now else ""

    def save(self, sid, expires_at):
        self.sid, self.expires_at = sid, expires_at
        self.saved.append(sid)

    def discard(self, sid):
        if self.sid == sid:
            self.sid, self.expires_at = "", None


def _client(session, login="IB#user", password="secret", **kwargs):
    return KapitalbankClient(login, password, session=session, **kwargs)


class KapitalbankClientTests(SimpleTestCase):
    def test_get_statement_parses_tiyin_and_dates(self):
        session = _BankSession(STATEMENT_JSON)
        st = _client(session).get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(st.saldo_out, Decimal("460000.00"))
        self.assertEqual(st.docs[0].amount, Decimal("50000.00"))
        self.assertEqual(st.docs[0].ddate, date(2026, 2, 24))
        self.assertIs(st.fin, True)
        self.assertEqual(st.oper_day, date(2026, 2, 24))
        _, kwargs = session.call_args
        self.assertEqual(kwargs["json"], {"branch": MFO, "account": ACCOUNT_1, "date": "24.02.2026", "sid": SID})
        self.assertTrue(session.call_args[0][0].endswith("/GetDoc1C"))

    def test_calls_current_production_host(self):
        # Regression: m.bank24.uz:2713 lost its DNS record on 2026-12-10; the bank moved the API (docs V.4).
        session = mock.Mock()
        session.post.side_effect = [_resp(APILOGIN_JSON), _resp(STATEMENT_JSON)]
        _client(session).get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(session.post.call_args_list[0][0][0], "https://b2b-open-api.kapitalbank.uz/Mobile.svc/APILogin")
        self.assertEqual(session.post.call_args[0][0], "https://b2b-open-api.kapitalbank.uz/Mobile.svc/GetDoc1C")

    def test_missing_or_null_saldo_out_is_none(self):
        for result in ({"content": [], "saldo_in": 0}, {"content": [], "saldo_in": 0, "saldo_out": None}):
            session = _BankSession({"error": None, "result": result})
            st = _client(session).get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
            self.assertIsNone(st.saldo_out)
        session = _BankSession({"error": None, "result": {"content": [], "saldo_out": 0}})
        st = _client(session).get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(st.saldo_out, Decimal("0.00"))

    def test_password_only_in_apilogin_and_sid_in_every_other_request(self):
        # Docs V.4, 1.1: APILogin returns a sid (24 h); other methods take it in the JSON body.
        session = _BankSession(STATEMENT_JSON)
        session.replies["GetWorkers1C"] = WORKERS_JSON
        session.replies["GetZP1C"] = ZP_JSON
        client = _client(session, login="IB#user", password="p:a@ss Ж")
        for day in (date(2026, 2, 23), date(2026, 2, 24)):
            client.get_statement(account_no=ACCOUNT_1, branch=MFO, day=day)
        client.list_payroll_workers(client_id="1")
        client.get_payroll_sheets(client_id="1", day=date(2026, 10, 2))
        client.list_accounts()
        client.list_clients()
        self.assertEqual(session.methods(), ["APILogin", "GetDoc1C", "GetDoc1C", "GetWorkers1C", "GetZP1C"])
        self.assertEqual(client.logins, 1)
        expected = "Basic " + base64.b64encode("IB#user:p:a@ss Ж".encode()).decode()
        login_headers = session.calls[0][2]
        self.assertEqual(login_headers["Authorization"], expected)
        self.assertEqual(login_headers["Content-Type"], "application/json")
        for method, body, headers in session.calls[1:]:
            self.assertEqual(body["sid"], SID, method)
            self.assertNotIn("Authorization", headers, method)
            self.assertEqual(headers["Content-Type"], "application/json")

    def test_stored_session_is_reused_without_login(self):
        now = datetime(2026, 12, 17, 5, 0, tzinfo=dt_timezone.utc)
        store = _MemoryStore("stored-sid", now + timedelta(hours=5))
        session = _BankSession(STATEMENT_JSON)
        client = _client(session, session_store=store, clock=lambda: now)
        client.get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(session.methods(), ["GetDoc1C"])
        self.assertEqual(session.calls[0][1]["sid"], "stored-sid")
        self.assertEqual(client.logins, 0)

    def test_expired_stored_session_logs_in_once_and_saves_sid(self):
        now = datetime(2026, 12, 17, 5, 0, tzinfo=dt_timezone.utc)
        store = _MemoryStore("old-sid", now - timedelta(minutes=1))
        session = _BankSession(STATEMENT_JSON)
        client = _client(session, session_store=store, clock=lambda: now)
        for _ in range(3):
            client.get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(session.methods(), ["APILogin", "GetDoc1C", "GetDoc1C", "GetDoc1C"])
        self.assertEqual(store.saved, [SID])
        self.assertEqual(store.expires_at, now + SESSION_TTL)

    def test_session_expired_relogs_once_then_gives_up(self):
        # 60101 "Сессия истекла": one new login per client, never a login loop.
        expired = {"error": {"code": 60101, "message": "Сессия истекла"}, "result": None}
        session = _BankSession([expired, STATEMENT_JSON])
        client = _client(session)
        client.get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(session.methods(), ["APILogin", "GetDoc1C", "APILogin", "GetDoc1C"])
        session.default = expired
        with self.assertRaises(KapitalbankError) as ctx:
            client.get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(ctx.exception.code, 60101)
        self.assertEqual(client.logins, 2)

    def test_session_renewed_by_another_run_is_taken_without_login(self):
        now = datetime(2026, 12, 17, 5, 0, tzinfo=dt_timezone.utc)
        store = _MemoryStore("old-sid", now + timedelta(hours=1))
        expired = {"error": {"code": 60101, "message": "Сессия истекла"}, "result": None}
        session = _BankSession([expired, STATEMENT_JSON])
        original_discard = store.discard

        def renewed_elsewhere(sid):
            original_discard(sid)
            store.sid, store.expires_at = "fresh-sid", now + timedelta(hours=20)

        store.discard = renewed_elsewhere
        client = _client(session, session_store=store, clock=lambda: now)
        client.get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(session.methods(), ["GetDoc1C", "GetDoc1C"])
        self.assertEqual(session.calls[1][1]["sid"], "fresh-sid")
        self.assertEqual(client.logins, 0)

    def test_auth_error_kills_client_without_more_requests(self):
        # 16.12.2026: five wrong attempts within a second locked every login (60600, 61003, 60103).
        for code in (60600, 61003, 60103, 61002, 61004):
            with self.subTest(code=code):
                session = _BankSession({"error": {"code": code, "message": "Логин или пароль указаны не верно"}})
                client = _client(session, login="IB#user", password="p:a@ss")
                with self.assertRaises(KapitalbankAuthError) as ctx:
                    client.get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
                self.assertEqual(ctx.exception.code, code)
                for _ in range(5):
                    with self.assertRaises(KapitalbankAuthError):
                        client.get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 25))
                with self.assertRaises(KapitalbankAuthError):
                    client.list_accounts()
                self.assertEqual(session.methods(), ["APILogin", "GetDoc1C"])
                self.assertIs(client.stopped, ctx.exception)
                self.assertNotIn("p:a@ss", str(ctx.exception))
                self.assertNotIn("IB#user", str(ctx.exception))

    def test_general_failure_60600_of_a_request_is_not_a_login_refusal(self):
        # 22.12.2026: one such answer to GetDoc1C on a live session paused a working connection.
        general = {"error": {"code": 60600, "message": "[8DF605DD63325CC-00000-2C73] Что-то пошло не так."}}
        session = _BankSession([_resp(general), STATEMENT_JSON])
        client = _client(session)
        with self.assertRaises(KapitalbankError) as ctx:
            client.get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertNotIsInstance(ctx.exception, KapitalbankAuthError)
        self.assertEqual(ctx.exception.code, 60600)
        self.assertIsNone(client.stopped)
        st = client.get_statement(account_no=ACCOUNT_2, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(len(st.docs), 2)
        self.assertEqual(session.methods(), ["APILogin", "GetDoc1C", "GetDoc1C"])

    def test_wrong_password_60600_of_a_request_is_a_refusal(self):
        # The text of 16.12.2026: the same code, but it names the login and password.
        session = _BankSession({"error": {"code": 60600, "message": "Не верный логин или пароль"}})
        client = _client(session)
        for _ in range(3):
            with self.assertRaises(KapitalbankAuthError):
                client.get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(session.methods(), ["APILogin", "GetDoc1C"])

    def test_general_failure_60600_of_the_login_is_a_refusal(self):
        general = {"error": {"code": 60600, "message": "Что-то пошло не так."}, "result": None}
        session = _BankSession(STATEMENT_JSON, login=general)
        client = _client(session)
        for _ in range(3):
            with self.assertRaises(KapitalbankAuthError):
                client.get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(session.methods(), ["APILogin"])

    def test_refused_apilogin_is_sent_once(self):
        # Fail-closed: any error code or HTTP 4xx of the login is a refusal, known code or not
        # (404, 408 and 429 say nothing about the password: see the next test).
        locked = {"error": {"code": 60103, "message": "Учетная запись заблокирована"}, "result": None}
        unknown = {"error": {"code": 77777, "message": "Новый код банка"}, "result": None}
        for login_reply in (locked, unknown, _resp({}, 401), _resp({}, 400), _resp({}, 403)):
            with self.subTest(login_reply=login_reply):
                session = _BankSession(STATEMENT_JSON, login=login_reply)
                client = _client(session)
                for _ in range(3):
                    with self.assertRaises(KapitalbankAuthError):
                        client.get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
                self.assertEqual(session.methods(), ["APILogin"])

    def test_login_failure_without_verdict_stops_the_client(self):
        # No sid, network error or HTTP 5xx: not a pause, but no second login in the same run.
        for login_reply in (
            {"error": None, "result": {"clients": []}},
            requests.ConnectionError("boom"),
            _resp({}, 502),
            _resp({}, 404),
            _resp({}, 408),
            _resp({}, 429),
        ):
            with self.subTest(login_reply=login_reply):
                session = _BankSession(STATEMENT_JSON, login=login_reply)
                client = _client(session)
                for _ in range(3):
                    with self.assertRaises(KapitalbankLoginError) as ctx:
                        client.get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
                    self.assertNotIsInstance(ctx.exception, KapitalbankAuthError)
                with self.assertRaises(KapitalbankLoginError):
                    client.list_accounts()
                self.assertEqual(session.methods(), ["APILogin"])

    def test_no_login_while_the_connection_is_paused(self):
        store = _MemoryStore(paused=True)
        session = _BankSession(STATEMENT_JSON)
        client = _client(session, session_store=store)
        with self.assertRaises(KapitalbankPausedError):
            client.get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(session.calls, [])

    def test_login_count_is_capped_per_client(self):
        expired = {"error": {"code": 60101, "message": "Сессия истекла"}, "result": None}
        session = _BankSession(expired)
        client = _client(session)
        for _ in range(4):
            with self.assertRaises(KapitalbankError):
                client.get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(client.logins, MAX_LOGINS)
        self.assertEqual(session.methods().count("APILogin"), MAX_LOGINS)

    def test_retries_network_errors_then_raises(self):
        session = _BankSession(requests.ConnectionError("boom"))
        with self.assertRaises(KapitalbankError):
            _client(session).get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(session.methods(), ["APILogin"] + ["GetDoc1C"] * (NETWORK_RETRIES + 1))

    def test_api_error_is_not_retried(self):
        session = _BankSession({"error": {"code": 60009, "message": "Неверный формат запроса"}})
        with self.assertRaises(KapitalbankError) as ctx:
            _client(session).get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(ctx.exception.code, 60009)
        self.assertEqual(session.methods(), ["APILogin", "GetDoc1C"])

    def test_http_5xx_retried_and_4xx_not(self):
        session = _BankSession([_resp({}, 502), STATEMENT_JSON])
        st = _client(session).get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(len(st.docs), 2)
        session = _BankSession(_resp({}, 404))
        with self.assertRaises(KapitalbankError) as ctx:
            _client(session).get_statement(account_no=ACCOUNT_1, branch=MFO, day=date(2026, 2, 24))
        self.assertEqual(ctx.exception.message, "HTTP 404")
        self.assertIsNone(ctx.exception.code)
        self.assertEqual(session.methods(), ["APILogin", "GetDoc1C"])

    def test_list_accounts_flattens_all_clients(self):
        session = mock.Mock()
        session.post.return_value = _resp(APILOGIN_JSON)
        accounts = _client(session).list_accounts()
        self.assertEqual([a.account_no for a in accounts], [ACCOUNT_1, ACCOUNT_2])
        self.assertEqual(accounts[0].balance, Decimal("460000.00"))
        self.assertEqual(accounts[1].balance, Decimal("123.45"))
        self.assertEqual(accounts[0].currency, "000")
        self.assertEqual(accounts[0].state_name, "Открыт")
        self.assertTrue(session.post.call_args[0][0].endswith("/APILogin"))

    def test_list_accounts_pads_numeric_branch_and_currency(self):
        # The real APILogin returns branch and val as numbers: 1158 and 0.
        account = {**APILOGIN_JSON["result"]["clients"][0]["accounts"][0], "branch": 1158, "val": 0}
        usd = {**account, "account": ACCOUNT_2, "val": 840}
        payload = {**APILOGIN_JSON, "result": {**APILOGIN_JSON["result"], "clients": [{"accounts": [account, usd]}]}}
        session = mock.Mock()
        session.post.return_value = _resp(payload)
        accounts = _client(session).list_accounts()
        self.assertEqual([(a.branch, a.currency) for a in accounts], [(MFO, "000"), (MFO, "840")])


class KapitalbankPayrollDirectoryTests(SimpleTestCase):
    def _session(self, payload):
        login = payload if "sid" in ((payload or {}).get("result") or {}) else APILOGIN_JSON
        return _BankSession(payload, login=login)

    def test_list_clients_parses_client_id_and_payroll_accounts(self):
        session = self._session(APILOGIN_WITH_ZP_JSON)
        clients = _client(session).list_clients()
        self.assertEqual(len(clients), 1)
        self.assertEqual(clients[0].client_id, str(PAYROLL_CLIENT_ID))
        self.assertEqual(clients[0].branch, MFO)
        self.assertEqual(clients[0].payroll_accounts, ((TRANSIT_ACCOUNT, MFO),))
        self.assertTrue(session.call_args[0][0].endswith("/APILogin"))

    def test_list_clients_without_payroll_accounts(self):
        clients = _client(self._session(APILOGIN_JSON)).list_clients()
        self.assertEqual([c.payroll_accounts for c in clients], [(), ()])

    def test_list_payroll_workers_keeps_only_whitelisted_fields(self):
        session = self._session(WORKERS_JSON)
        workers = _client(session).list_payroll_workers(client_id=str(PAYROLL_CLIENT_ID))
        self.assertEqual(session.call_args[1]["json"], {"client_id": PAYROLL_CLIENT_ID, "sid": SID})
        self.assertTrue(session.call_args[0][0].endswith("/GetWorkers1C"))
        self.assertEqual([w.employee_id for w in workers], ["E1001", "E1002", "E1003"])
        self.assertEqual(workers[0].account_no, CARD_ACCOUNTS[0])
        self.assertEqual(workers[0].full_name, CARD_NAMES[0])
        self.assertEqual(workers[0].masked_card, "8600********0001")
        self.assertEqual(workers[0].branch, MFO)
        # A full card number from the bank is masked while parsing.
        self.assertEqual(workers[2].masked_card, "5614********0003")
        for worker in workers:
            text = f"{asdict(worker)!r} {worker!r}"
            for marker in PII_MARKERS:
                self.assertNotIn(marker, text)
            self.assertEqual(set(asdict(worker)), {"employee_id", "account_no", "full_name", "masked_card", "branch"})

    def test_get_payroll_sheets_flattens_rows_and_converts_tiyin(self):
        session = self._session(ZP_JSON)
        rows = _client(session).get_payroll_sheets(client_id=str(PAYROLL_CLIENT_ID), day=date(2026, 10, 2))
        self.assertEqual(session.call_args[1]["json"], {"client_id": PAYROLL_CLIENT_ID, "date": "02.10.2026", "sid": SID})
        self.assertTrue(session.call_args[0][0].endswith("/GetZP1C"))
        self.assertEqual([(r.employee_id, r.account_no) for r in rows], [("E1004", CARD_ACCOUNTS[3]), ("E1001", CARD_ACCOUNTS[0])])
        self.assertEqual(rows[0].amount, Decimal("2808000.00"))
        self.assertEqual(rows[0].sheet_date, date(2026, 10, 2))
        self.assertEqual(rows[0].sheet_name, "Ведомость №8 (02.10.2026)")

    def test_payroll_sheet_date_with_time_or_garbage(self):
        sheet = {**ZP_JSON["result"][0], "date_oper": "02.10.2026 10:15:00"}
        rows = _client(self._session({"error": None, "result": [sheet]})).get_payroll_sheets(client_id="1", day=date(2026, 10, 2))
        self.assertEqual(rows[0].sheet_date, date(2026, 10, 2))
        sheet = {**ZP_JSON["result"][0], "date_oper": "n/a"}
        rows = _client(self._session({"error": None, "result": [sheet]})).get_payroll_sheets(client_id="1", day=date(2026, 10, 2))
        self.assertIsNone(rows[0].sheet_date)

    def test_empty_or_unexpected_result_gives_empty_list(self):
        for payload in ({"error": None, "result": None}, {"error": None, "result": {"x": 1}}, {"error": None}):
            self.assertEqual(_client(self._session(payload)).list_payroll_workers(client_id="1"), [])
            self.assertEqual(_client(self._session(payload)).get_payroll_sheets(client_id="1", day=date(2026, 10, 2)), [])

    def test_mask_card(self):
        self.assertEqual(mask_card("8600 1234 5678 9012"), "8600********9012")
        self.assertEqual(mask_card("8600********9012"), "8600********9012")
        self.assertEqual(mask_card(None), "")
        self.assertEqual(mask_card("12345"), "")

    def test_bank_error_has_no_secret_and_logs_no_personal_data(self):
        session = mock.Mock()
        session.post.return_value = _resp({"error": {"code": 61002, "message": "IP"}, "result": None})
        client = _client(session, login="IB#user", password="p:a@ss")
        with self.assertLogs("apps.modules.kapitalbank.client", level="WARNING") as logs:
            with self.assertRaises(KapitalbankError) as ctx:
                client.list_payroll_workers(client_id=str(PAYROLL_CLIENT_ID))
        self.assertEqual(ctx.exception.code, 61002)
        text = str(ctx.exception) + "\n".join(logs.output)
        for secret in ("p:a@ss", "IB#user", *PII_MARKERS, *CARD_NAMES):
            self.assertNotIn(secret, text)

    def test_successful_parse_logs_nothing(self):
        with self.assertNoLogs("apps.modules.kapitalbank.client", level="DEBUG"):
            _client(self._session(WORKERS_JSON)).list_payroll_workers(client_id="1")
            _client(self._session(ZP_JSON)).get_payroll_sheets(client_id="1", day=date(2026, 10, 2))
