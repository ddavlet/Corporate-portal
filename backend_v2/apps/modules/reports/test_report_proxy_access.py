from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.response import Response
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()
URLS = ("/api/pnl-data/", "/api/cashflow-data/")
VIEWS = "apps.modules.n8n_integration.views"
SHARED = "app.example.com"


@override_settings(BASE_DOMAIN="example.com", PORTAL_SHARED_HOST=SHARED, ALLOWED_HOSTS=["*"])
class ReportProxyAccessTests(APITestCase):
    """/api/pnl-data/ and /api/cashflow-data/ open to the same people as /api/reports/*."""

    def setUp(self):
        self.tenant = self._tenant("proxyown")
        self.other = self._tenant("proxyother")

    def _tenant(self, subdomain):
        tenant = Tenant.objects.create(name=subdomain, subdomain=subdomain, is_active=True)
        TenantModuleConfig.objects.create(tenant=tenant, module_key="reports", is_enabled=True)
        return tenant

    def _member(self, username, tenant, *, role=None, is_active=True):
        user = User.objects.create_user(username=username, password="x")
        TenantMembership.objects.create(tenant=tenant, user=user, is_active=is_active)
        if role:
            TenantUserRole.objects.create(tenant=tenant, user=user, role=role)
        return user

    def _assert_status(self, user, expected, *, host="proxyown.example.com", company=None):
        headers = {"HTTP_HOST": host}
        if company:
            headers["HTTP_X_TENANT"] = company
        if user:
            headers["HTTP_AUTHORIZATION"] = f"Bearer {RefreshToken.for_user(user).access_token}"
        for url in URLS:
            with (
                self.subTest(url=url),
                patch(f"{VIEWS}._proxy_n8n_json", return_value=Response({"ok": True})) as proxy,
                patch(f"{VIEWS}._pnl_payload_backend_or_proxy", return_value=Response({"ok": True})) as pnl,
            ):
                self.assertEqual(self.client.get(url, **headers).status_code, expected)
                self.assertEqual(proxy.call_count + pnl.call_count, 1 if expected == 200 else 0)

    def test_director_of_the_company_reads_the_reports(self):
        self._assert_status(self._member("own_director", self.tenant, role=TenantUserRole.ROLE_DIRECTOR), 200)

    def test_admin_of_another_company_is_refused(self):
        self._assert_status(self._member("other_admin", self.other, role=TenantUserRole.ROLE_ADMIN), 403)

    def test_member_without_a_report_role_is_refused(self):
        self._assert_status(self._member("no_role", self.tenant), 403)

    def test_deactivated_member_is_refused(self):
        user = self._member("left", self.tenant, role=TenantUserRole.ROLE_DIRECTOR, is_active=False)
        self._assert_status(user, 403)

    def test_disabled_reports_module_is_refused(self):
        TenantModuleConfig.objects.filter(tenant=self.tenant, module_key="reports").update(is_enabled=False)
        self._assert_status(self._member("mod_off", self.tenant, role=TenantUserRole.ROLE_DIRECTOR), 403)

    def test_anonymous_is_refused(self):
        self._assert_status(None, 401)

    def test_investor_reads_only_the_own_company(self):
        self._assert_status(self._member("own_investor", self.tenant, role=TenantUserRole.ROLE_INVESTOR), 200)
        self._assert_status(self._member("other_investor", self.other, role=TenantUserRole.ROLE_INVESTOR), 403)

    def test_shared_host_opens_only_the_own_company(self):
        director = self._member("shared_director", self.tenant, role=TenantUserRole.ROLE_DIRECTOR)
        self._assert_status(director, 200, host=SHARED, company="proxyown")
        self._assert_status(director, 403, host=SHARED, company="proxyother")
        self._assert_status(director, 403, host=SHARED)
