"""alert_undelivered_telegram: one alert per undelivered message, per company, once."""

from __future__ import annotations

from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.modules.investments.approval_resend_services import resend_invest_return_approval_card
from apps.modules.investments.models import InvestmentReturnApproval, InvestReturn, ProjectInvestment
from apps.modules.investments.tests_delivery_keys import InvestCardFixtureMixin
from apps.modules.requests.models import Approval, Request
from apps.modules.telegram_approvals import delivery_alerts
from apps.modules.telegram_approvals.delivery_alerts import (
    ALERT_KIND,
    MAX_CARD_LINES,
    MAX_TEXT_LENGTH,
    UNDELIVERED_CARD_KIND,
)
from apps.modules.telegram_approvals.fixtures import QUEUED, REFUSED, answers, sent_keys, sent_payloads
from apps.modules.telegram_approvals.models import TelegramDelivery
from apps.modules.telegram_approvals.services import approval_card_delivery_key, blocking_delivery
from apps.modules.telegram_approvals.tests_dispatch_on_commit import simulate_autocommit
from apps.tenants.models import Tenant

COMMAND = "alert_undelivered_telegram"
OWNER = "900100"
PERMANENT = TelegramDelivery.STATUS_FAILED_PERMANENT


@override_settings(TELEGRAM_DELIVERY_ALERT_CHAT_IDS=[OWNER])
class AlertUndeliveredTests(InvestCardFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.approver.full_name = "Иван <Петров>"
        self.approver.save(update_fields=["full_name"])
        token_patcher = patch.object(delivery_alerts, "get_tenant_bot_token", return_value="123456:test-token")
        self.bot_token = token_patcher.start()
        self.addCleanup(token_patcher.stop)

    def _run(self, *args, command=COMMAND) -> str:
        out = StringIO()
        call_command(command, *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    def _alerts(self) -> list[dict]:
        return [p for p in sent_payloads(self.gw) if f":{ALERT_KIND}:" in p["idempotency_key"]]

    def _request_approval(self, *, tenant=None, days=2, status=Request.STATUS_PROGRESS_1) -> Approval:
        submitted_at = timezone.now() - timedelta(days=days)
        request_obj = Request.objects.create(
            tenant=tenant or self.tenant,
            created_by=self.author,
            requester=self.author,
            title="Alert test",
            status=status,
            billing_date=submitted_at.date(),
            payment_type=Request.PAYMENT_TYPE_CASH,
            submitted_at=submitted_at,
        )
        return Approval.objects.create(
            request=request_obj, approver_user=self.approver, approver_recipient_id="455001", step=1
        )

    def _row(self, *, key, kind="note", status=PERMANENT, days=0, tenant=None, link=None, **fields):
        tenant = tenant or self.tenant
        row = TelegramDelivery(
            tenant=tenant,
            idempotency_key=key,
            key_base=key,
            kind=kind,
            status=status,
            action="send",
            recipient_id="455001",
            **fields,
        )
        if link is not None:
            row.link = link
        row.save()
        TelegramDelivery.objects.filter(pk=row.pk).update(created_at=timezone.now() - timedelta(days=days))
        row.refresh_from_db()
        return row

    def _card_row(self, approval, **fields):
        tenant = fields.pop("tenant", self.tenant)
        key = approval_card_delivery_key(approval, tenant_id=tenant.pk)
        fields.setdefault("last_error", "Forbidden: bot was blocked by the user")
        return self._row(key=key, kind="req-approval", tenant=tenant, link=approval, **fields)

    def _aged_return(self, *, days=2, **kwargs) -> InvestmentReturnApproval:
        approval = self.add_return_approval(self.make_return(), **kwargs)
        InvestmentReturnApproval.objects.filter(pk=approval.pk).update(created_at=timezone.now() - timedelta(days=days))
        return approval

    def _is_alerted(self, row) -> bool:
        row.refresh_from_db()
        return row.alerted_at is not None

    def test_failed_card_is_reported_once_with_escaped_values(self):
        Tenant.objects.filter(pk=self.tenant.pk).update(name="A & <b>B")
        approval = self._request_approval(days=0)
        row = self._card_row(approval, error_code=403)

        with self.assertLogs(delivery_alerts.logger, level="ERROR") as logs:
            self._run()
        self._run()

        alerts = self._alerts()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["recipient_id"], OWNER)
        self.assertTrue(alerts[0]["idempotency_key"].startswith(f"t{self.tenant.pk}:{ALERT_KIND}:"))
        self.assertIn("Компания: A &amp; &lt;b&gt;B", alerts[0]["text"])
        self.assertIn(
            f"• Заявка №{approval.request_id} — Иван &lt;Петров&gt;: бот заблокирован получателем", alerts[0]["text"]
        )
        self.assertTrue(self._is_alerted(row))
        self.assertIn(f"id={row.pk} tenant_id={self.tenant.pk} kind=req-approval", logs.output[0])

    def test_old_failure_is_reported_after_missed_runs(self):
        row = self._card_row(self._request_approval(days=60), days=45)

        self._run()

        self.assertEqual(len(self._alerts()), 1)
        self.assertTrue(self._is_alerted(row))

    def test_open_row_is_reported_after_eight_days_and_not_again_when_it_fails(self):
        fresh = self._row(key="k-fresh", status=TelegramDelivery.STATUS_QUEUED, days=7)
        stuck = self._row(key="k-stuck", status=TelegramDelivery.STATUS_QUEUED, days=9)
        temporary = self._row(key="k-temp", status=TelegramDelivery.STATUS_FAILED_TEMPORARY, days=9)

        self._run()

        self.assertEqual([self._is_alerted(r) for r in (fresh, stuck, temporary)], [False, True, True])
        self.assertIn("• заметки: 2", self._alerts()[0]["text"])
        TelegramDelivery.objects.filter(pk=stuck.pk).update(status=PERMANENT)
        self._run()
        self.assertEqual(len(self._alerts()), 1)

    def test_reopened_binding_failure_is_reported_only_when_it_fails_again(self):
        approval = self._aged_return()
        row = self._row(
            key=self.return_key(approval),
            kind="invret-approval",
            link=approval,
            days=10,
            last_error="ambiguous: binder: RuntimeError",
        )
        self._run()
        call_command("retry_failed_invest_cards", "--tenant", str(self.tenant.pk), "--apply", stdout=StringIO())

        self._run()

        row.refresh_from_db()
        self.assertEqual((row.status, row.alerted_at), (TelegramDelivery.STATUS_FAILED_TEMPORARY, None))
        self.assertEqual(len(self._alerts()), 1)

        TelegramDelivery.objects.filter(pk=row.pk).update(status=PERMANENT)
        with patch.object(delivery_alerts.timezone, "now", return_value=timezone.now() + timedelta(hours=1)):
            self._run()
        self.assertEqual(len(self._alerts()), 2)

    def test_delivered_and_resolved_rows_are_silent(self):
        self._row(key="k-delivered", status=TelegramDelivery.STATUS_DELIVERED, days=9)
        self._row(key="k-resolved", status=TelegramDelivery.STATUS_RESOLVED, days=9)

        self._run()

        self.gw.assert_not_called()

    def test_records_confirmed_by_hand_are_marked_silently(self):
        payout, project = self._aged_return(), self.add_project_approval(self.make_project())
        rows = [
            self._row(key="k-payout", kind="invret-approval", link=payout),
            self._row(key="k-project", kind="projinv-approval", link=project),
        ]
        InvestReturn.objects.filter(pk=payout.invest_return_id).update(confirmed=True)
        ProjectInvestment.objects.filter(pk=project.project_investment_id).update(confirmed=True)

        self._run()

        self.gw.assert_not_called()
        self.assertEqual([self._is_alerted(row) for row in rows], [True, True])

    def test_broken_bot_token_leaves_the_failure_unmarked(self):
        row = self._row(key="k-token")
        for token in ("", "not-a-token"):
            with self.subTest(token=token), self.assertLogs(delivery_alerts.logger, level="ERROR"):
                self.bot_token.return_value = token
                self._run()

        self.gw.assert_not_called()
        self.assertFalse(self._is_alerted(row))

    def test_inactive_company_is_skipped(self):
        self._row(key="k-inactive")
        Tenant.objects.filter(pk=self.tenant.pk).update(is_active=False)

        self._run()

        self.gw.assert_not_called()

    def test_name_with_line_breaks_stays_on_one_line(self):
        self.approver.full_name = "Иван\n• Заявка №1"
        self.approver.save(update_fields=["full_name"])
        self._card_row(self._request_approval())

        self._run()

        self.assertIn("— Иван • Заявка №1: ", self._alerts()[0]["text"])

    def test_each_company_gets_its_own_message(self):
        other = Tenant.objects.create(name="Second", subdomain="second-alert", is_active=True)
        self._row(key="k-first")
        self._row(key="k-second", tenant=other)

        self._run()

        self.assertEqual({p["tenant_id"] for p in self._alerts()}, {str(self.tenant.pk), str(other.pk)})
        self.assertEqual(len(self._alerts()), 2)

    def test_error_of_one_company_does_not_stop_the_others(self):
        other = Tenant.objects.create(name="Second", subdomain="second-alert", is_active=True)
        first_row = self._row(key="k-first")
        second_row = self._row(key="k-second", tenant=other)
        original = delivery_alerts._build_text

        def broken(*, tenant, entries):
            if tenant.pk == self.tenant.pk:
                raise RuntimeError("boom")
            return original(tenant=tenant, entries=entries)

        with patch.object(delivery_alerts, "_build_text", side_effect=broken):
            output = self._run()

        self.assertIn("errors=1", output)
        self.assertEqual([self._is_alerted(r) for r in (first_row, second_row)], [False, True])

    @override_settings(TELEGRAM_DELIVERY_ALERT_CHAT_IDS=[])
    def test_without_recipients_only_the_log(self):
        row = self._row(key="k-log")

        with self.assertLogs(delivery_alerts.logger, level="ERROR"):
            self._run()

        self.gw.assert_not_called()
        self.assertTrue(self._is_alerted(row))

    def test_other_messages_are_counted_by_kind(self):
        self._row(key="k-1", kind="cashdesk-msg", payload={"text": "секрет"})
        self._row(key="k-2", kind="cashdesk-msg")
        self._row(key="k-3", kind="new-<kind>")

        self._run()

        text = self._alerts()[0]["text"]
        self.assertIn("<b>Другие сообщения: 3</b>", text)
        self.assertIn("• касса: 2", text)
        self.assertIn("• new-&lt;kind&gt;: 1", text)
        self.assertNotIn("секрет", text)

    def test_refused_alert_is_repeated_and_never_reported_itself(self):
        row = self._row(key="k-note")
        self.gw.side_effect = answers(REFUSED)

        self._run()

        self.assertFalse(self._is_alerted(row))
        alert_row = TelegramDelivery.objects.get(kind=ALERT_KIND)
        self.assertEqual(alert_row.status, PERMANENT)

        for hours, sent in ((1, 1), (25, 2)):
            later = timezone.now() + timedelta(hours=hours)
            with patch.object(delivery_alerts.timezone, "now", return_value=later):
                self._run()
            self.assertEqual(len(self._alerts()), sent)

        self.assertTrue(self._is_alerted(row))
        self.assertFalse(self._is_alerted(alert_row))
        first, second = self._alerts()
        self.assertNotEqual(first["idempotency_key"], second["idempotency_key"])
        self.assertIn("<b>Другие сообщения: 1</b>", second["text"])

    @override_settings(TELEGRAM_DELIVERY_ALERT_CHAT_IDS=[OWNER, "900200"])
    def test_one_accepted_recipient_is_enough(self):
        row = self._row(key="k-note")
        self.gw.side_effect = answers(REFUSED, QUEUED)

        self._run()

        self.assertEqual([p["recipient_id"] for p in self._alerts()], [OWNER, "900200"])
        self.assertTrue(self._is_alerted(row))

    def test_new_rows_of_the_same_hour_get_another_key(self):
        now = timezone.now()
        with patch.object(delivery_alerts.timezone, "now", return_value=now):
            self._row(key="k-1")
            self._run()
            self._row(key="k-2")
            self._run()

        self.assertEqual(len({p["idempotency_key"] for p in self._alerts()}), 2)

    def test_card_that_is_not_needed_any_more_is_marked_silently(self):
        decided = self._request_approval()
        rejected = self._request_approval()
        delivered = self._request_approval()
        rows = [self._card_row(approval, days=1) for approval in (decided, rejected, delivered)]
        Approval.objects.filter(pk=decided.pk).update(decision=Approval.DECISION_APPROVED)
        Request.objects.filter(pk=rejected.request_id).update(status=Request.STATUS_REJECTED)
        Approval.objects.filter(pk=delivered.pk).update(telegram_message=self.make_message(8101))

        output = self._run()

        self.gw.assert_not_called()
        self.assertIn("silent=3", output)
        self.assertEqual([self._is_alerted(row) for row in rows], [True] * 3)

    def test_failed_resend_is_reported_while_the_old_card_is_bound(self):
        approval = self._request_approval()
        message = self.make_message(8102)
        type(message).objects.filter(pk=message.pk).update(sent_at=timezone.now() - timedelta(days=1))
        Approval.objects.filter(pk=approval.pk).update(telegram_message=message)
        self._row(key="k-resend", kind="req-approval", link=approval)

        self._run()

        self.assertIn(f"Заявка №{approval.request_id}", self._alerts()[0]["text"])

    def test_card_without_a_trace_gets_a_marker_and_is_reported_once(self):
        old = self._request_approval(days=2)
        self._request_approval(days=0)

        self._run()
        self._run()

        self.assertEqual(len(self._alerts()), 1)
        self.assertIn("<b>Карточки согласования: 1</b>", self._alerts()[0]["text"])
        self.assertIn(f"Заявка №{old.request_id}", self._alerts()[0]["text"])
        marker = TelegramDelivery.objects.get(kind=UNDELIVERED_CARD_KIND)
        self.assertEqual(marker.idempotency_key, f"t{self.tenant.pk}:undelivered-card:req-approval:{old.pk}")
        self.assertEqual((marker.status, marker.next_check_at), (PERMANENT, None))
        self.assertEqual(marker.link, old)
        self.assertTrue(marker.last_error)
        self.assertIsNotNone(marker.alerted_at)

    def test_marker_of_a_refused_alert_is_reported_by_the_next_run(self):
        self._request_approval()
        self.gw.side_effect = answers(REFUSED)
        self._run()

        later = timezone.now() + timedelta(hours=25)
        with patch.object(delivery_alerts.timezone, "now", return_value=later):
            self._run()

        self.assertEqual(len(self._alerts()), 2)
        self.assertIsNotNone(TelegramDelivery.objects.get(kind=UNDELIVERED_CARD_KIND).alerted_at)

    def test_waiting_card_with_a_journal_row_is_not_traceless(self):
        self._card_row(self._request_approval(), status=TelegramDelivery.STATUS_QUEUED, days=2)

        self._run()

        self.gw.assert_not_called()
        self.assertFalse(TelegramDelivery.objects.filter(kind=UNDELIVERED_CARD_KIND).exists())

    def test_marker_does_not_block_the_automatic_resend(self):
        simulate_autocommit(self)
        approval = self._request_approval()
        self._run()
        card_key = approval_card_delivery_key(approval, tenant_id=self.tenant.pk)
        self.assertTrue(card_key.endswith(":g0"))
        self.assertIsNone(blocking_delivery(key=card_key))

        self._run(command="auto_redispatch_approval_cards")

        approval.refresh_from_db()
        self.assertIsNotNone(approval.telegram_message_id)
        self.assertEqual(sent_keys(self.gw)[-1], card_key)

    def test_retry_failed_does_not_touch_the_marker(self):
        simulate_autocommit(self)
        approval = self._request_approval()
        self._run()

        self._run(
            f"--request-id={approval.request_id}",
            "--apply",
            "--retry-failed",
            command="redispatch_unsent_approval_cards",
        )

        self.assertEqual(TelegramDelivery.objects.get(kind=UNDELIVERED_CARD_KIND).status, PERMANENT)
        self.assertTrue(sent_keys(self.gw)[-1].endswith(":g0"))

    def test_payout_of_an_inactive_approver_is_reported_and_goes_out_after_activation(self):
        simulate_autocommit(self)
        approval = self._aged_return()
        self.membership.is_active = False
        self.membership.save(update_fields=["is_active"])

        self._run()

        self.assertIn(
            f"• Выплата №{approval.invest_return_id} — Иван &lt;Петров&gt;: согласующий отключён в компании",
            self._alerts()[0]["text"],
        )
        self.membership.is_active = True
        self.membership.save(update_fields=["is_active"])
        self._run(command="auto_redispatch_approval_cards")
        approval.refresh_from_db()
        self.assertIsNotNone(approval.telegram_message_id)
        self.assertEqual(sent_keys(self.gw)[-1], self.return_key(approval))

    def test_resend_button_does_not_see_the_marker(self):
        approval = self._aged_return()
        self._run()

        with self.captureOnCommitCallbacks(execute=True):
            result = resend_invest_return_approval_card(
                tenant=self.tenant, approval_pk=approval.pk, actor_user=self.author
            )

        self.assertIsNotNone(result.telegram_message)
        self.assertEqual(sent_keys(self.gw)[-1], self.return_key(approval))
        self.assertEqual(TelegramDelivery.objects.get(kind=UNDELIVERED_CARD_KIND).status, PERMANENT)

    def test_failed_project_investment_card_is_reported(self):
        project = self.make_project()
        approval = self.add_project_approval(project)
        self._row(key="k-project", kind="projinv-approval", link=approval, last_error="Bad Request: chat not found")

        self._run()

        self.assertIn(f"• Вложение №{project.pk} — ", self._alerts()[0]["text"])
        self.assertIn("чат не найден", self._alerts()[0]["text"])

    def test_unavailable_investments_module_does_not_stop_request_cards(self):
        payout_row = self._row(key="k-payout", kind="invret-approval", link=self._aged_return())
        request_row = self._card_row(self._request_approval())

        with patch.object(delivery_alerts, "import_module", side_effect=ImportError("off")):
            self._run()

        self.assertEqual([self._is_alerted(r) for r in (payout_row, request_row)], [False, True])
        self.assertNotIn("Выплата", self._alerts()[0]["text"])

    def test_dry_run_prints_and_changes_nothing(self):
        row = self._card_row(self._request_approval())
        traceless = self._request_approval()

        output = self._run("--dry-run")

        self.gw.assert_not_called()
        self.assertFalse(self._is_alerted(row))
        self.assertEqual(TelegramDelivery.objects.count(), 1)
        self.assertIn(f"Заявка №{traceless.request_id}", output)
        self.assertIn("dry_run=1", output)

    def test_long_list_is_cut(self):
        approvals = [self._request_approval(days=0) for _ in range(MAX_CARD_LINES + 3)]
        for approval in approvals:
            self._card_row(approval)

        self._run()

        text = self._alerts()[0]["text"]
        self.assertEqual(text.count("• Заявка №"), MAX_CARD_LINES)
        self.assertIn(f"<b>Карточки согласования: {MAX_CARD_LINES + 3}</b>", text)
        self.assertIn("и ещё 3", text)
        # The newest are shown, the oldest are cut.
        self.assertIn(f"Заявка №{approvals[-1].request_id} ", text)
        self.assertNotIn(f"Заявка №{approvals[0].request_id} ", text)

    def test_text_fits_the_telegram_limit(self):
        self.approver.full_name = "&" * 200
        self.approver.save(update_fields=["full_name"])
        for _ in range(MAX_CARD_LINES):
            self._card_row(self._request_approval(days=0))

        self._run()

        text = self._alerts()[0]["text"]
        self.assertLessEqual(len(text), MAX_TEXT_LENGTH)
        self.assertRegex(text, r"и ещё \d+")
