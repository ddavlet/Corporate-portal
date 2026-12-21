"""DeliveryOutcome properties: what counts as delivered, pending, accepted and refused."""

from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from apps.modules.telegram_approvals.command_handlers import handle_telegram_command
from apps.modules.telegram_approvals.delivery_keys import make_delivery_key
from apps.modules.telegram_approvals.fixtures import QUEUED, answers, patch_gateway, sent_keys
from apps.modules.telegram_approvals.models import TelegramDelivery
from apps.modules.telegram_approvals.services import (
    OUTCOME_FAILED_PERMANENT,
    OUTCOME_FAILED_TEMPORARY,
    OUTCOME_QUEUED,
    OUTCOME_SENT,
    OUTCOME_SKIPPED,
    OUTCOME_UNKNOWN,
    DeliveryOutcome,
    GatewayResult,
    TelegramDispatcher,
)
from apps.tenants.models import Tenant


class DeliveryOutcomePropertiesTests(SimpleTestCase):
    def test_every_outcome(self):
        message = object()
        # (outcome, message, journaled) -> (delivered, pending, accepted, sent_unbound)
        cases = [
            ((OUTCOME_SENT, message, False), (True, False, True, False)),
            ((OUTCOME_SENT, None, True), (False, True, True, False)),
            ((OUTCOME_SENT, None, False), (False, True, True, True)),
            ((OUTCOME_QUEUED, None, True), (False, True, True, False)),
            ((OUTCOME_FAILED_TEMPORARY, None, True), (False, True, True, False)),
            ((OUTCOME_UNKNOWN, None, True), (False, True, True, False)),
            ((OUTCOME_FAILED_PERMANENT, None, False), (False, False, False, False)),
            ((OUTCOME_SKIPPED, None, False), (False, False, False, False)),
        ]
        for (outcome, telegram_message, journaled), expected in cases:
            with self.subTest(outcome=outcome, message=telegram_message is not None, journaled=journaled):
                result = DeliveryOutcome(
                    outcome=outcome,
                    telegram_message=telegram_message,
                    result=GatewayResult(outcome=outcome),
                    journaled=journaled,
                )
                self.assertEqual(
                    (result.delivered, result.pending, result.accepted, result.sent_unbound), expected
                )


class SentWithoutMessageIdTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Unbound", subdomain="unbound", is_active=True)
        self.key = make_delivery_key(self.tenant.pk, "test", 1)

    def _deliver(self):
        return TelegramDispatcher(self.tenant).deliver(
            action="send", recipient_id="1", text="t", idempotency_key=self.key
        )

    @patch_gateway(return_value={"ok": True})
    def test_first_send_is_unbound_and_leaves_no_journal_row(self, _gw):
        with self.assertLogs("apps.modules.telegram_approvals.services", level="WARNING") as logs:
            outcome = self._deliver()

        self.assertTrue(outcome.accepted)
        self.assertTrue(outcome.sent_unbound)
        self.assertFalse(TelegramDelivery.objects.exists())
        self.assertIn("without message_id", "\n".join(logs.output))

    @patch_gateway()
    def test_repeat_of_a_journaled_key_is_left_to_reconcile(self, gw):
        gw.side_effect = answers(QUEUED, {"ok": True})
        self._deliver()

        outcome = self._deliver()

        self.assertTrue(outcome.pending)
        self.assertFalse(outcome.sent_unbound)
        self.assertEqual(TelegramDelivery.objects.count(), 1)

    @override_settings(MESSAGING_GATEWAY_SEND_URL="")
    def test_no_gateway_url_is_a_refusal(self):
        with patch("apps.modules.telegram_approvals.services._resolve_gateway_url_for_tenant", return_value=""):
            outcome = self._deliver()

        self.assertFalse(outcome.accepted)
        self.assertFalse(TelegramDelivery.objects.exists())


class CommandReplyKeyTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="CmdReply", subdomain="cmdreply", is_active=True)
        self.tenant.set_telegram_bot_token("424242:secret")
        self.tenant.save(update_fields=["telegram_bot_token_enc"])

    @patch_gateway()
    def test_every_command_reply_has_its_own_key(self, gw):
        gw.side_effect = answers(QUEUED)

        for _ in range(2):
            result = handle_telegram_command(
                command="cash_ostatki", bot_id="424242", user_id="1", recipient_id="1"
            )
            self.assertTrue(result["handled"])

        keys = sent_keys(gw)
        self.assertEqual(len(set(keys)), 2)
        self.assertTrue(all(key.startswith(f"t{self.tenant.pk}:cmd-reply:") for key in keys), keys)

