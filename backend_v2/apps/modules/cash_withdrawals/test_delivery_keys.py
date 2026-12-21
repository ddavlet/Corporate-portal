"""Cash withdrawal cards and alerts the gateway accepts but delivers later."""

import datetime as dt

from django.contrib.admin.sites import site
from django.test import RequestFactory, TestCase, override_settings

from apps.modules.cash_withdrawals import messaging
from apps.modules.cash_withdrawals.admin import CashWithdrawalReceiptAdmin
from apps.modules.cash_withdrawals.alerts import process_due_alerts
from apps.modules.cash_withdrawals.fixtures import CashWithdrawalFixtures
from apps.modules.cash_withdrawals.models import CashWithdrawalMessage, CashWithdrawalReceipt
from apps.modules.cash_withdrawals.services import confirm_receipt
from apps.modules.cash_withdrawals.test_alerts import tashkent
from apps.modules.telegram_approvals.fixtures import (
    CONNECTION_LOST,
    QUEUED,
    REFUSED,
    answers,
    edited_payloads,
    patch_gateway,
    run_reconcile,
    sent_keys,
)


@override_settings(BASE_DOMAIN="example.com", N8N_INTEGRATION_TOKEN="")
class CashWithdrawalDeliveryTests(CashWithdrawalFixtures, TestCase):
    def setUp(self):
        self.make_fixtures()
        self.receipt = self.make_receipt(created_at=tashkent(2026, 9, 25, 23, 30))

    def _card_key(self, round_key="initial") -> str:
        return f"t{self.tenant.pk}:cash-wd-card:{self.receipt.pk}:to:-100500:{round_key}"

    @patch_gateway()
    def test_accepted_card_is_bound_once_by_reconcile(self, gw):
        for answer in (QUEUED, CONNECTION_LOST):
            with self.subTest(outcome=answer.outcome):
                self.receipt = self.make_receipt()
                gw.reset_mock()
                gw.side_effect = answers(answer, QUEUED)
                with self.assertNoLogs(messaging.logger, level="ERROR"):
                    self.assertEqual(messaging.send_receipt_cards(self.receipt), 1)
                    self.assertEqual(messaging.send_receipt_cards(self.receipt), 1)
                self.assertFalse(self.receipt.messages.exists())

                run_reconcile()
                run_reconcile()

                self.assertEqual(self.receipt.messages.filter(kind=CashWithdrawalMessage.Kind.CARD).count(), 1)
                self.assertEqual(sent_keys(gw), [self._card_key()] * 3)

                self.assertEqual(messaging.refresh_receipt_cards(self.receipt), 1)
                self.assertEqual(len(edited_payloads(gw)), 1)

    @patch_gateway()
    def test_repeated_send_of_a_sent_card_binds_nothing_new(self, gw):
        gw.side_effect = answers({"message_id": 5}, {"message_id": 5, "duplicate": True})

        messaging.send_receipt_cards(self.receipt)
        messaging.send_receipt_cards(self.receipt)

        self.assertEqual(self.receipt.messages.count(), 1)

    @patch_gateway()
    def test_refused_card_is_an_error(self, gw):
        gw.side_effect = answers(REFUSED)

        with self.assertLogs(messaging.logger, level="ERROR"):
            self.assertEqual(messaging.send_receipt_cards(self.receipt), 0)

    @patch_gateway()
    def test_card_arriving_after_confirmation_loses_its_button(self, gw):
        gw.side_effect = answers(QUEUED)
        messaging.send_receipt_cards(self.receipt)
        with self.captureOnCommitCallbacks(execute=True):
            confirm_receipt(receipt_id=self.receipt.pk, user=self.cashier)
        self.assertEqual(edited_payloads(gw), [])

        run_reconcile()

        self.assertEqual([payload["buttons"] for payload in edited_payloads(gw)], [[]])

    @patch_gateway()
    def test_every_admin_click_really_sends(self, gw):
        gw.side_effect = answers()
        messaging.send_receipt_cards(self.receipt)
        admin_obj = CashWithdrawalReceiptAdmin(CashWithdrawalReceipt, site)
        admin_obj.message_user = lambda *args, **kwargs: None
        request = RequestFactory().post("/")
        request.user = self.admin

        for _ in range(2):
            admin_obj.resend_card(request, CashWithdrawalReceipt.objects.filter(pk=self.receipt.pk))

        keys = sent_keys(gw)
        self.assertEqual(len(set(keys)), 3)
        self.assertEqual(keys[0], self._card_key())
        self.assertTrue(all(key.startswith(self._card_key("admin-")) for key in keys[1:]))
        self.assertEqual(self.receipt.messages.count(), 3)

    @patch_gateway()
    def test_accepted_alert_is_not_repeated_the_same_day(self, gw):
        gw.side_effect = answers(QUEUED)
        nine = tashkent(2026, 9, 28, 9)

        self.assertEqual(process_due_alerts(now_dt=nine), 1)
        self.assertEqual(process_due_alerts(now_dt=nine + dt.timedelta(minutes=30)), 0)

        self.receipt.refresh_from_db()
        self.assertEqual(self.receipt.alert_count, 1)
        run_reconcile()
        self.assertEqual(self.receipt.messages.filter(kind=CashWithdrawalMessage.Kind.ALERT).count(), 1)
        self.assertEqual(len(set(sent_keys(gw))), 1)

    @patch_gateway()
    def test_configuration_alert_counts_accepted(self, gw):
        gw.side_effect = answers(QUEUED, REFUSED)

        self.assertEqual(messaging.send_to_alert_recipients(config=self.config, text="t"), 1)
        self.assertEqual(messaging.send_to_alert_recipients(config=self.config, text="t"), 0)
        self.assertEqual(len(set(sent_keys(gw))), 2)
