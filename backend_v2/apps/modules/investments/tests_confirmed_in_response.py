"""HTTP answers show ``confirmed`` when a delivered notification step finishes the chain at once."""

from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase, override_settings
from rest_framework.test import APITestCase

from apps.modules.investments.models import (
    CbuExchangeRate,
    InvestmentApprovalConfig,
    InvestmentApprovalConfigStep,
    InvestmentProjectApprovalConfig,
    InvestmentProjectApprovalConfigStep,
)
from apps.modules.investments.tests_delivery_keys import NOTIFICATION, InvestCardFixtureMixin
from apps.modules.telegram_approvals.models import TenantTelegramChat
from apps.modules.telegram_approvals.tests_dispatch_on_commit import simulate_autocommit
from apps.tenants.models import TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()
HOST = "invcards.example.com"
N8N_TOKEN = "integ-test-secret"


@contextmanager
def _committing_atomic():
    """``transaction.atomic()`` whose on_commit hooks run at its end, as without the test transaction."""
    with TestCase.captureOnCommitCallbacks(execute=True):
        with transaction.atomic():
            yield


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"], N8N_INTEGRATION_TOKEN=N8N_TOKEN)
class ConfirmedInResponseTests(InvestCardFixtureMixin, APITestCase):
    def setUp(self):
        super().setUp()
        User.objects.get_or_create(pk=1, defaults={"username": "system"})
        TenantMembership.objects.create(tenant=self.tenant, user=self.author, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.author, role=TenantUserRole.ROLE_ADMIN)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="investments", is_enabled=True)
        CbuExchangeRate.objects.create(date=date(2026, 4, 1), usd_uzs_rate=Decimal("12500"))
        chat = TenantTelegramChat.objects.create(tenant=self.tenant, name="Invest", chat_id="-100777")
        InvestmentApprovalConfigStep.objects.create(
            config=InvestmentApprovalConfig.objects.create(tenant=self.tenant, is_enabled=True),
            step=1,
            step_type=NOTIFICATION,
            telegram_chat=chat,
        )
        InvestmentProjectApprovalConfigStep.objects.create(
            config=InvestmentProjectApprovalConfig.objects.create(tenant=self.tenant, is_enabled=True),
            step=1,
            step_type=NOTIFICATION,
            telegram_chat=chat,
        )
        self.client.force_authenticate(self.author)

    def _post(self, url, data, **extra):
        return self.client.post(url, data, format="json", HTTP_HOST=HOST, **extra)

    def _return_payload(self):
        return {
            "date": "2026-04-15",
            "billing_date": "2026-04-01",
            "sum": "500.00",
            "currency": "USD",
            "type": "дивиденды",
            "recipient": "инвестор",
        }

    def test_created_payout(self):
        simulate_autocommit(self)

        response = self._post("/api/investments/returns/", self._return_payload())

        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(response.data["confirmed"])

    def test_payout_created_by_n8n(self):
        simulate_autocommit(self)
        prefix = settings.N8N_INTEGRATION_URL_PREFIX.rstrip("/")

        response = self._post(
            f"{prefix}/investments/returns/portal-create/",
            self._return_payload(),
            HTTP_X_N8N_INTEGRATION_TOKEN=N8N_TOKEN,
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(response.data["confirmed"])

    def test_created_project_investment(self):
        simulate_autocommit(self)

        response = self._post(
            "/api/investments/project-investments/",
            {"date": "2026-04-15", "amount": "1000.00", "currency": "USD", "funding_method": "cash"},
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(response.data["confirmed"])

    def _decide(self, module, url):
        with patch(f"apps.modules.investments.{module}.transaction", SimpleNamespace(atomic=_committing_atomic)):
            response = self._post(url, {"decision": "approved"})
        self.assertEqual(response.status_code, 200, response.content)
        return response.data

    def test_payout_decision(self):
        invest_return = self.make_return()
        approval = self.add_return_approval(invest_return)
        self.add_return_approval(invest_return, step=2, step_type=NOTIFICATION, recipient="-100777")

        data = self._decide("approval_services", f"/api/investments/approvals/{approval.pk}/decision/")

        self.assertTrue(data["invest_return"]["confirmed"])

    def test_project_investment_decision(self):
        project = self.make_project()
        approval = self.add_project_approval(project)
        self.add_project_approval(project, step=2, step_type=NOTIFICATION, recipient="-100777")

        data = self._decide(
            "project_investment_approval_services", f"/api/investments/project-approvals/{approval.pk}/decision/"
        )

        self.assertTrue(data["project_investment"]["confirmed"])
