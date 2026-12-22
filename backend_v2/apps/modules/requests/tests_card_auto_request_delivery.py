"""Messages about auto-created card requests the gateway accepts but delivers later."""

from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.modules.requests import card_expense_auto_request_notify as notify
from apps.modules.requests.card_expense_auto_requests import process_card_expense_auto_request
from apps.modules.requests.models import CardAutoRequestNotification
from apps.modules.requests.tests_card_expense_auto_request_notify import CardAutoRequestNotifyTestMixin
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
from apps.modules.telegram_approvals.services import DELIVERY_QUEUED_NOTE


class CardAutoRequestDeliveryTests(CardAutoRequestNotifyTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        # The mixin replaces the dispatcher methods; here the real ones run over a fake gateway.
        patch.stopall()
        self.user = self._member("alisher", chat_id=111)
        self.config.notify_users.set([self.user])
        patcher = patch_gateway()
        self.gw = patcher.start()
        self.addCleanup(patcher.stop)

    def _notify(self) -> CardAutoRequestNotification:
        result = process_card_expense_auto_request(self._expense().pk)
        with self.captureOnCommitCallbacks(execute=True):
            notify.notify_card_auto_requests([result.request_id])
        return CardAutoRequestNotification.objects.get(request_id=result.request_id)

    def test_accepted_message_waits_and_is_bound_by_reconcile(self):
        for answer in (QUEUED, CONNECTION_LOST):
            with self.subTest(outcome=answer.outcome):
                self.gw.reset_mock()
                self.gw.side_effect = answers(answer, QUEUED)
                with self.assertNoLogs(notify.logger, level="ERROR"):
                    record = self._notify()
                    self.assertEqual((record.status, record.error), ("pending", DELIVERY_QUEUED_NOTE))
                    notify.send_card_auto_request_notifications([record.pk])

                run_reconcile()

                record.refresh_from_db()
                self.assertEqual((record.status, record.error), ("sent", ""))
                self.assertIsNotNone(record.telegram_message_id)
                self.assertEqual(sent_keys(self.gw), [f"t{self.tenant.pk}:card-auto-req:{record.pk}"] * 3)
                self.assertEqual(edited_payloads(self.gw), [])

    def test_message_of_a_request_checked_meanwhile_is_rendered_again(self):
        self.gw.side_effect = answers(QUEUED)
        record = self._notify()
        CardAutoRequestNotification.objects.filter(pk=record.pk).update(
            reviewed_by=self.user, reviewed_at=timezone.now()
        )

        run_reconcile()

        edits = edited_payloads(self.gw)
        self.assertEqual(len(edits), 1)
        self.assertIn("✅ Проверено: Alisher", edits[0]["text"])

    def test_refusal_is_failed(self):
        self.gw.side_effect = answers(REFUSED)

        with self.assertLogs(notify.logger, level="ERROR"):
            record = self._notify()

        self.assertEqual(record.status, "failed")
