from datetime import date
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from apps.modules.investments.models import InvestNotificationConfig
from apps.modules.requests.models import Approval, Request
from apps.tenants.models import Tenant, TenantMembership, TenantUserRole

User = get_user_model()


class DeactivateUserCommandTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme", subdomain="acme", is_active=True)
        self.other = Tenant.objects.create(name="Beta", subdomain="beta", is_active=True)
        self.user = User.objects.create_user(
            username="leaver",
            password="x",
            full_name="Уволенный Сотрудник",
            telegram_chat_id=700001,
            telegram_from_id=700001,
        )
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, is_active=True)
        TenantMembership.objects.create(tenant=self.other, user=self.user, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.user, role=TenantUserRole.ROLE_REQUESTER)
        self.requester = User.objects.create_user(username="req", password="x")
        self.request_obj = Request.objects.create(
            tenant=self.tenant,
            requester=self.requester,
            created_by=self.requester,
            title="Pending",
            description="",
            amount=Decimal("1000"),
            currency="UZS",
            payment_type="Наличные",
            urgency="Обычно",
            billing_date=date(2026, 12, 1),
            status="1",
            submitted_at=timezone.now(),
            company_payer="",
        )
        self.pending = Approval.objects.create(
            request=self.request_obj,
            approver_user=self.user,
            step=1,
            step_type=Approval.STEP_TYPE_SERIAL,
            decision=Approval.DECISION_PENDING,
        )

    def _run(self, *args):
        out = StringIO()
        call_command("deactivate_user", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_changes_nothing_and_reports_pending(self):
        output = self._run("--user=leaver")

        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertEqual(self.user.telegram_from_id, 700001)
        self.assertEqual(TenantMembership.objects.filter(user=self.user, is_active=True).count(), 2)
        self.assertIn(f"заявка #{self.request_obj.id} (acme), шаг 1", output)
        self.assertIn("Dry run", output)

    def test_apply_refused_while_pending_approval_exists(self):
        with self.assertRaises(CommandError):
            self._run("--user=leaver", "--apply")

        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertEqual(self.user.telegram_from_id, 700001)

    def test_apply_refused_while_responsible_for_invest_notifications(self):
        self.pending.decision = Approval.DECISION_APPROVED
        self.pending.save(update_fields=["decision"])
        InvestNotificationConfig.objects.create(tenant=self.tenant, responsible_user=self.user)

        with self.assertRaises(CommandError):
            self._run("--user=leaver", "--apply")

        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertEqual(self.user.telegram_chat_id, 700001)

    def test_apply_deactivates_user_memberships_and_telegram_without_deleting(self):
        self.pending.decision = Approval.DECISION_APPROVED
        self.pending.save(update_fields=["decision"])

        output = self._run("--user=leaver", "--apply")

        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertIsNone(self.user.telegram_chat_id)
        self.assertIsNone(self.user.telegram_from_id)
        self.assertEqual(TenantMembership.objects.filter(user=self.user).count(), 2)
        self.assertFalse(TenantMembership.objects.filter(user=self.user, is_active=True).exists())
        # Roles and approval history stay in place.
        self.assertTrue(TenantUserRole.objects.filter(user=self.user).exists())
        self.assertTrue(Approval.objects.filter(approver_user=self.user).exists())
        self.assertIn("chat_id=700001", output)

    def test_unknown_user_raises(self):
        with self.assertRaises(CommandError):
            self._run("--user=nobody")

    def test_superuser_is_refused(self):
        User.objects.create_superuser(username="root", password="x")
        with self.assertRaises(CommandError):
            self._run("--user=root", "--apply")
