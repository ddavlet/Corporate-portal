"""Portal decision endpoints of investment approvals: only the assigned approver or a tenant admin decides.

Regression: any user with access to the module (an investor) could decide somebody else's approval.
"""

from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from apps.modules.investments.approval_decision_access import NOT_ASSIGNED_APPROVER_DETAIL
from apps.modules.investments.approval_services import confirm_invest_return_approval_by_id
from apps.modules.investments.models import CbuExchangeRate
from apps.modules.investments.project_investment_approval_services import confirm_project_investment_approval_by_id
from apps.modules.investments.tests_delivery_keys import InvestCardFixtureMixin
from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()
HOST = "invcards.example.com"


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class InvestmentDecisionAccessTests(InvestCardFixtureMixin, APITestCase):
    def setUp(self):
        super().setUp()
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="investments", is_enabled=True)
        CbuExchangeRate.objects.create(date=date(2026, 4, 1), usd_uzs_rate=Decimal("12500"))
        self._role(self.approver, TenantUserRole.ROLE_INVESTOR)
        self.approver.telegram_from_id = 777001
        self.approver.save(update_fields=["telegram_from_id"])
        self.outsider = self._member("inv-outsider", TenantUserRole.ROLE_INVESTOR)
        self.admin = self._member("inv-admin", TenantUserRole.ROLE_ADMIN, full_name="Анна Админ")

        self.invest_return = self.make_return()
        self.return_approval = self.add_return_approval(self.invest_return)
        self.project = self.make_project()
        self.project_approval = self.add_project_approval(self.project)
        for approval in (self.return_approval, self.project_approval):
            approval.approver_external_user_id = 777001
            approval.save(update_fields=["approver_external_user_id"])
        self.cases = (
            ("approvals", self.return_approval, self.invest_return),
            ("project-approvals", self.project_approval, self.project),
        )

    def _role(self, user, role, tenant=None):
        TenantUserRole.objects.create(tenant=tenant or self.tenant, user=user, role=role)

    def _member(self, username, role, **extra):
        user = User.objects.create_user(username=username, password="x", **extra)
        TenantMembership.objects.create(tenant=self.tenant, user=user, is_active=True)
        self._role(user, role)
        return user

    def _decide(self, user, path, approval, **data):
        self.client.force_authenticate(user)
        return self.client.post(
            f"/api/investments/{path}/{approval.pk}/decision/",
            {"decision": "approved", **data},
            format="json",
            HTTP_HOST=HOST,
        )

    def _assert_refused(self, response, approval, parent):
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.data["detail"], NOT_ASSIGNED_APPROVER_DETAIL)
        approval.refresh_from_db()
        parent.refresh_from_db()
        self.assertEqual(approval.decision, approval.DECISION_PENDING)
        self.assertIsNone(approval.decided_at)
        self.assertFalse(parent.confirmed)

    def test_module_user_cannot_decide_for_another_approver(self):
        for path, approval, parent in self.cases:
            for decision in ("approved", "rejected"):
                with self.subTest(path=path, decision=decision):
                    response = self._decide(self.outsider, path, approval, decision=decision)
                    self._assert_refused(response, approval, parent)

    def test_telegram_ids_of_the_approver_in_the_body_do_not_help(self):
        for path, approval, parent in self.cases:
            with self.subTest(path=path):
                response = self._decide(self.outsider, path, approval, approver_external_user_id=777001)
                self._assert_refused(response, approval, parent)

    def test_admin_of_another_company_cannot_decide(self):
        other = Tenant.objects.create(name="Other", subdomain="invother", is_active=True)
        TenantMembership.objects.create(tenant=other, user=self.outsider, is_active=True)
        self._role(self.outsider, TenantUserRole.ROLE_ADMIN, tenant=other)
        for path, approval, parent in self.cases:
            with self.subTest(path=path):
                self._assert_refused(self._decide(self.outsider, path, approval), approval, parent)

    def test_assigned_approver_decides(self):
        for path, approval, parent in self.cases:
            with self.subTest(path=path):
                response = self._decide(self.approver, path, approval, comment="Проверено")
                self.assertEqual(response.status_code, 200, response.content)
                approval.refresh_from_db()
                parent.refresh_from_db()
                self.assertEqual(approval.decision, approval.DECISION_APPROVED)
                self.assertEqual(approval.decision_comment, "Проверено")
                self.assertTrue(parent.confirmed)

    def test_admin_decides_for_the_approver_and_is_named_in_the_comment(self):
        for path, approval, parent in self.cases:
            with self.subTest(path=path):
                response = self._decide(self.admin, path, approval, comment="Срочно")
                self.assertEqual(response.status_code, 200, response.content)
                approval.refresh_from_db()
                parent.refresh_from_db()
                self.assertEqual(approval.decision, approval.DECISION_APPROVED)
                self.assertEqual(approval.decision_comment, f"Решение принял администратор Анна Админ (ID {self.admin.pk}). Срочно")
                self.assertTrue(parent.confirmed)

    def test_admin_rejects_for_the_approver(self):
        for path, approval, parent in self.cases:
            with self.subTest(path=path):
                response = self._decide(self.admin, path, approval, decision="rejected")
                self.assertEqual(response.status_code, 200, response.content)
                approval.refresh_from_db()
                parent.refresh_from_db()
                self.assertEqual(approval.decision, approval.DECISION_REJECTED)
                self.assertFalse(parent.confirmed)

    def test_admin_removed_from_the_company_cannot_decide(self):
        TenantMembership.objects.filter(tenant=self.tenant, user=self.admin).update(is_active=False)
        for path, approval, _parent in self.cases:
            with self.subTest(path=path):
                self.assertEqual(self._decide(self.admin, path, approval).status_code, 403)
                approval.refresh_from_db()
                self.assertEqual(approval.decision, approval.DECISION_PENDING)

    def test_services_refuse_a_decision_without_identity(self):
        services = (confirm_invest_return_approval_by_id, confirm_project_investment_approval_by_id)
        for confirm, (_path, approval, _parent) in zip(services, self.cases, strict=True):
            with self.subTest(service=confirm.__name__):
                with self.assertRaisesMessage(ValueError, "Approver identity is required."):
                    confirm(tenant=self.tenant, approval_id=approval.pk, decision="approved")
