"""Bank session storage, the automatic pause on a refused login and the exchange window (16.12.2026:
the bank locked every login after 5 wrong attempts sent within a second, at 18:10 Tashkent)."""

import re
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase, TestCase

from apps.tenants.models import Tenant

from .client import KapitalbankAuthError
from .fixtures import KapitalbankFixtures
from .models import KapitalbankAlertSettings, KapitalbankConnection, SyncEvent
from .session import ConnectionSessionStore, pause_on_auth_error
from .window import in_exchange_window

PASSWORD = "S3cret-bank-pass"
LOGIN = "IB#secretlogin"
NOW = datetime(2026, 12, 17, 7, 0, tzinfo=dt_timezone.utc)  # 12:00 in Tashkent
SEND = "apps.modules.kapitalbank.alerts._send_text"


class SessionStoreTests(KapitalbankFixtures, TestCase):
    def setUp(self):
        self.make_fixtures()
        self.conn = KapitalbankConnection(tenant=self.tenant, login=LOGIN, is_enabled=True)
        self.conn.set_password(PASSWORD)
        self.conn.save()
        self.store = ConnectionSessionStore(self.conn)

    def test_sid_is_stored_encrypted_and_expires(self):
        self.store.save("bank-sid-1", NOW + timedelta(hours=23))
        self.conn.refresh_from_db()
        self.assertTrue(self.conn.session_enc)
        self.assertNotIn("bank-sid-1", self.conn.session_enc)
        self.assertEqual(self.store.load(NOW), "bank-sid-1")
        self.assertEqual(self.store.load(NOW + timedelta(hours=23)), "")

    def test_discard_keeps_a_newer_sid_of_another_run(self):
        self.store.save("new-sid", NOW + timedelta(hours=23))
        self.store.discard("old-sid")
        self.assertEqual(self.store.load(NOW), "new-sid")
        self.store.discard("new-sid")
        self.assertEqual(self.store.load(NOW), "")

    def test_password_change_drops_the_session(self):
        self.store.save("bank-sid-1", NOW + timedelta(hours=23))
        self.conn.refresh_from_db()
        self.conn.set_password("New-pass-1")
        self.conn.save()
        self.assertEqual(self.store.load(NOW), "")

    def test_session_is_shared_by_connections_with_one_bank_login(self):
        # lemonfit and lemonhavo: one bank login, one session; a second login would be a second attempt.
        other_tenant = Tenant.objects.create(name="Havo", subdomain="havo", is_active=True)
        other = KapitalbankConnection(tenant=other_tenant, login=LOGIN, is_enabled=True)
        other.set_password(PASSWORD)
        other.save()
        self.store.save("bank-sid-1", NOW + timedelta(hours=23))
        self.assertEqual(ConnectionSessionStore(other).load(NOW), "bank-sid-1")
        ConnectionSessionStore(other).discard("bank-sid-1")
        self.assertEqual(self.store.load(NOW), "")


    def test_admin_password_change_drops_the_session_of_the_whole_login(self):
        from .admin import KapitalbankConnectionForm

        other_tenant = Tenant.objects.create(name="Havo", subdomain="havo", is_active=True)
        other = KapitalbankConnection(tenant=other_tenant, login=LOGIN, is_enabled=True)
        other.set_password(PASSWORD)
        other.save()
        ConnectionSessionStore(other).save("bank-sid-1", NOW + timedelta(hours=23))
        form = KapitalbankConnectionForm(
            data={"tenant": self.tenant.pk, "login": LOGIN, "is_enabled": "on", "password": "New-pass-1"},
            instance=self.conn,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertEqual(ConnectionSessionStore(other).load(NOW), "")

class PauseOnAuthErrorTests(KapitalbankFixtures, TestCase):
    def setUp(self):
        self.make_fixtures()
        self.conn = KapitalbankConnection(tenant=self.tenant, login=LOGIN, is_enabled=True)
        self.conn.set_password(PASSWORD)
        self.conn.save()
        ConnectionSessionStore(self.conn).save("bank-sid-1", NOW + timedelta(hours=23))
        alert_settings = KapitalbankAlertSettings.load()
        alert_settings.recipient = self.owner
        alert_settings.save()

    @patch(SEND, return_value=True)
    def test_pause_once_with_one_message_and_no_secrets(self, send):
        exc = KapitalbankAuthError(61003, f"Логин или пароль указаны не верно. Попытка 1 ({LOGIN}, bank-sid-1)")

        first = pause_on_auth_error(self.conn, exc, now=NOW, source="import:daytime", secrets=["bank-sid-1"])
        again = pause_on_auth_error(self.conn, exc, now=NOW + timedelta(minutes=10), source="payroll_card:hourly")

        self.assertEqual((first, again), (True, False))
        self.conn.refresh_from_db()
        self.assertEqual(self.conn.paused_at, NOW)
        self.assertTrue(self.conn.pause_reason.startswith("Банк отклонил вход (код 61003)"))
        self.assertEqual((self.conn.session_enc, self.conn.session_expires_at), ("", None))
        self.assertTrue(self.conn.is_enabled)  # resume restores exactly this
        self.assertEqual(send.call_count, 1)
        text = send.call_args.kwargs["text"]
        self.assertIn("61003", text)
        self.assertIn(f"make kapitalbank-resume TENANT={self.tenant.subdomain}", text)
        events = list(SyncEvent.objects.values_list("kind", "message", "payload"))
        self.assertEqual(len([e for e in events if e[2].get("stage") == "auth_pause"]), 2)  # error + alert
        blob = f"{self.conn.pause_reason} {text} {events}"
        for secret in (PASSWORD, LOGIN, "bank-sid-1"):
            self.assertNotIn(secret, blob)

    @patch(SEND, return_value=True)
    def test_manual_pause_is_kept_and_not_alerted_again(self, send):
        KapitalbankConnection.objects.filter(pk=self.conn.pk).update(paused_at=NOW, pause_reason="вручную")

        paused = pause_on_auth_error(self.conn, KapitalbankAuthError(60103, "Учетная запись заблокирована"), now=NOW, source="x")

        self.assertFalse(paused)
        self.conn.refresh_from_db()
        self.assertEqual(self.conn.pause_reason, "вручную")
        send.assert_not_called()

    @patch(SEND, return_value=True)
    def test_refused_login_pauses_every_connection_on_it_with_one_message(self, send):
        other_tenant = Tenant.objects.create(name="Havo", subdomain="havo", is_active=True)
        other = KapitalbankConnection(tenant=other_tenant, login=LOGIN, is_enabled=True)
        other.set_password(PASSWORD)
        other.save()
        unrelated = KapitalbankConnection(tenant=Tenant.objects.create(name="X", subdomain="x", is_active=True), login="IB#other")
        unrelated.set_password(PASSWORD)
        unrelated.save()

        paused = pause_on_auth_error(self.conn, KapitalbankAuthError(61003, "Попытка 1"), now=NOW, source="import:daytime")

        self.assertTrue(paused)
        other.refresh_from_db()
        unrelated.refresh_from_db()
        self.assertEqual(other.paused_at, NOW)
        self.assertIsNone(unrelated.paused_at)
        self.assertEqual(send.call_count, 1)
        self.assertIn("TENANT=", send.call_args.kwargs["text"])
        self.assertIn("havo", send.call_args.kwargs["text"])
        self.assertFalse(pause_on_auth_error(other, KapitalbankAuthError(61003, "Попытка 2"), now=NOW, source="x"))
        self.assertEqual(send.call_count, 1)


class ExchangeWindowTests(SimpleTestCase):
    def test_window_is_7_to_20_tashkent(self):
        tashkent = lambda h, m: datetime(2026, 12, 17, h, m, tzinfo=dt_timezone.utc) - timedelta(hours=5)  # noqa: E731
        self.assertFalse(in_exchange_window(tashkent(6, 59)))
        self.assertTrue(in_exchange_window(tashkent(7, 0)))
        self.assertTrue(in_exchange_window(tashkent(19, 59)))
        self.assertFalse(in_exchange_window(tashkent(20, 0)))

    def test_no_exchange_on_saturday_and_sunday(self):
        for day in (19, 20):  # 19.12.2026 is a Saturday
            for hour in (0, 7, 12, 18):
                moment = datetime(2026, 12, day, hour, 0, tzinfo=dt_timezone.utc) - timedelta(hours=5)
                self.assertFalse(in_exchange_window(moment), (day, hour))
        self.assertTrue(in_exchange_window(datetime(2026, 12, 21, 7, 0, tzinfo=dt_timezone.utc)))  # Monday 12:00

    def test_crontab_bank_jobs_only_inside_window(self):
        crontab = (Path(settings.BASE_DIR) / "cron" / "crontab").read_text()
        self.assertRegex(crontab, r"(?m)^TZ=Asia/Tashkent$")
        jobs = [
            line.split()
            for line in crontab.splitlines()
            if not line.startswith("#")
            and ("import_kapitalbank_statements" in line or "sync_payroll_card_payouts" in line)
        ]
        self.assertEqual(len(jobs), 5)
        for minute, hour, _dom, _month, weekday, *_ in jobs:
            self.assertEqual(weekday, "1-5", (minute, hour))  # Monday to Friday only
            hours = _expand(hour, 0, 23)
            minutes = _expand(minute, 0, 59)
            self.assertTrue(hours and min(hours) >= 7 and max(hours) <= 19, (minute, hour))
            self.assertTrue(minutes)
        starts = {
            (" ".join(job[:2]), next(job[i + 1] for i, w in enumerate(job) if w == "--mode")): job
            for job in jobs
        }
        # Account list run at 07:00 (statements), full run at 07:30 (payroll, after the statements resolve batch tenants);
        # daytime import never at 07:00, where it would take the run lock from the account list run.
        self.assertIn(("0 7", "nightly"), starts)
        self.assertIn(("30 7", "nightly"), starts)
        for (when, mode), job in starts.items():
            if mode == "daytime":
                self.assertNotIn(0, [m for m in _expand(job[0], 0, 59) if 7 in _expand(job[1], 0, 23)])


def _expand(field: str, low: int, high: int) -> list[int]:
    """Minimal cron field parser: n, a-b, */s, a-b/s and lists; '*' alone is rejected (whole range)."""
    values: list[int] = []
    for part in field.split(","):
        match = re.fullmatch(r"(\*|\d+(?:-\d+)?)(?:/(\d+))?", part)
        if match is None or (match.group(1) == "*" and match.group(2) is None and (low, high) == (0, 23)):
            return []
        base, step = match.group(1), int(match.group(2) or 1)
        if base == "*":
            start, end = low, high
        elif "-" in base:
            start, end = map(int, base.split("-"))
        else:
            start = end = int(base)
        values.extend(range(start, end + 1, step))
    return values
