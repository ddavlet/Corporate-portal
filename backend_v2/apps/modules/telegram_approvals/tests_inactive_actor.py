"""Telegram cards stay in chats after a user is switched off or removed from a company.

Approval rows keep the Telegram IDs they were sent to (they are never cleared), so the callbacks
must check the user behind the row: `is_active` and an active `TenantMembership` in the tenant.
"""

from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APITestCase

from apps.modules.investments.models import InvestNotificationConfig, InvestPayoutSchedule, InvestReturn
from apps.modules.requests.approval_workflow import confirm_approval_by_id
from apps.modules.requests.models import Approval, Request
from apps.tenants.actor_access import INACTIVE_TENANT_ACTOR_DETAIL, is_active_tenant_actor
from apps.tenants.models import Tenant, TenantMembership

User = get_user_model()

WEBHOOK_URL = "/api/messaging-gateway/webhook/"


class IsActiveTenantActorTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="ActorCo", subdomain="actorco", is_active=True)
        self.other_tenant = Tenant.objects.create(name="OtherCo", subdomain="otherco", is_active=True)
        self.user = User.objects.create_user(username="actor", password="x")
        self.membership = TenantMembership.objects.create(tenant=self.tenant, user=self.user, is_active=True)

    def test_active_user_with_active_membership_may_act(self):
        self.assertTrue(is_active_tenant_actor(user=self.user, tenant=self.tenant))

    def test_deactivated_user_may_not_act(self):
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assertFalse(is_active_tenant_actor(user=self.user, tenant=self.tenant))

    def test_deactivated_membership_may_not_act(self):
        self.membership.is_active = False
        self.membership.save(update_fields=["is_active"])
        self.assertFalse(is_active_tenant_actor(user=self.user, tenant=self.tenant))

    def test_membership_in_another_tenant_does_not_count(self):
        self.assertFalse(is_active_tenant_actor(user=self.user, tenant=self.other_tenant))

    def test_missing_user_may_not_act(self):
        self.assertFalse(is_active_tenant_actor(user=None, tenant=self.tenant))


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class RequestApprovalCallbackInactiveApproverTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme", subdomain="acme", is_active=True)
        self.host = "acme.example.com"
        self.requester = User.objects.create_user(username="req", password="x")
        self.approver = User.objects.create_user(
            username="appr",
            password="x",
            telegram_chat_id=555001,
            telegram_from_id=777001,
        )
        TenantMembership.objects.create(tenant=self.tenant, user=self.requester, is_active=True)
        self.membership = TenantMembership.objects.create(tenant=self.tenant, user=self.approver, is_active=True)
        self.request_row = Request.objects.create(
            tenant=self.tenant,
            created_by=self.requester,
            requester=self.requester,
            title="Needs approval",
            status=Request.STATUS_PROGRESS_1,
            billing_date=date(2026, 3, 31),
        )
        # Stored IDs as they were when the card was sent; deactivation must not need to clear them.
        self.approval = Approval.objects.create(
            request=self.request_row,
            approver_user=self.approver,
            approver_recipient_id="555001",
            approver_external_user_id=777001,
            step=1,
            step_type=Approval.STEP_TYPE_SERIAL,
            decision=Approval.DECISION_PENDING,
        )

    def _press(self, code: str = "a"):
        return self.client.post(
            WEBHOOK_URL,
            {
                "event": "interaction",
                "payload": f"v2_{self.approval.id}:{code}",
                "user_id": "777001",
                "recipient_id": "555001",
                "platform": "telegram",
            },
            format="json",
            HTTP_HOST=self.host,
        )

    def _assert_refused(self, res):
        self.assertEqual(res.status_code, 403, res.content)
        self.assertEqual(res.data["detail"], INACTIVE_TENANT_ACTOR_DETAIL)
        self.approval.refresh_from_db()
        self.request_row.refresh_from_db()
        self.assertEqual(self.approval.decision, Approval.DECISION_PENDING)
        self.assertIsNone(self.approval.telegram_message_id)
        self.assertEqual(self.request_row.status, Request.STATUS_PROGRESS_1)
        # The stored Telegram IDs stay untouched.
        self.assertEqual(self.approval.approver_recipient_id, "555001")
        self.assertEqual(self.approval.approver_external_user_id, 777001)

    def test_deactivated_approver_cannot_approve_from_old_card(self):
        self.approver.is_active = False
        self.approver.save(update_fields=["is_active"])
        self._assert_refused(self._press("a"))

    def test_deactivated_approver_cannot_reject_from_old_card(self):
        self.approver.is_active = False
        self.approver.save(update_fields=["is_active"])
        self._assert_refused(self._press("r"))

    def test_approver_removed_from_company_cannot_decide(self):
        self.membership.is_active = False
        self.membership.save(update_fields=["is_active"])
        self._assert_refused(self._press("a"))

    def test_service_refuses_inactive_approver_identified_by_telegram(self):
        self.approver.is_active = False
        self.approver.save(update_fields=["is_active"])
        with self.assertRaises(PermissionDenied):
            confirm_approval_by_id(
                tenant=self.tenant,
                approval_id=self.approval.id,
                request_id=self.request_row.id,
                approver_recipient_id="555001",
                approver_external_user_id=777001,
                decision=Approval.DECISION_APPROVED,
            )
        self.approval.refresh_from_db()
        self.assertEqual(self.approval.decision, Approval.DECISION_PENDING)

    def test_service_refuses_approver_without_membership(self):
        self.membership.is_active = False
        self.membership.save(update_fields=["is_active"])
        with self.assertRaises(PermissionDenied):
            confirm_approval_by_id(
                tenant=self.tenant,
                approval_id=self.approval.id,
                approver_user_id=self.approver.id,
                decision=Approval.DECISION_APPROVED,
            )
        self.approval.refresh_from_db()
        self.assertEqual(self.approval.decision, Approval.DECISION_PENDING)


@override_settings(
    BASE_DOMAIN="example.com",
    MESSAGING_GATEWAY_SEND_URL="https://acme.example.com/v1/messaging/send",
    ALLOWED_HOSTS=["*"],
)
@patch(
    "apps.modules.investments.notification_services.refresh_payout_notification_message",
    return_value=True,
)
class InvestPayCallbackResponsibleUserTests(APITestCase):
    """`invest_pay:<schedule_id>` — «Создать заявку» on the payout reminder card."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="PayCo", subdomain="payco", is_active=True)
        self.host = "payco.example.com"
        self.responsible = User.objects.create_user(
            username="invest-responsible",
            password="x",
            telegram_chat_id=88002,
        )
        self.stranger = User.objects.create_user(username="stranger", password="x", telegram_chat_id=99003)
        self.membership = TenantMembership.objects.create(tenant=self.tenant, user=self.responsible, is_active=True)
        TenantMembership.objects.create(tenant=self.tenant, user=self.stranger, is_active=True)
        self.cfg = InvestNotificationConfig.objects.create(
            tenant=self.tenant,
            responsible_user=self.responsible,
            days_before=3,
            is_active=True,
        )
        self.schedule = InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=date(2026, 6, 15),
            amount=Decimal("1000.00"),
            currency="USD",
            return_type=InvestReturn.ReturnType.DIVIDEND,
            recipient=InvestReturn.Recipient.INVESTOR,
            created_by=self.responsible,
        )

    def _press(self, user_id: int):
        return self.client.post(
            WEBHOOK_URL,
            {
                "event": "interaction",
                "platform": "telegram",
                "payload": f"invest_pay:{self.schedule.pk}",
                "user_id": str(user_id),
                "recipient_id": str(user_id),
                "message_id": 12001,
            },
            format="json",
            HTTP_HOST=self.host,
        )

    def _assert_no_return_created(self):
        self.schedule.refresh_from_db()
        self.assertIsNone(self.schedule.created_return_id)
        self.assertFalse(InvestReturn.objects.filter(tenant=self.tenant).exists())

    def test_responsible_without_telegram_blocks_everyone(self, _refresh_mock):
        """Regression: an empty telegram_chat_id used to skip the check and let anyone press."""
        self.responsible.telegram_chat_id = None
        self.responsible.save(update_fields=["telegram_chat_id"])
        res = self._press(self.stranger.telegram_chat_id)
        self.assertEqual(res.status_code, 400, res.content)
        self._assert_no_return_created()

    def test_other_user_still_refused(self, _refresh_mock):
        res = self._press(self.stranger.telegram_chat_id)
        self.assertEqual(res.status_code, 400, res.content)
        self._assert_no_return_created()

    def test_deactivated_responsible_cannot_create_return(self, _refresh_mock):
        self.responsible.is_active = False
        self.responsible.save(update_fields=["is_active"])
        res = self._press(88002)
        self.assertEqual(res.status_code, 403, res.content)
        self._assert_no_return_created()

    def test_responsible_removed_from_company_cannot_create_return(self, _refresh_mock):
        self.membership.is_active = False
        self.membership.save(update_fields=["is_active"])
        res = self._press(88002)
        self.assertEqual(res.status_code, 403, res.content)
        self._assert_no_return_created()

    def test_active_responsible_still_creates_return(self, _refresh_mock):
        res = self._press(88002)
        self.assertEqual(res.status_code, 201, res.content)
        self.schedule.refresh_from_db()
        self.assertIsNotNone(self.schedule.created_return_id)


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class TaskCallbackInactiveAssigneeTests(APITestCase):
    """`task_p_<id>` / `task_a_<id>` buttons on a task card."""

    def setUp(self):
        from django.utils import timezone

        from apps.modules.tasks.models import Task

        self.Task = Task
        self.tenant = Tenant.objects.create(name="TaskCo", subdomain="taskco", is_active=True)
        self.host = "taskco.example.com"
        self.assignee = User.objects.create_user(
            username="task-assignee",
            password="x",
            telegram_chat_id=88001,
            telegram_from_id=88001,
        )
        self.membership = TenantMembership.objects.create(tenant=self.tenant, user=self.assignee, is_active=True)
        now = timezone.now()
        self.task = Task.objects.create(
            tenant=self.tenant,
            title="Callback task",
            description="",
            status=Task.Status.NEW,
            assignee=self.assignee,
            created_by=self.assignee,
            last_edit_at=now,
            last_edit_by=self.assignee,
        )

    def _press(self):
        return self.client.post(
            WEBHOOK_URL,
            {
                "event": "interaction",
                "platform": "telegram",
                "payload": f"task_p_{self.task.pk}",
                "user_id": "88001",
                "recipient_id": "88001",
            },
            format="json",
            HTTP_HOST=self.host,
        )

    def test_assignee_removed_from_company_cannot_move_task(self):
        self.membership.is_active = False
        self.membership.save(update_fields=["is_active"])
        res = self._press()
        self.assertEqual(res.status_code, 403, res.content)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, self.Task.Status.NEW)

    def test_deactivated_assignee_cannot_move_task(self):
        self.assignee.is_active = False
        self.assignee.save(update_fields=["is_active"])
        res = self._press()
        self.assertEqual(res.status_code, 403, res.content)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, self.Task.Status.NEW)
