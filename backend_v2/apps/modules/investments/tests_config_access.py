"""The investor role creates payouts but can neither confirm them nor change how they are approved."""

from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from apps.modules.investments.models import (
    CbuExchangeRate,
    InvestmentApprovalConfig,
    InvestmentApprovalConfigStep,
    InvestmentFormConfig,
    InvestmentProjectApprovalConfig,
    InvestmentProjectApprovalConfigStep,
    InvestmentReturnApproval,
    InvestReturn,
)
from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()
HOST = "invcfg.example.com"
RETURNS_URL = "/api/investments/returns/"


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class InvestorConfigAccessTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="InvCfg", subdomain="invcfg", is_active=True)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="investments", is_enabled=True)
        CbuExchangeRate.objects.create(date=date(2026, 4, 1), usd_uzs_rate=Decimal("12500"))
        self.admin = self._member("cfg-admin", TenantUserRole.ROLE_ADMIN)
        # The real case: people who are both director and investor.
        self.investor = self._member("cfg-investor", TenantUserRole.ROLE_INVESTOR, TenantUserRole.ROLE_DIRECTOR)

        self.config = InvestmentApprovalConfig.objects.create(tenant=self.tenant, is_enabled=True)
        step = InvestmentApprovalConfigStep.objects.create(config=self.config, step=1)
        step.approver_users.set([self.admin])
        self.project_config = InvestmentProjectApprovalConfig.objects.create(tenant=self.tenant, is_enabled=True)
        project_step = InvestmentProjectApprovalConfigStep.objects.create(config=self.project_config, step=1)
        project_step.approver_users.set([self.admin])
        self.form_config = InvestmentFormConfig.objects.create(
            tenant=self.tenant, allowed_return_types=["дивиденды"]
        )

    def _member(self, username, *roles):
        user = User.objects.create_user(username=username, password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=user, is_active=True)
        for role in roles:
            TenantUserRole.objects.create(tenant=self.tenant, user=user, role=role)
        return user

    def _cases(self):
        off = {"is_enabled": False, "steps": []}
        return (
            ("/api/investments/approval-config/", {"return_type": None, "recipient": None, **off}),
            ("/api/investments/project-approval-config/", off),
            ("/api/investments/form-config/", {"allowed_return_types": ["дивиденды", "проценты"]}),
        )

    def _post_return(self, user):
        self.client.force_authenticate(user)
        return self.client.post(
            RETURNS_URL,
            {
                "date": "2026-04-02",
                "billing_date": "2026-04-01",
                "sum": "1000.00",
                "currency": "USD",
                "type": "дивиденды",
                "recipient": "инвестор",
                "comment": "",
                "confirmed": True,
            },
            format="json",
            HTTP_HOST=HOST,
        )

    def test_investor_reads_but_cannot_change_settings(self):
        self.client.force_authenticate(self.investor)
        for url, payload in self._cases():
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url, HTTP_HOST=HOST).status_code, 200)
                self.assertEqual(self.client.put(url, payload, format="json", HTTP_HOST=HOST).status_code, 403)
        for config in (self.config, self.project_config):
            config.refresh_from_db()
            self.assertTrue(config.is_enabled)
            self.assertEqual(config.steps.count(), 1)
        self.form_config.refresh_from_db()
        self.assertEqual(self.form_config.allowed_return_types, ["дивиденды"])

    def test_admin_changes_settings(self):
        self.client.force_authenticate(self.admin)
        for url, payload in self._cases():
            with self.subTest(url=url):
                res = self.client.put(url, payload, format="json", HTTP_HOST=HOST)
                self.assertEqual(res.status_code, 200, res.data)

    def test_client_cannot_create_a_confirmed_payout(self):
        for user in (self.investor, self.admin):
            with self.subTest(user=user.username):
                res = self._post_return(user)
                self.assertEqual(res.status_code, 201, res.data)
                self.assertFalse(res.data["confirmed"])
                created = InvestReturn.objects.get(pk=res.data["id"])
                self.assertFalse(created.confirmed)
                self.assertEqual(
                    list(InvestmentReturnApproval.objects.filter(invest_return=created).values_list("decision", flat=True)),
                    [InvestmentReturnApproval.DECISION_PENDING],
                )

    def test_client_cannot_create_a_confirmed_payout_without_a_chain(self):
        InvestmentApprovalConfig.objects.filter(pk=self.config.pk).update(is_enabled=False)
        res = self._post_return(self.investor)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertFalse(InvestReturn.objects.get(pk=res.data["id"]).confirmed)
