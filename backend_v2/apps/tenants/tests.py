import os
from unittest.mock import patch

import requests
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.client import RequestFactory
from django.http import Http404
from rest_framework.test import APITestCase
from django.contrib.auth import get_user_model
from rest_framework_simplejwt.tokens import RefreshToken

from config.settings import _allowed_hosts_from_env, _portal_shared_host_from_env

from apps.tenants.middleware import (
    RewriteDockerInternalHostMiddleware,
    SharedHostTenantMiddleware,
    TenantSubdomainMiddleware,
)
from apps.tenants import shared_host as sh
from apps.tenants.admin import TenantAdminForm
from apps.tenants.models import (
    Tenant,
    TenantIntegrationConfig,
    TenantMembership,
    TenantModuleConfig,
    TenantUserPreference,
    TenantUserRole,
)

User = get_user_model()


class RewriteDockerInternalHostMiddlewareTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_rewrites_legacy_compose_service_hosts(self):
        def get_response(request):
            return request

        mw = RewriteDockerInternalHostMiddleware(get_response)
        for legacy in ("django_v2:8001", "backend_v2:8001"):
            with self.subTest(legacy=legacy):
                req = self.factory.get("/api/messaging-gateway/webhook/", HTTP_HOST=legacy)
                mw(req)
                self.assertEqual(req.META["HTTP_HOST"], "kolberg-django-v2:8001")

    def test_preserves_normal_hosts(self):
        def get_response(request):
            return request

        mw = RewriteDockerInternalHostMiddleware(get_response)
        req = self.factory.get("/api/health/", HTTP_HOST="acme.example.com")
        mw(req)
        self.assertEqual(req.META["HTTP_HOST"], "acme.example.com")


class TenantAdminFormTests(TestCase):
    def test_mcp_enabled_is_editable_in_admin(self):
        """MCP per company (https://<subdomain>/mcp) is switched by Tenant.mcp_enabled;
        it was missing from the admin, so a tenant could not be enabled from the UI."""
        from django.contrib import admin as django_admin

        tenant = Tenant.objects.create(name="KP", subdomain="kp-admin", is_active=True, mcp_enabled=False)
        form = TenantAdminForm(
            instance=tenant,
            data={
                "name": "KP",
                "subdomain": "kp-admin",
                "is_active": "on",
                "mcp_enabled": "on",
                "telegram_otp_enabled": "",
                "telegram_bot_token": "",
                "telegram_bot_username": "",
                "enabled_modules": ["requests"],
            },
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        tenant.refresh_from_db()
        self.assertTrue(tenant.mcp_enabled)

        model_admin = django_admin.site._registry[Tenant]
        self.assertIn("mcp_enabled", model_admin.fields)
        self.assertIn("mcp_enabled", model_admin.list_display)

    def test_save_commit_false_persists_tenant_before_module_upserts(self):
        form = TenantAdminForm(
            data={
                "name": "Admin Save Tenant",
                "subdomain": "admin-save-tenant",
                "is_active": "on",
                "telegram_otp_enabled": "",
                "telegram_bot_token": "",
                "telegram_bot_username": "adminsavebot",
                "telegram_oidc_client_id": "",
                "telegram_oidc_client_secret": "",
                "telegram_oidc_redirect_uri": "",
                "enabled_modules": ["requests"],
            }
        )
        self.assertTrue(form.is_valid(), form.errors)

        tenant = form.save(commit=False)

        self.assertIsNotNone(tenant.pk)
        self.assertTrue(Tenant.objects.filter(pk=tenant.pk).exists())
        self.assertTrue(
            TenantModuleConfig.objects.filter(tenant=tenant, module_key="requests").exists()
        )

    @patch("apps.tenants.views.requests.post")
    def test_save_syncs_telegram_bot_commands_when_token_set(self, mocked_post):
        mocked_post.return_value.status_code = 200
        mocked_post.return_value.content = b'{"ok": true}'
        mocked_post.return_value.json.return_value = {"ok": True}

        form = TenantAdminForm(
            data={
                "name": "Token Sync Tenant",
                "subdomain": "token-sync-tenant",
                "is_active": "on",
                "telegram_otp_enabled": "",
                "telegram_bot_token": "123456:abcdef",
                "telegram_bot_username": "tokensyncbot",
                "telegram_oidc_client_id": "",
                "telegram_oidc_client_secret": "",
                "telegram_oidc_redirect_uri": "",
                "enabled_modules": ["requests"],
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save(commit=True)

        mocked_post.assert_called_once()
        self.assertEqual(mocked_post.call_args.kwargs["json"]["bot_token"], "123456:abcdef")


    def _form_data(self, subdomain):
        return {
            "name": "Reserved",
            "subdomain": subdomain,
            "is_active": "on",
            "telegram_otp_enabled": "",
            "telegram_bot_token": "",
            "telegram_bot_username": "",
            "enabled_modules": ["requests"],
        }

    def test_rejects_reserved_app_subdomain(self):
        form = TenantAdminForm(data=self._form_data("app"))

        self.assertFalse(form.is_valid())
        self.assertIn("subdomain", form.errors)

    @override_settings(PORTAL_SHARED_HOST="portal.kolberg.uz")
    def test_rejects_first_label_of_shared_host(self):
        form = TenantAdminForm(data=self._form_data("portal"))

        self.assertFalse(form.is_valid())
        self.assertIn("subdomain", form.errors)

    def test_existing_tenant_with_reserved_slug_stays_editable(self):
        tenant = Tenant.objects.create(name="Legacy", subdomain="app", is_active=True)
        form = TenantAdminForm(instance=tenant, data=self._form_data("app"))

        self.assertTrue(form.is_valid(), form.errors)


@override_settings(BASE_DOMAIN="example.com", TENANT_SUBDOMAIN_FALLBACK=True, ALLOWED_HOSTS=["*"])
class TenantSubdomainMiddlewareTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

        self.tenant = Tenant.objects.create(
            name="Acme",
            subdomain="acme",
            is_active=True,
        )

    def test_attaches_tenant_for_known_subdomain(self):
        req = self.factory.get("/api/health/", HTTP_HOST="acme.example.com")

        def get_response(request):
            return request

        mw = TenantSubdomainMiddleware(get_response)
        res = mw(req)

        self.assertTrue(hasattr(res, "tenant"))
        self.assertEqual(res.tenant.id, self.tenant.id)

    def test_404_for_unknown_subdomain(self):
        req = self.factory.get("/api/health/", HTTP_HOST="unknown.example.com")

        def get_response(request):
            return request

        mw = TenantSubdomainMiddleware(get_response)
        with self.assertRaises(Http404):
            mw(req)

    def test_404_when_host_has_no_subdomain(self):
        req = self.factory.get("/api/health/", HTTP_HOST="example.com")

        def get_response(request):
            return request

        mw = TenantSubdomainMiddleware(get_response)
        with self.assertRaises(Http404):
            mw(req)

    def test_skips_tenant_for_messaging_gateway_webhook_on_internal_host(self):
        req = self.factory.post(
            "/api/messaging-gateway/webhook/",
            HTTP_HOST="kolberg_backend_local:8001",
        )

        def get_response(request):
            return request

        mw = TenantSubdomainMiddleware(get_response)
        res = mw(req)
        self.assertFalse(hasattr(res, "tenant"))

    def test_skips_tenant_for_messaging_gateway_events_on_internal_host(self):
        req = self.factory.post(
            "/api/messaging-gateway/events/",
            HTTP_HOST="kolberg_backend_local:8001",
        )

        def get_response(request):
            return request

        mw = TenantSubdomainMiddleware(get_response)
        res = mw(req)
        self.assertFalse(hasattr(res, "tenant"))

    @override_settings(MCP_HTTP_ENABLED=True)
    def test_former_mcp_host_is_unknown_tenant(self):
        """MCP lives on tenant hosts now; api.{BASE_DOMAIN} gets no special treatment."""
        req = self.factory.get("/mcp/login/", HTTP_HOST="api.example.com")

        def get_response(request):
            return request

        mw = TenantSubdomainMiddleware(get_response)
        with self.assertRaises(Http404):
            mw(req)


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class TenantIntegrationConfigApiTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme", subdomain="acme", is_active=True)
        self.admin = User.objects.create_user(username="admin", password="x")
        self.user = User.objects.create_user(username="user", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=self.admin, is_active=True)
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.admin, role=TenantUserRole.ROLE_ADMIN)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.user, role=TenantUserRole.ROLE_REQUESTER)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="requests", is_enabled=True)
        self.url = "/api/tenant-integration-config/"

    def _auth_headers(self, user):
        token = str(RefreshToken.for_user(user).access_token)
        return {"HTTP_HOST": "acme.example.com", "HTTP_AUTHORIZATION": f"Bearer {token}"}

    @patch("apps.tenants.views.requests.post")
    def test_admin_can_put_and_get_integration_config(self, mocked_post):
        mocked_post.return_value.status_code = 200
        mocked_post.return_value.content = b'{"ok": true}'
        mocked_post.return_value.json.return_value = {"ok": True}
        put = self.client.put(
            self.url,
            {
                "telegram_bot_token": "bot-secret",
                "telegram_bot_username": "@acme_login_bot",
                "telegram_oidc_client_id": "123456789",
                "telegram_oidc_client_secret": "oidc-secret",
                "telegram_oidc_redirect_uri": "https://main.kolberg.uz/app/login",
                "requests_file_gateway_token": "secret-3",
            },
            format="json",
            **self._auth_headers(self.admin),
        )
        self.assertEqual(put.status_code, 200, put.content)
        self.assertEqual(put.data["telegram_bot_token"], "********")
        self.assertEqual(put.data["requests_file_gateway_token"], "********")

        cfg = TenantIntegrationConfig.objects.get(tenant=self.tenant)
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.get_telegram_bot_token(), "bot-secret")
        self.assertEqual(self.tenant.telegram_bot_username, "acme_login_bot")
        self.assertEqual(cfg.telegram_oidc_client_id, "123456789")
        self.assertEqual(cfg.get_telegram_oidc_client_secret(), "oidc-secret")
        self.assertEqual(cfg.telegram_oidc_redirect_uri, "https://main.kolberg.uz/app/login")
        self.assertEqual(cfg.get_requests_file_gateway_token(), "secret-3")

        get = self.client.get(self.url, **self._auth_headers(self.admin))
        self.assertEqual(get.status_code, 200, get.content)
        self.assertEqual(get.data["requests_file_gateway_token"], "********")
        self.assertEqual(get.data["telegram_bot_username"], "acme_login_bot")
        self.assertEqual(get.data["telegram_oidc_client_id"], "123456789")
        self.assertEqual(get.data["telegram_oidc_client_secret"], "********")
        self.assertEqual(get.data["telegram_oidc_redirect_uri"], "https://main.kolberg.uz/app/login")
        # Обратная связь и ИИ-чат заявок удалены с портала — полей в API больше нет.
        self.assertNotIn("messaging_gateway_feedback_recipient_id", get.data)
        self.assertNotIn("messaging_gateway_feedback_action", get.data)
        self.assertNotIn("request_ai_chat_webhook_url", get.data)

    @patch("apps.tenants.views.requests.post")
    def test_put_syncs_wallet_balance_commands_when_token_provided(self, mocked_post):
        mocked_post.return_value.status_code = 200
        mocked_post.return_value.content = b'{"ok": true}'
        mocked_post.return_value.json.return_value = {"ok": True}

        res = self.client.put(
            self.url,
            {"telegram_bot_token": "bot-secret"},
            format="json",
            **self._auth_headers(self.admin),
        )
        self.assertEqual(res.status_code, 200, res.content)

        # commands + description + menu button (the latter may be skipped without BASE_DOMAIN)
        self.assertGreaterEqual(mocked_post.call_count, 2)
        call_args = mocked_post.call_args_list[0]
        self.assertEqual(call_args.args[0], "http://tg_gateway:8080/v1/messaging/commands/set")
        sent_commands = {c["command"] for c in call_args.kwargs["json"]["commands"]}
        self.assertEqual(sent_commands, {"bank_ostatki", "cash_ostatki", "card_ostatki"})
        self.assertEqual(call_args.kwargs["json"]["bot_token"], "bot-secret")

    @patch("apps.tenants.views.requests.post")
    def test_put_does_not_sync_commands_when_token_not_provided(self, mocked_post):
        res = self.client.put(
            self.url,
            {"telegram_bot_username": "@acme_login_bot"},
            format="json",
            **self._auth_headers(self.admin),
        )
        self.assertEqual(res.status_code, 200, res.content)
        mocked_post.assert_not_called()

    def test_non_admin_forbidden(self):
        res = self.client.get(self.url, **self._auth_headers(self.user))
        self.assertEqual(res.status_code, 403)

    @patch("apps.tenants.views.requests.get")
    def test_messaging_webhook_info_gateway_network_error_returns_502(self, mocked_get):
        self.tenant.set_telegram_bot_token("123456:token")
        self.tenant.save(update_fields=["telegram_bot_token_enc"])
        mocked_get.side_effect = requests.RequestException("DNS failure")

        res = self.client.post(
            "/api/tenant-integration-config/messaging-webhook/",
            {"action": "info"},
            format="json",
            **self._auth_headers(self.admin),
        )
        self.assertEqual(res.status_code, 502, res.content)
        self.assertIn("DNS failure", str(res.data.get("detail", "")))

    def test_access_matrix_admin_only(self):
        matrix_url = "/api/access-matrix/"

        # Non-admin forbidden
        denied = self.client.get(matrix_url, **self._auth_headers(self.user))
        self.assertEqual(denied.status_code, 403)

        # Admin allowed
        ok = self.client.get(matrix_url, **self._auth_headers(self.admin))
        self.assertEqual(ok.status_code, 200, ok.content)
        self.assertIn("modules", ok.data)
        self.assertIn("role_module_rows", ok.data)
        self.assertIn("users", ok.data)
        usernames = {row["username"] for row in ok.data["users"]}
        self.assertIn("admin", usernames)
        self.assertIn("user", usernames)

        by_role = {row["role"]: row for row in ok.data["role_module_rows"]}
        self.assertTrue(by_role["admin"]["module_access"]["requests"])
        self.assertFalse(by_role["accountant"]["module_access"]["reports"])
        self.assertTrue(by_role["investor"]["module_access"]["investments"])
        self.assertFalse(by_role["director"]["module_access"]["investments"])

    def test_access_matrix_put_requires_admin(self):
        matrix_url = "/api/access-matrix/"
        payload = {
            "assignments": [
                {"user_id": self.user.id, "roles": [TenantUserRole.ROLE_REQUESTER, TenantUserRole.ROLE_APPROVER]},
                {"user_id": self.admin.id, "roles": [TenantUserRole.ROLE_ADMIN]},
            ]
        }
        denied = self.client.put(matrix_url, payload, format="json", **self._auth_headers(self.user))
        self.assertEqual(denied.status_code, 403)

        ok = self.client.put(matrix_url, payload, format="json", **self._auth_headers(self.admin))
        self.assertEqual(ok.status_code, 200, ok.content)
        roles_user = next(row["roles"] for row in ok.data["users"] if row["username"] == "user")
        roles_admin = next(row["roles"] for row in ok.data["users"] if row["username"] == "admin")
        self.assertEqual(sorted(roles_user), sorted(["approver", "requester"]))
        self.assertEqual(roles_admin, ["admin"])

    def test_access_matrix_put_rejects_non_member_user_id(self):
        matrix_url = "/api/access-matrix/"
        outsider = User.objects.create_user(username="outsider", password="x")
        payload = {
            "assignments": [
                {"user_id": self.admin.id, "roles": [TenantUserRole.ROLE_ADMIN]},
                {"user_id": outsider.id, "roles": [TenantUserRole.ROLE_REQUESTER]},
            ]
        }
        res = self.client.put(matrix_url, payload, format="json", **self._auth_headers(self.admin))
        self.assertEqual(res.status_code, 400, res.content)

    def test_access_matrix_put_rejects_removing_last_admin(self):
        matrix_url = "/api/access-matrix/"
        payload = {
            "assignments": [
                {"user_id": self.admin.id, "roles": [TenantUserRole.ROLE_REQUESTER]},
                {"user_id": self.user.id, "roles": [TenantUserRole.ROLE_REQUESTER]},
            ]
        }
        res = self.client.put(matrix_url, payload, format="json", **self._auth_headers(self.admin))
        self.assertEqual(res.status_code, 400, res.content)
        self.assertTrue(
            TenantUserRole.objects.filter(
                tenant=self.tenant, user=self.admin, role=TenantUserRole.ROLE_ADMIN
            ).exists()
        )

    def test_settings_access_flags_for_roles(self):
        url = "/api/settings-access/"

        # requester: no settings
        requester_res = self.client.get(url, **self._auth_headers(self.user))
        self.assertEqual(requester_res.status_code, 200, requester_res.content)
        self.assertEqual(requester_res.data["tenant_name"], self.tenant.name)
        self.assertFalse(requester_res.data["can_open_settings"])
        self.assertFalse(requester_res.data["can_open_admin"])
        self.assertFalse(requester_res.data["can_manage_tenant_settings"])

        director = User.objects.create_user(username="director", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=director, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=director, role=TenantUserRole.ROLE_DIRECTOR)
        director_res = self.client.get(url, **self._auth_headers(director))
        self.assertEqual(director_res.status_code, 200, director_res.content)
        self.assertTrue(director_res.data["can_open_settings"])
        self.assertFalse(director_res.data["can_open_admin"])
        self.assertFalse(director_res.data["can_manage_tenant_settings"])

        admin_res = self.client.get(url, **self._auth_headers(self.admin))
        self.assertEqual(admin_res.status_code, 200, admin_res.content)
        self.assertTrue(admin_res.data["can_open_settings"])
        self.assertTrue(admin_res.data["can_open_admin"])
        self.assertTrue(admin_res.data["can_manage_tenant_settings"])

    def test_investor_gets_only_reports_effective_access(self):
        investor = User.objects.create_user(username="investor", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=investor, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=investor, role=TenantUserRole.ROLE_INVESTOR)
        TenantModuleConfig.objects.update_or_create(
            tenant=self.tenant, module_key="reports", defaults={"is_enabled": True}
        )
        TenantModuleConfig.objects.update_or_create(
            tenant=self.tenant, module_key="requests", defaults={"is_enabled": True}
        )

        catalog = self.client.get("/api/modules/", **self._auth_headers(investor))
        self.assertEqual(catalog.status_code, 200, catalog.content)
        by_key = {row["module_key"]: row for row in catalog.data["modules"]}
        self.assertTrue(by_key["reports"]["effective_enabled"])
        self.assertFalse(by_key["requests"]["effective_enabled"])

    def test_investor_cannot_open_admin_or_settings_endpoints(self):
        investor = User.objects.create_user(username="investor2", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=investor, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=investor, role=TenantUserRole.ROLE_INVESTOR)

        settings_res = self.client.get("/api/settings-access/", **self._auth_headers(investor))
        self.assertEqual(settings_res.status_code, 200, settings_res.content)
        self.assertFalse(settings_res.data["can_open_settings"])
        self.assertFalse(settings_res.data["can_open_admin"])

        admin_res = self.client.get("/api/access-matrix/", **self._auth_headers(investor))
        self.assertEqual(admin_res.status_code, 403)

    def test_investor_can_reach_reports_but_not_requests_module(self):
        investor = User.objects.create_user(username="investor3", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=investor, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=investor, role=TenantUserRole.ROLE_INVESTOR)
        TenantModuleConfig.objects.update_or_create(
            tenant=self.tenant, module_key="reports", defaults={"is_enabled": True}
        )
        TenantModuleConfig.objects.update_or_create(
            tenant=self.tenant, module_key="requests", defaults={"is_enabled": True}
        )

        reports_res = self.client.get("/api/reports/pnl/", **self._auth_headers(investor))
        self.assertNotEqual(reports_res.status_code, 403)

        requests_res = self.client.get("/api/requests/", **self._auth_headers(investor))
        self.assertEqual(requests_res.status_code, 403)

    def test_accountant_and_cashier_cannot_access_reports_module(self):
        TenantModuleConfig.objects.update_or_create(
            tenant=self.tenant, module_key="reports", defaults={"is_enabled": True}
        )
        for role, username in (
            (TenantUserRole.ROLE_ACCOUNTANT, "solo_acc"),
            (TenantUserRole.ROLE_CASHIER, "solo_cash"),
        ):
            user = User.objects.create_user(username=username, password="x")
            TenantMembership.objects.create(tenant=self.tenant, user=user, is_active=True)
            TenantUserRole.objects.create(tenant=self.tenant, user=user, role=role)

            catalog = self.client.get("/api/modules/", **self._auth_headers(user))
            self.assertEqual(catalog.status_code, 200, catalog.content)
            by_key = {row["module_key"]: row for row in catalog.data["modules"]}
            self.assertTrue(by_key["reports"]["tenant_enabled"])
            self.assertFalse(by_key["reports"]["user_allowed"])
            self.assertFalse(by_key["reports"]["effective_enabled"])

            reports_res = self.client.get("/api/reports/pnl/", **self._auth_headers(user))
            self.assertEqual(reports_res.status_code, 403)


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class TenantCashExpenseIdFormatApiTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme", subdomain="cashfmt", is_active=True)
        self.director = User.objects.create_user(username="cashfmt-dir", password="x")
        self.accountant = User.objects.create_user(username="cashfmt-acc", password="x")
        self.requester = User.objects.create_user(username="cashfmt-req", password="x")
        for u in (self.director, self.accountant, self.requester):
            TenantMembership.objects.create(tenant=self.tenant, user=u, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.director, role=TenantUserRole.ROLE_DIRECTOR)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.accountant, role=TenantUserRole.ROLE_ACCOUNTANT)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.requester, role=TenantUserRole.ROLE_REQUESTER)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="wallets", is_enabled=True)
        self.url = "/api/tenant/cash-expense-id-format/"
        self.host_hdr = {"HTTP_HOST": "cashfmt.example.com"}

    def _auth(self, user):
        token = str(RefreshToken.for_user(user).access_token)
        return {**self.host_hdr, "HTTP_AUTHORIZATION": f"Bearer {token}"}

    def test_director_gets_defaults_and_can_set_pad_without_prefix(self):
        g = self.client.get(self.url, **self._auth(self.director))
        self.assertEqual(g.status_code, 200, g.content)
        self.assertEqual(g.data["cash_expense_external_id_prefix"], "1-")
        self.assertEqual(g.data["cash_expense_external_id_digit_width"], 9)

        p = self.client.put(
            self.url,
            {"cash_expense_external_id_prefix": "", "cash_expense_external_id_digit_width": 11},
            format="json",
            **self._auth(self.director),
        )
        self.assertEqual(p.status_code, 200, p.content)
        self.assertEqual(p.data["cash_expense_external_id_prefix"], "")
        self.assertEqual(p.data["cash_expense_external_id_digit_width"], 11)
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.cash_expense_external_id_prefix, "")
        self.assertEqual(self.tenant.cash_expense_external_id_digit_width, 11)

    def test_accountant_can_update(self):
        p = self.client.put(
            self.url,
            {"cash_expense_external_id_prefix": "X-", "cash_expense_external_id_digit_width": 6},
            format="json",
            **self._auth(self.accountant),
        )
        self.assertEqual(p.status_code, 200, p.content)
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.cash_expense_external_id_prefix, "X-")
        self.assertEqual(self.tenant.cash_expense_external_id_digit_width, 6)

    def test_requester_forbidden(self):
        r = self.client.get(self.url, **self._auth(self.requester))
        self.assertEqual(r.status_code, 403)


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class TenantPayrollDocIdFormatApiTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme", subdomain="payfmt", is_active=True)
        self.director = User.objects.create_user(username="payfmt-dir", password="x")
        self.requester = User.objects.create_user(username="payfmt-req", password="x")
        for u in (self.director, self.requester):
            TenantMembership.objects.create(tenant=self.tenant, user=u, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.director, role=TenantUserRole.ROLE_DIRECTOR)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.requester, role=TenantUserRole.ROLE_REQUESTER)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="payroll", is_enabled=True)
        self.url = "/api/tenant/payroll-doc-id-format/"
        self.host_hdr = {"HTTP_HOST": "payfmt.example.com"}

    def _auth(self, user):
        token = str(RefreshToken.for_user(user).access_token)
        return {**self.host_hdr, "HTTP_AUTHORIZATION": f"Bearer {token}"}

    def test_director_gets_defaults_and_can_update(self):
        g = self.client.get(self.url, **self._auth(self.director))
        self.assertEqual(g.status_code, 200, g.content)
        self.assertEqual(g.data["payroll_doc_id_prefix"], "1-")
        self.assertEqual(g.data["payroll_doc_id_digit_width"], 9)

        p = self.client.put(
            self.url,
            {"payroll_doc_id_prefix": "Z-", "payroll_doc_id_digit_width": 8},
            format="json",
            **self._auth(self.director),
        )
        self.assertEqual(p.status_code, 200, p.content)
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.payroll_doc_id_prefix, "Z-")
        self.assertEqual(self.tenant.payroll_doc_id_digit_width, 8)

    def test_requester_forbidden(self):
        r = self.client.get(self.url, **self._auth(self.requester))
        self.assertEqual(r.status_code, 403)


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class TenantPayrollSettingsApiTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme", subdomain="paysettings", is_active=True)
        self.director = User.objects.create_user(username="paysettings-dir", password="x")
        self.requester = User.objects.create_user(username="paysettings-req", password="x")
        for u in (self.director, self.requester):
            TenantMembership.objects.create(tenant=self.tenant, user=u, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.director, role=TenantUserRole.ROLE_DIRECTOR)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.requester, role=TenantUserRole.ROLE_REQUESTER)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="payroll", is_enabled=True)
        self.url = "/api/tenant/payroll-settings/"
        self.host_hdr = {"HTTP_HOST": "paysettings.example.com"}

    def _auth(self, user):
        token = str(RefreshToken.for_user(user).access_token)
        return {**self.host_hdr, "HTTP_AUTHORIZATION": f"Bearer {token}"}

    def test_director_gets_default_false_and_can_enable(self):
        g = self.client.get(self.url, **self._auth(self.director))
        self.assertEqual(g.status_code, 200, g.content)
        self.assertFalse(g.data["create_payment_request_on_payroll_accrual"])

        p = self.client.put(
            self.url,
            {"create_payment_request_on_payroll_accrual": True},
            format="json",
            **self._auth(self.director),
        )
        self.assertEqual(p.status_code, 200, p.content)
        self.tenant.refresh_from_db()
        self.assertTrue(self.tenant.create_payment_request_on_payroll_accrual)

    def test_requester_forbidden(self):
        r = self.client.get(self.url, **self._auth(self.requester))
        self.assertEqual(r.status_code, 403)


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class UserPreferencesApiTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme", subdomain="acme", is_active=True)
        self.other_tenant = Tenant.objects.create(name="Beta", subdomain="beta", is_active=True)
        self.user = User.objects.create_user(username="prefs_user", password="x")
        self.other_user = User.objects.create_user(username="prefs_other", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, is_active=True)
        TenantMembership.objects.create(tenant=self.tenant, user=self.other_user, is_active=True)
        TenantMembership.objects.create(tenant=self.other_tenant, user=self.user, is_active=True)
        self.bulk_url = "/api/user-preferences/"
        self.single_url = "/api/user-preferences/dashboard.widgets.v1/"

    def _auth_headers(self, user, host="acme.example.com"):
        token = str(RefreshToken.for_user(user).access_token)
        return {"HTTP_HOST": host, "HTTP_AUTHORIZATION": f"Bearer {token}"}

    def test_upsert_and_isolation_by_tenant_and_user(self):
        put = self.client.put(
            self.single_url,
            {"value": {"pendingApprovals": False, "incomeBreakdown": True}},
            format="json",
            **self._auth_headers(self.user),
        )
        self.assertEqual(put.status_code, 200, put.content)
        self.assertEqual(put.data["key"], "dashboard.widgets.v1")

        row = TenantUserPreference.objects.get(
            tenant=self.tenant,
            user=self.user,
            key="dashboard.widgets.v1",
        )
        self.assertEqual(row.value["pendingApprovals"], False)

        TenantUserPreference.objects.create(
            tenant=self.tenant,
            user=self.other_user,
            key="dashboard.widgets.v1",
            value={"pendingApprovals": True},
        )
        TenantUserPreference.objects.create(
            tenant=self.other_tenant,
            user=self.user,
            key="dashboard.widgets.v1",
            value={"pendingApprovals": True},
        )

        acme_get = self.client.get(
            f"{self.bulk_url}?keys=dashboard.widgets.v1",
            **self._auth_headers(self.user, host="acme.example.com"),
        )
        self.assertEqual(acme_get.status_code, 200, acme_get.content)
        self.assertEqual(len(acme_get.data["items"]), 1)
        self.assertEqual(acme_get.data["items"][0]["value"]["pendingApprovals"], False)

        beta_get = self.client.get(
            f"{self.bulk_url}?keys=dashboard.widgets.v1",
            **self._auth_headers(self.user, host="beta.example.com"),
        )
        self.assertEqual(beta_get.status_code, 200, beta_get.content)
        self.assertEqual(len(beta_get.data["items"]), 1)
        self.assertEqual(beta_get.data["items"][0]["value"]["pendingApprovals"], True)

    def test_forbidden_without_membership(self):
        stranger = User.objects.create_user(username="stranger", password="x")
        denied = self.client.get(
            f"{self.bulk_url}?keys=dashboard.widgets.v1",
            **self._auth_headers(stranger, host="acme.example.com"),
        )
        self.assertEqual(denied.status_code, 403, denied.content)


class AllowedHostsEnvTests(SimpleTestCase):
    """Internal Docker callbacks; ALLOWED_HOSTS must allow legacy and RFC-valid alias names."""

    def test_empty_env_defaults_to_wildcard(self):
        with patch.dict(os.environ, {"DJANGO_ALLOWED_HOSTS": ""}, clear=False):
            self.assertEqual(_allowed_hosts_from_env(), ["*"])

    def test_wildcard_entry_skips_internal_merge(self):
        with patch.dict(os.environ, {"DJANGO_ALLOWED_HOSTS": "example.com,*"}, clear=False):
            self.assertEqual(_allowed_hosts_from_env(), ["example.com", "*"])

    def test_restricted_list_includes_docker_backend_service_names(self):
        with patch.dict(
            os.environ,
            {"DJANGO_ALLOWED_HOSTS": "neuron.kolberg.uz,main.kolberg.uz"},
            clear=False,
        ):
            got = _allowed_hosts_from_env()
            self.assertEqual(got[:2], ["neuron.kolberg.uz", "main.kolberg.uz"])
            self.assertIn("django_v2", got)
            self.assertIn("backend_v2", got)
            self.assertIn("kolberg-django-v2", got)

    def test_restricted_list_includes_shared_portal_host(self):
        with patch.dict(
            os.environ,
            {"DJANGO_ALLOWED_HOSTS": "neuron.kolberg.uz", "PORTAL_SHARED_HOST": " App.Kolberg.uz:443 "},
            clear=False,
        ):
            got = _allowed_hosts_from_env()
        self.assertEqual(got[0], "neuron.kolberg.uz")
        self.assertIn("app.kolberg.uz", got)

    def test_empty_shared_host_adds_nothing(self):
        with patch.dict(
            os.environ, {"DJANGO_ALLOWED_HOSTS": "neuron.kolberg.uz", "PORTAL_SHARED_HOST": ""}, clear=False
        ):
            got = _allowed_hosts_from_env()
        self.assertEqual(got, ["neuron.kolberg.uz", "django_v2", "backend_v2", "kolberg-django-v2"])

    def test_wildcard_stays_wildcard_with_shared_host(self):
        with patch.dict(os.environ, {"DJANGO_ALLOWED_HOSTS": "", "PORTAL_SHARED_HOST": "app.kolberg.uz"}, clear=False):
            self.assertEqual(_allowed_hosts_from_env(), ["*"])

    def test_shared_host_written_as_url_gives_its_host(self):
        for raw in ("https://App.Kolberg.uz", "https://app.kolberg.uz:443/", "app.kolberg.uz/app", "http://app.kolberg.uz/x"):
            with self.subTest(raw=raw), patch.dict(
                os.environ, {"DJANGO_ALLOWED_HOSTS": "neuron.kolberg.uz", "PORTAL_SHARED_HOST": raw}, clear=False
            ):
                self.assertEqual(_portal_shared_host_from_env(), "app.kolberg.uz")
                got = _allowed_hosts_from_env()
                self.assertIn("app.kolberg.uz", got)
                self.assertNotIn("https", got)
                self.assertNotIn("http", got)

    def test_shared_host_url_without_host_disables_mode(self):
        with patch.dict(os.environ, {"PORTAL_SHARED_HOST": "https://"}, clear=False):
            self.assertEqual(_portal_shared_host_from_env(), "")


class SyncTelegramBotCommandsCommandTests(TestCase):
    def setUp(self):
        self.tenant_with_bot = Tenant.objects.create(name="Acme", subdomain="acme-cmd", is_active=True)
        self.tenant_with_bot.set_telegram_bot_token("123456:abcdef")
        self.tenant_with_bot.save(update_fields=["telegram_bot_token_enc"])
        self.tenant_without_bot = Tenant.objects.create(name="NoBot", subdomain="nobot-cmd", is_active=True)

    @patch("apps.tenants.views.requests.post")
    def test_syncs_only_tenants_with_configured_bot(self, mocked_post):
        from io import StringIO

        from django.core.management import call_command

        mocked_post.return_value.status_code = 200
        mocked_post.return_value.content = b'{"ok": true}'
        mocked_post.return_value.json.return_value = {"ok": True}

        out = StringIO()
        call_command("sync_telegram_bot_commands", stdout=out)

        mocked_post.assert_called_once()
        self.assertEqual(mocked_post.call_args.kwargs["json"]["bot_token"], "123456:abcdef")
        self.assertIn("acme-cmd", out.getvalue())
        self.assertNotIn("nobot-cmd", out.getvalue())

    @patch("apps.tenants.views.requests.post")
    def test_tenant_filter_targets_single_tenant(self, mocked_post):
        from django.core.management import call_command

        mocked_post.return_value.status_code = 200
        mocked_post.return_value.content = b'{"ok": true}'
        mocked_post.return_value.json.return_value = {"ok": True}

        call_command("sync_telegram_bot_commands", tenant=self.tenant_with_bot.pk)

        mocked_post.assert_called_once()



@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class SharedHostHelpersTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _req(self, host, path="/api/requests/"):
        return self.factory.get(path, HTTP_HOST=host)

    @override_settings(PORTAL_SHARED_HOST="")
    def test_empty_setting_disables_everything(self):
        self.assertEqual(sh.shared_host(), "")
        self.assertFalse(sh.is_shared_host(self._req("app.example.com")))
        self.assertEqual(sh.reserved_subdomains(), frozenset({"app"}))

    @override_settings(PORTAL_SHARED_HOST="app.example.com")
    def test_port_and_case_are_ignored(self):
        self.assertTrue(sh.is_shared_host(self._req("APP.Example.com:8443")))

    @override_settings(PORTAL_SHARED_HOST="portal.other.org")
    def test_host_outside_base_domain(self):
        self.assertTrue(sh.is_shared_host(self._req("portal.other.org")))
        self.assertFalse(sh.is_shared_host(self._req("app.example.com")))
        self.assertEqual(sh.reserved_subdomains(), frozenset({"app", "portal"}))

    @override_settings(PORTAL_SHARED_HOST="app.example.com")
    def test_exact_match_only(self):
        for host in ("x.app.example.com", "app.example.com.evil.org", "acme.example.com", "example.com"):
            with self.subTest(host=host):
                self.assertFalse(sh.is_shared_host(self._req(host)))

    def test_excluded_and_tenantless_paths(self):
        for path in (
            "/api/messaging-gateway/webhook/",
            "/api/messaging-gateway/events/",
            "/api/admin/",
            "/mcp",
            "/mcp/login/",
            "/.well-known/oauth-authorization-server",
            "/api/n8n/vendors/",
        ):
            with self.subTest(path=path):
                self.assertTrue(sh.is_excluded_path(path))
        for path in (
            "/api/messaging-gateway/chats/",
            "/api/messaging-gateway/bot-setup/",
            "/api/requests/",
            "/api/mcpx/",
            "/api/administrator/",
        ):
            with self.subTest(path=path):
                self.assertFalse(sh.is_excluded_path(path))
        for path in (
            "/api/auth/token/",
            "/api/me/companies/",
            "/api/notifications/action-items/all/",
            "/api/portal/config/",
        ):
            with self.subTest(path=path):
                self.assertTrue(sh.is_tenantless_path(path))
        for path in (
            "/api/notifications/action-items/",
            "/api/investments/",
            "/api/investments/public/payout-schedule/x/",
            "/api/requests/",
        ):
            with self.subTest(path=path):
                self.assertFalse(sh.is_tenantless_path(path))

    def test_excluded_prefix_requires_path_boundary(self):
        for path in ("/mcpx", "/api/adminx/", "/.well-knownx", "/api/messaging-gateway/webhooks/"):
            with self.subTest(path=path):
                self.assertFalse(sh.is_excluded_path(path))
        self.assertFalse(sh.is_excluded_path(""))

    def test_resolve_member_tenant(self):
        user = User.objects.create_user(username="sh-helper", password="x")
        active = Tenant.objects.create(name="A", subdomain="sh-active", is_active=True)
        inactive = Tenant.objects.create(name="B", subdomain="sh-inactive", is_active=False)
        left = Tenant.objects.create(name="C", subdomain="sh-left", is_active=True)
        Tenant.objects.create(name="D", subdomain="sh-foreign", is_active=True)
        TenantMembership.objects.create(tenant=active, user=user, is_active=True)
        TenantMembership.objects.create(tenant=inactive, user=user, is_active=True)
        TenantMembership.objects.create(tenant=left, user=user, is_active=False)

        cases = (("SH-Active", active), ("sh-inactive", None), ("sh-left", None), ("sh-foreign", None))
        for subdomain, expected in cases:
            with self.subTest(subdomain=subdomain), self.assertNumQueries(1):
                self.assertEqual(sh.resolve_member_tenant(subdomain=subdomain, user=user), expected)

    def test_member_tenants(self):
        user = User.objects.create_user(username="sh-members", password="x")
        beta = Tenant.objects.create(name="Beta", subdomain="sh-m-beta", is_active=True)
        alpha = Tenant.objects.create(name="Alpha", subdomain="sh-m-alpha", is_active=True)
        inactive = Tenant.objects.create(name="Inactive", subdomain="sh-m-inactive", is_active=False)
        left = Tenant.objects.create(name="Left", subdomain="sh-m-left", is_active=True)
        Tenant.objects.create(name="Foreign", subdomain="sh-m-foreign", is_active=True)
        for tenant in (beta, alpha, inactive):
            TenantMembership.objects.create(tenant=tenant, user=user, is_active=True)
        TenantMembership.objects.create(tenant=left, user=user, is_active=False)

        self.assertEqual(list(sh.member_tenants(user=user)), [alpha, beta])

    @override_settings(PORTAL_SHARED_HOST="portal.example.com")
    def test_reserved_tenants_in_use(self):
        Tenant.objects.create(name="Portal", subdomain="portal", is_active=True)
        Tenant.objects.create(name="App", subdomain="app", is_active=True)
        Tenant.objects.create(name="Off", subdomain="sh-off", is_active=False)

        self.assertEqual(sh.reserved_tenants_in_use(), ["app", "portal"])

    def test_validate_subdomain_not_reserved(self):
        from django.core.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            sh.validate_subdomain_not_reserved("App")
        sh.validate_subdomain_not_reserved("acme")


@override_settings(BASE_DOMAIN="example.com", PORTAL_SHARED_HOST="app.example.com", ALLOWED_HOSTS=["*"])
class SharedHostTenantMiddlewareTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.lemonfit = Tenant.objects.create(name="Lemonfit", subdomain="lemonfit", is_active=True)
        Tenant.objects.create(name="Lemonaqua", subdomain="lemonaqua", is_active=True)
        self.mw = SharedHostTenantMiddleware(lambda request: request)

    def _call(self, path, host="app.example.com", **headers):
        return self.mw(self.factory.get(path, HTTP_HOST=host, **headers))

    @override_settings(PORTAL_SHARED_HOST="")
    def test_empty_setting_keeps_unknown_tenant_404(self):
        with self.assertRaises(Http404):
            self._call("/api/requests/", HTTP_X_TENANT="lemonfit")

    def test_shared_host_keeps_header_without_tenant(self):
        res = self._call("/api/requests/", HTTP_X_TENANT=" LemonFit ")

        self.assertIsNone(res.tenant)
        self.assertTrue(res.portal_shared_host)
        self.assertEqual(res.tenant_header, "lemonfit")

    def test_auth_token_path_passes_without_header(self):
        res = self._call("/api/auth/token/")

        self.assertIsNone(res.tenant)
        self.assertEqual(res.tenant_header, "")

    def test_integration_paths_are_unknown_tenant(self):
        for path in ("/api/admin/", "/mcp", "/mcp/token", "/.well-known/oauth-x"):
            with self.subTest(path=path), self.assertRaises(Http404):
                self._call(path, HTTP_X_TENANT="lemonfit")

    def test_mcp_login_passes_without_tenant_and_ignores_header(self):
        for path in ("/mcp/login/", "/mcp/login"):
            with self.subTest(path=path):
                res = self._call(path, HTTP_X_TENANT="lemonfit")
                self.assertIsNone(res.tenant)
                self.assertTrue(res.portal_shared_host)
                self.assertEqual(res.tenant_header, "")

    def test_mcp_login_on_tenant_host_resolves_tenant_as_before(self):
        res = self._call("/mcp/login/", host="lemonfit.example.com")
        self.assertEqual(res.tenant, self.lemonfit)
        self.assertFalse(getattr(res, "portal_shared_host", False))

    def test_reserved_tenant_is_never_resolved_by_shared_host_name(self):
        Tenant.objects.create(name="App", subdomain="app", is_active=True)

        with self.assertLogs("apps.tenants.middleware", level="ERROR"), self.assertRaises(Http404):
            self._call("/api/admin/")
        res = self._call("/api/requests/")
        self.assertIsNone(res.tenant)

    def test_reserved_tenant_error_is_logged_once_per_process(self):
        Tenant.objects.create(name="App", subdomain="app", is_active=True)

        with self.assertLogs("apps.tenants.middleware", level="ERROR") as logs:
            self._call("/api/requests/")
        self.assertEqual(len(logs.output), 1)
        with self.assertNoLogs("apps.tenants.middleware", level="ERROR"):
            self._call("/api/requests/")

    def test_webhook_passes_without_tenant(self):
        for path in ("/api/messaging-gateway/webhook/", "/api/messaging-gateway/events/"):
            with self.subTest(path=path):
                res = self._call(path, HTTP_X_TENANT="lemonfit")
                self.assertFalse(hasattr(res, "tenant"))

    def test_telegram_chats_use_header_branch(self):
        for path in ("/api/messaging-gateway/chats/", "/api/messaging-gateway/bot-setup/"):
            with self.subTest(path=path):
                res = self._call(path, HTTP_X_TENANT="lemonfit")
                self.assertIsNone(res.tenant)
                self.assertEqual(res.tenant_header, "lemonfit")

    def test_subdomain_ignores_mismatching_header_with_one_warning(self):  # crit. 6
        with self.assertLogs("apps.tenants.middleware", level="WARNING") as logs:
            res = self._call("/api/requests/", host="lemonfit.example.com", HTTP_X_TENANT="lemonaqua")

        self.assertEqual(res.tenant, self.lemonfit)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("header='lemonaqua'", logs.output[0])

    def test_logged_header_is_clipped_and_quoted(self):
        with self.assertLogs("apps.tenants.middleware", level="WARNING") as logs:
            self._call("/api/requests/", host="lemonfit.example.com", HTTP_X_TENANT="x" * 500)

        self.assertIn("header='" + "x" * 64 + "'", logs.output[0])
        self.assertNotIn("x" * 65, logs.output[0])

    @override_settings(PORTAL_SHARED_HOST="")
    def test_mode_off_does_not_log_header(self):
        with self.assertNoLogs("apps.tenants.middleware", level="WARNING"):
            res = self._call("/api/requests/", host="lemonfit.example.com", HTTP_X_TENANT="lemonaqua")

        self.assertEqual(res.tenant, self.lemonfit)

    def test_subdomain_with_matching_header_does_not_warn(self):
        with self.assertNoLogs("apps.tenants.middleware", level="WARNING"):
            res = self._call("/api/requests/", host="lemonfit.example.com", HTTP_X_TENANT="lemonfit")

        self.assertEqual(res.tenant, self.lemonfit)
        self.assertFalse(hasattr(res, "portal_shared_host"))


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class ReservedSubdomainCheckTests(TestCase):
    def _run(self):
        from apps.tenants.checks import check_reserved_subdomains_unused

        return check_reserved_subdomains_unused()

    def test_no_warning_without_reserved_tenant(self):
        Tenant.objects.create(name="Acme", subdomain="acme-check", is_active=True)

        self.assertEqual(self._run(), [])

    @override_settings(PORTAL_SHARED_HOST="portal.example.com")
    def test_warns_about_active_tenant_with_reserved_slug(self):
        Tenant.objects.create(name="Portal", subdomain="portal", is_active=True)
        Tenant.objects.create(name="App", subdomain="app", is_active=False)

        warnings = self._run()

        self.assertEqual([w.id for w in warnings], ["tenants.W001"])
        self.assertIn("portal", warnings[0].msg)
        self.assertNotIn("app", warnings[0].msg.split(":")[-1])
