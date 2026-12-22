from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from apps.modules.cash_withdrawals.fixtures import gateway_ok
from apps.modules.telegram_approvals.fixtures import (
    CONNECTION_LOST,
    QUEUED,
    answers,
    delivered,
    patch_gateway,
    run_reconcile,
    sent_keys,
)

from .alerts import (
    format_amount,
    notify_down,
    notify_missing_docs,
    notify_mismatch,
    notify_new_account,
    notify_own_transfer,
    notify_resolved,
    send_owner_alert,
)
from .classification import HAS_MOVEMENTS, KIND_CONTROLLED, KIND_INFORMATIONAL
from .client import StatementDoc
from .fixtures import ACCOUNT_1, ACCOUNT_2, MFO, KapitalbankFixtures
from .models import AccountSyncState, BankAccountLink, KapitalbankAlertSettings, KapitalbankConnection, SyncEvent

PASSWORD = "S3cret-bank-pass"


def utc(day, hour, minute):
    return datetime(2026, 10, day, hour, minute, tzinfo=timezone.utc)


class AlertsTests(KapitalbankFixtures, TestCase):
    def setUp(self):
        self.make_fixtures()
        conn = KapitalbankConnection(tenant=self.tenant, login="IB#secretlogin", is_enabled=True)
        conn.set_password(PASSWORD)
        conn.save()
        settings_obj = KapitalbankAlertSettings.load()
        settings_obj.recipient = self.owner
        settings_obj.save()
        self.link = BankAccountLink.objects.create(
            tenant=self.tenant, account_no=ACCOUNT_1, branch=MFO, name="Расчетный счет 1",
            decision=BankAccountLink.LINKED, bank_account=self.bank_account1,
        )

    def doc(self):
        return StatementDoc(
            general_id="GEN1", b2_id="B1", num="1", ddate=date(2026, 10, 20), vdate=date(2026, 10, 20),
            acc_dt=ACCOUNT_1, acc_ct=ACCOUNT_2, name_dt="A", name_ct="B", inn_dt="1", inn_ct="2",
            mfo_dt=MFO, mfo_ct=MFO, purpose="Перевод <между> своими", dtype="21",
            amount=Decimal("1500000.50"), state=1, dir=2,
        )

    def test_format_amount(self):
        self.assertEqual(format_amount(Decimal("-361569643.41")), "-361 569 643,41")
        self.assertEqual(format_amount(Decimal("5")), "5,00")

    @patch_gateway()
    def test_mismatch_sent_once_then_daily(self, gw):
        gw.side_effect = gateway_ok()
        kw = dict(bank=Decimal("1000.00"), portal=Decimal("-361568643.41"))
        self.assertTrue(notify_mismatch(self.link, now=utc(1, 10, 0), **kw))
        self.assertFalse(notify_mismatch(self.link, now=utc(1, 10, 10), **kw))
        self.assertTrue(notify_mismatch(self.link, now=utc(2, 10, 20), **kw))
        self.assertEqual(gw.call_count, 2)
        payload = gw.call_args_list[0].kwargs["payload"]
        self.assertEqual(payload["recipient_id"], "1387986")
        self.assertIn("-361 569 643,41", payload["text"])
        self.assertIn("Kolberg Plus", payload["text"])
        self.assertIn("…3001", payload["text"])

    @patch_gateway()
    def test_resolved_sent_once_after_mismatch(self, gw):
        gw.side_effect = gateway_ok()
        self.assertFalse(notify_resolved(self.link, now=utc(1, 9, 0)))
        notify_mismatch(self.link, bank=Decimal("1"), portal=Decimal("2"), now=utc(1, 10, 0))
        self.assertTrue(notify_resolved(self.link, now=utc(1, 11, 0)))
        self.assertFalse(notify_resolved(self.link, now=utc(1, 12, 0)))
        self.assertEqual(gw.call_count, 2)
        state = AccountSyncState.objects.get(link=self.link)
        self.assertIsNone(state.mismatch_since)
        self.assertIsNone(state.mismatch_alerted_at)

    @patch_gateway()
    def test_down_alert_at_most_daily(self, gw):
        gw.side_effect = gateway_ok()
        self.assertTrue(notify_down(self.link, code=401, message="Неверный <пароль>", now=utc(1, 10, 0)))
        self.assertFalse(notify_down(self.link, code=401, message="x", now=utc(1, 20, 0)))
        self.assertTrue(notify_down(self.link, code=None, message="x", now=utc(2, 10, 1)))
        self.assertIn("&lt;пароль&gt;", gw.call_args_list[0].kwargs["payload"]["text"])

    @patch_gateway()
    def test_own_transfer_once_per_document(self, gw):
        gw.side_effect = gateway_ok()
        self.assertTrue(notify_own_transfer(self.link, self.doc(), target_account=ACCOUNT_2))
        self.assertFalse(notify_own_transfer(self.link, self.doc(), target_account=ACCOUNT_2))
        self.assertEqual(gw.call_count, 1)
        text = gw.call_args.kwargs["payload"]["text"]
        self.assertIn("1 500 000,50", text)
        self.assertIn("счёт не отслеживается", text)
        self.assertIn("&lt;между&gt;", text)
        self.assertTrue(SyncEvent.objects.filter(dedup_key=f"own_transfer:{self.link.pk}:GEN1").exists())

    @patch_gateway()
    def test_own_transfer_pending_target_says_not_decided(self, gw):
        gw.side_effect = gateway_ok()
        BankAccountLink.objects.create(tenant=self.tenant, account_no=ACCOUNT_2, branch=MFO)
        notify_own_transfer(self.link, self.doc(), target_account=ACCOUNT_2)
        self.assertIn("счёт не разобран", gw.call_args.kwargs["payload"]["text"])

    @patch_gateway()
    def test_missing_docs_once_per_day(self, gw):
        gw.side_effect = gateway_ok()
        day = date(2026, 10, 20)
        self.assertTrue(notify_missing_docs(self.link, day=day, external_ids=["A", "B"], now=utc(21, 8, 0)))
        self.assertFalse(notify_missing_docs(self.link, day=day, external_ids=["A", "B"], now=utc(21, 9, 0)))
        self.assertTrue(notify_missing_docs(self.link, day=day, external_ids=["A", "B"], now=utc(22, 8, 0)))
        self.assertEqual(gw.call_count, 2)

    @patch_gateway()
    def test_failed_send_does_not_block_retry(self, gw):
        gw.return_value = None
        args = dict(tenant=self.tenant, link=self.link, kind=SyncEvent.ALERT_OWN_TRANSFER, dedup_key="k1")
        self.assertFalse(send_owner_alert("t", **args))
        gw.side_effect = gateway_ok()
        self.assertTrue(send_owner_alert("t", **args))
        self.assertFalse(send_owner_alert("t", **args))
        self.assertEqual(SyncEvent.objects.filter(dedup_key="k1").count(), 1)

    @patch_gateway()
    def test_mismatch_not_marked_alerted_when_send_fails(self, gw):
        gw.return_value = None
        kw = dict(bank=Decimal("1"), portal=Decimal("2"))
        self.assertFalse(notify_mismatch(self.link, now=utc(1, 10, 0), **kw))
        self.assertIsNone(AccountSyncState.objects.get(link=self.link).mismatch_alerted_at)
        gw.return_value = {"message_id": 1}
        self.assertTrue(notify_mismatch(self.link, now=utc(1, 10, 5), **kw))

    def test_alert_sent_by_bot_of_account_tenant(self):
        from apps.tenants.models import Tenant

        other = Tenant.objects.create(name="Other", subdomain="other", is_active=True)
        other_link = BankAccountLink.objects.create(
            tenant=other, account_no="20208000999999999999", branch=MFO, name="Чужой счёт",
            decision=BankAccountLink.IGNORED, ignore_reason="тест",
        )
        with patch("apps.modules.kapitalbank.alerts.get_requests_messaging_gateway_settings") as gw_settings, patch(
            "apps.modules.kapitalbank.alerts.TelegramDispatcher"
        ) as dispatcher:
            dispatcher.return_value.deliver.return_value = delivered(SimpleNamespace(message_id=1))
            self.assertTrue(notify_down(self.link, code=1, message="m", now=utc(1, 10, 0)))
            self.assertTrue(notify_down(other_link, code=1, message="m", now=utc(1, 10, 0)))
        self.assertEqual([c.args[0] for c in dispatcher.call_args_list], [self.tenant, other])
        self.assertEqual([c.kwargs["tenant"] for c in gw_settings.call_args_list], [self.tenant, other])
        for call in dispatcher.return_value.deliver.call_args_list:
            self.assertEqual(call.kwargs["recipient_id"], "1387986")

    @patch_gateway()
    def test_no_settings_logs_and_returns_false(self, gw):
        KapitalbankAlertSettings.objects.filter(pk=1).update(recipient=None)
        with self.assertLogs("apps.modules.kapitalbank.alerts", level="ERROR"):
            self.assertFalse(notify_down(self.link, code=1, message="m", now=utc(1, 10, 0)))
        gw.assert_not_called()

    @patch_gateway()
    def test_no_password_in_alert_text(self, gw):
        gw.side_effect = gateway_ok()
        notify_mismatch(self.link, bank=Decimal("1"), portal=Decimal("2"), now=utc(1, 10, 0))
        notify_resolved(self.link, now=utc(1, 11, 0))
        notify_down(self.link, code=500, message="err", now=utc(1, 12, 0))
        notify_own_transfer(self.link, self.doc(), target_account=ACCOUNT_2)
        notify_missing_docs(self.link, day=date(2026, 10, 20), external_ids=["A"], now=utc(1, 13, 0))
        texts = [c.kwargs["payload"]["text"] for c in gw.call_args_list]
        texts += list(SyncEvent.objects.values_list("message", flat=True))
        self.assertEqual(len(gw.call_args_list), 5)
        for text in texts:
            self.assertNotIn(PASSWORD, text)
            self.assertNotIn("secretlogin", text)
        for payload in SyncEvent.objects.values_list("payload", flat=True):
            self.assertNotIn(PASSWORD, str(payload))

    @patch_gateway()
    def test_times_and_dedup_day_are_local(self, gw):
        gw.side_effect = gateway_ok()
        now = utc(26, 20, 30)  # 2026-10-27 01:30 in Tashkent

        notify_down(self.link, code=500, message="err", now=now)
        notify_missing_docs(self.link, day=date(2026, 10, 26), external_ids=["A"], now=now)

        self.assertIn("27.10.2026 01:30", gw.call_args_list[0].kwargs["payload"]["text"])
        self.assertTrue(
            SyncEvent.objects.filter(dedup_key=f"missing:{self.link.pk}:2026-10-26:2026-10-27").exists()
        )

    @patch_gateway()
    def test_ok_response_without_message_id_counts_as_sent(self, gw):
        gw.return_value = {"ok": True}
        with self.assertLogs("apps.modules.kapitalbank.alerts", level="WARNING") as logs:
            self.assertTrue(notify_down(self.link, code=500, message="err", now=utc(1, 10, 0)))
        self.assertTrue(any("without message_id" in line for line in logs.output))
        self.assertIsNotNone(AccountSyncState.objects.get(link=self.link).down_alerted_at)
        args = dict(tenant=self.tenant, link=self.link, kind=SyncEvent.ALERT_OWN_TRANSFER, dedup_key="k-ok")
        self.assertTrue(send_owner_alert("t", **args))
        event = SyncEvent.objects.get(dedup_key="k-ok")
        self.assertNotIn("failed", event.payload)

    @patch_gateway()
    def test_gateway_exception_or_non_ok_is_failed(self, gw):
        gw.side_effect = RuntimeError("gateway down")
        self.assertFalse(notify_down(self.link, code=500, message="err", now=utc(1, 10, 0)))
        gw.side_effect = None
        gw.return_value = None  # non-OK HTTP status / unreachable: post_messaging_gateway returns None
        self.assertFalse(notify_down(self.link, code=500, message="err", now=utc(1, 10, 5)))
        self.assertIsNone(AccountSyncState.objects.get(link=self.link).down_alerted_at)

    @patch_gateway()
    def test_resolved_keeps_state_when_send_fails(self, gw):
        gw.side_effect = gateway_ok()
        notify_mismatch(self.link, bank=Decimal("1"), portal=Decimal("2"), now=utc(1, 10, 0))
        gw.side_effect = None
        gw.return_value = None

        self.assertFalse(notify_resolved(self.link, now=utc(1, 11, 0)))

        state = AccountSyncState.objects.get(link=self.link)
        self.assertEqual(state.mismatch_alerted_at, utc(1, 10, 0))
        self.assertIsNotNone(state.mismatch_since)
        self.assertEqual(state.mismatch_bank, Decimal("1"))
        gw.return_value = None
        gw.side_effect = gateway_ok()
        self.assertTrue(notify_resolved(self.link, now=utc(1, 11, 10)))
        state.refresh_from_db()
        self.assertIsNone(state.mismatch_alerted_at)
        self.assertIsNone(state.mismatch_since)

    @patch_gateway()
    def test_unalerted_mismatch_is_cleared_silently(self, gw):
        AccountSyncState.objects.create(link=self.link, mismatch_since=utc(1, 10, 0), mismatch_bank=Decimal("1"))
        self.assertFalse(notify_resolved(self.link, now=utc(1, 11, 0)))
        gw.assert_not_called()
        self.assertIsNone(AccountSyncState.objects.get(link=self.link).mismatch_since)

    @patch_gateway()
    def test_new_account_alert_text(self, gw):
        gw.side_effect = gateway_ok()
        new_account = "20208840900000000001"  # placeholder
        link = BankAccountLink.objects.create(
            tenant=self.tenant, account_no=new_account, branch=MFO, name="Текущий <валютный>",
            currency="USD", last_balance=Decimal("1234567.50"),
        )

        self.assertTrue(notify_new_account(link, kind=KIND_INFORMATIONAL, now=utc(1, 10, 0)))
        self.assertFalse(notify_new_account(link, kind=KIND_INFORMATIONAL, now=utc(2, 10, 0)))  # once per link

        self.assertEqual(gw.call_count, 1)
        text = gw.call_args_list[0].kwargs["payload"]["text"]
        self.assertIn("Открыт новый счёт", text)
        self.assertIn("Kolberg Plus", text)
        self.assertIn(f"Счёт: {new_account}\n", text)
        self.assertIn("Название в банке: Текущий &lt;валютный&gt;\n", text)
        self.assertIn("Валюта: USD\n", text)
        self.assertIn("Остаток: 1 234 567,50\n", text)
        self.assertIn("Тип: информационный\n", text)
        self.assertIn("Сменить тип: админка → Капиталбанк → Привязки счетов", text)
        event = SyncEvent.objects.get(kind=SyncEvent.ALERT_NEW_ACCOUNT)
        self.assertEqual(event.dedup_key, f"new_account:{link.pk}")
        self.assertEqual(event.link_id, link.pk)
        self.assertEqual(event.payload["account_kind"], KIND_INFORMATIONAL)

    @patch_gateway()
    def test_new_account_alert_text_when_not_attached(self, gw):
        gw.side_effect = gateway_ok()
        link = BankAccountLink.objects.create(tenant=self.tenant, account_no="20208000900000000002", branch=MFO)

        self.assertTrue(notify_new_account(link, kind=KIND_CONTROLLED, problem=HAS_MOVEMENTS, now=utc(1, 10, 0)))

        text = gw.call_args_list[0].kwargs["payload"]["text"]
        self.assertIn(
            f"Тип: не удалось поставить на контроль автоматически: {HAS_MOVEMENTS}; привяжите вручную в админке\n",
            text,
        )
        self.assertNotIn("поставлен на контроль", text)
        self.assertIn("Название в банке: —\n", text)
        self.assertIn("Валюта: UZS\n", text)
        self.assertIn("Остаток: —\n", text)

    @patch_gateway()
    def test_accepted_alert_is_not_sent_a_second_time(self, gw):
        for number, answer in enumerate((QUEUED, CONNECTION_LOST)):
            with self.subTest(outcome=answer.outcome):
                gw.reset_mock()
                gw.side_effect = answers(answer)
                dedup_key = f"accepted-{number}"
                args = dict(tenant=self.tenant, link=self.link, kind=SyncEvent.ALERT_OWN_TRANSFER, dedup_key=dedup_key)
                self.assertTrue(send_owner_alert("t", **args))
                self.assertFalse(send_owner_alert("t", **args))

                run_reconcile()

                event = SyncEvent.objects.get(dedup_key=dedup_key)
                self.assertNotIn("failed", event.payload)
                self.assertEqual(sent_keys(gw), [f"t{self.tenant.pk}:kb-alert:{event.pk}"] * 2)

    @patch_gateway()
    def test_alerts_without_dedup_key_have_their_own_keys(self, gw):
        gw.side_effect = answers()
        args = dict(tenant=self.tenant, link=self.link, kind=SyncEvent.ALERT_OWN_TRANSFER)

        self.assertTrue(send_owner_alert("t", **args))
        self.assertTrue(send_owner_alert("t", **args))

        keys = sent_keys(gw)
        self.assertEqual(len(set(keys)), 2)
        self.assertTrue(all(key.startswith(f"t{self.tenant.pk}:kb-alert:") for key in keys), keys)

    @patch_gateway()
    def test_accepted_down_alert_moves_its_timestamp(self, gw):
        gw.side_effect = answers(CONNECTION_LOST)

        self.assertTrue(notify_down(self.link, code=500, message="err", now=utc(1, 10, 0)))
        self.assertFalse(notify_down(self.link, code=500, message="err", now=utc(1, 10, 5)))

        self.assertEqual(len(sent_keys(gw)), 1)
        self.assertEqual(AccountSyncState.objects.get(link=self.link).down_alerted_at, utc(1, 10, 0))
