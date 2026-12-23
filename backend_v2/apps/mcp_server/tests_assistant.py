"""Assistant write tools of the MCP server: journal, limits, holders, resends, messages, comments."""

import datetime
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import Throttled, ValidationError

from apps.mcp_server.models import AssistantActionLog
from apps.modules.requests.models import Approval, Request, RequestComment
from apps.modules.telegram_approvals.fixtures import run_reconcile
from apps.modules.telegram_approvals.models import TelegramMessage, TelegramMessageHistory
from apps.modules.telegram_approvals.services import OUTCOME_SENT, GatewayResult
from apps.modules.telegram_approvals.tests_dispatch_on_commit import failed_permanent_response, queued_response
from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()

GATEWAY_POST = "apps.modules.telegram_approvals.services.requests.post"
RECONCILE_POST = "apps.modules.telegram_approvals.delivery_reconcile.post_messaging_gateway_result"
PREFIX_START = "Ассистент Kolberg по поручению "

ASSISTANT_TOOLS = (
    "get_request_holders",
    "resend_request_approval_card",
    "send_message_to_approver",
    "add_request_comment",
    "resend_invest_return_approval_card",
    "resend_project_investment_approval_card",
    "list_assistant_actions",
    "notify_me",
)


def _gateway_response(message_id):
    body = {"result": {"message_id": message_id}} if message_id is not None else {}
    resp = type("Resp", (), {"status_code": 200, "content": b"{}"})()
    resp.json = lambda: body
    return resp


def _bind_tenant(tenant):
    from apps.mcp_server.tenant_context import McpTenant, set_current_tenant

    return set_current_tenant(McpTenant(id=tenant.id, subdomain=tenant.subdomain, name=tenant.name))


def _mcp_access_token(user, tenant_id):
    from apps.mcp_server.oauth.tokens import mcp_jwt_pair_for_user

    _, access = mcp_jwt_pair_for_user(user, tenant_id)
    return str(access)


def _server():
    from apps.mcp_server import server

    return server


def _today_start():
    return timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)


# The run after a deploy sees the limits of the server .env: a changed limit must not fail it.
DEFAULT_DAILY_LIMITS = {
    "MCP_ASSISTANT_MSG_PER_TENANT_DAY": 100,
    "MCP_ASSISTANT_RESEND_PER_TENANT_DAY": 50,
    "MCP_ASSISTANT_COMMENT_PER_TENANT_DAY": 50,
    "MCP_ASSISTANT_REJECT_PER_TENANT_DAY": 20,
    "MCP_ASSISTANT_LINK_PER_TENANT_DAY": 50,
    "MCP_ASSISTANT_EDIT_PER_TENANT_DAY": 30,
    "MCP_ASSISTANT_DELETE_MERGE_PER_TENANT_DAY": 10,
    "MCP_ASSISTANT_NOTIFY_ME_PER_USER_DAY": 10,
}


@override_settings(
    BASE_DOMAIN="example.com",
    MESSAGING_GATEWAY_SEND_URL="https://assistant.example.com/v1/messaging/send",
    ALLOWED_HOSTS=["*"],
    **DEFAULT_DAILY_LIMITS,
)
class _AssistantTestBase(TestCase):
    def setUp(self):
        self.tenant = self._tenant("asst")
        self.director = self._member("asst_dir", TenantUserRole.ROLE_DIRECTOR)
        self.admin = self._member("asst_admin", TenantUserRole.ROLE_ADMIN)
        self.accountant = self._member("asst_acc", TenantUserRole.ROLE_ACCOUNTANT)
        self.approver = self._member(
            "asst_appr", TenantUserRole.ROLE_APPROVER, telegram_chat_id=455001, full_name="Ivan Approver"
        )
        self._as(self.admin)

    def tearDown(self):
        from apps.mcp_server.auth import set_request_token
        from apps.mcp_server.tenant_context import set_current_tenant

        set_current_tenant(None)
        set_request_token("")

    def _tenant(self, subdomain):
        tenant = Tenant.objects.create(name=subdomain, subdomain=subdomain, is_active=True, mcp_enabled=True)
        for key in ("requests", "investments"):
            TenantModuleConfig.objects.create(tenant=tenant, module_key=key, is_enabled=True)
        return tenant

    def _member(self, username, role, tenant=None, **extra):
        tenant = tenant or self.tenant
        user = User.objects.create_user(username=username, password="x", **extra)
        TenantMembership.objects.create(tenant=tenant, user=user, is_active=True)
        if role:
            TenantUserRole.objects.create(tenant=tenant, user=user, role=role)
        return user

    def _as(self, user, tenant=None):
        from apps.mcp_server.auth import set_request_token

        tenant = tenant or self.tenant
        _bind_tenant(tenant)
        set_request_token(_mcp_access_token(user, tenant.id))

    def _request(self, status=Request.STATUS_PROGRESS_1, tenant=None):
        return Request.objects.create(
            tenant=tenant or self.tenant,
            created_by=self.director,
            requester=self.director,
            category="Office",
            amount=Decimal("100"),
            currency="UZS",
            status=status,
            billing_date=date(2026, 1, 15),
        )

    def _card(self, *, recipient_id="455001", message_id=5001, resend_count=0, last_resend_at=None, tenant=None):
        return TelegramMessage.objects.create(
            tenant=tenant or self.tenant,
            recipient_id=recipient_id,
            message_id=message_id,
            sent_at=timezone.now(),
            resend_count=resend_count,
            last_resend_at=last_resend_at,
        )

    def _approval(self, req, *, user=None, step=1, card=None, decision=Approval.DECISION_PENDING):
        user = user or self.approver
        return Approval.objects.create(
            request=req,
            approver_user=user,
            approver_recipient_id=str(user.telegram_chat_id) if user.telegram_chat_id else None,
            step=step,
            decision=decision,
            telegram_message=card,
        )

    def _logs(self, tenant=None):
        return AssistantActionLog.objects.filter(tenant=tenant or self.tenant).order_by("id")

    def _log_row(self, *, tenant=None, action=AssistantActionLog.ACTION_SEND_MESSAGE, recipient=None,
                 target_id=1, delivery=True, result=AssistantActionLog.RESULT_OK, created_at=None):
        row = AssistantActionLog.objects.create(
            tenant=tenant or self.tenant,
            action=action,
            result=result,
            actor_user=self.director,
            channel=AssistantActionLog.CHANNEL_USER,
            target_type=AssistantActionLog.TARGET_REQUEST,
            target_id=target_id,
            recipient_user=recipient,
            delivery_attempted=delivery,
        )
        if created_at is not None:
            AssistantActionLog.objects.filter(pk=row.pk).update(created_at=created_at)
        return row


class AssistantActionsServiceTests(_AssistantTestBase):
    def test_ensure_admin_rejects_accountant_and_director(self):
        from apps.mcp_server.assistant_actions import ensure_admin

        for user in (self.accountant, self.director):
            with self.subTest(user=user.username):
                with self.assertRaises(PermissionError):
                    ensure_admin(user, self.tenant, "requests")
                with self.assertRaises(PermissionError):
                    ensure_admin(user, self.tenant, None)

    def test_ensure_admin_allows_admin(self):
        from apps.mcp_server.assistant_actions import ensure_admin

        ensure_admin(self.admin, self.tenant, "requests")
        ensure_admin(self.admin, self.tenant, None)

    def test_ensure_admin_rejects_disabled_module(self):
        from apps.mcp_server.assistant_actions import ensure_admin

        TenantModuleConfig.objects.filter(tenant=self.tenant, module_key="requests").update(is_enabled=False)
        with self.assertRaises(PermissionError):
            ensure_admin(self.admin, self.tenant, "requests")

    def _action_log(self):
        from apps.mcp_server.assistant_actions import action_log

        return action_log(
            tenant=self.tenant,
            user=self.director,
            action=AssistantActionLog.ACTION_ADD_COMMENT,
            target_type=AssistantActionLog.TARGET_REQUEST,
            target_id=7,
        )

    def test_action_log_writes_one_ok_row(self):
        with self._action_log() as entry:
            entry.text = "hello"
        rows = list(self._logs())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].result, AssistantActionLog.RESULT_OK)
        self.assertEqual(rows[0].text, "hello")
        self.assertEqual(rows[0].target_id, 7)
        self.assertEqual(rows[0].actor_user_id, self.director.id)
        self.assertEqual(rows[0].channel, AssistantActionLog.CHANNEL_USER)

    def test_action_log_writes_one_error_row_and_reraises(self):
        with self.assertRaisesRegex(ValueError, "boom"):
            with self._action_log():
                raise ValueError("boom")
        rows = list(self._logs())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].result, AssistantActionLog.RESULT_ERROR)
        self.assertEqual(rows[0].error, "boom")

    def test_action_log_writes_one_limited_row_and_reraises(self):
        from apps.mcp_server.assistant_actions import AssistantLimitExceeded

        with self.assertRaises(AssistantLimitExceeded):
            with self._action_log():
                raise AssistantLimitExceeded("Message limit reached: per_tenant")
        rows = list(self._logs())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].result, AssistantActionLog.RESULT_LIMITED)

    def _check(self, *, request_id=1, recipient=None):
        from apps.mcp_server.assistant_actions import check_message_limits

        check_message_limits(tenant=self.tenant, request_id=request_id, recipient_user_id=(recipient or self.approver).id)

    @override_settings(MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS=0)
    def test_per_request_recipient_limit(self):
        for _ in range(3):
            self._log_row(recipient=self.approver, target_id=1)
        with self.assertRaisesRegex(ValueError, "per_request_recipient"):
            self._check(request_id=1)
        self._check(request_id=2)

    @override_settings(MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS=0, MCP_ASSISTANT_MSG_PER_RECIPIENT_DAY=2)
    def test_per_recipient_limit(self):
        self._log_row(recipient=self.approver, target_id=1)
        self._log_row(recipient=self.approver, target_id=2)
        with self.assertRaisesRegex(ValueError, "per_recipient"):
            self._check(request_id=3)
        self._check(request_id=3, recipient=self.admin)

    @override_settings(MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS=0, MCP_ASSISTANT_MSG_PER_TENANT_DAY=2)
    def test_per_tenant_limit(self):
        self._log_row(recipient=self.admin, target_id=1)
        self._log_row(recipient=self.director, target_id=2)
        with self.assertRaisesRegex(ValueError, "per_tenant"):
            self._check(request_id=3)

    def test_recipient_cooldown(self):
        self._log_row(recipient=self.approver, target_id=1, created_at=timezone.now() - datetime.timedelta(seconds=10))
        with self.assertRaisesRegex(ValueError, "cooldown"):
            self._check(request_id=2)
        with override_settings(MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS=5):
            self._check(request_id=2)

    @override_settings(MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS=0)
    def test_rows_without_delivery_attempt_are_not_counted(self):
        for _ in range(3):
            self._log_row(recipient=self.approver, target_id=1, delivery=False, result=AssistantActionLog.RESULT_ERROR)
        self._check(request_id=1)

    @override_settings(MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS=0)
    def test_failed_delivery_attempts_are_counted(self):
        for _ in range(3):
            self._log_row(recipient=self.approver, target_id=1, result=AssistantActionLog.RESULT_ERROR)
        with self.assertRaisesRegex(ValueError, "per_request_recipient"):
            self._check(request_id=1)

    @override_settings(MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS=0)
    def test_yesterday_2359_tashkent_is_not_counted(self):
        yesterday = _today_start() - datetime.timedelta(minutes=1)
        for _ in range(3):
            self._log_row(recipient=self.approver, target_id=1, created_at=yesterday)
        self._check(request_id=1)

    @override_settings(MCP_ASSISTANT_RESEND_PER_TENANT_DAY=2)
    def test_resend_tenant_ceiling(self):
        from apps.mcp_server.assistant_actions import check_resend_tenant_limit

        other = self._tenant("asst-other")
        self._log_row(tenant=other, action=AssistantActionLog.ACTION_RESEND_REQUEST_CARD)
        self._log_row(tenant=other, action=AssistantActionLog.ACTION_RESEND_REQUEST_CARD)
        self._log_row(action=AssistantActionLog.ACTION_RESEND_REQUEST_CARD)
        self._log_row(action=AssistantActionLog.ACTION_SEND_MESSAGE)
        check_resend_tenant_limit(tenant=self.tenant)
        self._log_row(action=AssistantActionLog.ACTION_RESEND_INVEST_RETURN_CARD)
        with self.assertRaisesRegex(ValueError, "Resend limit reached for tenant"):
            check_resend_tenant_limit(tenant=self.tenant)

    def test_service_error_text(self):
        from apps.mcp_server.assistant_actions import service_error_text

        self.assertEqual(service_error_text(ValidationError({"detail": "Card gone."})), "Card gone.")
        self.assertEqual(service_error_text(ValidationError({"approval_id": ["Not found."]})), "Not found.")
        self.assertEqual(service_error_text(Throttled(wait=5)), "retry in 5 s")

    def test_caller_context_for_user_token(self):
        from apps.mcp_server.assistant_actions import caller_context

        self.assertEqual(caller_context(self.director), (AssistantActionLog.CHANNEL_USER, ""))

    def test_caller_context_ignores_legacy_svc_claim(self):
        from rest_framework_simplejwt.tokens import AccessToken
        from apps.mcp_server.assistant_actions import caller_context
        from apps.mcp_server.auth import set_request_token

        token = AccessToken.for_user(self.director)
        token["svc"] = True
        token["mcp_tenant_id"] = self.tenant.id
        set_request_token(str(token))
        self.addCleanup(set_request_token, "")
        self.assertEqual(caller_context(self.director), (AssistantActionLog.CHANNEL_USER, ""))

    def test_message_prefix_names_the_caller(self):
        from apps.mcp_server.assistant_actions import message_prefix

        self.assertEqual(message_prefix(self.approver, ""), PREFIX_START + "Ivan Approver:\n\n")
        self.assertEqual(message_prefix(self.approver, "key <x>"), PREFIX_START + "key &lt;x&gt;:\n\n")


class GetRequestHoldersTests(_AssistantTestBase):
    def test_only_current_step_holders_with_all_fields(self):
        req = self._request(Request.STATUS_PROGRESS_1)
        current = self._approval(req, step=1, card=self._card(resend_count=1))
        self._approval(req, user=self.director, step=2)

        result = _server().get_request_holders(tenant_id=self.tenant.id, request_id=req.id)

        self.assertNotIn("error", result)
        self.assertEqual(result["current_step"], 1)
        self.assertEqual(len(result["holders"]), 1)
        holder = result["holders"][0]
        self.assertEqual(
            set(holder),
            {
                "approval_id", "user_id", "name", "step", "step_type", "has_telegram", "has_card",
                "card_in_private_chat", "card_sent_at", "resend_count", "resend_available_at",
                "can_resend", "can_message",
            },
        )
        self.assertEqual(holder["approval_id"], current.id)
        self.assertEqual(holder["user_id"], self.approver.id)
        self.assertEqual(holder["name"], "Ivan Approver")
        self.assertTrue(holder["has_telegram"])
        self.assertTrue(holder["has_card"])
        self.assertTrue(holder["card_in_private_chat"])
        self.assertIsNotNone(holder["card_sent_at"])
        self.assertEqual(holder["resend_count"], 1)
        self.assertIsNone(holder["resend_available_at"])
        self.assertTrue(holder["can_resend"])
        self.assertTrue(holder["can_message"])

    def test_other_tenant_request_is_not_disclosed(self):
        other = self._tenant("asst-foreign")
        req = self._request(tenant=other)
        self._approval(req, card=self._card(tenant=other))

        result = _server().get_request_holders(tenant_id=self.tenant.id, request_id=req.id)

        self.assertEqual(set(result), {"error"})
        self.assertIn("not found", result["error"])

    def test_accountant_is_refused(self):
        self._as(self.accountant)
        req = self._request()
        result = _server().get_request_holders(tenant_id=self.tenant.id, request_id=req.id)
        self.assertIn("Admin role required", result["error"])

    def test_group_chat_card_cannot_be_messaged(self):
        req = self._request()
        self._approval(req, card=self._card(recipient_id="-100777"))

        holder = _server().get_request_holders(tenant_id=self.tenant.id, request_id=req.id)["holders"][0]

        self.assertTrue(holder["has_card"])
        self.assertFalse(holder["card_in_private_chat"])
        self.assertFalse(holder["can_message"])

    def test_cannot_resend_after_limit_or_during_cooldown(self):
        req = self._request()
        exhausted = self._approval(req, card=self._card(resend_count=3))
        cooling = self._approval(
            req, user=self.admin, card=self._card(message_id=5002, last_resend_at=timezone.now())
        )

        holders = {
            h["approval_id"]: h
            for h in _server().get_request_holders(tenant_id=self.tenant.id, request_id=req.id)["holders"]
        }

        self.assertFalse(holders[exhausted.id]["can_resend"])
        self.assertFalse(holders[cooling.id]["can_resend"])
        self.assertIsNotNone(holders[cooling.id]["resend_available_at"])


    def test_cannot_resend_when_attempts_on_the_card_used_up_the_limit(self):
        req = self._request()
        card = self._card()
        self._approval(req, card=card)
        for _ in range(3):
            TelegramMessageHistory.objects.create(
                telegram_message=card, action=TelegramMessageHistory.ACTION_RESEND_NEW, success=False
            )

        holder = _server().get_request_holders(tenant_id=self.tenant.id, request_id=req.id)["holders"][0]

        self.assertEqual(holder["resend_count"], 0)
        self.assertFalse(holder["can_resend"])


class ListAssistantActionsTests(_AssistantTestBase):
    def _list(self, **kwargs):
        return _server().list_assistant_actions(tenant_id=self.tenant.id, **kwargs)

    def test_own_tenant_only_newest_first(self):
        other = self._tenant("asst-list-other")
        foreign = self._log_row(tenant=other)
        older = self._log_row(created_at=timezone.now() - datetime.timedelta(hours=2))
        newer = self._log_row(created_at=timezone.now() - datetime.timedelta(hours=1))

        ids = [row["id"] for row in self._list()]

        self.assertEqual(ids, [newer.id, older.id])
        self.assertNotIn(foreign.id, ids)

    def test_period(self):
        old = self._log_row(created_at=timezone.now() - datetime.timedelta(days=10))
        self.assertNotIn(old.id, [row["id"] for row in self._list(days=7)])
        self.assertIn(old.id, [row["id"] for row in self._list(days=30)])

    def test_invalid_arguments(self):
        for kwargs in ({"limit": 201}, {"limit": 0}, {"days": 0}, {"days": 91}, {"action": "bogus"}):
            with self.subTest(**kwargs):
                result = self._list(**kwargs)
                self.assertEqual(len(result), 1)
                self.assertIn("error", result[0])

    def test_limit_truncates_to_newest(self):
        self._log_row(created_at=timezone.now() - datetime.timedelta(hours=2))
        newer = self._log_row(created_at=timezone.now() - datetime.timedelta(hours=1))
        self.assertEqual([row["id"] for row in self._list(limit=1)], [newer.id])

    def test_filter_by_request(self):
        mine = self._log_row(target_id=11)
        self._log_row(target_id=12)
        self.assertEqual([row["id"] for row in self._list(request_id=11)], [mine.id])

    def test_accountant_is_refused(self):
        self._as(self.accountant)
        self.assertIn("error", self._list()[0])


class ResendRequestCardTests(_AssistantTestBase):
    def _resend(self, req, approval):
        return _server().resend_request_approval_card(
            tenant_id=self.tenant.id, request_id=req.id, approval_id=approval.id
        )

    @patch(GATEWAY_POST)
    def test_success_increments_resend_count_and_logs_ok(self, mocked_post):
        mocked_post.side_effect = [_gateway_response(5001), _gateway_response(6001)]
        req = self._request()
        approval = self._approval(req, card=self._card())

        result = self._resend(req, approval)

        self.assertEqual(result, {"ok": True, "approval_id": approval.id, "request_id": req.id, "resend_count": 1})
        approval.refresh_from_db()  # the approval moves to the TelegramMessage of the new card
        self.assertEqual(approval.telegram_message.message_id, 6001)
        log = self._logs().get()
        self.assertEqual(log.result, AssistantActionLog.RESULT_OK)
        self.assertEqual(log.action, AssistantActionLog.ACTION_RESEND_REQUEST_CARD)
        self.assertEqual(log.approval_id, approval.id)
        self.assertEqual(log.recipient_user_id, self.approver.id)
        self.assertEqual(log.telegram_message_id, 6001)
        self.assertTrue(log.delivery_attempted)

    @patch(GATEWAY_POST)
    def test_service_refusals_send_nothing_and_log_error(self, mocked_post):
        cases = [
            ("limit", {"card": {"resend_count": 3}}, "Resend refused"),
            ("cooldown", {"card": {"last_resend_at": timezone.now()}}, "Resend cooldown"),
            ("decided", {"card": {}, "decision": Approval.DECISION_APPROVED}, "Resend refused"),
            ("no card", {}, "Resend refused"),
        ]
        for name, spec, expected in cases:
            with self.subTest(case=name):
                req = self._request()
                card = self._card(**spec["card"]) if "card" in spec else None
                approval = self._approval(
                    req, card=card, decision=spec.get("decision", Approval.DECISION_PENDING)
                )

                result = self._resend(req, approval)

                self.assertIn(expected, result["error"])
                self.assertEqual(self._logs().last().result, AssistantActionLog.RESULT_ERROR)
                self.assertTrue(self._logs().last().error.startswith(expected))
        mocked_post.assert_not_called()
        self.assertEqual(self._logs().count(), len(cases))

    @patch(GATEWAY_POST)
    def test_gateway_failure_logs_warning_and_error(self, mocked_post):
        mocked_post.return_value = _gateway_response(None)
        req = self._request()
        approval = self._approval(req, card=self._card())

        with self.assertLogs("apps.mcp_server.tools.assistant", level="WARNING") as captured:
            result = self._resend(req, approval)

        self.assertEqual(result, {"error": "Messaging gateway failed"})
        joined = "\n".join(captured.output)
        self.assertIn(f"tenant_id={self.tenant.id}", joined)
        self.assertIn(f"approval_id={approval.id}", joined)
        log = self._logs().get()
        self.assertEqual(log.result, AssistantActionLog.RESULT_ERROR)
        self.assertTrue(log.delivery_attempted)

    @patch(GATEWAY_POST)
    def test_approval_of_other_request_or_tenant_is_refused(self, mocked_post):
        req = self._request()
        other_req = self._request()
        foreign_approval = self._approval(other_req, card=self._card())
        other = self._tenant("asst-resend-other")
        foreign_req = self._request(tenant=other)
        foreign_tenant_approval = self._approval(foreign_req, card=self._card(tenant=other))

        self.assertIn("Approval not found", self._resend(req, foreign_approval)["error"])
        self.assertIn("not found", self._resend(foreign_req, foreign_tenant_approval)["error"])

        mocked_post.assert_not_called()
        self.assertEqual(
            list(self._logs().values_list("result", "delivery_attempted")),
            [(AssistantActionLog.RESULT_ERROR, False)] * 2,
        )

    @override_settings(MCP_ASSISTANT_RESEND_PER_TENANT_DAY=0)
    @patch(GATEWAY_POST)
    def test_tenant_ceiling_is_limited(self, mocked_post):
        req = self._request()
        approval = self._approval(req, card=self._card())

        result = self._resend(req, approval)

        self.assertIn("Resend limit reached for tenant", result["error"])
        mocked_post.assert_not_called()
        self.assertEqual(self._logs().get().result, AssistantActionLog.RESULT_LIMITED)


class ResendInvestCardTests(_AssistantTestBase):
    def setUp(self):
        super().setUp()
        from apps.modules.investments.models import CbuExchangeRate

        CbuExchangeRate.objects.create(date=date(2026, 4, 15), usd_uzs_rate=Decimal("10000"))

    def _project_approval(self, *, tenant=None, card=True, step=1, step_type=None):
        from apps.modules.investments.models import (
            InvestmentProjectApprovalConfigStep,
            ProjectInvestment,
            ProjectInvestmentApproval,
        )

        tenant = tenant or self.tenant
        project = ProjectInvestment.objects.create(
            tenant=tenant,
            date=date(2026, 4, 15),
            amount=Decimal("1000.00"),
            currency="USD",
            funding_method=ProjectInvestment.FundingMethod.CASH,
            created_by=self.director,
        )
        return ProjectInvestmentApproval.objects.create(
            tenant=tenant,
            project_investment=project,
            step=step,
            step_type=step_type or InvestmentProjectApprovalConfigStep.STEP_TYPE_SERIAL,
            approver_user=self.approver,
            approver_recipient_id="455001",
            approver_external_user_id=477001,
            telegram_message=self._card(tenant=tenant, message_id=4321) if card else None,
        )

    def _invest_return(self):
        from apps.modules.investments.models import InvestReturn

        return InvestReturn.objects.create(
            tenant=self.tenant,
            date=date(2026, 4, 15),
            billing_date=date(2026, 4, 1),
            sum=Decimal("1200.00"),
            currency="USD",
            type=InvestReturn.ReturnType.choices[0][0],
            recipient=InvestReturn.Recipient.choices[0][0],
            created_by=self.director,
        )

    def _return_approval(self, invest_return, *, card=True, step=1, step_type=None, resend_count=0, last_resend_at=None):
        from apps.modules.investments.models import InvestmentApprovalConfigStep, InvestmentReturnApproval

        return InvestmentReturnApproval.objects.create(
            tenant=self.tenant,
            invest_return=invest_return,
            step=step,
            step_type=step_type or InvestmentApprovalConfigStep.STEP_TYPE_SERIAL,
            approver_user=self.approver,
            approver_recipient_id="455001",
            approver_external_user_id=477001,
            telegram_message=(
                self._card(message_id=5321, resend_count=resend_count, last_resend_at=last_resend_at)
                if card else None
            ),
        )

    def _resend_project(self, approval):
        return _server().resend_project_investment_approval_card(tenant_id=self.tenant.id, approval_id=approval.id)

    def _resend_return(self, approval):
        return _server().resend_invest_return_approval_card(tenant_id=self.tenant.id, approval_id=approval.id)

    @patch(GATEWAY_POST)
    def test_other_tenant_approval_is_refused(self, mocked_post):
        other = self._tenant("asst-inv-other")
        foreign = self._project_approval(tenant=other)

        result = self._resend_project(foreign)

        self.assertIn("Approval not found", result["error"])
        mocked_post.assert_not_called()
        self.assertEqual(self._logs().get().result, AssistantActionLog.RESULT_ERROR)

    @patch(GATEWAY_POST)
    def test_project_investment_card_is_resent(self, mocked_post):
        mocked_post.side_effect = [_gateway_response(4321), _gateway_response(9999)]
        approval = self._project_approval()

        result = self._resend_project(approval)

        self.assertEqual(
            result, {"ok": True, "approval_id": approval.id, "resend_count": 1, "first_send": False}
        )
        log = self._logs().get()
        self.assertEqual(log.result, AssistantActionLog.RESULT_OK)
        self.assertEqual(log.action, AssistantActionLog.ACTION_RESEND_PROJECT_INVESTMENT_CARD)
        self.assertEqual(log.target_type, AssistantActionLog.TARGET_PROJECT_INVESTMENT)
        self.assertEqual(log.target_id, approval.project_investment_id)
        self.assertEqual(log.telegram_message_id, 9999)

    @patch(GATEWAY_POST)
    def test_invest_return_card_is_resent(self, mocked_post):
        mocked_post.side_effect = [_gateway_response(5321), _gateway_response(8888)]
        approval = self._return_approval(self._invest_return())

        result = self._resend_return(approval)

        self.assertEqual(result["resend_count"], 1)
        self.assertFalse(result["first_send"])
        log = self._logs().get()
        self.assertEqual(log.result, AssistantActionLog.RESULT_OK)
        self.assertEqual(log.target_type, AssistantActionLog.TARGET_INVEST_RETURN)

    @patch(GATEWAY_POST)
    def test_queued_resend_answers_ok(self, mocked_post):
        mocked_post.side_effect = [_gateway_response(5321), queued_response()]
        approval = self._return_approval(self._invest_return())

        result = self._resend_return(approval)

        self.assertEqual((result["ok"], result["status"]), (True, "queued"))
        self.assertIn("Do not retry", result["note"])
        log = self._logs().get()
        self.assertEqual((log.result, log.telegram_message_id), (AssistantActionLog.RESULT_OK, None))

    @patch(GATEWAY_POST)
    def test_unsent_card_of_current_step_is_sent_first_time(self, mocked_post):
        mocked_post.return_value = _gateway_response(7777)
        approval = self._return_approval(self._invest_return(), card=False)

        result = self._resend_return(approval)

        self.assertEqual(result["resend_count"], 0)
        self.assertTrue(result["first_send"])
        self.assertEqual(mocked_post.call_count, 1)
        self.assertEqual(self._logs().get().result, AssistantActionLog.RESULT_OK)

    @patch(GATEWAY_POST)
    def test_project_unsent_card_is_sent_first_time(self, mocked_post):
        mocked_post.return_value = _gateway_response(6666)
        approval = self._project_approval(card=False)

        result = self._resend_project(approval)

        self.assertTrue(result["first_send"])
        self.assertEqual(result["resend_count"], 0)

    @patch(GATEWAY_POST)
    def test_unsent_card_of_future_step_is_refused(self, mocked_post):
        invest_return = self._invest_return()
        self._return_approval(invest_return, card=False, step=1)
        later = self._return_approval(invest_return, card=False, step=2)

        result = self._resend_return(later)

        self.assertIn("Resend refused", result["error"])
        mocked_post.assert_not_called()
        self.assertEqual(self._logs().get().result, AssistantActionLog.RESULT_ERROR)

    @patch(GATEWAY_POST)
    def test_notification_step_is_refused(self, mocked_post):
        from apps.modules.investments.models import InvestmentApprovalConfigStep

        approval = self._return_approval(
            self._invest_return(), step_type=InvestmentApprovalConfigStep.STEP_TYPE_NOTIFICATION
        )

        self.assertIn("Resend refused", self._resend_return(approval)["error"])
        mocked_post.assert_not_called()

    @patch(GATEWAY_POST)
    def test_fourth_resend_and_cooldown_are_refused(self, mocked_post):
        exhausted = self._return_approval(self._invest_return(), resend_count=3)
        cooling = self._return_approval(self._invest_return(), last_resend_at=timezone.now())

        self.assertIn("Resend refused", self._resend_return(exhausted)["error"])
        self.assertIn("Resend cooldown", self._resend_return(cooling)["error"])
        mocked_post.assert_not_called()


class SendMessageToApproverTests(_AssistantTestBase):
    def setUp(self):
        super().setUp()
        self.req = self._request()
        self.approval = self._approval(self.req, card=self._card(message_id=5001))

    def _send(self, text="Please check the request", user=None, req=None):
        return _server().send_message_to_approver(
            tenant_id=self.tenant.id,
            request_id=(req or self.req).id,
            user_id=(user or self.approver).id,
            text=text,
        )

    @patch(GATEWAY_POST)
    def test_reply_to_card_with_assistant_mark(self, mocked_post):
        mocked_post.return_value = _gateway_response(7001)

        result = self._send("Please <b>check</b>")

        self.assertEqual(result["message_id"], 7001)
        self.assertEqual(result["reply_to_message_id"], 5001)
        self.assertEqual(result["approval_id"], self.approval.id)
        payload = mocked_post.call_args.kwargs["json"]
        self.assertEqual(payload["reply_to_message_id"], 5001)
        self.assertEqual(payload["recipient_id"], "455001")
        self.assertTrue(payload["text"].startswith(PREFIX_START + "asst_admin:\n\n"))
        self.assertIn("&lt;b&gt;check&lt;/b&gt;", payload["text"])
        log = self._logs().get()
        self.assertEqual(log.result, AssistantActionLog.RESULT_OK)
        self.assertEqual(log.recipient_user_id, self.approver.id)
        self.assertEqual(log.approval_id, self.approval.id)
        self.assertEqual(log.telegram_message_id, 7001)
        self.assertTrue(log.delivery_attempted)
        self.assertTrue(log.text.startswith(PREFIX_START))

    @patch(GATEWAY_POST)
    def test_queued_reply_is_ok_and_keeps_the_reply_target(self, mocked_post):
        mocked_post.return_value = queued_response()

        result = self._send()

        self.assertEqual((result["ok"], result["status"], result["message_id"]), (True, "queued", None))
        self.assertEqual(result["reply_to_message_id"], 5001)
        payload = mocked_post.call_args.kwargs["json"]
        self.assertEqual(payload["reply_to_message_id"], 5001)
        log = self._logs().get()
        self.assertEqual(payload["idempotency_key"], f"t{self.tenant.id}:mcp-action:{log.pk}")
        self.assertEqual((log.result, log.telegram_message_id), (AssistantActionLog.RESULT_OK, None))

    @patch(GATEWAY_POST)
    def test_reply_goes_to_current_message_id_after_resend(self, mocked_post):
        mocked_post.return_value = _gateway_response(7002)
        TelegramMessage.objects.filter(pk=self.approval.telegram_message_id).update(message_id=5999, resend_count=1)

        self._send()

        self.assertEqual(mocked_post.call_args.kwargs["json"]["reply_to_message_id"], 5999)

    @patch(GATEWAY_POST)
    def test_invalid_recipients_are_refused_without_sending(self, mocked_post):
        other = self._tenant("asst-msg-other")
        outsider = self._member("asst_outsider", TenantUserRole.ROLE_APPROVER, tenant=other, telegram_chat_id=455099)
        no_chat = self._member("asst_nochat", TenantUserRole.ROLE_APPROVER)
        self._approval(self.req, user=no_chat)
        no_card = self._member("asst_nocard", TenantUserRole.ROLE_APPROVER, telegram_chat_id=455002)
        self._approval(self.req, user=no_card)

        self.assertIn("not an active member", self._send(user=outsider)["error"])
        self.assertIn("no Telegram chat", self._send(user=no_chat)["error"])
        self.assertIn("no pending approval card", self._send(user=no_card)["error"])

        mocked_post.assert_not_called()
        self.assertEqual(
            list(self._logs().values_list("result", "delivery_attempted")),
            [(AssistantActionLog.RESULT_ERROR, False)] * 3,
        )
        self.assertIsNone(self._logs().first().recipient_user_id)

    @patch(GATEWAY_POST)
    def test_group_chat_card_is_refused(self, mocked_post):
        TelegramMessage.objects.filter(pk=self.approval.telegram_message_id).update(recipient_id="-100777")

        result = self._send()

        self.assertEqual(result, {"error": "Approver card was not sent to the approver private chat"})
        mocked_post.assert_not_called()
        self.assertEqual(self._logs().get().result, AssistantActionLog.RESULT_ERROR)

    @override_settings(MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS=0)
    @patch(GATEWAY_POST)
    def test_fourth_message_is_limited_until_next_day(self, mocked_post):
        mocked_post.return_value = _gateway_response(7003)
        for _ in range(3):
            self.assertNotIn("error", self._send())

        result = self._send()

        self.assertIn("Message limit reached: per_request_recipient", result["error"])
        self.assertEqual(mocked_post.call_count, 3)
        last = self._logs().last()
        self.assertEqual(last.result, AssistantActionLog.RESULT_LIMITED)
        self.assertFalse(last.delivery_attempted)

        self._logs().update(created_at=_today_start() - datetime.timedelta(minutes=1))
        self.assertNotIn("error", self._send())
        self.assertEqual(mocked_post.call_count, 4)

    @patch(GATEWAY_POST)
    def test_cooldown_between_messages_to_same_person(self, mocked_post):
        mocked_post.return_value = _gateway_response(7004)
        self.assertNotIn("error", self._send())

        result = self._send()

        self.assertIn("cooldown", result["error"])
        self.assertEqual(mocked_post.call_count, 1)
        self.assertEqual(self._logs().last().result, AssistantActionLog.RESULT_LIMITED)

    @override_settings(MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS=0, MCP_ASSISTANT_MSG_PER_REQUEST_RECIPIENT_DAY=1)
    @patch(GATEWAY_POST)
    def test_gateway_failure_is_logged_and_counted(self, mocked_post):
        mocked_post.return_value = failed_permanent_response()

        with self.assertLogs("apps.mcp_server.tools.assistant", level="WARNING") as captured:
            result = self._send()

        self.assertEqual(result, {"error": "Messaging gateway failed"})
        joined = "\n".join(captured.output)
        self.assertIn(f"tenant_id={self.tenant.id}", joined)
        self.assertIn(f"request_id={self.req.id}", joined)
        self.assertIn(f"recipient_user_id={self.approver.id}", joined)
        log = self._logs().get()
        self.assertEqual(log.result, AssistantActionLog.RESULT_ERROR)
        self.assertTrue(log.delivery_attempted)

        self.assertIn("Message limit reached", self._send()["error"])
        self.assertEqual(mocked_post.call_count, 1)

    @override_settings(MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS=0, MCP_ASSISTANT_MSG_PER_REQUEST_RECIPIENT_DAY=1)
    @patch(GATEWAY_POST)
    def test_concurrent_call_sees_reserved_attempt_and_is_limited(self, mocked_post):
        nested = []

        def gateway(*args, **kwargs):
            # A second call arrives while the first one waits for the gateway.
            if not nested:
                nested.append(self._send())
            return _gateway_response(7010)

        mocked_post.side_effect = gateway

        result = self._send()

        self.assertEqual(result["message_id"], 7010)
        self.assertIn("Message limit reached: per_request_recipient", nested[0]["error"])
        self.assertEqual(mocked_post.call_count, 1)
        self.assertEqual(
            list(self._logs().values_list("result", "delivery_attempted", "telegram_message_id")),
            [(AssistantActionLog.RESULT_OK, True, 7010), (AssistantActionLog.RESULT_LIMITED, False, None)],
        )

    @patch(GATEWAY_POST)
    def test_nothing_is_sent_when_journal_row_cannot_be_written(self, mocked_post):
        mocked_post.return_value = _gateway_response(7011)

        with patch(
            "apps.mcp_server.assistant_actions.AssistantActionLog.objects.create",
            side_effect=RuntimeError("journal down"),
        ):
            with self.assertLogs("apps.mcp_server.assistant_actions", level="ERROR"):
                result = self._send()

        self.assertIn("error", result)
        mocked_post.assert_not_called()

    @override_settings(MCP_ASSISTANT_MESSAGE_MAX_CHARS=10)
    @patch(GATEWAY_POST)
    def test_empty_and_long_text_are_refused(self, mocked_post):
        self.assertIn("must not be empty", self._send("   ")["error"])
        self.assertIn("too long", self._send("x" * 11)["error"])
        mocked_post.assert_not_called()
        self.assertEqual(self._logs().count(), 2)

    @patch(GATEWAY_POST)
    def test_journal_has_no_bot_token_or_chat_id(self, mocked_post):
        mocked_post.return_value = _gateway_response(7005)
        self.tenant.set_telegram_bot_token("123456:SECRETTOKEN")
        self.tenant.save(update_fields=["telegram_bot_token_enc"])

        self.assertNotIn("error", self._send())

        self.assertEqual(mocked_post.call_args.kwargs["json"]["bot_token"], "123456:SECRETTOKEN")
        row = self._logs().get()
        for field in row._meta.concrete_fields:
            if field.name == "created_at":
                continue
            value = str(getattr(row, field.attname))
            with self.subTest(field=field.name):
                self.assertNotIn("SECRETTOKEN", value)
                self.assertNotIn("455001", value)


class AddRequestCommentTests(_AssistantTestBase):
    REFRESH = "apps.modules.telegram_approvals.services.refresh_request_messages"

    def _comment(self, body="Please speed up", req=None):
        return _server().add_request_comment(tenant_id=self.tenant.id, request_id=(req or self._request()).id, body=body)

    @patch(REFRESH)
    def test_comment_from_token_user_with_prefix(self, mocked_refresh):
        req = self._request()

        result = self._comment(req=req)

        comment = RequestComment.objects.get(request=req)
        self.assertEqual(comment.created_by_id, self.admin.id)
        self.assertEqual(comment.body, "Ассистент: Please speed up")
        self.assertEqual(result["id"], comment.id)
        self.assertEqual(result["author_id"], self.admin.id)
        mocked_refresh.assert_called_once()
        log = self._logs().get()
        self.assertEqual(log.result, AssistantActionLog.RESULT_OK)
        self.assertEqual(log.action, AssistantActionLog.ACTION_ADD_COMMENT)
        self.assertEqual(log.text, comment.body)

    @patch(REFRESH)
    def test_other_tenant_request_is_refused(self, mocked_refresh):
        other = self._tenant("asst-comment-other")
        foreign = self._request(tenant=other)

        result = self._comment(req=foreign)

        self.assertIn("not found", result["error"])
        self.assertFalse(RequestComment.objects.filter(request=foreign).exists())
        self.assertEqual(self._logs().get().result, AssistantActionLog.RESULT_ERROR)

    @patch(REFRESH)
    def test_empty_body_is_refused(self, mocked_refresh):
        self.assertIn("must not be empty", self._comment(body="  ")["error"])
        self.assertFalse(RequestComment.objects.exists())

    @override_settings(MCP_ASSISTANT_COMMENT_PER_TENANT_DAY=1)
    @patch(REFRESH)
    def test_daily_comment_ceiling_per_tenant(self, mocked_refresh):
        req = self._request()
        other = self._tenant("asst-comment-ceiling")
        self._log_row(tenant=other, action=AssistantActionLog.ACTION_ADD_COMMENT)

        self.assertNotIn("error", self._comment(req=req))
        result = self._comment(req=req)

        self.assertIn("Comment limit reached for tenant", result["error"])
        self.assertEqual(RequestComment.objects.filter(request=req).count(), 1)
        self.assertEqual(mocked_refresh.call_count, 1)
        self.assertEqual(
            list(self._logs().values_list("result", "delivery_attempted")),
            [(AssistantActionLog.RESULT_OK, True), (AssistantActionLog.RESULT_LIMITED, False)],
        )

        self._logs().update(created_at=_today_start() - datetime.timedelta(minutes=1))
        self.assertNotIn("error", self._comment(req=req))

    @patch(REFRESH, side_effect=RuntimeError("gateway down"))
    def test_refresh_failure_does_not_block_comment(self, mocked_refresh):
        req = self._request()

        with self.assertLogs("apps.mcp_server.tools.assistant", level="ERROR"):
            result = self._comment(req=req)

        self.assertNotIn("error", result)
        self.assertTrue(RequestComment.objects.filter(request=req).exists())
        self.assertEqual(self._logs().get().result, AssistantActionLog.RESULT_OK)


class NotifyMeTests(_AssistantTestBase):
    def setUp(self):
        super().setUp()
        User.objects.filter(pk=self.admin.pk).update(telegram_chat_id=455777)

    def _notify(self, text="Evening digest", tenant=None):
        return _server().notify_me(tenant_id=(tenant or self.tenant).id, text=text)

    @patch(GATEWAY_POST)
    def test_sends_to_caller_private_chat_only(self, mocked_post):
        mocked_post.return_value = _gateway_response(8001)

        result = self._notify("<b>3</b> requests wait")

        self.assertEqual(result, {"ok": True, "message_id": 8001})
        payload = mocked_post.call_args.kwargs["json"]
        self.assertEqual(payload["recipient_id"], "455777")
        self.assertEqual(payload["text"], "<b>3</b> requests wait")
        self.assertNotIn("reply_to_message_id", payload)
        log = self._logs().get()
        self.assertEqual(log.action, AssistantActionLog.ACTION_NOTIFY_ME)
        self.assertEqual(log.result, AssistantActionLog.RESULT_OK)
        self.assertEqual(log.target_type, AssistantActionLog.TARGET_USER)
        self.assertEqual(log.target_id, self.admin.id)
        self.assertEqual(log.recipient_user_id, self.admin.id)
        self.assertEqual(log.telegram_message_id, 8001)
        self.assertTrue(log.delivery_attempted)

    @patch(GATEWAY_POST)
    def test_caller_without_telegram_chat_is_refused(self, mocked_post):
        self._as(self._member("asst_admin_no_tg", TenantUserRole.ROLE_ADMIN))

        result = self._notify()

        self.assertEqual(result, {"error": "Your user has no Telegram chat linked"})
        mocked_post.assert_not_called()
        log = self._logs().get()
        self.assertEqual(log.result, AssistantActionLog.RESULT_ERROR)
        self.assertFalse(log.delivery_attempted)

    @patch(GATEWAY_POST)
    def test_every_call_has_its_own_key(self, mocked_post):
        mocked_post.side_effect = [_gateway_response(8004), _gateway_response(8005)]
        self._notify()
        self._notify()

        keys = [call.kwargs["json"]["idempotency_key"] for call in mocked_post.call_args_list]
        rows = self._logs().order_by("pk").values_list("pk", flat=True)
        self.assertEqual(keys, [f"t{self.tenant.id}:mcp-action:{pk}" for pk in rows])
        self.assertEqual(len(set(keys)), 2)

    @override_settings(MCP_ASSISTANT_NOTIFY_ME_PER_USER_DAY=1)
    @patch(GATEWAY_POST)
    def test_queued_message_is_ok_counts_and_gets_its_id_from_reconcile(self, mocked_post):
        mocked_post.return_value = queued_response()

        result = self._notify()

        self.assertEqual((result["ok"], result["status"], result["message_id"]), (True, "queued", None))
        self.assertIn("Do not retry", result["note"])
        log = self._logs().get()
        self.assertEqual((log.result, log.telegram_message_id), (AssistantActionLog.RESULT_OK, None))
        self.assertIn("Notify limit reached", self._notify()["error"])

        with patch(RECONCILE_POST, return_value=GatewayResult(outcome=OUTCOME_SENT, message_id=8006, data={})):
            run_reconcile()

        log.refresh_from_db()
        self.assertEqual(log.telegram_message_id, 8006)

    @override_settings(MCP_ASSISTANT_NOTIFY_ME_PER_USER_DAY=2)
    @patch(GATEWAY_POST)
    def test_daily_limit_per_user_across_tenants(self, mocked_post):
        mocked_post.return_value = _gateway_response(8002)
        second = self._tenant("asst-notify-second")
        TenantMembership.objects.create(tenant=second, user=self.admin, is_active=True)
        TenantUserRole.objects.create(tenant=second, user=self.admin, role=TenantUserRole.ROLE_ADMIN)
        self.assertNotIn("error", self._notify())
        self._as(self.admin, tenant=second)
        self.assertNotIn("error", self._notify(tenant=second))

        result = self._notify(tenant=second)

        self.assertIn("Notify limit reached: per_user", result["error"])
        self.assertEqual(mocked_post.call_count, 2)
        last = self._logs(tenant=second).last()
        self.assertEqual(last.result, AssistantActionLog.RESULT_LIMITED)
        self.assertFalse(last.delivery_attempted)

        AssistantActionLog.objects.update(created_at=_today_start() - datetime.timedelta(minutes=1))
        self.assertNotIn("error", self._notify(tenant=second))

    @override_settings(MCP_ASSISTANT_NOTIFY_ME_PER_USER_DAY=1)
    @patch(GATEWAY_POST)
    def test_concurrent_call_is_limited(self, mocked_post):
        nested = []

        def gateway(*args, **kwargs):
            if not nested:
                nested.append(self._notify())
            return _gateway_response(8003)

        mocked_post.side_effect = gateway

        self.assertNotIn("error", self._notify())

        self.assertIn("Notify limit reached", nested[0]["error"])
        self.assertEqual(mocked_post.call_count, 1)

    @patch(GATEWAY_POST)
    def test_gateway_failure_logs_warning_and_error(self, mocked_post):
        mocked_post.return_value = failed_permanent_response()

        with self.assertLogs("apps.mcp_server.tools.assistant", level="WARNING") as captured:
            result = self._notify()

        self.assertEqual(result, {"error": "Messaging gateway failed"})
        self.assertIn(f"tenant_id={self.tenant.id}", "\n".join(captured.output))
        log = self._logs().get()
        self.assertEqual(log.result, AssistantActionLog.RESULT_ERROR)
        self.assertTrue(log.delivery_attempted)

    @override_settings(MCP_ASSISTANT_NOTIFY_ME_MAX_CHARS=10)
    @patch(GATEWAY_POST)
    def test_empty_and_long_text_are_refused(self, mocked_post):
        self.assertIn("must not be empty", self._notify("  ")["error"])
        self.assertIn("too long", self._notify("x" * 11)["error"])
        mocked_post.assert_not_called()


class AssistantToolVisibilityTests(_AssistantTestBase):
    def _visible(self, user):
        from apps.mcp_server.access import visible_tools
        from apps.mcp_server.django_tools import TOOL_ACCESS

        _server()
        return visible_tools(TOOL_ACCESS, user_id=user.id, tenant_id=self.tenant.id)

    def test_accountant_does_not_see_assistant_tools(self):
        visible = self._visible(self.accountant)
        for name in ASSISTANT_TOOLS:
            with self.subTest(tool=name):
                self.assertNotIn(name, visible)

    def test_admin_sees_assistant_tools(self):
        visible = self._visible(self.admin)
        for name in ASSISTANT_TOOLS:
            with self.subTest(tool=name):
                self.assertIn(name, visible)

    def test_director_does_not_see_assistant_tools(self):
        visible = self._visible(self.director)
        for name in ASSISTANT_TOOLS:
            with self.subTest(tool=name):
                self.assertNotIn(name, visible)

    @patch(GATEWAY_POST)
    def test_direct_write_call_by_accountant_is_refused_and_logged_once(self, mocked_post):
        self._assert_direct_writes_refused(self.accountant, mocked_post)

    @patch(GATEWAY_POST)
    def test_direct_write_call_by_director_is_refused_and_logged_once(self, mocked_post):
        self._assert_direct_writes_refused(self.director, mocked_post)

    def _assert_direct_writes_refused(self, user, mocked_post):
        self._as(user)
        req = self._request()
        approval = self._approval(req, card=self._card())
        server = _server()
        calls = [
            lambda: server.resend_request_approval_card(tenant_id=self.tenant.id, request_id=req.id, approval_id=approval.id),
            lambda: server.send_message_to_approver(
                tenant_id=self.tenant.id, request_id=req.id, user_id=self.approver.id, text="hi"
            ),
            lambda: server.add_request_comment(tenant_id=self.tenant.id, request_id=req.id, body="hi"),
            lambda: server.resend_invest_return_approval_card(tenant_id=self.tenant.id, approval_id=1),
            lambda: server.resend_project_investment_approval_card(tenant_id=self.tenant.id, approval_id=1),
            lambda: server.notify_me(tenant_id=self.tenant.id, text="hi"),
        ]
        for index, call in enumerate(calls, start=1):
            with self.subTest(call=index):
                result = call()
                self.assertIn("error", result)
                self.assertEqual(self._logs().count(), index)
                last = self._logs().last()
                self.assertEqual(last.result, AssistantActionLog.RESULT_ERROR)
                self.assertEqual(last.actor_user_id, user.id)
        mocked_post.assert_not_called()
        self.assertFalse(RequestComment.objects.exists())

    def test_tool_source_has_no_cyrillic(self):
        source = (Path(__file__).resolve().parent / "tools" / "assistant.py").read_text(encoding="utf-8")
        self.assertIsNone(re.search("[А-Яа-яЁё]", source))
