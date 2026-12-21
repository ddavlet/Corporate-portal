"""Telegram messages to the card's notify_users about auto-created card requests."""

import itertools
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.modules.requests.card_expense_auto_request_notify import (
    NO_TELEGRAM_ERROR,
    build_card_auto_request_text,
    card_auto_request_buttons,
    notify_card_auto_requests,
    refresh_card_auto_request_messages,
)
from apps.modules.requests.card_expense_auto_requests import (
    process_card_expense_auto_request,
    run_card_expense_auto_requests_hook,
)
from apps.modules.requests.models import CardAutoRequestNotification, Request
from apps.modules.requests.tests_card_expense_auto_requests import CardExpenseAutoRequestTestMixin
from apps.modules.telegram_approvals.fixtures import delivered, refused
from apps.modules.telegram_approvals.models import TelegramMessage
from apps.modules.telegram_approvals.services import TelegramDispatcher
from apps.tenants.models import TenantMembership

User = get_user_model()
_message_ids = itertools.count(1000)


class CardAutoRequestNotifyTestMixin(CardExpenseAutoRequestTestMixin):
    def setUp(self):
        super().setUp()
        self.tenant.telegram_bot_username = "lemon_bot"
        self.tenant.save(update_fields=["telegram_bot_username"])
        self.sent = []
        # A plain function on the class binds as a method, so it receives the dispatcher instance.
        send_patcher = patch.object(
            TelegramDispatcher, "deliver", new=lambda dispatcher, **kwargs: self._fake_send(dispatcher, **kwargs)
        )
        send_patcher.start()
        self.addCleanup(send_patcher.stop)

    def _fake_send(self, dispatcher, **kwargs):
        self.sent.append(kwargs)
        return delivered(
            TelegramMessage.objects.create(
                tenant=dispatcher.tenant,
                recipient_id=str(kwargs["recipient_id"]),
                message_id=next(_message_ids),
                sent_at=timezone.now(),
            )
        )

    def _member(self, username, *, chat_id=None, active=True):
        user = User.objects.create_user(username=username, password="x", full_name=username.title())
        if chat_id is not None:
            user.telegram_chat_id = chat_id
            user.telegram_from_id = chat_id
            user.save(update_fields=["telegram_chat_id", "telegram_from_id"])
        TenantMembership.objects.create(tenant=self.tenant, user=user, is_active=active)
        return user


class CardAutoRequestNotifyTests(CardAutoRequestNotifyTestMixin, TestCase):
    def test_hook_sends_to_recipients_with_telegram_and_skips_others(self):
        with_tg = self._member("alisher", chat_id=111)
        without_tg = self._member("dilnoza")
        self.config.notify_users.set([with_tg, without_tg])
        expense = self._expense()

        with self.captureOnCommitCallbacks(execute=True):
            run_card_expense_auto_requests_hook(tenant=self.tenant, expense_ids=[expense.pk])

        rows = {n.recipient_id: n for n in CardAutoRequestNotification.objects.all()}
        self.assertEqual(rows[with_tg.pk].status, CardAutoRequestNotification.Status.SENT)
        self.assertIsNotNone(rows[with_tg.pk].telegram_message_id)
        self.assertEqual(rows[without_tg.pk].status, CardAutoRequestNotification.Status.SKIPPED)
        self.assertEqual(rows[without_tg.pk].error, NO_TELEGRAM_ERROR)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["recipient_id"], "111")
        request_id = rows[with_tg.pk].request_id
        self.assertIn(f"Автозаявка № {request_id}", self.sent[0]["text"])
        self.assertEqual(
            self.sent[0]["buttons"],
            [[{"label": "Проверить заявку", "url": f"https://t.me/lemon_bot/portal?startapp=autoreq_{request_id}"}]],
        )

    def test_inactive_member_and_outsider_are_not_notified(self):
        left = self._member("left_user", chat_id=222, active=False)
        outsider = User.objects.create_user(username="outsider", password="x", telegram_chat_id=333)
        self.config.notify_users.set([left, outsider])
        expense = self._expense()

        with self.captureOnCommitCallbacks(execute=True):
            run_card_expense_auto_requests_hook(tenant=self.tenant, expense_ids=[expense.pk])

        self.assertFalse(CardAutoRequestNotification.objects.exists())
        self.assertEqual(self.sent, [])

    def test_no_recipients_means_no_messages(self):
        expense = self._expense()

        with self.captureOnCommitCallbacks(execute=True):
            run_card_expense_auto_requests_hook(tenant=self.tenant, expense_ids=[expense.pk])

        self.assertFalse(CardAutoRequestNotification.objects.exists())
        self.assertEqual(self.sent, [])

    def test_repeated_notify_is_idempotent(self):
        user = self._member("alisher", chat_id=111)
        self.config.notify_users.set([user])
        result = process_card_expense_auto_request(self._expense().pk)

        with self.captureOnCommitCallbacks(execute=True):
            notify_card_auto_requests([result.request_id])
        with self.captureOnCommitCallbacks(execute=True):
            notify_card_auto_requests([result.request_id])

        self.assertEqual(CardAutoRequestNotification.objects.count(), 1)
        self.assertEqual(len(self.sent), 1)

    def test_gateway_failure_marks_failed(self):
        user = self._member("alisher", chat_id=111)
        self.config.notify_users.set([user])
        expense = self._expense()

        with patch.object(TelegramDispatcher, "deliver", return_value=refused()):
            with self.captureOnCommitCallbacks(execute=True):
                run_card_expense_auto_requests_hook(tenant=self.tenant, expense_ids=[expense.pk])

        notification = CardAutoRequestNotification.objects.get()
        self.assertEqual(notification.status, CardAutoRequestNotification.Status.FAILED)

    def test_closing_existing_request_sends_nothing(self):
        user = self._member("alisher", chat_id=111)
        self.config.notify_users.set([user])
        self._approved_request()
        expense = self._expense()

        with self.captureOnCommitCallbacks(execute=True):
            run_card_expense_auto_requests_hook(tenant=self.tenant, expense_ids=[expense.pk])

        # The approved request was linked and closed; no new request was created.
        self.assertEqual(Request.objects.count(), 1)
        self.assertEqual(Request.objects.get().expense_ref_id, expense.pk)
        self.assertFalse(CardAutoRequestNotification.objects.exists())
        self.assertEqual(self.sent, [])

    def test_text_shows_card_values_and_missing_vendor(self):
        self.config.vendor_ref = None
        self.config.save(update_fields=["vendor_ref"])
        result = process_card_expense_auto_request(self._expense(amount="2072379.00", note="UzCard: 2882").pk)
        request_obj = Request.objects.get(pk=result.request_id)

        text = build_card_auto_request_text(request_obj)

        self.assertIn("2 072 379 UZS", text)
        self.assertIn("Поставщик: не указан", text)
        self.assertIn("Назначение платежа: Реклама", text)
        self.assertIn("Дата расхода: 10.11.2026", text)
        self.assertIn("Вложения: 0", text)
        self.assertIn("Проверьте назначение платежа.", text)

        reviewer = self._member("alisher")
        reviewed = build_card_auto_request_text(request_obj, reviewed_by=reviewer, reviewed_at=timezone.now())
        self.assertIn("✅ Проверено: Alisher", reviewed)

    def test_no_bot_username_means_no_button(self):
        self.tenant.telegram_bot_username = ""
        self.tenant.save(update_fields=["telegram_bot_username"])
        result = process_card_expense_auto_request(self._expense().pk)
        request_obj = Request.objects.get(pk=result.request_id)

        self.assertEqual(card_auto_request_buttons(request_obj), [])

    def test_refresh_edits_every_sent_message(self):
        first = self._member("alisher", chat_id=111)
        second = self._member("bobur", chat_id=222)
        self.config.notify_users.set([first, second])
        expense = self._expense()
        with self.captureOnCommitCallbacks(execute=True):
            run_card_expense_auto_requests_hook(tenant=self.tenant, expense_ids=[expense.pk])
        notification = CardAutoRequestNotification.objects.first()
        CardAutoRequestNotification.objects.filter(request_id=notification.request_id).update(
            reviewed_by=first, reviewed_at=timezone.now()
        )

        with patch.object(TelegramDispatcher, "edit", return_value=object()) as edit:
            edited = refresh_card_auto_request_messages(notification.request)

        self.assertEqual(edited, 2)
        self.assertIn("✅ Проверено: Alisher", edit.call_args.kwargs["text"])
