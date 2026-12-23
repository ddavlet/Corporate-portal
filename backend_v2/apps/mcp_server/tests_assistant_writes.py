"""Assistant write tools, package 2: find_company_user, send_message_to_user, reject_request,
link_expense_to_request (dry_run preview / execute, live tenant admins only)."""

import datetime
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.mcp_server.models import AssistantActionLog
from apps.mcp_server.tests_assistant import DEFAULT_DAILY_LIMITS
from apps.modules.bank_expenses.models import BankExpense
from apps.modules.cashier.models import CashExpense
from apps.modules.corporate_card.models import CardExpense
from apps.modules.requests.models import Approval, Request, RequestComment
from apps.modules.telegram_approvals.tests_dispatch_on_commit import failed_permanent_response
from apps.modules.vendors.models import Vendor
from apps.modules.wallets.models import BankAccount, Wallet
from apps.modules.wallets.resolution import get_or_create_cash_wallet, get_or_create_corporate_wallet
from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()

GATEWAY_POST = "apps.modules.telegram_approvals.services.requests.post"
REFRESH = "apps.modules.telegram_approvals.services.refresh_request_messages"
PREFIX = "Ассистент Kolberg по поручению Owner Admin:\n\n"
ADMIN_CHAT_ID = 466001
RECIPIENT_CHAT_ID = 466004
WRITE_TOOLS = (
    "send_message_to_user", "reject_request", "link_expense_to_request",
    "update_request", "unlink_expense", "undo_assistant_action",
    "set_request_status", "set_approval_decision", "delete_request", "merge_requests",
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


def _payed_at(d: date) -> int:
    return d.year * 10000 + d.month * 100 + d.day


def _at_noon(d: date):
    return timezone.make_aware(datetime.datetime(d.year, d.month, d.day, 12, 0))


@override_settings(
    BASE_DOMAIN="example.com",
    MESSAGING_GATEWAY_SEND_URL="https://assistant.example.com/v1/messaging/send",
    ALLOWED_HOSTS=["*"],
    **DEFAULT_DAILY_LIMITS,
)
class _WritesTestBase(TestCase):
    MODULES = ("requests", "bank", "cash", "corporate_card")

    def setUp(self):
        self.system = self._system_user()
        self.tenant = self._tenant("aw")
        self.admin = self._member(
            "aw_admin", TenantUserRole.ROLE_ADMIN, telegram_chat_id=ADMIN_CHAT_ID, full_name="Owner Admin"
        )
        self.director = self._member("aw_dir", TenantUserRole.ROLE_DIRECTOR, telegram_chat_id=466002)
        self.accountant = self._member("aw_acc", TenantUserRole.ROLE_ACCOUNTANT, telegram_chat_id=466003)
        self.approver = self._member(
            "aw_appr", TenantUserRole.ROLE_APPROVER, telegram_chat_id=RECIPIENT_CHAT_ID, full_name="Ivan Approver"
        )
        self._as(self.admin)

    def tearDown(self):
        from apps.mcp_server.auth import set_request_token
        from apps.mcp_server.tenant_context import set_current_tenant

        set_current_tenant(None)
        set_request_token("")

    @staticmethod
    def _system_user():
        # The probe takes the next pk, so an explicit pk=1 below never collides with the sequence.
        User.objects.create_user(username="aw_seq_probe", password="x")
        if not User.objects.filter(pk=1).exists():
            User.objects.create(pk=1, username="aw_system", full_name="Система")
        return User.objects.get(pk=1)

    def _tenant(self, subdomain):
        tenant = Tenant.objects.create(name=subdomain, subdomain=subdomain, is_active=True, mcp_enabled=True)
        for key in self.MODULES:
            TenantModuleConfig.objects.create(tenant=tenant, module_key=key, is_enabled=True)
        return tenant

    def _member(self, username, role, tenant=None, **extra):
        tenant = tenant or self.tenant
        user = User.objects.create_user(username=username, password="x", **extra)
        self._join(user, role, tenant)
        return user

    def _app_user(self, **extra):
        """The technical user «app» already exists (created by data migrations): reuse it."""
        user, _ = User.objects.get_or_create(username="app")
        if extra:
            User.objects.filter(pk=user.pk).update(**extra)
            user.refresh_from_db()
        self._join(user, TenantUserRole.ROLE_ADMIN, self.tenant)
        return user

    @staticmethod
    def _join(user, role, tenant):
        TenantMembership.objects.get_or_create(tenant=tenant, user=user, defaults={"is_active": True})
        if role:
            TenantUserRole.objects.get_or_create(tenant=tenant, user=user, role=role)

    def _as(self, user, tenant=None):
        from apps.mcp_server.auth import set_request_token

        tenant = tenant or self.tenant
        _bind_tenant(tenant)
        set_request_token(_mcp_access_token(user, tenant.id))

    def _request(self, status=Request.STATUS_PROGRESS_1, tenant=None, **extra):
        fields = {
            "tenant": tenant or self.tenant,
            "created_by": self.director,
            "requester": self.director,
            "category": "Office",
            "amount": Decimal("100"),
            "currency": "UZS",
            "status": status,
            "billing_date": date(2026, 1, 15),
        }
        fields.update(extra)
        return Request.objects.create(**fields)

    def _logs(self, tenant=None):
        return AssistantActionLog.objects.filter(tenant=tenant or self.tenant).order_by("id")


class LiveAdminGuardTests(_WritesTestBase):
    def _guard(self, user, module_key=None):
        from apps.mcp_server.assistant_actions import ensure_live_admin

        return ensure_live_admin(user, self.tenant, module_key)

    def test_live_admin_with_telegram_passes(self):
        self._guard(self.admin, "requests")
        self._guard(self.admin)

    def test_director_and_accountant_are_refused(self):
        for user in (self.director, self.accountant):
            with self.subTest(user=user.username):
                with self.assertRaises(PermissionError):
                    self._guard(user)

    def test_system_and_app_users_are_refused_even_as_admins(self):
        app = self._app_user(telegram_chat_id=466010)
        self._join(self.system, TenantUserRole.ROLE_ADMIN, self.tenant)
        User.objects.filter(pk=self.system.pk).update(telegram_chat_id=466011)
        self.system.refresh_from_db()
        for user in (app, self.system):
            with self.subTest(user=user.username):
                with self.assertRaisesMessage(PermissionError, "Technical accounts"):
                    self._guard(user)

    def test_admin_without_telegram_is_refused(self):
        admin = self._member("aw_admin_notg", TenantUserRole.ROLE_ADMIN)
        with self.assertRaisesMessage(PermissionError, "no Telegram chat"):
            self._guard(admin)

    def test_inactive_membership_is_refused(self):
        TenantMembership.objects.filter(user=self.admin, tenant=self.tenant).update(is_active=False)
        with self.assertRaises(PermissionError):
            self._guard(self.admin)

    def test_disabled_module_is_refused(self):
        TenantModuleConfig.objects.filter(tenant=self.tenant, module_key="requests").update(is_enabled=False)
        with self.assertRaises(PermissionError):
            self._guard(self.admin, "requests")


class DeniedCallersTests(_WritesTestBase):
    """Criteria 1 and 3: refusal, one error row per call, no side effects."""

    def setUp(self):
        super().setUp()
        self.req = self._request()
        Approval.objects.create(request=self.req, approver_user=self.approver, step=1)

    def _calls(self):
        server = _server()
        return [
            lambda: server.find_company_user(tenant_id=self.tenant.id, query="ivan"),
            lambda: server.send_message_to_user(
                tenant_id=self.tenant.id, user_id=self.approver.id, text="hi", dry_run=False
            ),
            lambda: server.reject_request(
                tenant_id=self.tenant.id, request_id=self.req.id, reason="dup", dry_run=False
            ),
            lambda: server.link_expense_to_request(
                tenant_id=self.tenant.id, request_id=self.req.id, expense_type="bank", expense_id=1, dry_run=False
            ),
        ]

    def _assert_refused(self, user, mocked_post):
        self._as(user)
        for index, call in enumerate(self._calls(), start=1):
            with self.subTest(call=index):
                result = call()
                error = result[0]["error"] if isinstance(result, list) else result["error"]
                self.assertTrue(error)
                self.assertEqual(self._logs().count(), index)
                last = self._logs().last()
                self.assertEqual(last.result, AssistantActionLog.RESULT_ERROR)
                self.assertEqual(last.actor_user_id, user.id)
                self.assertFalse(last.delivery_attempted)
        mocked_post.assert_not_called()
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, Request.STATUS_PROGRESS_1)
        self.assertFalse(Approval.objects.filter(request=self.req, approver_user=user).exists())
        self.assertFalse(RequestComment.objects.exists())

    @patch(GATEWAY_POST)
    def test_director_is_refused(self, mocked_post):
        self._assert_refused(self.director, mocked_post)

    @patch(GATEWAY_POST)
    def test_accountant_is_refused(self, mocked_post):
        self._assert_refused(self.accountant, mocked_post)

    @patch(GATEWAY_POST)
    def test_app_user_with_regular_token_is_refused(self, mocked_post):
        app = self._app_user(telegram_chat_id=466010)
        self._assert_refused(app, mocked_post)

    @patch(GATEWAY_POST)
    def test_system_user_with_regular_token_is_refused(self, mocked_post):
        self._join(self.system, TenantUserRole.ROLE_ADMIN, self.tenant)
        User.objects.filter(pk=self.system.pk).update(telegram_chat_id=466011)
        self._assert_refused(User.objects.get(pk=self.system.pk), mocked_post)


class FindCompanyUserTests(_WritesTestBase):
    def _find(self, query, **kwargs):
        return _server().find_company_user(tenant_id=self.tenant.id, query=query, **kwargs)

    def test_finds_by_name_and_username_case_insensitive(self):
        by_name = self._find("IVAN")
        by_username = self._find("aw_APP")

        self.assertEqual([row["user_id"] for row in by_name], [self.approver.id])
        self.assertEqual([row["user_id"] for row in by_username], [self.approver.id])
        self.assertEqual(
            by_name[0],
            {
                "user_id": self.approver.id,
                "name": "Ivan Approver",
                "username": "aw_appr",
                "roles": [TenantUserRole.ROLE_APPROVER],
                "has_telegram": True,
            },
        )
        self.assertNotIn(str(RECIPIENT_CHAT_ID), str(by_name))
        log = self._logs().last()
        self.assertEqual((log.action, log.result), (AssistantActionLog.ACTION_FIND_USER, AssistantActionLog.RESULT_OK))

    def test_only_active_members_of_this_company_without_technical_users(self):
        other = self._tenant("aw-find-other")
        self._member("aw_ivan_outside", TenantUserRole.ROLE_APPROVER, tenant=other)
        left = self._member("aw_ivan_left", TenantUserRole.ROLE_APPROVER)
        TenantMembership.objects.filter(user=left, tenant=self.tenant).update(is_active=False)
        self._member("aw_ivan_off", TenantUserRole.ROLE_APPROVER, is_active=False)
        self._app_user(full_name="Ivan App")
        self._join(self.system, TenantUserRole.ROLE_ADMIN, self.tenant)
        User.objects.filter(pk=self.system.pk).update(full_name="Ivan System")

        result = self._find("ivan")

        self.assertEqual([row["user_id"] for row in result], [self.approver.id])

    def test_empty_query_and_bad_limit_are_refused(self):
        self.assertIn("must not be empty", self._find("  ")[0]["error"])
        self.assertIn("'limit'", self._find("ivan", limit=0)[0]["error"])
        self.assertEqual(
            list(self._logs().values_list("result", flat=True)), [AssistantActionLog.RESULT_ERROR] * 2
        )


class SendMessageToUserTests(_WritesTestBase):
    def _send(self, text="Please check the payments", user=None, dry_run=False):
        return _server().send_message_to_user(
            tenant_id=self.tenant.id, user_id=(user or self.approver).id, text=text, dry_run=dry_run
        )

    @patch(GATEWAY_POST)
    def test_preview_does_not_send(self, mocked_post):
        result = _server().send_message_to_user(tenant_id=self.tenant.id, user_id=self.approver.id, text="Hi <b>")

        mocked_post.assert_not_called()
        self.assertEqual(result["mode"], "preview")
        self.assertEqual(result["text"], PREFIX + "Hi &lt;b&gt;")
        self.assertEqual(result["recipient"]["user_id"], self.approver.id)
        self.assertEqual(result["recipient"]["name"], "Ivan Approver")
        self.assertTrue(result["bot"])
        self.assertNotIn(str(RECIPIENT_CHAT_ID), str(result))
        log = self._logs().get()
        self.assertEqual(log.phase, AssistantActionLog.PHASE_PREVIEW)
        self.assertEqual(log.result, AssistantActionLog.RESULT_OK)
        self.assertFalse(log.delivery_attempted)
        self.assertEqual(log.recipient_user_id, self.approver.id)

    @patch(GATEWAY_POST)
    def test_execute_sends_once_with_mark(self, mocked_post):
        mocked_post.return_value = _gateway_response(8101)

        result = self._send("Please check")

        self.assertEqual(result, {"ok": True, "mode": "execute", "recipient_user_id": self.approver.id, "message_id": 8101})
        self.assertEqual(mocked_post.call_count, 1)
        payload = mocked_post.call_args.kwargs["json"]
        self.assertEqual(payload["recipient_id"], str(RECIPIENT_CHAT_ID))
        self.assertEqual(payload["text"], PREFIX + "Please check")
        log = self._logs().get()
        self.assertEqual((log.phase, log.result), (AssistantActionLog.PHASE_EXECUTE, AssistantActionLog.RESULT_OK))
        self.assertTrue(log.delivery_attempted)
        self.assertEqual(log.telegram_message_id, 8101)
        self.assertNotIn(str(RECIPIENT_CHAT_ID), log.text + log.error)

    @patch(GATEWAY_POST)
    def test_invalid_recipients_are_refused(self, mocked_post):
        other = self._tenant("aw-msg-other")
        outsider = self._member("aw_outsider", TenantUserRole.ROLE_APPROVER, tenant=other, telegram_chat_id=466020)
        left = self._member("aw_left", TenantUserRole.ROLE_APPROVER, telegram_chat_id=466021)
        TenantMembership.objects.filter(user=left, tenant=self.tenant).update(is_active=False)
        off = self._member("aw_off", TenantUserRole.ROLE_APPROVER, telegram_chat_id=466022, is_active=False)
        no_chat = self._member("aw_nochat", TenantUserRole.ROLE_APPROVER)

        for user in (outsider, left, off):
            with self.subTest(user=user.username):
                self.assertIn("not an active member", self._send(user=user)["error"])
        self.assertIn("no Telegram chat", self._send(user=no_chat)["error"])
        self.assertIn("no Telegram chat", self._send(user=no_chat, dry_run=True)["error"])

        mocked_post.assert_not_called()
        self.assertEqual(
            set(self._logs().values_list("result", "delivery_attempted")), {(AssistantActionLog.RESULT_ERROR, False)}
        )

    @override_settings(MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS=0, MCP_ASSISTANT_MSG_PER_RECIPIENT_DAY=1)
    @patch(GATEWAY_POST)
    def test_previews_do_not_count_and_limit_blocks_without_gateway(self, mocked_post):
        mocked_post.return_value = _gateway_response(8102)
        for _ in range(3):
            self.assertEqual(self._send(dry_run=True)["mode"], "preview")

        self.assertTrue(self._send()["ok"])
        result = self._send()

        self.assertIn("Message limit reached: per_recipient", result["error"])
        self.assertEqual(mocked_post.call_count, 1)
        last = self._logs().last()
        self.assertEqual(last.result, AssistantActionLog.RESULT_LIMITED)
        self.assertFalse(last.delivery_attempted)

    @patch(GATEWAY_POST)
    def test_cooldown_between_messages(self, mocked_post):
        mocked_post.return_value = _gateway_response(8103)
        self.assertTrue(self._send()["ok"])

        self.assertIn("cooldown", self._send()["error"])
        self.assertEqual(mocked_post.call_count, 1)

    @override_settings(MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS=0)
    @patch(GATEWAY_POST)
    def test_gateway_failure_is_logged(self, mocked_post):
        mocked_post.return_value = failed_permanent_response()

        with self.assertLogs("apps.mcp_server.tools.assistant_writes", level="WARNING"):
            result = self._send()

        self.assertEqual(result, {"error": "Messaging gateway failed"})
        self.assertEqual(mocked_post.call_count, 1)
        log = self._logs().get()
        self.assertEqual(log.result, AssistantActionLog.RESULT_ERROR)
        self.assertTrue(log.delivery_attempted)

    @patch(GATEWAY_POST)
    def test_empty_and_long_text_are_refused(self, mocked_post):
        self.assertIn("must not be empty", self._send(text="  ")["error"])
        self.assertIn("too long", self._send(text="x" * 1001)["error"])
        mocked_post.assert_not_called()


class RejectRequestToolTests(_WritesTestBase):
    def setUp(self):
        super().setUp()
        self.req = self._request()
        self.approval = Approval.objects.create(request=self.req, approver_user=self.approver, step=1)
        refresh = patch(REFRESH)
        refresh.start()
        self.addCleanup(refresh.stop)

    def _reject(self, reason="Duplicate of #10", dry_run=False, request_id=None):
        return _server().reject_request(
            tenant_id=self.tenant.id, request_id=request_id or self.req.id, reason=reason, dry_run=dry_run
        )

    def test_preview_changes_nothing(self):
        result = _server().reject_request(tenant_id=self.tenant.id, request_id=self.req.id, reason="Duplicate")

        self.assertEqual(result["mode"], "preview")
        self.assertEqual(result["request"]["id"], self.req.id)
        self.assertEqual((result["step"], result["step_type"]), (1, Approval.STEP_TYPE_SERIAL))
        self.assertTrue(result["will_create_admin_approval"])
        self.assertEqual(result["comment"], "Ассистент: Duplicate")
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, Request.STATUS_PROGRESS_1)
        self.assertEqual(Approval.objects.filter(request=self.req).count(), 1)
        log = self._logs().get()
        self.assertEqual((log.phase, log.result), (AssistantActionLog.PHASE_PREVIEW, AssistantActionLog.RESULT_OK))
        self.assertFalse(log.delivery_attempted)

    def test_execute_rejects_with_admin_approval(self):
        result = self._reject("Duplicate of #10")

        self.req.refresh_from_db()
        self.assertEqual(self.req.status, Request.STATUS_REJECTED)
        admin_row = Approval.objects.get(request=self.req, approver_user=self.admin)
        self.assertEqual(admin_row.decision, Approval.DECISION_REJECTED)
        self.assertEqual(admin_row.comment, "Ассистент: Duplicate of #10")
        self.approval.refresh_from_db()
        self.assertEqual(self.approval.decision, Approval.DECISION_CANCELED)
        self.assertEqual(
            result,
            {"ok": True, "mode": "execute", "request_id": self.req.id, "status": Request.STATUS_REJECTED,
             "approval_id": admin_row.id},
        )
        log = self._logs().get()
        self.assertEqual((log.phase, log.result), (AssistantActionLog.PHASE_EXECUTE, AssistantActionLog.RESULT_OK))
        self.assertEqual(log.approval_id, admin_row.id)
        self.assertTrue(log.delivery_attempted)

    def test_repeat_execute_is_refused(self):
        self.assertTrue(self._reject()["ok"])

        result = self._reject()

        self.assertIn("error", result)
        self.assertEqual(Approval.objects.filter(request=self.req, approver_user=self.admin).count(), 1)
        self.assertEqual(self._logs().last().result, AssistantActionLog.RESULT_ERROR)

    def test_empty_or_long_reason_is_refused(self):
        self.assertIn("must not be empty", self._reject(reason="   ")["error"])
        self.assertIn("too long", self._reject(reason="x" * 1001)["error"])
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, Request.STATUS_PROGRESS_1)

    def test_closed_statuses_are_refused_in_preview(self):
        for status in (Request.STATUS_PAYED, Request.STATUS_REJECTED, Request.STATUS_DELETED):
            with self.subTest(status=status):
                Request.all_objects.filter(pk=self.req.pk).update(status=status)
                result = self._reject(dry_run=True)
                self.assertIn("error", result)
                self.assertEqual(Request.all_objects.get(pk=self.req.pk).status, status)

    def test_request_of_other_company_is_not_found(self):
        other = self._tenant("aw-rej-other")
        self._join(self.admin, TenantUserRole.ROLE_ADMIN, other)
        foreign = self._request(tenant=other)
        Approval.objects.create(request=foreign, approver_user=self.admin, step=1)

        result = self._reject(request_id=foreign.id)

        self.assertIn("not found", result["error"])
        foreign.refresh_from_db()
        self.assertEqual(foreign.status, Request.STATUS_PROGRESS_1)

    def test_refusal_inside_workflow_leaves_no_trace_but_error_row(self):
        with patch(
            "apps.modules.requests.approval_workflow.check_request_mutation",
            side_effect=ValidationError({"detail": "Заявка входит во вложение №5"}),
        ):
            result = self._reject()

        self.assertIn("вложение", result["error"])
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, Request.STATUS_PROGRESS_1)
        self.assertFalse(Approval.objects.filter(request=self.req, approver_user=self.admin).exists())
        log = self._logs().get()
        self.assertEqual((log.phase, log.result), (AssistantActionLog.PHASE_EXECUTE, AssistantActionLog.RESULT_ERROR))
        self.assertFalse(log.delivery_attempted)

    def test_changed_status_between_preview_and_execute_is_refused(self):
        self.assertEqual(self._reject(dry_run=True)["mode"], "preview")
        Request.objects.filter(pk=self.req.pk).update(status=Request.STATUS_PAYED)

        self.assertIn("error", self._reject())
        self.assertFalse(Approval.objects.filter(request=self.req, approver_user=self.admin).exists())

    def _assert_limited_without_effect(self, result, req):
        self.assertIn("Reject limit reached for tenant", result["error"])
        req.refresh_from_db()
        self.assertEqual(req.status, Request.STATUS_PROGRESS_1)
        self.assertFalse(Approval.objects.filter(request=req, approver_user=self.admin).exists())
        last = self._logs().last()
        self.assertEqual((last.phase, last.result), (AssistantActionLog.PHASE_EXECUTE, AssistantActionLog.RESULT_LIMITED))
        self.assertFalse(last.delivery_attempted)

    @override_settings(MCP_ASSISTANT_REJECT_PER_TENANT_DAY=1)
    def test_daily_limit_counts_executed_rejects_only(self):
        second = self._request()
        Approval.objects.create(request=second, approver_user=self.approver, step=1)
        with patch(
            "apps.modules.requests.approval_workflow.check_request_mutation",
            side_effect=ValidationError({"detail": "refused"}),
        ):
            self.assertIn("error", self._reject())
        for _ in range(2):
            self.assertEqual(self._reject(dry_run=True)["mode"], "preview")

        self.assertTrue(self._reject()["ok"])
        self.assertEqual(self._reject(request_id=second.id, dry_run=True)["mode"], "preview")
        result = self._reject(request_id=second.id)

        self._assert_limited_without_effect(result, second)

    @override_settings(MCP_ASSISTANT_REJECT_PER_TENANT_DAY=0)
    def test_zero_limit_switches_reject_off(self):
        self.assertEqual(self._reject(dry_run=True)["mode"], "preview")

        self._assert_limited_without_effect(self._reject(), self.req)


class SharedMessageLimitsTests(_WritesTestBase):
    """send_message_to_approver and send_message_to_user share per-person, per-tenant limits and the cooldown."""

    def setUp(self):
        super().setUp()
        from apps.modules.telegram_approvals.models import TelegramMessage

        self.req = self._request()
        card = TelegramMessage.objects.create(
            tenant=self.tenant, recipient_id=str(RECIPIENT_CHAT_ID), message_id=5101, sent_at=timezone.now()
        )
        Approval.objects.create(
            request=self.req, approver_user=self.approver, approver_recipient_id=str(RECIPIENT_CHAT_ID), step=1,
            telegram_message=card,
        )

    def _to_approver(self):
        return _server().send_message_to_approver(
            tenant_id=self.tenant.id, request_id=self.req.id, user_id=self.approver.id, text="Check the card"
        )

    def _to_user(self, user=None):
        return _server().send_message_to_user(
            tenant_id=self.tenant.id, user_id=(user or self.approver).id, text="Check the payments", dry_run=False
        )

    def _assert_limited(self, result, reason, mocked_post):
        self.assertIn(f"Message limit reached: {reason}", result["error"])
        self.assertEqual(mocked_post.call_count, 1)
        last = self._logs().last()
        self.assertEqual(last.result, AssistantActionLog.RESULT_LIMITED)
        self.assertFalse(last.delivery_attempted)

    @patch(GATEWAY_POST)
    def test_cooldown_after_approver_message_blocks_user_message(self, mocked_post):
        mocked_post.return_value = _gateway_response(8201)
        self.assertEqual(self._to_approver()["message_id"], 8201)

        self._assert_limited(self._to_user(), "cooldown", mocked_post)

    @patch(GATEWAY_POST)
    def test_cooldown_after_user_message_blocks_approver_message(self, mocked_post):
        mocked_post.return_value = _gateway_response(8202)
        self.assertTrue(self._to_user()["ok"])

        self._assert_limited(self._to_approver(), "cooldown", mocked_post)

    @override_settings(MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS=0, MCP_ASSISTANT_MSG_PER_RECIPIENT_DAY=1)
    @patch(GATEWAY_POST)
    def test_per_recipient_limit_is_shared(self, mocked_post):
        mocked_post.return_value = _gateway_response(8203)
        self.assertTrue(self._to_user()["ok"])

        self._assert_limited(self._to_approver(), "per_recipient", mocked_post)

    @override_settings(MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS=0, MCP_ASSISTANT_MSG_PER_TENANT_DAY=1)
    @patch(GATEWAY_POST)
    def test_per_tenant_limit_is_shared(self, mocked_post):
        mocked_post.return_value = _gateway_response(8204)
        self.assertEqual(self._to_approver()["message_id"], 8204)

        self._assert_limited(self._to_user(user=self.director), "per_tenant", mocked_post)


class LinkExpenseToRequestTests(_WritesTestBase):
    DAY = date(2026, 3, 10)

    def setUp(self):
        super().setUp()
        bank_account = BankAccount.objects.create(tenant=self.tenant, label="Main")
        self.bank_wallet = Wallet.objects.create(
            tenant=self.tenant, wallet_type=Wallet.Type.BANK, currency="UZS", bank_account=bank_account
        )
        self.cash_wallet = get_or_create_cash_wallet(tenant=self.tenant, currency="UZS")
        self.card_wallet = get_or_create_corporate_wallet(tenant=self.tenant, currency="UZS")
        self.vendor = Vendor.objects.create(
            tenant=self.tenant, kind=Vendor.KIND_TRANSFER, name="Acme LLC", created_by=self.admin
        )
        self.other_vendor = Vendor.objects.create(
            tenant=self.tenant, kind=Vendor.KIND_TRANSFER, name="Other LLC", created_by=self.admin
        )
        self.cash_vendor = Vendor.objects.create(
            tenant=self.tenant, kind=Vendor.KIND_CASH, name="Shop", created_by=self.admin
        )
        self._seq = 0

    # -- fixtures -------------------------------------------------------------

    def _next(self):
        self._seq += 1
        return self._seq

    def _bank(self, amount="500.00", day=DAY, vendor=None, tenant=None):
        n = self._next()
        return BankExpense.objects.create(
            tenant=tenant or self.tenant, created_by=self.admin, row_no=n, doc_date=day, process_date=day,
            expense_year=day.year, expense_month=day.month, expense_day=day.day, doc_no=f"D-{n}",
            debit_turnover=Decimal(amount), payment_purpose="services", vendor=vendor or self.vendor,
            wallet=self.bank_wallet,
        )

    def _cash(self, amount="500.00", day=DAY, vendor=None):
        return CashExpense.objects.create(
            tenant=self.tenant, external_id=f"C-{self._next()}", amount=Decimal(amount), currency="UZS",
            expense_at=_at_noon(day), expense_year=day.year, expense_month=day.month, expense_day=day.day,
            vendor=vendor or self.cash_vendor, created_by=self.admin, wallet=self.cash_wallet,
        )

    def _card(self, amount="500.00", day=DAY):
        return CardExpense.objects.create(
            tenant=self.tenant, title="CARD", amount=Decimal(amount), currency="UZS", expense_at=_at_noon(day),
            wallet=self.card_wallet, created_by=self.admin,
        )

    def _paid(self, payment_type=Request.PAYMENT_TYPE_TRANSFER, amount="500.00", day=DAY, vendor=None, **extra):
        return self._request(
            status=Request.STATUS_PAYED, payment_type=payment_type, amount=Decimal(amount), payed_at=_payed_at(day),
            vendor_ref=vendor, **extra,
        )

    def _cases(self):
        """(expense_type, expense, request, expected expense_id) for bank, cash and card."""
        bank = self._bank()
        cash = self._cash()
        card = self._card()
        return [
            ("bank", bank, self._paid(vendor=self.vendor), bank.doc_no),
            ("cash", cash, self._paid(Request.PAYMENT_TYPE_CASH, vendor=self.cash_vendor), cash.external_id),
            ("card", card, self._paid(Request.PAYMENT_TYPE_CARD), str(card.id)),
        ]

    def _link(self, req, expense_type, expense, dry_run=False, **flags):
        return _server().link_expense_to_request(
            tenant_id=self.tenant.id, request_id=req.id, expense_type=expense_type, expense_id=expense.id,
            dry_run=dry_run, **flags,
        )

    def _assert_unlinked(self, req):
        req.refresh_from_db()
        self.assertIsNone(req.expense_ref_id)
        self.assertIsNone(req.expense_ref_target)

    # -- exact match ----------------------------------------------------------

    def test_exact_match_preview_then_execute_for_each_type(self):
        for kind, expense, req, expected_id in self._cases():
            with self.subTest(kind=kind):
                preview = self._link(req, kind, expense, dry_run=True)
                self.assertEqual(preview["mode"], "preview")
                self.assertEqual(preview["discrepancies"], [])
                self.assertEqual(preview["required_flags"], [])
                self.assertEqual(preview["expense"]["id"], expense.id)
                self.assertEqual(preview["request"]["id"], req.id)
                self._assert_unlinked(req)

                result = self._link(req, kind, expense)

                self.assertTrue(result["ok"])
                req.refresh_from_db()
                self.assertEqual(req.expense_ref_id, expense.id)
                self.assertEqual(req.expense_ref_target, kind)
                self.assertEqual(req.expense_id, expected_id)
                comment = RequestComment.objects.get(request=req)
                self.assertEqual(comment.created_by_id, self.system.pk)
                self.assertIn("вручную по поручению Owner Admin", comment.body)
                self.assertNotIn("Расхождения", comment.body)
                rows = AssistantActionLog.objects.filter(target_id=req.id).order_by("id")
                self.assertEqual(
                    list(rows.values_list("phase", "result")),
                    [(AssistantActionLog.PHASE_PREVIEW, AssistantActionLog.RESULT_OK),
                     (AssistantActionLog.PHASE_EXECUTE, AssistantActionLog.RESULT_OK)],
                )

    # -- discrepancies --------------------------------------------------------

    def test_amount_mismatch_needs_allow_mismatch(self):
        for kind, expense, req, _ in self._cases():
            with self.subTest(kind=kind):
                Request.objects.filter(pk=req.pk).update(amount=Decimal("499.00"))
                preview = self._link(req, kind, expense, dry_run=True)
                self.assertEqual([d["kind"] for d in preview["discrepancies"]], ["amount"])
                self.assertEqual(preview["required_flags"], ["allow_mismatch"])

                refused = self._link(req, kind, expense)
                self.assertIn("allow_mismatch=true is required", refused["error"])
                self._assert_unlinked(req)
                self.assertFalse(RequestComment.objects.filter(request=req).exists())

                self.assertTrue(self._link(req, kind, expense, allow_mismatch=True)["ok"])
                req.refresh_from_db()
                self.assertEqual(req.expense_ref_id, expense.id)
                body = RequestComment.objects.get(request=req).body
                self.assertIn("Расхождения: сумма расхода 500.00 ≠ сумма заявки 499.00", body)

    def test_date_outside_window_needs_allow_mismatch(self):
        expense = self._bank(day=date(2026, 3, 25))
        req = self._paid(vendor=self.vendor)

        self.assertEqual([d["kind"] for d in self._link(req, "bank", expense, dry_run=True)["discrepancies"]], ["date_window"])
        self.assertIn("date_window", self._link(req, "bank", expense)["error"])
        self._assert_unlinked(req)
        self.assertTrue(self._link(req, "bank", expense, allow_mismatch=True)["ok"])

    def test_vendor_mismatch_needs_allow_mismatch(self):
        expense = self._bank(vendor=self.other_vendor)
        req = self._paid(vendor=self.vendor)

        preview = self._link(req, "bank", expense, dry_run=True)
        self.assertEqual(preview["discrepancies"], [{"kind": "vendor", "request": "Acme LLC", "expense": "Other LLC"}])
        self.assertIn("allow_mismatch", self._link(req, "bank", expense)["error"])
        self._assert_unlinked(req)
        self.assertTrue(self._link(req, "bank", expense, allow_mismatch=True)["ok"])

    # -- refusals -------------------------------------------------------------

    def test_unpaid_request_is_refused(self):
        expense = self._bank()
        req = self._paid(vendor=self.vendor)
        Request.objects.filter(pk=req.pk).update(status=Request.STATUS_APPROVED)

        self.assertIn("not paid", self._link(req, "bank", expense, dry_run=True)["error"])
        self.assertIn("not paid", self._link(req, "bank", expense, allow_mismatch=True)["error"])
        self._assert_unlinked(req)

    def test_expense_of_other_company_is_not_found(self):
        other = self._tenant("aw-link-other")
        foreign = BankExpense.objects.create(
            tenant=other, created_by=self.admin, row_no=1, doc_date=self.DAY, process_date=self.DAY,
            expense_year=2026, expense_month=3, expense_day=10, doc_no="X-1", debit_turnover=Decimal("500.00"),
            payment_purpose="x", wallet=self.bank_wallet,
        )
        req = self._paid(vendor=self.vendor)

        self.assertIn("not found", self._link(req, "bank", foreign)["error"])
        self._assert_unlinked(req)

    def test_request_of_other_company_is_not_found(self):
        other = self._tenant("aw-link-other-req")
        self._join(self.admin, TenantUserRole.ROLE_ADMIN, other)
        req = self._paid(vendor=None, tenant=other)
        expense = self._bank()

        self.assertIn("not found", self._link(req, "bank", expense)["error"])
        self._assert_unlinked(req)

    def test_payment_type_must_match_expense_type(self):
        expense = self._bank()
        req = self._paid(Request.PAYMENT_TYPE_CASH)

        self.assertIn("does not match", self._link(req, "bank", expense, allow_mismatch=True)["error"])
        self._assert_unlinked(req)

    def test_unknown_expense_type_is_refused(self):
        req = self._paid(vendor=self.vendor)
        result = _server().link_expense_to_request(
            tenant_id=self.tenant.id, request_id=req.id, expense_type="payroll", expense_id=1, dry_run=False
        )
        self.assertIn("Unknown expense_type", result["error"])

    def test_disabled_expense_module_is_refused_for_each_type(self):
        for (kind, expense, req, _), module in zip(self._cases(), ("bank", "cash", "corporate_card")):
            with self.subTest(kind=kind):
                TenantModuleConfig.objects.filter(tenant=self.tenant, module_key=module).update(is_enabled=False)
                self.assertIn("module", self._link(req, kind, expense)["error"])
                self._assert_unlinked(req)
                TenantModuleConfig.objects.filter(tenant=self.tenant, module_key=module).update(is_enabled=True)

    def test_already_linked_to_same_expense_is_refused(self):
        expense = self._bank()
        req = self._paid(vendor=self.vendor, expense_ref_id=expense.id, expense_ref_target="bank")

        self.assertIn("already linked", self._link(req, "bank", expense, replace_existing=True)["error"])

    # -- existing links -------------------------------------------------------

    def test_expense_held_by_other_request_needs_replace_existing(self):
        expense = self._bank()
        holder = self._paid(vendor=self.vendor, expense_ref_id=expense.id, expense_ref_target="bank", expense_id="D-1")
        req = self._paid(vendor=self.vendor)

        preview = self._link(req, "bank", expense, dry_run=True)
        self.assertEqual([c["id"] for c in preview["claimants"]], [holder.id])
        self.assertEqual(preview["required_flags"], ["replace_existing"])
        self.assertIn("replace_existing=true is required", self._link(req, "bank", expense)["error"])
        self._assert_unlinked(req)
        holder.refresh_from_db()
        self.assertEqual(holder.expense_ref_id, expense.id)

        result = self._link(req, "bank", expense, replace_existing=True)

        self.assertEqual(result["replaced"]["released_requests"], [holder.id])
        holder.refresh_from_db()
        self.assertIsNone(holder.expense_ref_id)
        self.assertIsNone(holder.expense_ref_target)
        self.assertIsNone(holder.expense_id)
        self.assertIn(f"привязан к заявке #{req.id}", RequestComment.objects.get(request=holder).body)
        req.refresh_from_db()
        self.assertEqual(req.expense_ref_id, expense.id)

    def test_request_with_own_link_needs_replace_existing(self):
        old = self._bank()
        new = self._bank()
        req = self._paid(vendor=self.vendor, expense_ref_id=old.id, expense_ref_target="bank", expense_id=old.doc_no)

        self.assertIn("the request already has a link", self._link(req, "bank", new)["error"])
        req.refresh_from_db()
        self.assertEqual(req.expense_ref_id, old.id)

        result = self._link(req, "bank", new, replace_existing=True)

        self.assertEqual(result["replaced"]["previous"]["expense_ref_id"], old.id)
        req.refresh_from_db()
        self.assertEqual((req.expense_ref_id, req.expense_id), (new.id, new.doc_no))
        body = RequestComment.objects.get(request=req).body
        self.assertIn(f"Прежняя привязка: расход банка #{old.id}", body)

    def test_link_taken_between_preview_and_execute_is_refused(self):
        expense = self._bank()
        req = self._paid(vendor=self.vendor)
        self.assertEqual(self._link(req, "bank", expense, dry_run=True)["required_flags"], [])
        other = self._paid(vendor=self.vendor, expense_ref_id=expense.id, expense_ref_target="bank")

        self.assertIn("replace_existing=true is required", self._link(req, "bank", expense)["error"])
        self._assert_unlinked(req)
        other.refresh_from_db()
        self.assertEqual(other.expense_ref_id, expense.id)

    def test_conditional_update_does_not_overwrite_a_concurrent_link(self):
        expense = self._bank()
        intruder = self._bank()
        req = self._paid(vendor=self.vendor)

        from apps.mcp_server.tools import assistant_writes

        real_missing_flags = assistant_writes._missing_flags

        def concurrent_writer(state, **flags):
            # Runs after the locked state check, right before the conditional update.
            Request.objects.filter(pk=req.pk).update(expense_ref_id=intruder.id, expense_ref_target="bank")
            return real_missing_flags(state, **flags)

        with patch("apps.mcp_server.tools.assistant_writes._missing_flags", side_effect=concurrent_writer):
            result = self._link(req, "bank", expense)

        self.assertIn("Concurrent update", result["error"])
        self.assertFalse(RequestComment.objects.filter(request=req).exists())
        log = self._logs().get()
        self.assertEqual((log.phase, log.result), (AssistantActionLog.PHASE_EXECUTE, AssistantActionLog.RESULT_ERROR))

    # -- card warning ---------------------------------------------------------

    def test_card_preview_warns_about_kapitalbank_link_without_track_from(self):
        from apps.modules.kapitalbank.models import BankAccountLink

        expense = self._card()
        req = self._paid(Request.PAYMENT_TYPE_CARD)
        self.assertEqual(self._link(req, "card", expense, dry_run=True)["warnings"], [])

        BankAccountLink.objects.create(
            tenant=self.tenant, account_no="22618000000000000001", branch="00001",
            decision=BankAccountLink.LINKED, card_account_id=self.card_wallet.corporate_card_account_id,
        )

        self.assertIn("track_from", self._link(req, "card", expense, dry_run=True)["warnings"][0])

    # -- warnings about links the portal does not see --------------------------

    def test_amount_mismatch_warns_about_compliance_report(self):
        from apps.mcp_server.tools.assistant_writes import AMOUNT_MISMATCH_WARNING

        expense = self._card()
        req = self._paid(Request.PAYMENT_TYPE_CARD)
        self.assertNotIn(AMOUNT_MISMATCH_WARNING, self._link(req, "card", expense, dry_run=True)["warnings"])

        Request.objects.filter(pk=req.pk).update(amount=Decimal("499.00"))

        self.assertIn(AMOUNT_MISMATCH_WARNING, self._link(req, "card", expense, dry_run=True)["warnings"])

    def _drf_request(self):
        """A real DRF PATCH request carrying tenant and user, as the portal view passes it."""
        from rest_framework.request import Request as DrfRequest
        from rest_framework.test import APIRequestFactory

        drf = DrfRequest(APIRequestFactory().patch("/api/requests/", {}, format="json"))
        drf.user = self.admin
        drf.tenant = self.tenant
        drf._request.tenant = self.tenant
        return drf

    def _portal_edit(self, req):
        """What the portal serializer writes when an admin edits the request (payment purpose only)."""

        from apps.modules.requests.serializers import PortalRequestSerializer

        req.refresh_from_db()
        serializer = PortalRequestSerializer(
            instance=req,
            data={"payment_purpose": "edited in portal"},
            partial=True,
            context={"request": self._drf_request()},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        return serializer.validated_data

    def test_link_the_portal_cannot_resolve_is_warned_and_dropped_on_edit(self):
        from apps.mcp_server.tools.assistant_writes import PORTAL_EDIT_WARNING

        expense = self._bank()
        req = self._paid(vendor=self.vendor, requester=self.admin)  # no expense_year: the resolver finds nothing

        self.assertIn(PORTAL_EDIT_WARNING, self._link(req, "bank", expense, dry_run=True)["warnings"])
        self.assertTrue(self._link(req, "bank", expense)["ok"])

        self.assertIsNone(self._portal_edit(req)["expense_ref_id"])

    def test_link_the_portal_resolves_has_no_warning_and_survives_edit(self):
        from apps.mcp_server.tools.assistant_writes import PORTAL_EDIT_WARNING

        expense = self._bank()
        req = self._paid(vendor=self.vendor, requester=self.admin, expense_year=self.DAY.year)

        self.assertNotIn(PORTAL_EDIT_WARNING, self._link(req, "bank", expense, dry_run=True)["warnings"])
        self.assertTrue(self._link(req, "bank", expense)["ok"])

        validated = self._portal_edit(req)
        self.assertEqual((validated["expense_ref_id"], validated["expense_ref_target"]), (expense.id, "bank"))

    # -- a document number typed without a resolved link -----------------------

    def test_typed_document_number_needs_replace_existing_and_is_kept_in_comment(self):
        expense = self._bank()
        req = self._paid(vendor=self.vendor, expense_id="55")

        preview = self._link(req, "bank", expense, dry_run=True)
        self.assertEqual(preview["required_flags"], ["replace_existing"])
        self.assertEqual(preview["existing"]["expense_id"], "55")
        self.assertIn("the request already has a link", self._link(req, "bank", expense)["error"])
        req.refresh_from_db()
        self.assertEqual((req.expense_id, req.expense_ref_id), ("55", None))

        self.assertTrue(self._link(req, "bank", expense, replace_existing=True)["ok"])

        req.refresh_from_db()
        self.assertEqual((req.expense_ref_id, req.expense_id), (expense.id, expense.doc_no))
        self.assertIn("Прежняя привязка: №55", RequestComment.objects.get(request=req).body)

    def test_typed_number_of_the_same_expense_needs_no_flag(self):
        expense = self._bank()
        req = self._paid(vendor=self.vendor, expense_id=expense.doc_no)

        self.assertEqual(self._link(req, "bank", expense, dry_run=True)["required_flags"], [])
        self.assertTrue(self._link(req, "bank", expense)["ok"])
        self.assertNotIn("Прежняя привязка", RequestComment.objects.get(request=req).body)

    # -- daily ceiling --------------------------------------------------------

    def _assert_link_limited(self, result, req):
        self.assertIn("Link limit reached for tenant", result["error"])
        self._assert_unlinked(req)
        self.assertFalse(RequestComment.objects.filter(request=req).exists())
        last = self._logs().last()
        self.assertEqual((last.phase, last.result), (AssistantActionLog.PHASE_EXECUTE, AssistantActionLog.RESULT_LIMITED))
        self.assertFalse(last.delivery_attempted)

    @override_settings(MCP_ASSISTANT_LINK_PER_TENANT_DAY=1)
    def test_daily_limit_counts_executed_links_only(self):
        first, second = self._bank(), self._bank()
        req_1, req_2 = self._paid(vendor=self.vendor), self._paid(vendor=self.vendor)
        Request.objects.filter(pk=req_1.pk).update(amount=Decimal("499.00"))
        self.assertIn("allow_mismatch", self._link(req_1, "bank", first)["error"])  # refused: does not count
        Request.objects.filter(pk=req_1.pk).update(amount=Decimal("500.00"))
        for _ in range(2):
            self.assertEqual(self._link(req_1, "bank", first, dry_run=True)["mode"], "preview")

        self.assertTrue(self._link(req_1, "bank", first)["ok"])
        self.assertEqual(self._link(req_2, "bank", second, dry_run=True)["mode"], "preview")
        result = self._link(req_2, "bank", second)

        self._assert_link_limited(result, req_2)

    @override_settings(MCP_ASSISTANT_LINK_PER_TENANT_DAY=0)
    def test_zero_limit_switches_link_off(self):
        expense = self._bank()
        req = self._paid(vendor=self.vendor)
        self.assertEqual(self._link(req, "bank", expense, dry_run=True)["mode"], "preview")

        self._assert_link_limited(self._link(req, "bank", expense), req)


class AssistantWritesRegistryTests(_WritesTestBase):
    def test_tools_are_visible_to_live_admin_only(self):
        from apps.mcp_server.access import visible_tools
        from apps.mcp_server.django_tools import TOOL_ACCESS

        _server()
        names = WRITE_TOOLS + ("find_company_user",)
        admin_visible = visible_tools(TOOL_ACCESS, user_id=self.admin.id, tenant_id=self.tenant.id)
        for name in names:
            with self.subTest(tool=name):
                self.assertIn(name, admin_visible)
        for user in (self.director, self.accountant):
            visible = visible_tools(TOOL_ACCESS, user_id=user.id, tenant_id=self.tenant.id)
            for name in names:
                with self.subTest(user=user.username, tool=name):
                    self.assertNotIn(name, visible)

    def test_instructions_require_preview_and_owner_yes(self):
        server = _server()
        instructions = getattr(server.mcp, "instructions", None) or Path(server.__file__).read_text(encoding="utf-8")
        self.assertIn('dry_run=false ONLY after the\n     owner\'s explicit "yes"', instructions)
        self.assertIn("Never set allow_mismatch or replace_existing on your own", instructions)

    def test_list_assistant_actions_shows_phase(self):
        _server().find_company_user(tenant_id=self.tenant.id, query="ivan")
        _server().send_message_to_user(tenant_id=self.tenant.id, user_id=self.approver.id, text="hi")

        rows = _server().list_assistant_actions(tenant_id=self.tenant.id)

        self.assertEqual([row["phase"] for row in rows], [AssistantActionLog.PHASE_PREVIEW, ""])
        self.assertEqual(rows[0]["action"], AssistantActionLog.ACTION_SEND_USER_MESSAGE)
        self.assertNotIn(str(RECIPIENT_CHAT_ID), str(rows))

    def test_tool_source_has_no_cyrillic(self):
        source = (Path(__file__).resolve().parent / "tools" / "assistant_writes.py").read_text(encoding="utf-8")
        self.assertIsNone(re.search("[А-Яа-яЁё]", source))
