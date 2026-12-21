"""auto_redispatch_approval_cards for payouts and project investments."""

from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from apps.modules.investments.approval_card_flow import INVEST_RETURN_FLOW, dispatch_pending_cards
from apps.modules.investments.approval_redispatch import redispatch_record
from apps.modules.investments.models import (
    InvestmentReturnApproval,
    InvestReturn,
    ProjectInvestment,
    ProjectInvestmentApproval,
)
from apps.modules.investments.tests_delivery_keys import ENSURE_REVENUE, NOTIFICATION, InvestCardFixtureMixin
from apps.modules.requests.models import Approval, Request
from apps.modules.telegram_approvals.fixtures import QUEUED, REFUSED, answers, sent_keys, sent_payloads
from apps.modules.telegram_approvals.tests_dispatch_on_commit import simulate_autocommit

COMMAND = "auto_redispatch_approval_cards"
COMMAND_MODULE = "apps.modules.requests.management.commands.auto_redispatch_approval_cards"
User = get_user_model()


class AutoRedispatchInvestCardsTests(InvestCardFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        simulate_autocommit(self)
        User.objects.get_or_create(pk=1, defaults={"username": "system"})

    def _age(self, approval, *, minutes=10):
        type(approval).objects.filter(pk=approval.pk).update(created_at=timezone.now() - timedelta(minutes=minutes))
        return approval

    def _stuck_return(self, *, minutes=10, **kwargs) -> InvestmentReturnApproval:
        return self._age(self.add_return_approval(self.make_return(), **kwargs), minutes=minutes)

    def _stuck_project(self, **kwargs) -> ProjectInvestmentApproval:
        return self._age(self.add_project_approval(self.make_project(), **kwargs))

    def _stuck_request(self) -> Approval:
        submitted_at = timezone.now() - timedelta(minutes=10)
        request_obj = Request.objects.create(
            tenant=self.tenant,
            created_by=self.author,
            requester=self.author,
            title="Card test",
            status=Request.STATUS_PROGRESS_1,
            billing_date=submitted_at.date(),
            payment_type=Request.PAYMENT_TYPE_CASH,
            submitted_at=submitted_at,
        )
        return Approval.objects.create(
            request=request_obj, approver_user=self.approver, approver_recipient_id="455001", step=1
        )

    def _run(self, *args) -> str:
        out = StringIO()
        call_command(COMMAND, *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    def _has_card(self, approval) -> bool:
        approval.refresh_from_db()
        return approval.telegram_message_id is not None

    def test_sends_cards_of_every_group(self):
        approvals = [self._stuck_request(), self._stuck_return(), self._stuck_project()]

        output = self._run()

        self.assertEqual([self._has_card(approval) for approval in approvals], [True] * 3)
        self.assertRegex(
            output,
            r"auto_redispatch requests=1 sent=3 skipped=0 errors=0 seconds=[\d.]+ requests_sent=1 "
            r"invest_returns=1 invest_returns_sent=1 project_investments=1 project_investments_sent=1",
        )

    def test_second_run_makes_no_http(self):
        self._stuck_return()
        self._run()

        self._run()

        self.assertEqual(len(sent_payloads(self.gw)), 1)

    def test_failed_permanent_and_waiting_cards_are_skipped(self):
        for answer in (REFUSED, QUEUED):
            with self.subTest(outcome=answer.outcome):
                self.gw.reset_mock()
                self.gw.side_effect = answers(answer)
                approval = self._stuck_return()
                self._run("--kinds", "invest_returns")

                output = self._run("--kinds", "invest_returns")

                self.assertEqual(sent_keys(self.gw), [self.return_key(approval)])
                self.assertIn("invest_returns=0 ", output)
                self.assertRegex(output, r"skipped=[12] ")

    def test_only_the_current_step_is_sent(self):
        first = self._stuck_return()
        later = self._age(self.add_return_approval(first.invest_return, step=2))

        self._run()

        self.assertEqual((self._has_card(first), self._has_card(later)), (True, False))

    def test_fresh_too_old_and_rejected_are_left_out(self):
        self._stuck_return(minutes=0)
        self._stuck_return(minutes=31 * 24 * 60)
        rejected = self._stuck_return()
        other = self._age(
            self.add_return_approval(rejected.invest_return, recipient="455002", approver=self.second_approver)
        )
        InvestmentReturnApproval.objects.filter(pk=other.pk).update(
            decision=InvestmentReturnApproval.DECISION_REJECTED, decided_at=timezone.now() - timedelta(minutes=9)
        )

        self._run()

        self.gw.assert_not_called()

    def test_records_confirmed_by_hand_are_left_out(self):
        payout, project = self._stuck_return(), self._stuck_project()
        InvestReturn.objects.filter(pk=payout.invest_return_id).update(confirmed=True)
        ProjectInvestment.objects.filter(pk=project.project_investment_id).update(confirmed=True)

        self._run()

        self.gw.assert_not_called()

    def test_confirmation_between_the_search_and_the_send_is_seen_under_the_lock(self):
        approval = self._stuck_return()
        found_unconfirmed = approval.invest_return
        InvestReturn.objects.filter(pk=found_unconfirmed.pk).update(confirmed=True)

        self.assertEqual(redispatch_record(flow=INVEST_RETURN_FLOW, parent=found_unconfirmed), 0)
        self.gw.assert_not_called()

        # The regular dispatch still serves records created as confirmed.
        self.assertEqual(dispatch_pending_cards(flow=INVEST_RETURN_FLOW, parent=found_unconfirmed), 1)

    def test_private_card_of_an_inactive_approver_is_skipped(self):
        self.membership.is_active = False
        self.membership.save(update_fields=["is_active"])
        private = self._stuck_return()
        group_chat = self._stuck_return(recipient="-100777")
        notification = self._stuck_return(step_type=NOTIFICATION, recipient="455009")

        output = self._run()

        self.assertEqual(
            [self._has_card(approval) for approval in (private, group_chat, notification)], [False, True, True]
        )
        self.assertIn("skipped=1 ", output)

    def test_repeats_a_delivered_last_notification_whose_confirmation_failed(self):
        self.gw.side_effect = answers({"message_id": 71}, {"message_id": 71, "duplicate": True})
        approval = self._stuck_project(step_type=NOTIFICATION)

        with patch(ENSURE_REVENUE, side_effect=RuntimeError("no cash desk")):
            self._run()

        self.assertFalse(self._has_card(approval))
        self.assertEqual(approval.decision, ProjectInvestmentApproval.DECISION_PENDING)

        self._run()

        self.assertTrue(self._has_card(approval))
        self.assertEqual(approval.decision, ProjectInvestmentApproval.DECISION_APPROVED)
        approval.project_investment.refresh_from_db()
        self.assertTrue(approval.project_investment.confirmed)
        self.assertEqual(len(set(sent_keys(self.gw))), 1)

    def test_kinds_limits_the_groups(self):
        request_approval, return_approval, project_approval = (
            self._stuck_request(), self._stuck_return(), self._stuck_project()
        )

        self._run("--kinds", "project_investments")

        self.assertEqual(
            [self._has_card(a) for a in (request_approval, return_approval, project_approval)], [False, False, True]
        )
        with self.assertRaises(CommandError):
            self._run("--kinds", "payroll")

    def test_groups_share_the_limit_in_turns(self):
        returns = [self._stuck_return() for _ in range(3)]
        project = self._stuck_project()

        self._run("--limit", "2")

        self.assertTrue(self._has_card(project))
        self.assertEqual(sum(self._has_card(approval) for approval in returns), 1)

    def test_unavailable_investments_module_does_not_stop_requests(self):
        request_approval = self._stuck_request()
        self._stuck_return()

        with patch(f"{COMMAND_MODULE}.import_module", side_effect=ImportError("no investments")):
            with self.assertLogs(COMMAND_MODULE, level="WARNING") as logs:
                self._run()

        self.assertTrue(self._has_card(request_approval))
        self.assertEqual(len(sent_payloads(self.gw)), 1)
        self.assertIn("investments module is not available", "\n".join(logs.output))
