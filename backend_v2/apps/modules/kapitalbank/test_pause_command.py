from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DEFAULT_DB_ALIAS, connections
from django.test import TestCase

from apps.tenants.models import Tenant

from .fixtures import KapitalbankFixtures
from .models import BankAccountLink, KapitalbankConnection
from .runner import LOCK_ID


def _call(*args):
    out = StringIO()
    call_command("kapitalbank_pause", *args, stdout=out)
    return out.getvalue()


class KapitalbankPauseCommandTests(KapitalbankFixtures, TestCase):
    def setUp(self):
        self.make_fixtures()
        self.conn = KapitalbankConnection.objects.create(tenant=self.tenant, login="IB#one", is_enabled=True)
        self.beta = Tenant.objects.create(name="Beta", subdomain="beta", is_active=True)
        self.off = KapitalbankConnection.objects.create(tenant=self.beta, login="IB#two", is_enabled=False)

    def _reload(self):
        self.conn.refresh_from_db()
        self.off.refresh_from_db()

    def test_pause_all_keeps_is_enabled_and_resume_restores_it(self):
        out = _call("--reason", "Банк заблокировал учётки")
        self._reload()
        self.assertIn("Поставлено на паузу: 2 из 2", out)
        for conn in (self.conn, self.off):
            self.assertIsNotNone(conn.paused_at)
            self.assertEqual(conn.pause_reason, "Банк заблокировал учётки")
        self.assertTrue(self.conn.is_enabled)
        self.assertFalse(self.off.is_enabled)

        out = _call("--resume")
        self._reload()
        self.assertIn("Пауза снята: 2 из 2", out)
        self.assertIsNone(self.conn.paused_at)
        self.assertEqual(self.conn.pause_reason, "")
        self.assertTrue(self.conn.is_enabled)
        self.assertFalse(self.off.is_enabled)  # resume never switches on what was off before the pause

    def test_pause_one_tenant_by_subdomain_or_id(self):
        _call("--tenant", "kp")
        self._reload()
        self.assertIsNotNone(self.conn.paused_at)
        self.assertEqual(self.conn.pause_reason, "пауза через make kapitalbank-pause")
        self.assertIsNone(self.off.paused_at)

        _call("--tenant", str(self.beta.pk))
        self._reload()
        self.assertIsNotNone(self.off.paused_at)

    def test_repeated_pause_keeps_the_first_time(self):
        _call()
        self._reload()
        first = self.conn.paused_at
        out = _call("--reason", "ещё раз")
        self._reload()
        self.assertIn("Поставлено на паузу: 0 из 2", out)
        self.assertEqual(self.conn.paused_at, first)
        self.assertEqual(self.conn.pause_reason, "ещё раз")

    def test_unknown_tenant_changes_nothing(self):
        with self.assertRaises(CommandError):
            _call("--tenant", "kp,nope")
        self._reload()
        self.assertIsNone(self.conn.paused_at)

    def test_status_changes_nothing(self):
        out = _call("--status")
        self._reload()
        self.assertIsNone(self.conn.paused_at)
        self.assertIn("kp (id", out)
        self.assertIn("работает", out)
        self.assertIn("выключено", out)

    def test_status_and_resume_are_exclusive(self):
        with self.assertRaises(CommandError):
            _call("--status", "--resume")

    def test_reason_only_with_pause(self):
        for flag in ("--resume", "--status"):
            with self.subTest(flag), self.assertRaises(CommandError):
                _call(flag, "--reason", "x")

    def test_blank_reason_falls_back_to_default(self):
        _call("--tenant", "kp", "--reason", "   ")
        self._reload()
        self.assertEqual(self.conn.pause_reason, "пауза через make kapitalbank-pause")

    def test_warns_when_a_run_is_in_progress(self):
        other = connections.create_connection(DEFAULT_DB_ALIAS)
        try:
            with other.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_lock(%s)", [LOCK_ID])
            out = _call("--tenant", "kp")
            with other.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [LOCK_ID])
        finally:
            other.close()
        self.assertIn("сейчас идёт импорт выписок", out)
        self.assertNotIn("синхронизация выплат", out)
        self.assertNotIn("ВНИМАНИЕ", _call("--tenant", "kp"))


class KapitalbankAccountPauseCommandTests(KapitalbankFixtures, TestCase):
    A1 = "20208000900000000001"
    A2 = "20208000900000000002"

    def setUp(self):
        self.make_fixtures()
        self.conn = KapitalbankConnection.objects.create(tenant=self.tenant, login="IB#one", is_enabled=True)
        self.link1 = BankAccountLink.objects.create(tenant=self.tenant, account_no=self.A1, branch="01158")
        self.link2 = BankAccountLink.objects.create(tenant=self.tenant, account_no=self.A2, branch="01158")
        beta = Tenant.objects.create(name="Beta", subdomain="beta", is_active=True)
        KapitalbankConnection.objects.create(tenant=beta, login="IB#two", is_enabled=True)
        # The same number at another tenant must stay untouched.
        self.foreign = BankAccountLink.objects.create(tenant=beta, account_no=self.A1, branch="01158")

    def _reload(self):
        for obj in (self.conn, self.link1, self.link2, self.foreign):
            obj.refresh_from_db()

    def test_pause_and_resume_one_account(self):
        out = _call("--tenant", "kp", "--account", self.A1, "--reason", "счёт закрывается")
        self._reload()
        self.assertIn("Счета поставлены на паузу (kp): 1 из 1", out)
        self.assertIn(f"счёт {self.A1} есть и у другой компании", out)
        self.assertIsNotNone(self.link1.paused_at)
        self.assertEqual(self.link1.pause_reason, "счёт закрывается")
        self.assertIsNone(self.link2.paused_at)
        self.assertIsNone(self.foreign.paused_at)
        self.assertIsNone(self.conn.paused_at)  # the company keeps working

        status = _call("--status")
        self.assertIn(f"счёт {self.A1}", status)
        self.assertIn("счёт закрывается", status)

        out = _call("--resume", "--tenant", "kp", "--account", self.A1)
        self._reload()
        self.assertIn("Пауза счетов снята (kp): 1 из 1", out)
        self.assertIn("make import-kapitalbank MODE=manual TENANT=kp DATE_FROM=", out)
        self.assertIsNone(self.link1.paused_at)
        self.assertEqual(self.link1.pause_reason, "")

    def test_account_needs_exactly_one_tenant(self):
        for args in (["--account", self.A1], ["--tenant", "kp,beta", "--account", self.A1]):
            with self.subTest(args), self.assertRaises(CommandError):
                _call(*args)
        self._reload()
        self.assertIsNone(self.link1.paused_at)

    def test_unknown_account_changes_nothing(self):
        with self.assertRaises(CommandError):
            _call("--tenant", "kp", "--account", f"{self.A1},20208000999999999999")
        self._reload()
        self.assertIsNone(self.link1.paused_at)

    def test_warns_when_the_whole_company_is_paused(self):
        _call("--tenant", "kp")
        out = _call("--tenant", "kp", "--account", self.A2)
        self.assertIn("вся компания на паузе", out)
