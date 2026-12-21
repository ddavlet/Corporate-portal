"""Payout and project investment cards: keys, dispatch after commit, binding by the reconcile job."""

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import Throttled, ValidationError

from apps.modules.investments.approval_card_flow import INVEST_RETURN_FLOW, dispatch_pending_cards
from apps.modules.investments.approval_resend_services import approval_can_resend, resend_invest_return_approval_card
from apps.modules.investments.approval_services import route_invest_return_approvals
from apps.modules.investments.models import (
    InvestmentApprovalConfigStep,
    InvestmentReturnApproval,
    InvestReturn,
    ProjectInvestment,
    ProjectInvestmentApproval,
)
from apps.modules.investments.project_investment_approval_services import route_project_investment_approvals
from apps.modules.investments.telegram_binders import bind_invest_return_card
from apps.modules.telegram_approvals.binders import BIND_ALREADY, BIND_BOUND, BIND_STALE
from apps.modules.telegram_approvals.fixtures import (
    CONNECTION_LOST,
    QUEUED,
    REFUSED,
    OnCommitAPIClient,
    answers,
    edited_payloads,
    patch_gateway,
    run_reconcile,
    sent_keys,
    sent_payloads,
)
from apps.modules.telegram_approvals.models import TelegramDelivery, TelegramMessage, TelegramMessageHistory
from apps.modules.telegram_approvals.services import RESEND_MAX
from apps.tenants.models import Tenant, TenantMembership

User = get_user_model()
SERIAL = InvestmentApprovalConfigStep.STEP_TYPE_SERIAL
NOTIFICATION = InvestmentApprovalConfigStep.STEP_TYPE_NOTIFICATION
ENSURE_REVENUE = "apps.modules.investments.funding_revenue.ensure_investor_cash_revenue"


class InvestCardFixtureMixin:
    """Tenant with approvers, a payout and a project investment; the gateway is one mock ``self.gw``."""

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="InvCards", subdomain="invcards", is_active=True)
        self.author = User.objects.create_user(username="inv-cards-author", password="x")
        self.approver = User.objects.create_user(username="inv-cards-approver", password="x")
        self.membership = TenantMembership.objects.create(tenant=self.tenant, user=self.approver, is_active=True)
        # A step holds one approval per user: the second card of a step needs another approver.
        self.second_approver = User.objects.create_user(username="inv-cards-approver-2", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=self.second_approver, is_active=True)
        # The confirmed event would go to n8n.
        events_patcher = patch("apps.modules.investments.events.INVEST_RETURN_CONFIRMED_HANDLERS", ())
        events_patcher.start()
        self.addCleanup(events_patcher.stop)
        patcher = patch_gateway()
        self.gw = patcher.start()
        self.addCleanup(patcher.stop)
        self.gw.side_effect = answers()

    def make_return(self) -> InvestReturn:
        return InvestReturn.objects.create(
            tenant=self.tenant,
            date=date(2026, 4, 15),
            billing_date=date(2026, 4, 1),
            sum=Decimal("1200.00"),
            currency="USD",
            type=InvestReturn.ReturnType.DIVIDEND,
            recipient=InvestReturn.Recipient.INVESTOR,
            created_by=self.author,
        )

    def add_return_approval(self, invest_return, *, step=1, step_type=SERIAL, recipient="455001", approver=None):
        return InvestmentReturnApproval.objects.create(
            tenant=self.tenant,
            invest_return=invest_return,
            step=step,
            step_type=step_type,
            approver_user=approver or self.approver,
            approver_recipient_id=recipient,
        )

    def make_project(self) -> ProjectInvestment:
        return ProjectInvestment.objects.create(
            tenant=self.tenant,
            date=date(2026, 4, 15),
            amount=Decimal("1000.00"),
            currency="USD",
            funding_method=ProjectInvestment.FundingMethod.CASH,
            created_by=self.author,
        )

    def add_project_approval(self, project, *, step=1, step_type=SERIAL, recipient="455001"):
        return ProjectInvestmentApproval.objects.create(
            tenant=self.tenant,
            project_investment=project,
            step=step,
            step_type=step_type,
            approver_user=self.approver,
            approver_recipient_id=recipient,
        )

    def return_key(self, approval, *, generation=0) -> str:
        return f"t{self.tenant.pk}:invret-approval:{approval.pk}:to:{approval.approver_recipient_id}:g{generation}"

    def route(self, invest_return) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            route_invest_return_approvals(invest_return=invest_return)

    def make_message(self, message_id, *, recipient="455001") -> TelegramMessage:
        return TelegramMessage.objects.create(
            tenant=self.tenant, recipient_id=recipient, message_id=message_id, sent_at=timezone.now()
        )


class InvestCardDispatchTests(InvestCardFixtureMixin, TestCase):
    def test_card_goes_out_after_commit_with_its_key(self):
        invest_return = self.make_return()
        approval = self.add_return_approval(invest_return)

        with self.captureOnCommitCallbacks(execute=True):
            route_invest_return_approvals(invest_return=invest_return)
            self.gw.assert_not_called()

        self.assertEqual(sent_keys(self.gw), [self.return_key(approval)])
        approval.refresh_from_db()
        self.assertIsNotNone(approval.telegram_message_id)

    def test_project_investment_key(self):
        project = self.make_project()
        approval = self.add_project_approval(project)

        with self.captureOnCommitCallbacks(execute=True):
            route_project_investment_approvals(project_investment=project)

        self.assertEqual(sent_keys(self.gw), [f"t{self.tenant.pk}:projinv-approval:{approval.pk}:to:455001:g0"])
        approval.refresh_from_db()
        self.assertIsNotNone(approval.telegram_message_id)

    def test_rolled_back_routing_sends_nothing(self):
        invest_return = self.make_return()
        self.add_return_approval(invest_return)

        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    route_invest_return_approvals(invest_return=invest_return)
                    raise RuntimeError("rollback")

        self.gw.assert_not_called()

    def test_queued_notification_is_bound_once_by_reconcile_and_moves_the_chain(self):
        for answer in (QUEUED, CONNECTION_LOST):
            with self.subTest(outcome=answer.outcome):
                self.gw.reset_mock()
                self.gw.side_effect = answers(answer)
                invest_return = self.make_return()
                notification = self.add_return_approval(invest_return, step_type=NOTIFICATION)
                serial = self.add_return_approval(invest_return, step=2, recipient="455002")

                self.route(invest_return)
                self.route(invest_return)

                self.assertEqual(sent_keys(self.gw), [self.return_key(notification)])
                notification.refresh_from_db()
                self.assertEqual(notification.decision, InvestmentReturnApproval.DECISION_PENDING)

                run_reconcile()
                run_reconcile()

                notification.refresh_from_db()
                serial.refresh_from_db()
                self.assertEqual(notification.decision, InvestmentReturnApproval.DECISION_APPROVED)
                self.assertIsNotNone(notification.telegram_message_id)
                self.assertIsNotNone(serial.telegram_message_id)
                self.assertEqual(
                    sent_keys(self.gw),
                    [self.return_key(notification), self.return_key(notification), self.return_key(serial)],
                )

    def test_failed_permanent_card_is_not_sent_again(self):
        self.gw.side_effect = answers(REFUSED)
        invest_return = self.make_return()
        approval = self.add_return_approval(invest_return)

        self.route(invest_return)
        self.route(invest_return)

        self.assertEqual(len(sent_payloads(self.gw)), 1)
        self.assertEqual(
            TelegramDelivery.objects.get(idempotency_key=self.return_key(approval)).status,
            TelegramDelivery.STATUS_FAILED_PERMANENT,
        )

    def test_private_card_of_an_inactive_approver_is_not_sent(self):
        self.membership.is_active = False
        self.membership.save(update_fields=["is_active"])
        invest_return = self.make_return()
        self.add_return_approval(invest_return)

        with self.assertLogs("apps.modules.investments.approval_card_flow", level="WARNING"):
            self.route(invest_return)

        self.gw.assert_not_called()

    def test_failed_confirmation_after_the_last_notification_is_repeated(self):
        self.gw.side_effect = answers(QUEUED)
        project = self.make_project()
        approval = self.add_project_approval(project, step_type=NOTIFICATION)
        with self.captureOnCommitCallbacks(execute=True):
            route_project_investment_approvals(project_investment=project)

        with patch(ENSURE_REVENUE, side_effect=RuntimeError("no cash desk")) as ensure:
            run_reconcile()

        ensure.assert_called_once()
        approval.refresh_from_db()
        project.refresh_from_db()
        self.assertEqual(approval.decision, ProjectInvestmentApproval.DECISION_PENDING)
        self.assertIsNone(approval.telegram_message_id)
        self.assertFalse(project.confirmed)

        run_reconcile()

        approval.refresh_from_db()
        project.refresh_from_db()
        self.assertEqual(approval.decision, ProjectInvestmentApproval.DECISION_APPROVED)
        self.assertTrue(project.confirmed)

    def test_dispatch_counts_only_cards_sent_at_once(self):
        self.gw.side_effect = answers({"message_id": 1}, QUEUED)
        invest_return = self.make_return()
        self.add_return_approval(invest_return)
        self.add_return_approval(invest_return, recipient="455002", approver=self.second_approver)

        self.assertEqual(dispatch_pending_cards(flow=INVEST_RETURN_FLOW, parent=invest_return), 1)


class InvestCardBinderTests(InvestCardFixtureMixin, TestCase):
    def _bind(self, approval, message) -> str:
        with self.captureOnCommitCallbacks(execute=True):
            return bind_invest_return_card(approval, message)

    def test_late_card_of_a_decided_approval_loses_its_buttons(self):
        self.gw.side_effect = answers(QUEUED)
        invest_return = self.make_return()
        approval = self.add_return_approval(invest_return)
        self.route(invest_return)
        InvestmentReturnApproval.objects.filter(pk=approval.pk).update(
            decision=InvestmentReturnApproval.DECISION_APPROVED, decided_at=timezone.now()
        )

        run_reconcile()

        approval.refresh_from_db()
        self.assertIsNone(approval.telegram_message_id)
        self.assertEqual([payload["buttons"] for payload in edited_payloads(self.gw)], [[]])

    def test_card_of_a_rejected_payout_is_stale(self):
        invest_return = self.make_return()
        rejected = self.add_return_approval(invest_return)
        approval = self.add_return_approval(invest_return, recipient="455002", approver=self.second_approver)
        InvestmentReturnApproval.objects.filter(pk=rejected.pk).update(
            decision=InvestmentReturnApproval.DECISION_REJECTED, decided_at=timezone.now()
        )

        self.assertEqual(self._bind(approval, self.make_message(1, recipient="455002")), BIND_STALE)

        self.assertEqual(len(edited_payloads(self.gw)), 1)

    def test_same_chat_message_stored_by_the_callback_is_already_bound(self):
        approval = self.add_return_approval(self.make_return())
        stored_by_callback = self.make_message(77)
        InvestmentReturnApproval.objects.filter(pk=approval.pk).update(telegram_message=stored_by_callback)

        self.assertEqual(self._bind(approval, self.make_message(77)), BIND_ALREADY)

        approval.refresh_from_db()
        self.assertEqual(approval.telegram_message_id, stored_by_callback.pk)
        self.assertEqual(edited_payloads(self.gw), [])

    def test_another_card_of_the_approval_is_stale(self):
        approval = self.add_return_approval(self.make_return())
        first = self.make_message(77)

        self.assertEqual(self._bind(approval, first), BIND_BOUND)
        self.assertEqual(self._bind(approval, self.make_message(78)), BIND_STALE)

        approval.refresh_from_db()
        self.assertEqual(approval.telegram_message_id, first.pk)
        self.assertEqual([payload["message_id"] for payload in edited_payloads(self.gw)], [78])


class InvestCardResendTests(InvestCardFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.approval = self.add_return_approval(self.make_return())
        self.card = self.make_message(500)
        self.approval.telegram_message = self.card
        self.approval.save(update_fields=["telegram_message"])

    def _resend(self):
        return resend_invest_return_approval_card(
            tenant=self.tenant, approval_pk=self.approval.pk, actor_user=self.author
        )

    def _end_cooldown(self):
        TelegramMessage.objects.update(last_resend_at=None)

    def _key(self, card, number) -> str:
        return f"t{self.tenant.pk}:invret-approval:{self.approval.pk}:tm:{card.pk}:resend:{number}"

    def test_two_resends_have_different_keys(self):
        first = self._resend().telegram_message
        self._end_cooldown()
        second = self._resend().telegram_message

        self.assertEqual(sent_keys(self.gw), [self._key(self.card, 1), self._key(first, 1)])
        self.assertEqual((first.resend_count, second.resend_count), (1, 2))
        self.approval.refresh_from_db()
        self.assertEqual(self.approval.telegram_message_id, second.pk)

    def test_queued_resend_is_a_success_and_is_bound_by_reconcile(self):
        self.gw.side_effect = answers(QUEUED)

        result = self._resend()

        self.assertTrue(result.pending)
        self.approval.refresh_from_db()
        self.assertEqual(self.approval.telegram_message_id, self.card.pk)

        run_reconcile()

        self.approval.refresh_from_db()
        self.assertNotEqual(self.approval.telegram_message_id, self.card.pk)
        self.assertEqual(self.approval.telegram_message.resend_count, 1)
        self.assertEqual(sent_keys(self.gw), [self._key(self.card, 1)] * 2)

    def test_queued_attempts_count_toward_the_limit(self):
        self.gw.side_effect = answers(QUEUED, QUEUED, QUEUED)
        self._resend()
        with self.assertRaises(Throttled):
            self._resend()
        for _ in range(2):
            self._end_cooldown()
            self._resend()
        self._end_cooldown()

        with self.assertRaises(ValidationError):
            self._resend()

        self.assertEqual(sent_keys(self.gw), [self._key(self.card, number) for number in (1, 2, 3)])

    def test_refused_resend_returns_none(self):
        self.gw.side_effect = answers(REFUSED)

        self.assertIsNone(self._resend())

    def _legacy_resend_rows(self, *results):
        """History of the old in-place resend: no idempotency_key in the payload."""
        for success in results:
            TelegramMessageHistory.objects.create(
                telegram_message=self.card,
                action=TelegramMessageHistory.ACTION_RESEND_NEW,
                message_id=self.card.message_id if success else None,
                request_payload={"action": "send_interactive"},
                success=success,
            )

    def _can_resend(self) -> bool:
        return approval_can_resend(InvestmentReturnApproval.objects.get(pk=self.approval.pk))

    def test_old_resends_are_counted_once(self):
        TelegramMessage.objects.filter(pk=self.card.pk).update(resend_count=2)
        self._legacy_resend_rows(True, True, False)

        self.assertTrue(self._can_resend())
        result = self._resend()

        self.assertEqual(result.telegram_message.resend_count, RESEND_MAX)
        # The number in the key still counts every history row.
        self.assertEqual(sent_keys(self.gw), [self._key(self.card, 4)])
        self.assertFalse(self._can_resend())

    def test_button_state_counts_refused_attempts_like_the_resend_does(self):
        self.gw.side_effect = answers(*[REFUSED] * RESEND_MAX)
        for _ in range(RESEND_MAX):
            self.assertTrue(self._can_resend())
            self.assertIsNone(self._resend())
            self._end_cooldown()

        self.assertFalse(self._can_resend())
        with self.assertRaises(ValidationError):
            self._resend()

    def test_two_queued_resends_leave_buttons_only_on_the_bound_card(self):
        self.gw.side_effect = answers(QUEUED, QUEUED)
        self._resend()
        self._end_cooldown()
        self._resend()
        self.gw.reset_mock()
        self.gw.side_effect = answers({"message_id": 501}, {"message_id": 502})

        run_reconcile()

        self.approval.refresh_from_db()
        self.assertEqual(self.approval.telegram_message.message_id, 502)
        self.assertEqual(self.approval.telegram_message.resend_count, 2)
        # The first card lost its buttons at the resend itself, so it is not edited again.
        self.assertEqual(
            [(payload["message_id"], payload["buttons"]) for payload in edited_payloads(self.gw)], [(501, [])]
        )


class InvestFirstCardRetryTests(InvestCardFixtureMixin, TestCase):
    """The resend button for a card whose first send failed permanently."""

    def setUp(self):
        super().setUp()
        self.approval = self.add_return_approval(self.make_return())

    def _press(self):
        return resend_invest_return_approval_card(
            tenant=self.tenant, approval_pk=self.approval.pk, actor_user=self.author
        )

    def _end_cooldown(self):
        TelegramDelivery.objects.update(updated_at=timezone.now() - timedelta(minutes=1))

    def test_retries_have_a_pause_and_a_limit(self):
        self.gw.side_effect = answers(*[REFUSED] * 10)
        self.assertIsNone(self._press())
        self.assertIsNone(self._press())
        with self.assertRaises(Throttled):
            self._press()
        for _ in range(RESEND_MAX - 1):
            self._end_cooldown()
            self.assertTrue(approval_can_resend(self.approval))
            self.assertIsNone(self._press())
        self._end_cooldown()

        with self.assertRaises(ValidationError):
            self._press()

        self.assertFalse(approval_can_resend(self.approval))
        self.assertEqual(
            sent_keys(self.gw),
            [self.return_key(self.approval, generation=number) for number in range(RESEND_MAX + 1)],
        )

    def test_inactive_approver_is_refused(self):
        self.membership.is_active = False
        self.membership.save(update_fields=["is_active"])

        self.assertFalse(approval_can_resend(self.approval))
        with self.assertRaises(ValidationError):
            self._press()

        self.gw.assert_not_called()


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class QueuedResendPressTests(InvestCardFixtureMixin, TestCase):
    """A button of a queued resend is pressed before the reconcile job knows its message_id."""

    client_class = OnCommitAPIClient
    PRESSER = 477001

    def setUp(self):
        super().setUp()
        self.invest_return = self.make_return()
        self.approval = self.add_return_approval(self.invest_return)
        self.approval.approver_external_user_id = self.PRESSER
        self.approval.telegram_message = self.make_message(500)
        self.approval.save(update_fields=["approver_external_user_id", "telegram_message"])

    def _queue_resend(self):
        self.gw.side_effect = answers(QUEUED)
        resend_invest_return_approval_card(tenant=self.tenant, approval_pk=self.approval.pk, actor_user=self.author)

    def _press(self, message_id, *, user_id=PRESSER):
        return self.client.post(
            "/api/messaging-gateway/webhook/",
            {
                "event": "interaction",
                "payload": f"inv_{self.approval.pk}:a",
                "user_id": str(user_id),
                "recipient_id": "455001",
                "message_id": message_id,
                "platform": "telegram",
            },
            format="json",
            HTTP_HOST="invcards.example.com",
        )

    def _assert_untouched(self):
        self.approval.refresh_from_db()
        self.assertEqual(self.approval.decision, InvestmentReturnApproval.DECISION_PENDING)
        self.assertEqual(self.approval.telegram_message.message_id, 500)
        self.assertEqual(TelegramMessage.objects.count(), 1)

    def test_press_binds_the_card_and_decides(self):
        self._queue_resend()

        response = self._press(501)

        self.assertEqual(response.status_code, 200, response.content)
        self.approval.refresh_from_db()
        self.invest_return.refresh_from_db()
        self.assertEqual(self.approval.decision, InvestmentReturnApproval.DECISION_APPROVED)
        self.assertEqual(self.approval.telegram_message.message_id, 501)
        self.assertEqual(self.approval.telegram_message.resend_count, 1)
        self.assertTrue(self.invest_return.confirmed)

        self.gw.reset_mock()
        self.gw.side_effect = answers({"message_id": 501, "duplicate": True})
        run_reconcile()

        self.assertEqual(TelegramMessage.objects.filter(message_id=501).count(), 1)
        self.assertEqual(TelegramDelivery.objects.get().status, TelegramDelivery.STATUS_DELIVERED)
        self.assertEqual(edited_payloads(self.gw), [])

    def test_unknown_or_older_message_is_refused(self):
        self.assertEqual(self._press(501).status_code, 400)
        self._queue_resend()
        self.assertEqual(self._press(499).status_code, 400)

        self._assert_untouched()

    def test_other_user_and_inactive_approver_are_refused_before_any_write(self):
        self._queue_resend()
        self.assertEqual(self._press(501, user_id=999).status_code, 400)
        self.membership.is_active = False
        self.membership.save(update_fields=["is_active"])
        self.assertEqual(self._press(501).status_code, 403)

        self._assert_untouched()
