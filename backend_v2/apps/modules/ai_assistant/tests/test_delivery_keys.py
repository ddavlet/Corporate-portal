"""Assistant answers and confirmations: keys, queued parts, binding by the reconcile job."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.modules.ai_assistant import callbacks, jobs
from apps.modules.ai_assistant.models import ChainNode, PendingConfirmation
from apps.modules.ai_assistant.telegram_out import send_answer, send_typing
from apps.modules.telegram_approvals.fixtures import (
    CONNECTION_LOST,
    QUEUED,
    REFUSED,
    answers,
    edited_payloads,
    patch_gateway,
    run_reconcile,
    sent_keys,
    sent_payloads,
)
from apps.modules.telegram_approvals.models import TelegramMessage
from apps.tenants.models import Tenant

User = get_user_model()
CHAT = "-100500"
LONG_TEXT = "x" * 9000  # three parts


class _DeliveryTestBase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme", subdomain="acme", is_active=True)
        self.user = User.objects.create_user(username="dir", password="x")
        patcher = patch_gateway()
        self.gw = patcher.start()
        self.addCleanup(patcher.stop)
        self.gw.side_effect = answers()


class AnswerDeliveryTests(_DeliveryTestBase):
    def _agent_outcome(self, text=LONG_TEXT):
        return SimpleNamespace(text=text, messages=[{"role": "user", "content": "q"}])

    def test_parts_share_one_nonce(self):
        send_answer(self.tenant, CHAT, 100, LONG_TEXT)

        keys = sent_keys(self.gw)
        base = keys[0].rsplit(":", 1)[0]
        self.assertTrue(base.startswith(f"t{self.tenant.pk}:ai-answer:"))
        self.assertEqual(keys, [f"{base}:{index}" for index in range(3)])

    def test_answer_and_error_text_to_one_message_both_go_out(self):
        send_answer(self.tenant, CHAT, 100, "Ответ")
        send_answer(self.tenant, CHAT, 100, jobs.ERROR_TEXT)

        self.assertEqual(len(set(sent_keys(self.gw))), 2)

    def test_queued_part_does_not_stop_the_answer(self):
        for answer in (QUEUED, CONNECTION_LOST):
            with self.subTest(outcome=answer.outcome):
                self.gw.reset_mock()
                ChainNode.objects.all().delete()
                self.gw.side_effect = answers({"message_id": 201}, answer, {"message_id": 203})

                self.assertTrue(jobs._deliver_answer(self.tenant, CHAT, 100, self._agent_outcome()))

                payloads = sent_payloads(self.gw)
                self.assertEqual([payload["reply_to_message_id"] for payload in payloads], [100, 201, 201])
                nodes = ChainNode.objects.order_by("message_id")
                self.assertEqual(
                    list(nodes.values_list("message_id", "parent_message_id")), [(201, 100), (203, 201)]
                )
                self.assertEqual(nodes[1].text, payloads[2]["text"])

    def test_queued_answer_sends_no_error_text(self):
        self.gw.side_effect = answers(QUEUED)

        self.assertTrue(jobs._deliver_answer(self.tenant, CHAT, 100, self._agent_outcome("Ответ")))

        self.assertEqual(len(sent_payloads(self.gw)), 1)

    def test_refused_answer_is_followed_by_the_error_text(self):
        self.gw.side_effect = answers(REFUSED)

        self.assertFalse(jobs._deliver_answer(self.tenant, CHAT, 100, self._agent_outcome("Ответ")))

        self.assertEqual([payload["text"] for payload in sent_payloads(self.gw)], ["Ответ", jobs.ERROR_TEXT])

    def test_typing_has_no_key(self):
        with patch("apps.modules.ai_assistant.telegram_out.post_messaging_gateway") as post:
            send_typing(self.tenant, CHAT)

        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["payload"]["action"], "typing")
        self.assertNotIn("idempotency_key", post.call_args.kwargs["payload"])
        self.gw.assert_not_called()


class ConfirmationDeliveryTests(_DeliveryTestBase):
    def _confirm(self) -> PendingConfirmation:
        jobs._deliver_confirmation(
            self.tenant,
            CHAT,
            100,
            user=self.user,
            tg_id=777001,
            origin_message_id=100,
            outcome=SimpleNamespace(
                messages=[], pending_tool_calls=[{"id": "t1", "name": "create_request", "input": {"amount": 5}}]
            ),
            descriptions={"create_request": "Создать заявку"},
        )
        return PendingConfirmation.objects.latest("pk")

    def test_queued_confirmation_stays_pending_and_is_bound_by_reconcile(self):
        for answer in (QUEUED, CONNECTION_LOST):
            with self.subTest(outcome=answer.outcome):
                self.gw.reset_mock()
                self.gw.side_effect = answers(answer)
                pending = self._confirm()
                self.assertEqual(pending.status, PendingConfirmation.STATUS_PENDING)
                self.assertIsNone(pending.confirmation_message_id)

                run_reconcile()

                pending.refresh_from_db()
                self.assertEqual(sent_keys(self.gw), [f"t{self.tenant.pk}:ai-confirm:{pending.pk}"] * 2)
                node = ChainNode.objects.get(message_id=pending.confirmation_message.message_id)
                self.assertEqual(node.parent_message_id, 100)
                self.assertIn("Создать заявку", node.text)
                self.assertEqual(edited_payloads(self.gw), [])

    def test_late_confirmation_loses_its_buttons(self):
        for fields in (
            {"expires_at": timezone.now() - timedelta(minutes=1)},
            {"status": PendingConfirmation.STATUS_CANCELLED},
        ):
            with self.subTest(fields=list(fields)):
                self.gw.reset_mock()
                self.gw.side_effect = answers(QUEUED)
                pending = self._confirm()
                PendingConfirmation.objects.filter(pk=pending.pk).update(**fields)

                run_reconcile()

                pending.refresh_from_db()
                self.assertIsNone(pending.confirmation_message_id)
                self.assertNotEqual(pending.status, PendingConfirmation.STATUS_PENDING)
                self.assertEqual([payload["buttons"] for payload in edited_payloads(self.gw)], [[]])

    def test_refused_confirmation_is_closed(self):
        self.gw.side_effect = answers(REFUSED)

        with self.assertRaises(RuntimeError):
            self._confirm()

        self.assertEqual(PendingConfirmation.objects.get().status, PendingConfirmation.STATUS_CANCELLED)

    def _press(self, pending, *, message_id=900, user_id=777001):
        payload = f"aiq:{pending.pk}:y"
        with patch.object(callbacks, "submit_resume") as submit, self.captureOnCommitCallbacks(execute=True):
            _code, body = callbacks.handle_confirmation_callback(
                payload=payload,
                event_data={"payload": payload, "user_id": str(user_id), "recipient_id": CHAT, "message_id": message_id},
            )
        return body["detail"], submit.call_count

    def test_queued_confirmation_is_accepted_before_reconcile(self):
        for answer in (QUEUED, CONNECTION_LOST):
            with self.subTest(outcome=answer.outcome):
                self.gw.reset_mock()
                TelegramMessage.objects.all().delete()
                ChainNode.objects.all().delete()
                self.gw.side_effect = answers(answer)
                pending = self._confirm()
                text = sent_payloads(self.gw)[0]["text"]

                self.assertEqual(self._press(pending), (PendingConfirmation.STATUS_CONFIRMED, 1))
                self.assertEqual(self._press(pending), ("ignored", 0))

                self.assertEqual(
                    [(payload["message_id"], payload["text"]) for payload in edited_payloads(self.gw)],
                    [(900, f"{text}\n\n✅ Подтверждено")],
                )
                node = ChainNode.objects.get(message_id=900)
                self.assertEqual((node.parent_message_id, node.text), (100, text))

                self.gw.reset_mock()
                self.gw.side_effect = answers({"message_id": 900, "duplicate": True})
                run_reconcile()

                self.assertEqual(len(sent_payloads(self.gw)), 1)
                self.assertEqual(edited_payloads(self.gw), [])
                self.assertEqual(TelegramMessage.objects.filter(message_id=900).count(), 1)
                pending.refresh_from_db()
                self.assertEqual(pending.status, PendingConfirmation.STATUS_CONFIRMED)

    def test_press_of_another_user_does_not_bind_a_queued_confirmation(self):
        self.gw.side_effect = answers(QUEUED)
        pending = self._confirm()

        self.assertEqual(self._press(pending, user_id=999), ("ignored", 0))

        pending.refresh_from_db()
        self.assertEqual(pending.status, PendingConfirmation.STATUS_PENDING)
        self.assertIsNone(pending.confirmation_message_id)
        self.assertEqual(TelegramMessage.objects.count(), 0)
