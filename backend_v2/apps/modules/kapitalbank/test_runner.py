import base64
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.db import DEFAULT_DB_ALIAS, connections
from django.test import TestCase

from apps.modules.bank_expenses.models import BankExpense, BankRevenue
from apps.modules.cash_withdrawals.fixtures import gateway_ok
from apps.modules.telegram_approvals.fixtures import patch_gateway
from apps.modules.vendors.models import Vendor
from apps.modules.wallets.calendar_utils import TASHKENT, start_of_year_utc
from apps.modules.wallets.models import BankAccount, CorporateCardAccount, Wallet
from apps.modules.wallets.resolution import get_or_create_bank_wallet_for_account
from apps.tenants.models import Tenant, TenantModuleConfig

from .classification import OTHER_CURRENCY, SERVICE_IGNORE_REASON
from .client import (
    BankListedAccount,
    KapitalbankAuthError,
    KapitalbankError,
    KapitalbankLoginError,
    Statement,
    StatementDoc,
)
from .fixtures import ACCOUNT_1, ACCOUNT_2, MFO, KapitalbankFixtures
from .ingest import IngestResult
from .models import AccountSyncState, BankAccountLink, KapitalbankAlertSettings, KapitalbankConnection, SyncEvent
from .runner import LOCK_ID, RECHECK_DAYS_BACK, days_for, refresh_accounts, run

PASSWORD = "S3cret-bank-pass"
LOGIN = "IB#secretlogin"
PENDING_ACCOUNT = "20208000904843803009"
IGNORED_ACCOUNT = "20208000904843803010"
NEW_ACCOUNT = "20208000904843803011"
SERVICE_ACCOUNT = "20208000000000000001"
# Placeholder numbers whose balance-account prefix gives the kind (classification.PREFIX_KINDS).
NEW_ACCOUNT_2 = "20208000904843803012"
HAVO_ACCOUNT = "20208000704843803020"
NEW_SERVICE_ACCOUNT = "22613000900000000001"
NEW_CARD_ACCOUNT = "22620000900000000001"
COUNTERPARTY = "20208840100400002020"
NOW = datetime(2026, 10, 26, 7, 0, tzinfo=dt_timezone.utc)  # 12:00 in Tashkent
TODAY = date(2026, 10, 26)
PAST_DAYS = [TODAY - timedelta(days=n) for n in range(RECHECK_DAYS_BACK, 0, -1)]  # oldest first, as re-fetched
BASIC_TOKEN = base64.b64encode(f"{LOGIN}:{PASSWORD}".encode()).decode()


def make_doc(n, *, day, incoming, account=ACCOUNT_1, counterparty=COUNTERPARTY, amount="1000.00"):
    ours = (MFO, account, "ООО Наша")
    theirs = ("00365", counterparty, "ООО Контрагент")
    dt, ct = (theirs, ours) if incoming else (ours, theirs)
    return StatementDoc(
        general_id=f"RUN{n}",
        b2_id=f"B{n}",
        num=f"{n:012d}",
        ddate=day,
        vdate=day,
        acc_dt=dt[1],
        acc_ct=ct[1],
        name_dt=dt[2],
        name_ct=ct[2],
        inn_dt="201122919",
        inn_ct="201122920",
        mfo_dt=dt[0],
        mfo_ct=ct[0],
        purpose=f"Оплата {n}",
        dtype="21",
        amount=Decimal(amount),
        state=1,
        dir=1 if incoming else 2,
    )


def statement(*docs, saldo_out="0.00", saldo_in="0.00"):
    return Statement(
        docs=list(docs),
        saldo_in=Decimal(saldo_in),
        saldo_out=None if saldo_out is None else Decimal(saldo_out),
        total_debit=Decimal(0),
        total_credit=Decimal(0),
        fin=True,
        oper_day=None,
    )


def listed(account_no):
    return BankListedAccount(
        account_no=account_no, branch=MFO, name="Счёт", currency="000", state_name="Открыт", balance=Decimal("1.00")
    )


class FakeClient:
    """statements[(account_no, day)] is a queue: each fetch pops one, the last one repeats."""

    def __init__(self):
        self.calls = []
        self.statements = {}
        self.errors = {}
        self.day_errors = {}
        self.accounts = []
        self.list_calls = 0
        self.list_error = None

    def get_statement(self, *, account_no, branch, day):
        self.calls.append((account_no, day))
        if account_no in self.errors:
            raise self.errors[account_no]
        if (account_no, day) in self.day_errors:
            raise self.day_errors[(account_no, day)]
        queue = self.statements.get((account_no, day))
        if not queue:
            return statement()
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def list_accounts(self):
        self.list_calls += 1
        if self.list_error is not None:
            raise self.list_error
        return self.accounts

    def days(self, account_no):
        return [day for acc, day in self.calls if acc == account_no]


class RunnerTests(KapitalbankFixtures, TestCase):
    def setUp(self):
        self.make_fixtures()
        self.conn = KapitalbankConnection(tenant=self.tenant, login=LOGIN, is_enabled=True)
        self.conn.set_password(PASSWORD)
        self.conn.save()
        alert_settings = KapitalbankAlertSettings.load()
        alert_settings.recipient = self.owner
        alert_settings.save()
        # …3004 is created first, so it is processed before …3001.
        self.link2 = BankAccountLink.objects.create(
            tenant=self.tenant, account_no=ACCOUNT_2, branch=MFO, name="Счёт 2",
            decision=BankAccountLink.LINKED, bank_account=self.bank_account2,
        )
        self.link1 = BankAccountLink.objects.create(
            tenant=self.tenant, account_no=ACCOUNT_1, branch=MFO, name="Счёт 1",
            decision=BankAccountLink.LINKED, bank_account=self.bank_account1,
        )
        BankAccountLink.objects.create(tenant=self.tenant, account_no=PENDING_ACCOUNT, branch=MFO)
        BankAccountLink.objects.create(
            tenant=self.tenant, account_no=IGNORED_ACCOUNT, branch=MFO,
            decision=BankAccountLink.IGNORED, ignore_reason="депозит",
        )
        self.fake = FakeClient()
        self.factory_calls = 0
        # Portal balance is "as of now" (wall clock); pin it to NOW so the tests are date-independent.
        patches = [
            patch("apps.modules.wallets.services.now_tashkent", lambda: NOW.astimezone(TASHKENT)),
            patch("apps.modules.wallets.services.ytd_bounds", lambda: (start_of_year_utc(2026), NOW, 2026)),
            patch_gateway(side_effect=gateway_ok()),
        ]
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.gw = mocks[-1]

    def factory(self, conn):
        self.factory_calls += 1
        return self.fake

    def run_import(self, mode="daytime", **kwargs):
        kwargs.setdefault("now", NOW)
        return run(mode=mode, client_factory=self.factory, **kwargs)

    def texts(self):
        return [c.kwargs["payload"]["text"] for c in self.gw.call_args_list]

    def other_connection(self):
        other = connections.create_connection(DEFAULT_DB_ALIAS)
        self.addCleanup(other.close)
        return other

    # --- days and scope -------------------------------------------------------------------

    def test_days_for(self):
        self.assertEqual(days_for("daytime", TODAY), [TODAY])
        self.assertEqual(days_for("nightly", TODAY), [TODAY])
        manual = [date(2026, 10, 20), date(2026, 10, 21)]
        self.assertEqual(days_for("manual", TODAY, manual), manual)
        with self.assertRaises(ValueError):
            days_for("manual", TODAY)

    def test_daytime_loads_today_only(self):
        report = self.run_import("daytime")

        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY])
        self.assertEqual(self.fake.days(ACCOUNT_2), [TODAY])
        self.assertEqual(self.fake.list_calls, 0)
        self.assertFalse(report.skipped_locked)
        self.assertEqual((report.accounts_ok, report.accounts_failed, report.alerts), (2, 0, 0))
        state = AccountSyncState.objects.get(link=self.link1)
        self.assertEqual(state.last_success_at, NOW)
        self.assertEqual(state.consecutive_failures, 0)
        self.gw.assert_not_called()

    def test_nightly_loads_today_only_and_refreshes_accounts(self):
        self.fake.accounts = [listed(ACCOUNT_1), listed(NEW_ACCOUNT)]

        report = self.run_import("nightly")

        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY])
        self.assertEqual(self.fake.days(ACCOUNT_2), [TODAY])
        self.assertEqual(self.fake.list_calls, 1)
        # A new account is attached the same night and loaded from today (see the new-account tests).
        new = BankAccountLink.objects.get(tenant=self.tenant, account_no=NEW_ACCOUNT)
        self.assertEqual(new.decision, BankAccountLink.LINKED)
        self.assertEqual(self.fake.days(NEW_ACCOUNT), [TODAY])
        self.link1.refresh_from_db()
        self.assertEqual(self.link1.decision, BankAccountLink.LINKED)
        self.assertEqual(self.link1.bank_account_id, self.bank_account1.pk)
        self.assertEqual(report.accounts_ok, 3)
        self.assertEqual(self.gw.call_count, 1)
        self.assertIn("Открыт новый счёт", self.texts()[0])

    def test_manual_loads_given_days(self):
        manual = [date(2026, 10, 1), date(2026, 10, 2)]
        self.run_import("manual", days=manual, tenant_subdomain="kp")
        self.assertEqual(self.fake.days(ACCOUNT_1), manual)
        self.assertEqual(self.fake.list_calls, 0)

    def test_only_linked_accounts_are_loaded(self):
        self.run_import("daytime")
        self.assertEqual({acc for acc, _ in self.fake.calls}, {ACCOUNT_1, ACCOUNT_2})

    def test_other_tenant_filter_loads_nothing(self):
        report = self.run_import("daytime", tenant_subdomain="other")
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(report.accounts_ok, 0)

    # --- isolation and errors -------------------------------------------------------------

    def test_one_account_failure_does_not_stop_others(self):
        self.fake.statements[(ACCOUNT_1, TODAY)] = [
            statement(make_doc(1, day=TODAY, incoming=True), saldo_out="1000.00")
        ]
        self.fake.errors[ACCOUNT_2] = KapitalbankError(60102, "Счёт заблокирован")

        report = self.run_import("daytime")

        self.assertTrue(BankRevenue.objects.filter(external_id="RUN1", wallet=self.wallet1).exists())
        self.assertEqual((report.accounts_ok, report.accounts_failed, report.created), (1, 1, 1))
        state = AccountSyncState.objects.get(link=self.link2)
        self.assertEqual(state.last_error_code, 60102)
        self.assertEqual(state.last_error_message, "Счёт заблокирован")
        self.assertEqual(state.last_error_at, NOW)
        self.assertEqual(state.consecutive_failures, 1)
        self.assertIsNone(state.last_success_at)
        self.assertTrue(SyncEvent.objects.filter(link=self.link2, kind=SyncEvent.ERROR).exists())
        self.assertTrue(SyncEvent.objects.filter(link=self.link1, kind=SyncEvent.IMPORTED, day=TODAY).exists())
        self.assertEqual(AccountSyncState.objects.get(link=self.link1).last_success_at, NOW)
        # A single daytime failure is not "down" yet; …3001 balance matches.
        self.gw.assert_not_called()
        self.assertEqual(report.alerts, 0)

    def test_non_bank_error_is_isolated_without_code(self):
        self.fake.errors[ACCOUNT_2] = ValueError("bad saldo")

        report = self.run_import("daytime")

        self.assertEqual((report.accounts_ok, report.accounts_failed), (1, 1))
        state = AccountSyncState.objects.get(link=self.link2)
        self.assertIsNone(state.last_error_code)
        self.assertIn("ValueError", state.last_error_message)
        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY])

    def test_error_texts_never_contain_credentials(self):
        self.fake.errors[ACCOUNT_2] = RuntimeError(f"auth {LOGIN}:{PASSWORD} Basic {BASIC_TOKEN} rejected")

        with self.assertLogs("apps.modules.kapitalbank.runner", level="ERROR") as logs:
            self.run_import("nightly")  # nightly: the failure is alerted, so the alert text is checked too

        state = AccountSyncState.objects.get(link=self.link2)
        stored = [state.last_error_message, *SyncEvent.objects.values_list("message", flat=True)]
        stored += [str(p) for p in SyncEvent.objects.values_list("payload", flat=True)]
        stored += self.texts()
        stored += logs.output
        self.assertTrue(self.texts())
        self.assertTrue(any("RuntimeError" in line for line in logs.output))
        for text in stored:
            self.assertNotIn(PASSWORD, text)
            self.assertNotIn("secretlogin", text)
            self.assertNotIn(BASIC_TOKEN, text)

    def test_missing_password_is_config_error(self):
        KapitalbankConnection.objects.filter(pk=self.conn.pk).update(password_enc="not-a-fernet-token")

        report = self.run_import("daytime")

        self.assertEqual(self.factory_calls, 0)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(report.accounts_failed, 2)
        event = SyncEvent.objects.get(kind=SyncEvent.ERROR)
        self.assertIsNone(event.link)
        self.assertEqual(event.tenant, self.tenant)
        self.assertNotIn("secretlogin", event.message)

    def test_missing_password_reaches_accounts_and_owner(self):
        KapitalbankConnection.objects.filter(pk=self.conn.pk).update(password_enc="")

        self.run_import("daytime")
        report = self.run_import("daytime", now=NOW + timedelta(minutes=10))

        self.assertEqual(self.fake.calls, [])
        state = AccountSyncState.objects.get(link=self.link1)
        self.assertEqual(state.consecutive_failures, 2)
        self.assertEqual(state.last_error_at, NOW + timedelta(minutes=10))
        self.assertIsNone(state.last_error_code)
        self.assertIn("Пароль банка", state.last_error_message)
        # second failure without any success → down alert for each linked account
        self.assertEqual(self.gw.call_count, 2)
        self.assertEqual(report.alerts, 2)
        self.assertIn("не работает", self.texts()[0])
        # one tenant-level event per day and cause, not one per run
        self.assertEqual(SyncEvent.objects.filter(kind=SyncEvent.ERROR, link=None).count(), 1)

    def test_dry_run_with_missing_password_writes_nothing(self):
        KapitalbankConnection.objects.filter(pk=self.conn.pk).update(password_enc="")

        report = self.run_import("nightly", dry_run=True)

        self.assertEqual(report.accounts_failed, 2)
        self.assertEqual(SyncEvent.objects.count(), 0)
        self.assertEqual(AccountSyncState.objects.count(), 0)
        self.gw.assert_not_called()

    def test_client_factory_failure_reaches_accounts(self):
        def broken_factory(conn):
            raise RuntimeError(f"cannot build client for {LOGIN}")

        run(mode="nightly", now=NOW, client_factory=broken_factory)

        state = AccountSyncState.objects.get(link=self.link2)
        self.assertEqual(state.consecutive_failures, 1)
        self.assertNotIn("secretlogin", state.last_error_message)
        event = SyncEvent.objects.get(kind=SyncEvent.ERROR, link=None)
        self.assertNotIn("secretlogin", event.message)
        self.assertEqual(self.gw.call_count, 2)  # nightly failure → down alert per account

    def test_tenant_level_exception_is_recorded_once_per_day(self):
        with patch("apps.modules.kapitalbank.runner._own_targets", side_effect=RuntimeError("db hiccup")):
            first = self.run_import("daytime")
            self.run_import("daytime", now=NOW + timedelta(minutes=10))

        self.assertEqual(first.accounts_failed, 2)
        self.assertEqual(self.fake.calls, [])
        events = SyncEvent.objects.filter(kind=SyncEvent.ERROR, link=None)
        self.assertEqual(events.count(), 1)
        self.assertEqual(events.get().payload["stage"], "tenant")
        self.assertEqual(AccountSyncState.objects.get(link=self.link1).consecutive_failures, 2)

    def test_bad_past_day_does_not_block_today(self):
        self.fake.day_errors[(ACCOUNT_1, TODAY - timedelta(days=2))] = KapitalbankError(None, "HTTP 502")
        self.fake.statements[(ACCOUNT_1, TODAY)] = [
            statement(make_doc(1, day=TODAY, incoming=True), saldo_out="1000.00")
        ]

        report = self.run_import("manual", days=[*PAST_DAYS, TODAY], tenant_subdomain="kp")

        self.assertEqual(self.fake.days(ACCOUNT_1), [*PAST_DAYS, TODAY])  # all days tried
        self.assertTrue(BankRevenue.objects.filter(external_id="RUN1", wallet=self.wallet1).exists())
        self.assertEqual((report.accounts_ok, report.accounts_failed), (1, 1))
        state = AccountSyncState.objects.get(link=self.link1)
        self.assertEqual(state.consecutive_failures, 1)
        self.assertIsNone(state.last_success_at)
        self.assertTrue(
            SyncEvent.objects.filter(link=self.link1, kind=SyncEvent.ERROR, day=TODAY - timedelta(days=2)).exists()
        )
        self.gw.assert_not_called()  # balance matched, and a single failure is not "down" yet

    def test_account_list_failure_still_loads_statements(self):
        self.fake.list_error = KapitalbankError(None, "HTTP 503")

        report = self.run_import("nightly")

        self.assertTrue(SyncEvent.objects.filter(kind=SyncEvent.ERROR, link=None, tenant=self.tenant).exists())
        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY])
        self.assertEqual(report.accounts_ok, 2)

    def test_alert_failure_does_not_fail_run(self):
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(saldo_out="1000.00")]
        with patch("apps.modules.kapitalbank.alerts.notify_mismatch", side_effect=RuntimeError("boom")):
            report = self.run_import("daytime")
        self.assertEqual((report.accounts_ok, report.accounts_failed, report.alerts), (2, 0, 0))
        self.assertEqual(AccountSyncState.objects.get(link=self.link1).last_success_at, NOW)

    def test_missing_docs_are_alerted(self):
        missing = IngestResult(missing_external_ids=["X1"])
        with patch("apps.modules.kapitalbank.runner.ingest_statement", return_value=missing):
            report = self.run_import("daytime", tenant_subdomain="kp")
        self.assertEqual(self.gw.call_count, 2)  # one per account
        self.assertIn("Документы пропали", self.texts()[0])
        self.assertEqual(report.alerts, 2)

    # --- balance reconciliation -----------------------------------------------------------

    def test_past_day_load_does_not_alert_balance(self):
        for day in PAST_DAYS:
            self.fake.statements[(ACCOUNT_1, day)] = [statement(saldo_out="999999.00")]

        self.run_import("manual", days=PAST_DAYS, tenant_subdomain="kp")

        self.gw.assert_not_called()
        self.assertEqual(self.fake.days(ACCOUNT_1), PAST_DAYS)  # no re-fetch

    def test_mismatch_self_heals_before_alert(self):
        late_day = TODAY - timedelta(days=3)
        late = make_doc(1, day=late_day, incoming=True, amount="1000.00")
        self.fake.statements[(ACCOUNT_1, late_day)] = [statement(late)]
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(saldo_out="1000.00")]

        report = self.run_import("nightly")

        self.gw.assert_not_called()
        self.assertTrue(BankRevenue.objects.filter(external_id="RUN1", wallet=self.wallet1).exists())
        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY] + PAST_DAYS + [TODAY])
        self.assertEqual((report.created, report.alerts), (1, 0))
        self.assertIsNone(AccountSyncState.objects.get(link=self.link1).mismatch_alerted_at)

    def test_persistent_mismatch_alerts_once(self):
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(saldo_out="1000.00")]

        first = self.run_import("daytime")
        second = self.run_import("daytime", now=NOW + timedelta(minutes=10))

        self.assertEqual(self.gw.call_count, 1)
        self.assertEqual((first.alerts, second.alerts), (1, 0))
        self.assertIn("Расхождение остатка", self.texts()[0])
        self.assertIn("1 000,00", self.texts()[0])
        state = AccountSyncState.objects.get(link=self.link1)
        self.assertEqual(state.mismatch_bank, Decimal("1000.00"))
        self.assertEqual(state.mismatch_portal, Decimal("0.00"))
        self.assertEqual(state.mismatch_alerted_at, NOW)

    def test_balance_checked_on_empty_statement(self):
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(saldo_out="500.00")]

        self.run_import("daytime")

        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY] + PAST_DAYS + [TODAY])
        self.assertEqual(self.gw.call_count, 1)
        self.assertIn("Расхождение остатка", self.texts()[0])

    def test_missing_saldo_out_skips_reconcile(self):
        AccountSyncState.objects.create(
            link=self.link1, mismatch_since=NOW - timedelta(hours=1), mismatch_alerted_at=NOW - timedelta(hours=1)
        )
        self.fake.statements[(ACCOUNT_1, TODAY)] = [
            statement(make_doc(1, day=TODAY, incoming=True), saldo_out=None)
        ]

        with self.assertLogs("apps.modules.kapitalbank.runner", level="WARNING") as logs:
            report = self.run_import("daytime")

        self.gw.assert_not_called()  # neither mismatch (portal 1000 vs nothing) nor resolved
        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY])  # no self-heal re-fetch
        self.assertTrue(any("saldo_out" in line for line in logs.output))
        detail = [d for d in report.details if d["account_no"] == ACCOUNT_1][0]
        self.assertIsNone(detail["saldo_out"])
        self.assertIn("skipped", detail["reconcile"])
        self.assertIsNotNone(AccountSyncState.objects.get(link=self.link1).mismatch_alerted_at)
        self.assertEqual(report.accounts_ok, 2)

    def test_resolved_after_alerted_mismatch(self):
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(saldo_out="1000.00")]
        self.run_import("daytime")
        self.fake.statements[(ACCOUNT_1, TODAY)] = [
            statement(make_doc(1, day=TODAY, incoming=True), saldo_out="1000.00")
        ]

        report = self.run_import("daytime", now=NOW + timedelta(minutes=10))

        self.assertEqual(self.gw.call_count, 2)
        self.assertEqual(report.alerts, 1)
        self.assertIn("сошёлся", self.texts()[1])
        self.assertIsNone(AccountSyncState.objects.get(link=self.link1).mismatch_alerted_at)

    # --- own transfers --------------------------------------------------------------------

    def test_transfer_to_untracked_own_account_alerts(self):
        to_pending = make_doc(1, day=TODAY, incoming=False, counterparty=PENDING_ACCOUNT, amount="300.00")
        to_linked = make_doc(2, day=TODAY, incoming=False, counterparty=ACCOUNT_2, amount="200.00")
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(to_pending, to_linked, saldo_out="-500.00")]

        first = self.run_import("daytime")
        second = self.run_import("daytime", now=NOW + timedelta(minutes=10))

        self.assertEqual(self.gw.call_count, 1)
        self.assertEqual((first.alerts, second.alerts), (1, 0))
        self.assertIn("Перевод на свой счёт", self.texts()[0])
        self.assertIn(PENDING_ACCOUNT, self.texts()[0])
        self.assertEqual(BankExpense.objects.filter(wallet=self.wallet1).count(), 2)

    def test_transfer_to_ignored_own_account_alerts(self):
        doc = make_doc(1, day=TODAY, incoming=False, counterparty=IGNORED_ACCOUNT, amount="300.00")
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(doc, saldo_out="-300.00")]

        self.run_import("daytime")

        self.assertEqual(self.gw.call_count, 1)
        self.assertIn(IGNORED_ACCOUNT, self.texts()[0])

    def test_transfer_to_bank_service_account_does_not_alert(self):
        # Fees (16…), conversion block (22613), card top-up (23102) and salary (23106) transits:
        # the owner's own accounts, ignored or undecided, but routine — no alert.
        targets = [
            ("16413000905698846002", BankAccountLink.IGNORED),
            ("22613000205698846001", BankAccountLink.IGNORED),
            ("23102000305425326001", BankAccountLink.IGNORED),
            ("23106000704843803001", BankAccountLink.PENDING),
        ]
        docs = []
        for n, (account_no, decision) in enumerate(targets, start=1):
            reason = "служебный" if decision == BankAccountLink.IGNORED else ""
            BankAccountLink.objects.create(
                tenant=self.tenant, account_no=account_no, branch=MFO, decision=decision, ignore_reason=reason
            )
            docs.append(make_doc(n, day=TODAY, incoming=False, counterparty=account_no, amount="100.00"))
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(*docs, saldo_out="-400.00")]

        report = self.run_import("daytime")

        self.assertEqual(report.alerts, 0)
        self.gw.assert_not_called()
        self.assertFalse(SyncEvent.objects.filter(kind=SyncEvent.ALERT_OWN_TRANSFER).exists())
        self.assertEqual(BankExpense.objects.filter(wallet=self.wallet1).count(), 4)

    def test_own_transfer_already_loaded_by_n8n_does_not_alert(self):
        # n8n's expense rows have no external_id; the document is already in the portal.
        doc = make_doc(1, day=TODAY, incoming=False, counterparty=PENDING_ACCOUNT, amount="300.00")
        BankExpense.objects.create(
            tenant=self.tenant,
            created_by_id=1,
            external_id="",
            row_no=1,
            doc_date=TODAY,
            process_date=TODAY,
            expense_year=TODAY.year,
            expense_month=TODAY.month,
            expense_day=TODAY.day,
            doc_no=doc.num,
            debit_turnover=Decimal("300.00"),
            payment_purpose=doc.purpose,
            wallet=self.wallet1,
        )
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(doc, saldo_out="-300.00")]

        report = self.run_import("daytime")

        self.gw.assert_not_called()
        self.assertEqual(report.alerts, 0)
        self.assertEqual(BankExpense.objects.filter(wallet=self.wallet1).count(), 1)
        self.assertFalse(SyncEvent.objects.filter(kind=SyncEvent.MISSING_DOCS).exists())

    def test_own_transfer_only_for_new_documents(self):
        doc = make_doc(1, day=TODAY, incoming=False, counterparty=NEW_ACCOUNT, amount="300.00")
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(doc, saldo_out="-300.00")]
        self.run_import("daytime")  # NEW_ACCOUNT unknown yet: imported, no alert
        BankAccountLink.objects.create(tenant=self.tenant, account_no=NEW_ACCOUNT, branch=MFO)

        self.run_import("daytime", now=NOW + timedelta(minutes=10))

        self.gw.assert_not_called()

    # --- down alerts ----------------------------------------------------------------------

    def test_down_alert_after_an_hour_without_success(self):
        AccountSyncState.objects.create(
            link=self.link2, last_success_at=NOW - timedelta(minutes=61), consecutive_failures=1
        )
        self.fake.errors[ACCOUNT_2] = KapitalbankError(None, "HTTP 502")

        report = self.run_import("daytime")

        self.assertEqual(self.gw.call_count, 1)
        self.assertIn("не работает", self.texts()[0])
        self.assertIn("HTTP 502", self.texts()[0])
        self.assertEqual(report.alerts, 1)

    def test_no_down_alert_within_an_hour(self):
        AccountSyncState.objects.create(
            link=self.link2, last_success_at=NOW - timedelta(minutes=30), consecutive_failures=5
        )
        self.fake.errors[ACCOUNT_2] = KapitalbankError(None, "HTTP 502")

        self.run_import("daytime")

        self.gw.assert_not_called()
        self.assertEqual(AccountSyncState.objects.get(link=self.link2).consecutive_failures, 6)

    def test_single_daytime_failure_does_not_alert_down(self):
        # a daytime run fails once after an earlier success
        AccountSyncState.objects.create(link=self.link2, last_success_at=NOW - timedelta(hours=7))
        self.fake.errors[ACCOUNT_2] = KapitalbankError(None, "HTTP 502")

        self.run_import("daytime")

        self.gw.assert_not_called()
        self.assertEqual(AccountSyncState.objects.get(link=self.link2).consecutive_failures, 1)

        self.run_import("daytime", now=NOW + timedelta(minutes=10))

        self.assertEqual(self.gw.call_count, 1)
        self.assertIn("не работает", self.texts()[0])

    def test_nightly_failure_alerts_down_even_after_recent_success(self):
        AccountSyncState.objects.create(link=self.link2, last_success_at=NOW - timedelta(minutes=10))
        self.fake.errors[ACCOUNT_2] = KapitalbankError(None, "HTTP 502")

        self.run_import("nightly")

        self.assertEqual(self.gw.call_count, 1)
        self.assertIn("не работает", self.texts()[0])

    # --- lock and dry run -----------------------------------------------------------------

    def test_concurrent_run_is_skipped(self):
        other = self.other_connection()
        with other.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(%s)", [LOCK_ID])
        try:
            report = self.run_import("daytime")
        finally:
            with other.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [LOCK_ID])

        self.assertTrue(report.skipped_locked)
        self.assertEqual(self.factory_calls, 0)
        self.assertEqual(self.fake.calls, [])

    def test_lock_released_after_run(self):
        self.fake.errors[ACCOUNT_2] = ValueError("boom")
        self.run_import("daytime")

        other = self.other_connection()
        with other.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [LOCK_ID])
            acquired = cursor.fetchone()[0]
            cursor.execute("SELECT pg_advisory_unlock(%s)", [LOCK_ID])
        self.assertTrue(acquired)

    def test_lock_released_when_run_raises(self):
        with patch("apps.modules.kapitalbank.runner._enabled_connections", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.run_import("daytime")

        other = self.other_connection()
        with other.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [LOCK_ID])
            acquired = cursor.fetchone()[0]
            cursor.execute("SELECT pg_advisory_unlock(%s)", [LOCK_ID])
        self.assertTrue(acquired)

    def test_dry_run_writes_nothing(self):
        self.fake.accounts = [listed(NEW_ACCOUNT)]
        self.fake.statements[(ACCOUNT_1, TODAY)] = [
            statement(
                make_doc(1, day=TODAY, incoming=True),
                make_doc(2, day=TODAY, incoming=False, counterparty=PENDING_ACCOUNT),
                saldo_out="77.00",
            )
        ]
        self.fake.errors[ACCOUNT_2] = KapitalbankError(60102, "x")
        links_before = BankAccountLink.objects.count()

        report = self.run_import("nightly", dry_run=True)

        self.assertEqual(BankRevenue.objects.count(), 0)
        self.assertEqual(BankExpense.objects.count(), 0)
        self.assertFalse(Vendor.objects.filter(tenant=self.tenant).exists())
        self.assertEqual(SyncEvent.objects.count(), 0)
        self.assertEqual(AccountSyncState.objects.count(), 0)
        self.assertEqual(BankAccountLink.objects.count(), links_before)
        self.assertEqual(self.fake.list_calls, 0)
        self.gw.assert_not_called()
        self.assertEqual((report.accounts_ok, report.accounts_failed, report.alerts), (1, 1, 0))
        today_detail = [d for d in report.details if d["account_no"] == ACCOUNT_1 and d["day"] == TODAY.isoformat()]
        self.assertEqual(len(today_detail), 1)
        self.assertEqual(len(today_detail[0]["would_create"]), 2)
        self.assertEqual(today_detail[0]["portal_balance"], "0.00")

    # --- transfers between linked accounts ------------------------------------------------

    def test_transfer_between_two_linked_accounts_imports_both_sides(self):
        # …3004 -> …3001, both LINKED: expense on …3004, revenue on …3001, balances match.
        transfer = make_doc(7, day=TODAY, incoming=False, account=ACCOUNT_2, counterparty=ACCOUNT_1, amount="1000.00")
        self.fake.statements[(ACCOUNT_2, TODAY)] = [statement(transfer, saldo_out="-1000.00")]
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(transfer, saldo_out="1000.00")]

        report = self.run_import("daytime")

        self.assertEqual(BankExpense.objects.get(external_id="RUN7").wallet, self.wallet2)
        self.assertEqual(BankRevenue.objects.get(external_id="RUN7").wallet, self.wallet1)
        self.assertEqual((report.accounts_ok, report.accounts_failed, report.created, report.alerts), (2, 0, 2, 0))
        self.gw.assert_not_called()  # no missing-docs, no mismatch, no own-transfer alert
        self.assertFalse(SyncEvent.objects.filter(kind=SyncEvent.MISSING_DOCS).exists())
        for detail in report.details:
            self.assertEqual(detail["missing_external_ids"], [])
            self.assertEqual(detail["reconcile"], "match")
        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY])  # no self-heal re-fetch needed

    # --- cutover: dry run before enabling, account list refresh ---------------------------

    def test_dry_run_for_named_tenant_ignores_is_enabled(self):
        KapitalbankConnection.objects.filter(pk=self.conn.pk).update(is_enabled=False)
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(make_doc(1, day=TODAY, incoming=True), saldo_out="1000.00")]

        report = self.run_import("daytime", dry_run=True, tenant_subdomain="kp")

        self.assertEqual({acc for acc, _ in self.fake.calls}, {ACCOUNT_1, ACCOUNT_2})  # LINKED only
        self.assertEqual(report.accounts_ok, 2)
        detail = [d for d in report.details if d["account_no"] == ACCOUNT_1][0]
        self.assertEqual([i["external_id"] for i in detail["would_create"]], ["RUN1"])
        self.assertEqual(BankRevenue.objects.count(), 0)
        self.assertEqual(SyncEvent.objects.count(), 0)
        self.assertEqual(AccountSyncState.objects.count(), 0)
        self.gw.assert_not_called()

    def test_disabled_tenant_is_not_loaded_without_dry_run_or_tenant(self):
        KapitalbankConnection.objects.filter(pk=self.conn.pk).update(is_enabled=False)

        self.run_import("daytime", tenant_subdomain="kp")
        self.run_import("daytime", dry_run=True)

        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.factory_calls, 0)

    def test_dry_run_disabled_tenant_without_password_fails_cleanly(self):
        KapitalbankConnection.objects.filter(pk=self.conn.pk).update(is_enabled=False, password_enc="")

        report = self.run_import("daytime", dry_run=True, tenant_subdomain="kp")

        self.assertEqual(self.factory_calls, 0)
        self.assertEqual(report.accounts_failed, 2)
        self.assertEqual(SyncEvent.objects.count(), 0)

    def test_paused_connection_sends_nothing_to_the_bank(self):
        # The pause beats is_enabled and covers every run kind, dry runs for a named tenant included.
        KapitalbankConnection.objects.filter(pk=self.conn.pk).update(paused_at=NOW, pause_reason="банк заблокировал")

        self.run_import("daytime")
        self.run_import("nightly")
        self.run_import("daytime", dry_run=True, tenant_subdomain="kp")

        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.fake.list_calls, 0)
        self.assertEqual(self.factory_calls, 0)
        self.assertEqual(SyncEvent.objects.count(), 0)
        self.gw.assert_not_called()

    def test_refresh_accounts_refuses_while_paused(self):
        KapitalbankConnection.objects.filter(pk=self.conn.pk).update(paused_at=NOW)

        report = refresh_accounts(tenant_subdomain="kp", now=NOW, client_factory=self.factory)

        self.assertIn("на паузе", report.error)
        self.assertEqual(self.factory_calls, 0)
        self.assertEqual(self.fake.list_calls, 0)

    def test_paused_account_is_skipped_and_the_rest_loads(self):
        BankAccountLink.objects.filter(pk=self.link1.pk).update(paused_at=NOW, pause_reason="счёт закрывается")

        report = self.run_import("daytime")

        self.assertEqual({acc for acc, _ in self.fake.calls}, {ACCOUNT_2})
        self.assertEqual(report.accounts_ok, 1)
        self.assertFalse(AccountSyncState.objects.filter(link=self.link1).exists())
        self.link1.refresh_from_db()
        self.assertEqual(self.link1.decision, BankAccountLink.LINKED)  # the pause keeps the linkage
        self.assertEqual(self.link1.bank_account_id, self.bank_account1.pk)

    def test_account_paused_during_the_run_is_not_requested(self):
        # …3004 (link2) is processed first; pausing …3001 meanwhile stops it before its first request.
        original = self.fake.get_statement

        def get_statement(**kwargs):
            BankAccountLink.objects.filter(pk=self.link1.pk).update(paused_at=NOW)
            return original(**kwargs)

        self.fake.get_statement = get_statement
        self.run_import("daytime")

        self.assertEqual({acc for acc, _ in self.fake.calls}, {ACCOUNT_2})

    # --- authorization errors and the exchange window ---------------------------------------

    def test_refused_login_stops_tenant_pauses_and_alerts_once(self):
        # 16.12.2026: every account × day was a separate request, 5 wrong attempts locked the login.
        self.fake.errors[ACCOUNT_2] = KapitalbankAuthError(61003, f"Логин или пароль указаны не верно. Попытка 1 {LOGIN}")

        report = self.run_import("daytime")

        self.assertEqual(self.fake.calls, [(ACCOUNT_2, TODAY)])  # …3004 first; …3001 never asked
        self.assertEqual(report.paused, 1)
        self.assertEqual(report.accounts_failed, 2)
        self.conn.refresh_from_db()
        self.assertIsNotNone(self.conn.paused_at)
        self.assertIn("61003", self.conn.pause_reason)
        texts = self.texts()
        self.assertEqual(len(texts), 1)  # the pause message only: no down alert per account
        self.assertIn("обмен на паузе", texts[0])
        self.assertIn("make kapitalbank-resume TENANT=kp", texts[0])
        event = SyncEvent.objects.get(kind=SyncEvent.ERROR)
        self.assertEqual((event.payload["code"], event.payload["stage"]), (61003, "auth_pause"))
        self.assertFalse(AccountSyncState.objects.filter(consecutive_failures__gt=0).exists())
        blob = f"{self.conn.pause_reason} {texts} {list(SyncEvent.objects.values_list('message', 'payload'))}"
        for secret in (PASSWORD, LOGIN, BASIC_TOKEN):
            self.assertNotIn(secret, blob)

        self.run_import("daytime")
        self.run_import("nightly")

        self.assertEqual(self.fake.calls, [(ACCOUNT_2, TODAY)])  # paused: no request until resume
        self.assertEqual(len(self.texts()), 1)

    def test_refused_login_pauses_other_company_on_same_bank_login(self):
        # Lemonfit ONE and Lemonfit Havo: one bank login, one attempt counter at the bank.
        havo = Tenant.objects.create(name="Havo", subdomain="havo", is_active=True)
        TenantModuleConfig.objects.create(tenant=havo, module_key="bank", is_enabled=True)
        havo_conn = KapitalbankConnection(tenant=havo, login=LOGIN, is_enabled=True)
        havo_conn.set_password(PASSWORD)
        havo_conn.save()
        wallet = get_or_create_bank_wallet_for_account(tenant=havo, account_no=HAVO_ACCOUNT, mfo=MFO)
        BankAccountLink.objects.create(
            tenant=havo, account_no=HAVO_ACCOUNT, branch=MFO, name="Havo",
            decision=BankAccountLink.LINKED, bank_account=wallet.bank_account,
        )
        self.fake.errors[ACCOUNT_2] = KapitalbankAuthError(61003, "Логин или пароль указаны не верно. Попытка 1")

        report = self.run_import("daytime")

        self.assertEqual(self.fake.calls, [(ACCOUNT_2, TODAY)])  # Havo never asked the bank
        self.assertEqual(report.paused, 1)
        havo_conn.refresh_from_db()
        self.assertIsNotNone(havo_conn.paused_at)
        texts = self.texts()
        self.assertEqual(len(texts), 1)  # one message names both companies
        self.assertIn("TENANT=", texts[0])
        self.assertIn("havo", texts[0])
        self.assertNotIn(LOGIN, f"{texts} {list(SyncEvent.objects.values_list('message', 'payload'))}")

    def test_refused_login_on_account_list_pauses_before_statements(self):
        self.fake.list_error = KapitalbankAuthError(60103, "Учетная запись заблокирована")

        report = self.run_import("nightly")

        self.assertEqual(self.fake.list_calls, 1)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(report.paused, 1)
        self.conn.refresh_from_db()
        self.assertIn("60103", self.conn.pause_reason)
        self.assertEqual(len(self.texts()), 1)

    def test_refused_login_on_manual_refresh_pauses(self):
        self.fake.list_error = KapitalbankAuthError(60600, "Не верный логин или пароль")

        report = refresh_accounts(tenant_subdomain="kp", now=NOW, client_factory=self.factory)

        self.assertIn("паузу", report.error)
        self.conn.refresh_from_db()
        self.assertIsNotNone(self.conn.paused_at)
        self.assertEqual(len(self.texts()), 1)

    def test_pause_between_two_days_stops_further_requests(self):
        # A pause set while a run goes (make kapitalbank-pause, or the payroll sync's refused
        # login on the same bank login) stops it before the next day, not at the end of the run.
        fetched = []

        def pause_after_first(*, account_no, branch, day):
            fetched.append((account_no, day))
            KapitalbankConnection.objects.filter(pk=self.conn.pk).update(paused_at=NOW, pause_reason="вручную")
            return statement()

        self.fake.get_statement = pause_after_first
        yesterday = TODAY - timedelta(days=1)

        report = self.run_import("manual", days=[yesterday, TODAY], tenant_subdomain="kp")

        self.assertEqual(fetched, [(ACCOUNT_2, yesterday)])
        self.assertEqual(report.accounts_failed, 2)
        self.assertEqual(report.paused, 0)  # the owner's pause: no second message
        self.conn.refresh_from_db()
        self.assertEqual(self.conn.pause_reason, "вручную")
        self.gw.assert_not_called()

    def test_login_failure_without_verdict_fails_tenant_once(self):
        # Network / 5xx / no sid at login: the dead client stops the tenant, no pause, one event.
        self.fake.errors[ACCOUNT_2] = KapitalbankLoginError(None, "Вход в банк не удался: HTTP 502")

        report = self.run_import("daytime")

        self.assertEqual(self.fake.calls, [(ACCOUNT_2, TODAY)])
        self.assertEqual((report.accounts_failed, report.paused), (2, 0))
        self.conn.refresh_from_db()
        self.assertIsNone(self.conn.paused_at)
        event = SyncEvent.objects.get(kind=SyncEvent.ERROR, link=None)
        self.assertEqual(event.payload["stage"], "login")
        # …3004, on which the login failed, counts too: otherwise a one-account tenant never gets a down alert.
        for link in (self.link1, self.link2):
            self.assertEqual(AccountSyncState.objects.get(link=link).consecutive_failures, 1)

    def test_failed_past_day_in_recheck_keeps_other_days_and_is_reported(self):
        late_day, broken = TODAY - timedelta(days=3), TODAY - timedelta(days=2)
        self.fake.statements[(ACCOUNT_1, late_day)] = [statement(make_doc(1, day=late_day, incoming=True))]
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(saldo_out="3000.00")]
        self.fake.day_errors[(ACCOUNT_1, broken)] = KapitalbankError(None, "HTTP 502")

        report = self.run_import("nightly")

        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY] + PAST_DAYS + [TODAY])
        self.assertTrue(BankRevenue.objects.filter(external_id="RUN1", wallet=self.wallet1).exists())
        self.assertEqual((report.accounts_ok, report.accounts_failed), (1, 1))
        self.assertFalse(SyncEvent.objects.filter(kind=SyncEvent.ALERT_MISMATCH).exists())  # unverified
        self.assertEqual(self.gw.call_count, 1)
        self.assertIn("не работает", self.texts()[0])

    def test_monday_loads_weekend_when_balance_differs(self):
        # No exchange at weekends: a weekend document changes the balance, so Monday's 07:00 run re-fetches it.
        self.assertEqual(TODAY.weekday(), 0)
        monday_7 = NOW.replace(hour=2)  # 07:00 in Tashkent
        friday, saturday, sunday = (TODAY - timedelta(days=n) for n in (3, 2, 1))
        self.fake.statements[(ACCOUNT_1, saturday)] = [statement(make_doc(1, day=saturday, incoming=True))]
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(saldo_out="1000.00")]

        self.run_import("nightly", now=monday_7)

        self.assertTrue({friday, saturday, sunday, TODAY} <= set(self.fake.days(ACCOUNT_1)))
        self.assertTrue(BankRevenue.objects.filter(external_id="RUN1", wallet=self.wallet1).exists())
        self.assertEqual(self.fake.days(ACCOUNT_2), [TODAY])  # its balance matches: no past day is asked
        self.gw.assert_not_called()

    def test_weekend_scheduled_runs_send_nothing(self):
        for days_back in (1, 2):  # Sunday and Saturday at 12:00 Tashkent
            for mode in ("daytime", "nightly"):
                report = self.run_import(mode, now=NOW - timedelta(days=days_back))
                self.assertTrue(report.skipped_window)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.factory_calls, 0)

    def test_other_bank_errors_do_not_pause(self):
        self.fake.errors[ACCOUNT_2] = KapitalbankError(60102, "Доступ запрещён")

        self.run_import("daytime")

        self.conn.refresh_from_db()
        self.assertIsNone(self.conn.paused_at)
        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY])

    def test_scheduled_runs_outside_window_send_nothing(self):
        # Exchange window 07:00–20:00 Tashkent (UTC+5): 06:59, 20:00 and the old 05:45 / 22:00 runs.
        for mode, utc in (("daytime", (1, 59)), ("daytime", (15, 0)), ("nightly", (0, 45)), ("daytime", (17, 0))):
            with self.subTest(mode=mode, utc=utc):
                report = self.run_import(mode, now=NOW.replace(hour=utc[0], minute=utc[1]))
                self.assertTrue(report.skipped_window)
        self.assertEqual(self.factory_calls, 0)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(SyncEvent.objects.count(), 0)

        report = self.run_import("daytime", now=NOW.replace(hour=2, minute=0))  # 07:00: inside
        self.assertFalse(report.skipped_window)
        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY])

    def test_manual_run_outside_window_goes_with_warning(self):
        evening = NOW.replace(hour=16)  # 21:00 in Tashkent
        with self.assertLogs("apps.modules.kapitalbank.runner", level="WARNING") as logs:
            report = self.run_import("manual", now=evening, days=[TODAY], tenant_subdomain="kp")
        self.assertFalse(report.skipped_window)
        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY])
        self.assertIn("вне окна обмена", "\n".join(logs.output))

    def test_refresh_accounts_works_while_disabled_and_writes_links_only(self):
        KapitalbankConnection.objects.filter(pk=self.conn.pk).update(is_enabled=False)
        self.fake.accounts = [listed(ACCOUNT_1), listed(NEW_ACCOUNT)]

        report = refresh_accounts(tenant_subdomain="kp", now=NOW, client_factory=self.factory)

        self.assertEqual(report.error, "")
        self.assertEqual([link.account_no for link in report.links], [ACCOUNT_1, NEW_ACCOUNT])
        self.assertEqual(self.fake.list_calls, 1)
        self.assertEqual(self.fake.calls, [])  # no statements
        new = BankAccountLink.objects.get(tenant=self.tenant, account_no=NEW_ACCOUNT)
        self.assertEqual(new.decision, BankAccountLink.PENDING)
        self.assertEqual(new.currency, "UZS")
        self.link1.refresh_from_db()
        self.assertEqual(self.link1.decision, BankAccountLink.LINKED)
        self.assertEqual(self.link1.bank_account_id, self.bank_account1.pk)
        self.assertEqual(SyncEvent.objects.count(), 0)
        self.assertEqual(AccountSyncState.objects.count(), 0)
        self.assertEqual(BankRevenue.objects.count() + BankExpense.objects.count(), 0)
        self.gw.assert_not_called()
        other = self.other_connection()
        with other.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [LOCK_ID])
            acquired = cursor.fetchone()[0]
            cursor.execute("SELECT pg_advisory_unlock(%s)", [LOCK_ID])
        self.assertTrue(acquired)

    def test_refresh_accounts_errors_are_redacted(self):
        self.fake.list_error = RuntimeError(f"auth {LOGIN}:{PASSWORD} rejected")

        with self.assertLogs("apps.modules.kapitalbank.runner", level="ERROR") as logs:
            report = refresh_accounts(tenant_subdomain="kp", now=NOW, client_factory=self.factory)

        self.assertIn("Не удалось обновить список счетов", report.error)
        for text in [report.error, *logs.output]:
            self.assertNotIn(PASSWORD, text)
            self.assertNotIn("secretlogin", text)
        self.assertEqual(refresh_accounts(tenant_subdomain="nope", now=NOW, client_factory=self.factory).links, [])
        KapitalbankConnection.objects.filter(pk=self.conn.pk).update(password_enc="")
        no_password = refresh_accounts(tenant_subdomain="kp", now=NOW, client_factory=self.factory)
        self.assertIn("Пароль", no_password.error)
        self.assertEqual(self.factory_calls, 1)

    # --- nightly account list failure reaches the owner ----------------------------------

    def test_nightly_account_list_failure_alerts_owner_once_per_day(self):
        self.fake.list_error = KapitalbankError(None, f"HTTP 503 for {LOGIN}:{PASSWORD}")

        first = self.run_import("nightly")
        second = self.run_import("nightly", now=NOW + timedelta(minutes=10))

        self.assertEqual(self.gw.call_count, 1)
        self.assertEqual((first.alerts, second.alerts), (1, 0))
        text = self.texts()[0]
        self.assertIn("Список счетов", text)
        self.assertIn("HTTP 503", text)
        self.assertNotIn(PASSWORD, text)
        self.assertNotIn("secretlogin", text)
        event = SyncEvent.objects.get(dedup_key=f"accounts_refresh:{self.tenant.pk}:{TODAY.isoformat()}")
        self.assertNotIn(PASSWORD, event.message)
        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY] * 2)  # statements still loaded on both runs

    # --- tracking start, opening balance, service accounts --------------------------------

    def track_link1_from(self, day):
        BankAccountLink.objects.filter(pk=self.link1.pk).update(track_from=day)

    def test_days_before_track_from_are_not_loaded(self):
        self.track_link1_from(TODAY)

        report = self.run_import("manual", days=[*PAST_DAYS, TODAY], tenant_subdomain="kp")

        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY])
        self.assertEqual(self.fake.days(ACCOUNT_2), [*PAST_DAYS, TODAY])  # no track_from: every day
        self.assertEqual((report.accounts_ok, report.accounts_failed), (2, 0))
        self.assertFalse(SyncEvent.objects.filter(link=self.link1).exclude(kind=SyncEvent.IMPORTED).exists())
        self.gw.assert_not_called()

    def test_recheck_does_not_load_before_track_from(self):
        self.track_link1_from(TODAY - timedelta(days=2))
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(saldo_out="1000.00")]

        self.run_import("daytime")

        recheck = [TODAY - timedelta(days=2), TODAY - timedelta(days=1)]
        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY] + recheck + [TODAY])
        self.assertEqual(self.fake.days(ACCOUNT_2), [TODAY])
        self.assertEqual(self.gw.call_count, 1)
        self.assertIn("Расхождение остатка", self.texts()[0])

    def test_opening_balance_synced_once_from_saldo_in(self):
        self.track_link1_from(TODAY)
        doc = make_doc(1, day=TODAY, incoming=True, amount="200.00")
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(doc, saldo_in="1500.00", saldo_out="1700.00")]

        self.run_import("daytime")

        self.wallet1.refresh_from_db()
        self.link1.refresh_from_db()
        self.assertEqual(self.wallet1.opening_balance, Decimal("1500.00"))
        self.assertEqual(self.link1.opening_synced_at, NOW)
        self.gw.assert_not_called()  # opening 1500 + 200 = bank 1700

        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(doc, saldo_in="9999.00", saldo_out="1700.00")]
        self.run_import("daytime", now=NOW + timedelta(minutes=10))

        self.wallet1.refresh_from_db()
        self.link1.refresh_from_db()
        self.assertEqual(self.wallet1.opening_balance, Decimal("1500.00"))
        self.assertEqual(self.link1.opening_synced_at, NOW)
        self.wallet2.refresh_from_db()
        self.assertEqual(self.wallet2.opening_balance, Decimal("0.00"))  # no track_from: never synced

    def test_missed_opening_day_is_loaded_even_when_balances_match(self):
        # Attached at a weekend, emptied before Monday: 0 = 0, but the start day was never loaded.
        start = TODAY - timedelta(days=2)
        self.track_link1_from(start)
        self.fake.statements[(ACCOUNT_1, start)] = [
            statement(make_doc(1, day=start, incoming=False, amount="500.00"), saldo_in="500.00", saldo_out="0.00")
        ]

        self.run_import("daytime")

        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY, start, TODAY - timedelta(days=1), TODAY])
        self.link1.refresh_from_db()
        self.assertEqual(self.link1.opening_synced_at, NOW)
        self.assertTrue(BankExpense.objects.filter(external_id="RUN1", wallet=self.wallet1).exists())
        self.assertFalse(SyncEvent.objects.filter(kind=SyncEvent.ALERT_MISMATCH).exists())

        self.run_import("daytime", now=NOW + timedelta(minutes=10))
        self.assertEqual(len(self.fake.days(ACCOUNT_1)), 5)  # once: the next run asks only for today

    def test_first_night_after_attach_has_no_mismatch_alert(self):
        self.track_link1_from(TODAY)
        before = TODAY - timedelta(days=2)
        self.fake.statements[(ACCOUNT_1, before)] = [
            statement(make_doc(1, day=before, incoming=True, amount="500.00"), saldo_in="1000.00", saldo_out="1500.00")
        ]
        self.fake.statements[(ACCOUNT_1, TODAY)] = [
            statement(make_doc(2, day=TODAY, incoming=True, amount="200.00"), saldo_in="1500.00", saldo_out="1700.00")
        ]

        report = self.run_import("nightly")

        self.assertFalse(SyncEvent.objects.filter(kind=SyncEvent.ALERT_MISMATCH).exists())
        self.gw.assert_not_called()
        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY])
        self.assertFalse(BankRevenue.objects.filter(external_id="RUN1").exists())
        self.assertTrue(BankRevenue.objects.filter(external_id="RUN2", wallet=self.wallet1).exists())
        detail = [d for d in report.details if d["account_no"] == ACCOUNT_1][0]
        self.assertEqual(detail["reconcile"], "match")

    def test_service_typed_linked_account_not_loaded_but_is_own_target(self):
        service_wallet = get_or_create_bank_wallet_for_account(
            tenant=self.tenant, account_no=SERVICE_ACCOUNT, mfo=MFO, account_type=BankAccount.AccountType.SERVICE
        )
        BankAccountLink.objects.create(
            tenant=self.tenant, account_no=SERVICE_ACCOUNT, branch=MFO, name="Служебный",
            decision=BankAccountLink.LINKED, bank_account=service_wallet.bank_account,
        )
        doc = make_doc(1, day=TODAY, incoming=False, counterparty=SERVICE_ACCOUNT, amount="300.00")
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(doc, saldo_out="-300.00")]

        report = self.run_import("daytime")

        self.assertEqual(self.fake.days(SERVICE_ACCOUNT), [])
        self.assertEqual({acc for acc, _ in self.fake.calls}, {ACCOUNT_1, ACCOUNT_2})
        self.assertEqual((report.accounts_ok, report.accounts_failed), (2, 0))
        self.assertTrue(SyncEvent.objects.filter(link=self.link1, kind=SyncEvent.ALERT_OWN_TRANSFER).exists())
        self.assertEqual(self.gw.call_count, 1)
        self.assertIn("Перевод на свой счёт", self.texts()[0])
        self.assertIn(SERVICE_ACCOUNT, self.texts()[0])

    def test_mismatch_alert_shows_currency_for_foreign_wallet(self):
        Wallet.objects.filter(pk=self.wallet1.pk).update(currency="USD")
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(saldo_out="1000.00")]
        self.fake.statements[(ACCOUNT_2, TODAY)] = [statement(saldo_out="500.00")]

        self.run_import("daytime")

        self.assertEqual(self.gw.call_count, 2)
        usd = [t for t in self.texts() if "…3001" in t][0]
        uzs = [t for t in self.texts() if "…3004" in t][0]
        self.assertIn("Банк: 1 000,00 USD\nПортал: 0,00 USD\nРазница: -1 000,00 USD\n", usd)
        self.assertIn("Банк: 500,00\nПортал: 0,00\nРазница: -500,00\nСверка: ", uzs)
        self.assertNotIn("USD", uzs)
        self.assertNotIn("UZS", uzs)

    def test_own_transfer_alert_shows_currency_for_foreign_wallet(self):
        Wallet.objects.filter(pk=self.wallet1.pk).update(currency="USD")
        doc = make_doc(1, day=TODAY, incoming=False, counterparty=PENDING_ACCOUNT, amount="300.00")
        self.fake.statements[(ACCOUNT_1, TODAY)] = [statement(doc, saldo_out="-300.00")]

        self.run_import("daytime")

        self.assertEqual(self.gw.call_count, 1)
        self.assertIn("Сумма: 300,00 USD\n", self.texts()[0])

    # --- a new account found at night is attached and the owner is told -------------------

    def new_account_events(self):
        return SyncEvent.objects.filter(kind=SyncEvent.ALERT_NEW_ACCOUNT)

    def new_account_texts(self):
        return [t for t in self.texts() if "Открыт новый счёт" in t]

    def test_nightly_attaches_new_controlled_account_and_alerts(self):
        self.fake.accounts = [listed(ACCOUNT_1), listed(PENDING_ACCOUNT), listed(NEW_ACCOUNT)]

        report = self.run_import("nightly")

        new = BankAccountLink.objects.select_related("bank_account").get(tenant=self.tenant, account_no=NEW_ACCOUNT)
        self.assertEqual(new.decision, BankAccountLink.LINKED)
        self.assertEqual(new.track_from, TODAY)
        self.assertEqual(new.decided_at, NOW)
        self.assertIsNone(new.decided_by)
        self.assertEqual(new.bank_account.account_no, NEW_ACCOUNT)
        self.assertEqual(new.bank_account.account_type, BankAccount.AccountType.CONTROLLED)
        wallet = Wallet.objects.get(bank_account=new.bank_account)
        self.assertEqual(wallet.currency, "UZS")
        self.assertEqual(self.fake.days(NEW_ACCOUNT), [TODAY])  # loaded the same night, from today
        self.assertEqual(new.opening_synced_at, NOW)  # opening balance taken from today's saldo_in
        event = self.new_account_events().get()
        self.assertEqual(event.link_id, new.pk)
        self.assertEqual(event.dedup_key, f"new_account:{new.pk}")
        # An account that was already pending before tonight is not touched.
        old_pending = BankAccountLink.objects.get(tenant=self.tenant, account_no=PENDING_ACCOUNT)
        self.assertEqual(old_pending.decision, BankAccountLink.PENDING)
        self.assertEqual(self.fake.days(PENDING_ACCOUNT), [])
        texts = self.new_account_texts()
        self.assertEqual(len(texts), 1)
        self.assertIn(NEW_ACCOUNT, texts[0])
        self.assertIn("Тип: поставлен на контроль", texts[0])
        self.assertEqual((report.accounts_ok, report.accounts_failed), (3, 0))

    def test_nightly_new_service_account_ignored_with_alert(self):
        self.fake.accounts = [listed(NEW_SERVICE_ACCOUNT)]

        self.run_import("nightly")

        new = BankAccountLink.objects.get(tenant=self.tenant, account_no=NEW_SERVICE_ACCOUNT)
        self.assertEqual(new.decision, BankAccountLink.IGNORED)
        self.assertEqual(new.ignore_reason, SERVICE_IGNORE_REASON)
        self.assertEqual(new.decided_at, NOW)
        self.assertIsNone(new.decided_by)
        self.assertIsNone(new.bank_account_id)
        self.assertIsNone(new.card_account_id)
        self.assertFalse(BankAccount.objects.filter(account_no=NEW_SERVICE_ACCOUNT).exists())
        self.assertEqual(self.fake.days(NEW_SERVICE_ACCOUNT), [])
        self.assertEqual(self.new_account_events().get().link_id, new.pk)
        texts = self.new_account_texts()
        self.assertEqual(len(texts), 1)
        self.assertIn(NEW_SERVICE_ACCOUNT, texts[0])
        self.assertIn("Тип: служебный, не загружается", texts[0])

    def test_nightly_new_card_account_attached_to_corporate_cards(self):
        self.fake.accounts = [listed(NEW_CARD_ACCOUNT)]

        self.run_import("nightly")

        new = BankAccountLink.objects.get(tenant=self.tenant, account_no=NEW_CARD_ACCOUNT)
        self.assertEqual(new.decision, BankAccountLink.LINKED)
        self.assertIsNone(new.bank_account_id)
        self.assertEqual(new.track_from, TODAY)
        card = CorporateCardAccount.objects.get(pk=new.card_account_id)
        self.assertEqual(card.external_ref, NEW_CARD_ACCOUNT)
        self.assertEqual(card.wallet.wallet_type, Wallet.Type.CORPORATE_CARD)
        self.assertFalse(BankAccount.objects.filter(account_no=NEW_CARD_ACCOUNT).exists())
        self.assertEqual(self.fake.days(NEW_CARD_ACCOUNT), [TODAY])
        self.assertEqual(self.new_account_events().get().link_id, new.pk)
        texts = self.new_account_texts()
        self.assertEqual(len(texts), 1)
        self.assertIn("Тип: привязан в Корпоративные карты", texts[0])

    def test_new_account_alert_sent_once_across_nights(self):
        self.fake.accounts = [listed(ACCOUNT_1), listed(NEW_ACCOUNT)]

        self.run_import("nightly")
        second = self.run_import("nightly", now=NOW + timedelta(days=1))

        self.assertEqual(self.new_account_events().count(), 1)
        self.assertEqual(len(self.new_account_texts()), 1)
        self.assertEqual(second.alerts, 0)
        new = BankAccountLink.objects.get(tenant=self.tenant, account_no=NEW_ACCOUNT)
        self.assertEqual(new.decision, BankAccountLink.LINKED)
        self.assertEqual(new.track_from, TODAY)  # the second night does not re-attach it
        self.assertEqual(new.decided_at, NOW)

    def test_manual_refresh_leaves_new_accounts_pending(self):
        self.fake.accounts = [listed(NEW_ACCOUNT), listed(NEW_SERVICE_ACCOUNT), listed(NEW_CARD_ACCOUNT)]

        report = refresh_accounts(tenant_subdomain="kp", now=NOW, client_factory=self.factory)

        self.assertEqual(report.error, "")
        for account_no in (NEW_ACCOUNT, NEW_SERVICE_ACCOUNT, NEW_CARD_ACCOUNT):
            link = BankAccountLink.objects.get(tenant=self.tenant, account_no=account_no)
            self.assertEqual(link.decision, BankAccountLink.PENDING)
        self.assertEqual(SyncEvent.objects.count(), 0)
        self.assertFalse(BankAccount.objects.filter(account_no=NEW_ACCOUNT).exists())
        self.gw.assert_not_called()

    def test_daytime_run_does_not_attach(self):
        self.fake.accounts = [listed(NEW_ACCOUNT_2)]
        # Even a pending account first seen at this very moment is left alone by a daytime run.
        fresh = BankAccountLink.objects.create(tenant=self.tenant, account_no=NEW_ACCOUNT, branch=MFO)
        BankAccountLink.objects.filter(pk=fresh.pk).update(first_seen_at=NOW)

        report = self.run_import("daytime")

        self.assertEqual(self.fake.list_calls, 0)
        self.assertFalse(BankAccountLink.objects.filter(account_no=NEW_ACCOUNT_2).exists())
        fresh.refresh_from_db()
        self.assertEqual(fresh.decision, BankAccountLink.PENDING)
        self.assertEqual(self.fake.days(NEW_ACCOUNT), [])
        self.assertFalse(self.new_account_events().exists())
        self.assertEqual(report.accounts_ok, 2)
        self.gw.assert_not_called()

    def test_nightly_new_account_attach_failure_still_alerts(self):
        # The portal already has this account with a USD wallet; the bank lists it in UZS.
        get_or_create_bank_wallet_for_account(tenant=self.tenant, account_no=NEW_ACCOUNT, mfo=MFO, currency="USD")
        self.fake.accounts = [listed(NEW_ACCOUNT), listed(NEW_ACCOUNT_2)]

        report = self.run_import("nightly")

        failed = BankAccountLink.objects.get(tenant=self.tenant, account_no=NEW_ACCOUNT)
        self.assertEqual(failed.decision, BankAccountLink.PENDING)
        self.assertIsNone(failed.bank_account_id)
        self.assertIsNone(failed.track_from)
        self.assertEqual(self.fake.days(NEW_ACCOUNT), [])
        # The other new account of the same night is still attached and loaded.
        ok = BankAccountLink.objects.get(tenant=self.tenant, account_no=NEW_ACCOUNT_2)
        self.assertEqual(ok.decision, BankAccountLink.LINKED)
        self.assertEqual(self.fake.days(NEW_ACCOUNT_2), [TODAY])
        self.assertEqual(self.new_account_events().count(), 2)
        event = self.new_account_events().get(link=failed)
        self.assertEqual(event.payload["problem"], OTHER_CURRENCY)
        text = [t for t in self.new_account_texts() if NEW_ACCOUNT in t][0]
        self.assertIn(
            f"Тип: не удалось поставить на контроль автоматически: {OTHER_CURRENCY}; привяжите вручную в админке",
            text,
        )
        self.assertNotIn("Тип: поставлен на контроль", text)
        self.assertEqual((report.accounts_ok, report.accounts_failed), (3, 0))

    def test_nightly_new_account_unexpected_error_does_not_stop_others(self):
        from .classification import new_account_outcome as real_new_account_outcome

        def flaky(link, **kwargs):
            if link.account_no == NEW_ACCOUNT:
                raise RuntimeError(f"boom {PASSWORD}")
            return real_new_account_outcome(link, **kwargs)

        self.fake.accounts = [listed(NEW_ACCOUNT), listed(NEW_ACCOUNT_2)]

        with patch("apps.modules.kapitalbank.runner.new_account_outcome", side_effect=flaky):
            with self.assertLogs("apps.modules.kapitalbank.runner", level="ERROR") as logs:
                report = self.run_import("nightly")

        failed = BankAccountLink.objects.get(tenant=self.tenant, account_no=NEW_ACCOUNT)
        self.assertEqual(failed.decision, BankAccountLink.PENDING)
        ok = BankAccountLink.objects.get(tenant=self.tenant, account_no=NEW_ACCOUNT_2)
        self.assertEqual(ok.decision, BankAccountLink.LINKED)
        self.assertEqual(self.new_account_events().count(), 2)
        self.assertEqual(self.new_account_events().get(link=failed).payload["decision"], BankAccountLink.PENDING)
        self.assertEqual(self.fake.days(ACCOUNT_1), [TODAY])  # the tenant is still loaded
        self.assertEqual((report.accounts_ok, report.accounts_failed), (3, 0))
        for text in [*logs.output, *self.texts()]:
            self.assertNotIn(PASSWORD, text)

    def gateway_down(self):
        self.gw.side_effect = None
        self.gw.return_value = None  # non-OK / unreachable gateway: the send fails

    def gateway_up(self):
        self.gw.reset_mock()
        self.gw.side_effect = gateway_ok()

    def delivered_new_account_events(self, link):
        return SyncEvent.objects.filter(kind=SyncEvent.ALERT_NEW_ACCOUNT, dedup_key=f"new_account:{link.pk}")

    def test_new_account_alert_retried_next_night_after_failed_send(self):
        self.fake.accounts = [listed(ACCOUNT_1), listed(NEW_ACCOUNT)]
        self.gateway_down()

        self.run_import("nightly")

        new = BankAccountLink.objects.get(tenant=self.tenant, account_no=NEW_ACCOUNT)
        self.assertEqual(new.decision, BankAccountLink.LINKED)  # attached although the message failed
        self.assertFalse(self.delivered_new_account_events(new).exists())
        self.assertTrue(self.new_account_events().filter(link=new, payload__failed=True).exists())

        self.gateway_up()
        second = self.run_import("nightly", now=NOW + timedelta(days=1))

        texts = self.new_account_texts()
        self.assertEqual(len(texts), 1)
        self.assertIn(NEW_ACCOUNT, texts[0])
        self.assertIn("Тип: поставлен на контроль", texts[0])
        self.assertEqual(self.delivered_new_account_events(new).count(), 1)
        self.assertEqual(second.alerts, 1)
        new.refresh_from_db()
        # Attached once, on the first night: the retry only resends the message.
        self.assertEqual(new.decided_at, NOW)
        self.assertEqual(new.track_from, TODAY)
        self.assertEqual(BankAccount.objects.filter(tenant=self.tenant, account_no=NEW_ACCOUNT).count(), 1)

        self.gateway_up()
        self.run_import("nightly", now=NOW + timedelta(days=2))

        self.assertEqual(self.new_account_texts(), [])  # delivered: never sent again
        self.assertEqual(self.delivered_new_account_events(new).count(), 1)

    def test_new_account_attach_retried_next_night_when_first_night_failed(self):
        # Night 1: the attach fails (portal wallet in USD, bank says UZS) and the message is not delivered.
        usd_wallet = get_or_create_bank_wallet_for_account(
            tenant=self.tenant, account_no=NEW_ACCOUNT, mfo=MFO, currency="USD"
        )
        self.fake.accounts = [listed(NEW_ACCOUNT)]
        self.gateway_down()

        self.run_import("nightly")

        new = BankAccountLink.objects.get(tenant=self.tenant, account_no=NEW_ACCOUNT)
        self.assertEqual(new.decision, BankAccountLink.PENDING)
        self.assertEqual(self.fake.days(NEW_ACCOUNT), [])
        self.assertFalse(self.delivered_new_account_events(new).exists())

        # Before night 2 the wallet currency is corrected: the retry now attaches it.
        Wallet.objects.filter(pk=usd_wallet.pk).update(currency="UZS")
        self.gateway_up()
        self.run_import("nightly", now=NOW + timedelta(days=1))

        new.refresh_from_db()
        self.assertEqual(new.decision, BankAccountLink.LINKED)
        self.assertEqual(new.bank_account_id, usd_wallet.bank_account_id)
        self.assertEqual(new.track_from, TODAY + timedelta(days=1))
        self.assertEqual(new.decided_at, NOW + timedelta(days=1))
        self.assertEqual(self.fake.days(NEW_ACCOUNT), [TODAY + timedelta(days=1)])  # loaded that night
        texts = self.new_account_texts()
        self.assertEqual(len(texts), 1)
        self.assertIn("Тип: поставлен на контроль", texts[0])
        self.assertNotIn("не удалось", texts[0])
        self.assertEqual(self.delivered_new_account_events(new).count(), 1)

    def test_new_account_still_failing_attach_is_alerted_on_retry(self):
        get_or_create_bank_wallet_for_account(tenant=self.tenant, account_no=NEW_ACCOUNT, mfo=MFO, currency="USD")
        self.fake.accounts = [listed(NEW_ACCOUNT)]
        self.gateway_down()
        self.run_import("nightly")

        self.gateway_up()
        self.run_import("nightly", now=NOW + timedelta(days=1))

        new = BankAccountLink.objects.get(tenant=self.tenant, account_no=NEW_ACCOUNT)
        self.assertEqual(new.decision, BankAccountLink.PENDING)
        texts = self.new_account_texts()
        self.assertEqual(len(texts), 1)
        self.assertIn(f"не удалось поставить на контроль автоматически: {OTHER_CURRENCY}", texts[0])
        self.assertEqual(self.delivered_new_account_events(new).count(), 1)
