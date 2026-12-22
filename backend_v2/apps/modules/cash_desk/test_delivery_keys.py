"""Cash desk and card top-up messages the gateway accepts but delivers later."""

from django.test import TestCase, override_settings

from apps.modules.cash_desk import card_topup, messaging, services
from apps.modules.cash_desk.card_topup_fixtures import CardTopupFixtures
from apps.modules.cash_desk.models import CardTopupNotification, CashDeskMessage
from apps.modules.telegram_approvals.fixtures import (
    CONNECTION_LOST,
    QUEUED,
    REFUSED,
    answers,
    patch_gateway,
    run_reconcile,
    sent_keys,
)
from apps.modules.telegram_approvals.services import DELIVERY_QUEUED_NOTE


@override_settings(BASE_DOMAIN="example.com", N8N_INTEGRATION_TOKEN="")
class CashDeskDeliveryTests(CardTopupFixtures, TestCase):
    def setUp(self):
        self.make_topup_fixtures()

    def _pay_cash(self) -> CashDeskMessage:
        req = self.make_request()
        with self.captureOnCommitCallbacks(execute=True):
            services.on_request_payed(request_obj=req)
        return CashDeskMessage.objects.get(request=req)

    def _pay_topup(self) -> CardTopupNotification:
        req = self.make_topup_request()
        with self.captureOnCommitCallbacks(execute=True):
            card_topup.on_request_payed(request_obj=req)
        return CardTopupNotification.objects.get(request=req)

    # (create the record, send it again, key kind, logger)
    def _senders(self):
        return [
            (self._pay_cash, messaging.send_movement_message, "cashdesk-msg", messaging.logger),
            (
                self._pay_topup,
                lambda pk: card_topup.send_card_topup_notifications([pk]),
                "card-topup",
                card_topup.logger,
            ),
        ]

    @patch_gateway()
    def test_accepted_message_waits_and_is_bound_by_reconcile(self, gw):
        for create, send_again, kind, logger in self._senders():
            for answer in (QUEUED, CONNECTION_LOST):
                with self.subTest(kind=kind, outcome=answer.outcome):
                    gw.reset_mock()
                    gw.side_effect = answers(answer, QUEUED)
                    with self.assertNoLogs(logger, level="ERROR"):
                        record = create()
                        self.assertEqual((record.status, record.error), ("pending", DELIVERY_QUEUED_NOTE))
                        send_again(record.pk)

                    run_reconcile()

                    record.refresh_from_db()
                    self.assertEqual((record.status, record.error), ("sent", ""))
                    self.assertIsNotNone(record.telegram_message_id)
                    self.assertEqual(set(sent_keys(gw)), {f"t{self.tenant.pk}:{kind}:{record.pk}"})

    @patch_gateway()
    def test_refusal_is_failed_with_an_error_in_the_log(self, gw):
        for create, _send_again, kind, logger in self._senders():
            with self.subTest(kind=kind):
                gw.side_effect = answers(REFUSED)
                with self.assertLogs(logger, level="ERROR"):
                    record = create()
                self.assertEqual(record.status, "failed")

    @patch_gateway(return_value={"ok": True})
    def test_sent_without_message_id_is_sent_without_a_link(self, _gw):
        for create, _send_again, kind, _logger in self._senders():
            with self.subTest(kind=kind):
                record = create()
                self.assertEqual((record.status, record.error, record.telegram_message_id), ("sent", "", None))
