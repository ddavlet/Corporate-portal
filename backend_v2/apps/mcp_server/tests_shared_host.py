"""MCP on the shared portal host (PORTAL_SHARED_HOST, app.kolberg.uz): one connector, the
company chosen per tool call. Tenant hosts must keep working exactly as before."""

from contextlib import contextmanager
from decimal import Decimal
from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APITestCase

from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()

SHARED = "app.kolberg.uz"
SHARED_BASE = f"https://{SHARED}/mcp"
_REDIRECT = "https://claude.ai/api/mcp/auth_callback"
_SIGN_SALT = "mcp-oauth-authorize"

_SHARED_SETTINGS = dict(
    MCP_HTTP_ENABLED=True,
    MCP_SHARED_HOST_ENABLED=True,
    BASE_DOMAIN="kolberg.uz",
    PORTAL_SHARED_HOST=SHARED,
    MCP_ALLOWED_ORIGINS=["https://claude.ai"],
    ALLOWED_HOSTS=[".kolberg.uz"],
)


def _tenant(subdomain, *, name=None, modules=(), mcp_enabled=True, is_active=True, otp=False):
    tenant = Tenant.objects.create(
        name=name or subdomain, subdomain=subdomain, is_active=is_active, mcp_enabled=mcp_enabled,
        telegram_otp_enabled=otp,
    )
    for key in modules:
        TenantModuleConfig.objects.create(tenant=tenant, module_key=key, is_enabled=True)
    return tenant


def _member(user, tenant, *roles, active=True):
    TenantMembership.objects.create(user=user, tenant=tenant, is_active=active)
    for role in roles:
        TenantUserRole.objects.create(tenant=tenant, user=user, role=role)


def _user_token(user):
    from apps.mcp_server.oauth.tokens import mcp_user_jwt_pair_for_user

    _, access = mcp_user_jwt_pair_for_user(user)
    return str(access)


def _tenant_token(user, tenant_id):
    from apps.mcp_server.oauth.tokens import mcp_jwt_pair_for_user

    _, access = mcp_jwt_pair_for_user(user, tenant_id)
    return str(access)


def _bind_tenant(tenant):
    from apps.mcp_server.tenant_context import McpTenant, set_current_tenant

    return set_current_tenant(McpTenant(id=tenant.id, subdomain=tenant.subdomain, name=tenant.name))


@contextmanager
def _shared_mode():
    from apps.mcp_server.tenant_context import reset_shared_host, set_shared_host

    token = set_shared_host()
    try:
        yield
    finally:
        reset_shared_host(token)


def _reset_context():
    from apps.mcp_server.auth import set_request_token
    from apps.mcp_server.tenant_context import set_current_tenant

    set_current_tenant(None)
    set_request_token("")


def _text(result):
    return "".join(getattr(c, "text", "") for c in result.content)


def _signed(tenant_id, redirect_uri=_REDIRECT):
    from django.core import signing

    return signing.dumps(
        {"client_id": "c1", "redirect_uri": redirect_uri, "redirect_uri_provided_explicitly": True,
         "code_challenge": "A" * 43, "state": "st", "scopes": ["mcp"], "tenant_id": tenant_id},
        salt=_SIGN_SALT,
    )


# ---------------------------------------------------------------------------
# Step 1 — the portal API refuses user-scoped MCP tokens
# ---------------------------------------------------------------------------


@override_settings(BASE_DOMAIN="example.com", PORTAL_SHARED_HOST="app.example.com", ALLOWED_HOSTS=["*"])
class PortalRejectsMcpUserTokenTests(APITestCase):
    def setUp(self):
        self.tenant = _tenant("acme")
        self.user = User.objects.create_user(username="portal-mcp-user", password="pass12345")
        _member(self.user, self.tenant)

    def _companies(self, host, access):
        return self.client.get("/api/me/companies/", HTTP_HOST=host, HTTP_AUTHORIZATION=f"Bearer {access}")

    def test_user_token_rejected_on_tenant_and_shared_host(self):
        token = _user_token(self.user)
        for host in ("acme.example.com", "app.example.com"):
            with self.subTest(host=host):
                self.assertEqual(self._companies(host, token).status_code, 401)

    def test_tenant_token_rejected_on_both_hosts(self):
        token = _tenant_token(self.user, self.tenant.id)
        for host in ("acme.example.com", "app.example.com"):
            with self.subTest(host=host):
                self.assertEqual(self._companies(host, token).status_code, 401)

    def test_portal_token_still_accepted(self):
        from rest_framework_simplejwt.tokens import AccessToken

        token = str(AccessToken.for_user(self.user))
        for host in ("acme.example.com", "app.example.com"):
            with self.subTest(host=host):
                self.assertEqual(self._companies(host, token).status_code, 200)

    def test_user_scope_refresh_refused(self):
        from apps.mcp_server.oauth.tokens import mcp_user_jwt_pair_for_user

        refresh, _ = mcp_user_jwt_pair_for_user(self.user)
        res = self.client.post(
            "/api/auth/token/refresh/", {"refresh": str(refresh)}, format="json", HTTP_HOST="acme.example.com"
        )
        self.assertEqual(res.status_code, 401)
        self.assertNotIn("refresh", res.data)
        self.assertNotIn("access", res.data)

    def test_is_mcp_token_by_kind(self):
        from rest_framework_simplejwt.tokens import AccessToken
        from apps.accounts.authentication import is_mcp_token

        self.assertTrue(is_mcp_token(AccessToken(_user_token(self.user))))
        self.assertTrue(is_mcp_token(AccessToken(_tenant_token(self.user, self.tenant.id))))
        self.assertFalse(is_mcp_token(AccessToken.for_user(self.user)))


# ---------------------------------------------------------------------------
# Step 2 — shared-host mode helpers and the single company resolution point
# ---------------------------------------------------------------------------


class CompanyResolutionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="cr-user")
        self.a = _tenant("cr-a", name="Alpha")
        self.b = _tenant("cr-b", name="Beta")
        self.off = _tenant("cr-off", name="Off", mcp_enabled=False)
        self.inactive = _tenant("cr-inact", name="Inactive", is_active=False)
        self.left = _tenant("cr-left", name="Left")
        self.foreign = _tenant("cr-foreign", name="Foreign")
        for tenant in (self.b, self.a, self.off, self.inactive):
            _member(self.user, tenant)
        _member(self.user, self.left, active=False)

    def test_available_companies_only_active_mcp_memberships_by_name(self):
        from apps.mcp_server.companies import available_companies

        self.assertEqual([c.subdomain for c in available_companies(self.user.id)], ["cr-a", "cr-b"])

    def test_company_required_when_several(self):
        from apps.mcp_server.companies import resolve_call_company

        for blank in (None, "", "  "):
            with self.subTest(company=blank), self.assertRaisesRegex(
                PermissionError, "^company is required: one of cr-a, cr-b$"
            ):
                resolve_call_company(self.user.id, blank)

    def test_single_company_is_used_without_argument(self):
        from apps.mcp_server.companies import resolve_call_company

        solo = User.objects.create_user(username="cr-solo")
        _member(solo, self.b)
        _member(solo, self.off)
        self.assertEqual(resolve_call_company(solo.id, None).id, self.b.id)
        self.assertEqual(resolve_call_company(solo.id, "").id, self.b.id)

    def test_pick_by_subdomain_any_case_and_by_id(self):
        from apps.mcp_server.companies import resolve_call_company

        for value in ("cr-a", "CR-A", " Cr-A ", self.a.id, str(self.a.id)):
            with self.subTest(company=value):
                self.assertEqual(resolve_call_company(self.user.id, value).id, self.a.id)

    def test_digit_subdomain_wins_over_id_of_another_company(self):
        from apps.mcp_server.companies import resolve_call_company

        # "Zeta" sorts after "Alpha": by name order alone, str(a.id) would pick Alpha by its id.
        digits = _tenant(str(self.a.id), name="Zeta")
        _member(self.user, digits)
        self.assertEqual(resolve_call_company(self.user.id, str(self.a.id)).id, digits.id)
        self.assertEqual(resolve_call_company(self.user.id, f" {self.a.id} ").id, digits.id)
        self.assertEqual(resolve_call_company(self.user.id, self.a.id).id, self.a.id)
        self.assertEqual(resolve_call_company(self.user.id, str(digits.id)).id, digits.id)

    def test_same_refusal_for_foreign_inactive_disabled_left_and_unknown(self):
        from apps.mcp_server.companies import resolve_call_company

        messages = set()
        for value in ("cr-foreign", "cr-inact", "cr-off", "cr-left", "nope", self.foreign.id, 999999):
            with self.subTest(company=value):
                with self.assertRaises(PermissionError) as ctx:
                    resolve_call_company(self.user.id, value)
                messages.add(str(ctx.exception).replace(f'"{value}"', '"X"'))
        self.assertEqual(messages, {'Company "X" is not available. Available: cr-a, cr-b'})

    def test_deactivated_user_has_no_companies(self):
        from apps.mcp_server.companies import available_companies, resolve_call_company

        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assertEqual(available_companies(self.user.id), [])
        # A named company gets the same "not available" error as an unknown one (no enumeration).
        with self.assertRaisesRegex(PermissionError, "is not available. Available: none"):
            resolve_call_company(self.user.id, "cr-a")
        with self.assertRaisesRegex(PermissionError, "No company"):
            resolve_call_company(self.user.id, None)

    def test_bool_is_not_an_id(self):
        from apps.mcp_server.companies import company_matches
        from apps.mcp_server.tenant_context import McpTenant

        self.assertFalse(company_matches(McpTenant(id=1, subdomain="x", name="X"), True))

    @override_settings(PORTAL_SHARED_HOST=SHARED)
    def test_is_shared_mcp_host_exact_match_only(self):
        from apps.mcp_server.tenant_context import is_shared_mcp_host

        for host in (SHARED, "APP.Kolberg.uz", "app.kolberg.uz:443", "app.kolberg.uz."):
            with self.subTest(host=host):
                self.assertTrue(is_shared_mcp_host(host))
        for host in ("x.app.kolberg.uz", "app.kolberg.uz.evil.org", "kolberg.uz", "lemon.kolberg.uz", "", None):
            with self.subTest(host=host):
                self.assertFalse(is_shared_mcp_host(host))

    @override_settings(PORTAL_SHARED_HOST="")
    def test_is_shared_mcp_host_off_when_not_configured(self):
        from apps.mcp_server.tenant_context import is_shared_mcp_host

        self.assertFalse(is_shared_mcp_host(SHARED))
        self.assertFalse(is_shared_mcp_host(""))

    @override_settings(PORTAL_SHARED_HOST=SHARED, MCP_ALLOWED_ORIGINS=["https://claude.ai"])
    def test_shared_origin_allowed(self):
        from apps.mcp_server.tenant_context import shared_origin_allowed

        for origin in (None, "", "https://claude.ai", "https://claude.ai/", f"https://{SHARED}"):
            with self.subTest(origin=origin):
                self.assertTrue(shared_origin_allowed(origin))
        for origin in ("https://evil.example", "https://cr-a.kolberg.uz", f"http://{SHARED}", "https://claude.ai.evil"):
            with self.subTest(origin=origin):
                self.assertFalse(shared_origin_allowed(origin))

    @override_settings(PORTAL_SHARED_HOST=SHARED)
    def test_request_base_url_and_call_binding(self):
        from apps.mcp_server.tenant_context import (
            McpTenant,
            _current,
            bind_call_tenant,
            current_tenant,
            is_shared_host_mode,
            request_base_url,
        )

        self.assertFalse(is_shared_host_mode())
        with _shared_mode():
            self.assertTrue(is_shared_host_mode())
            self.assertEqual(request_base_url(), SHARED_BASE)
            with self.assertRaises(PermissionError):
                current_tenant()
            with bind_call_tenant(McpTenant(id=self.a.id, subdomain="cr-a", name="Alpha")):
                self.assertEqual(current_tenant().id, self.a.id)
            self.assertIsNone(_current.get())
        self.assertFalse(is_shared_host_mode())


# ---------------------------------------------------------------------------
# Step 3 — token kinds never mix
# ---------------------------------------------------------------------------


class McpTokenKindTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="kind-user")
        self.a = _tenant("kind-a", modules=("requests",))
        self.b = _tenant("kind-b")
        _member(self.user, self.a, TenantUserRole.ROLE_ADMIN)

    def tearDown(self):
        _reset_context()

    def test_user_token_valid_on_shared_host_only(self):
        from apps.mcp_server.auth import _decode_token

        token = _user_token(self.user)
        with _shared_mode():
            self.assertEqual(_decode_token(token), self.user.id)
        _bind_tenant(self.a)
        with self.assertRaisesRegex(PermissionError, "not valid for this company"):
            _decode_token(token)

    def test_tenant_token_invalid_on_shared_host_even_with_bound_company(self):
        from apps.mcp_server.auth import _decode_token
        from apps.mcp_server.tenant_context import McpTenant, bind_call_tenant

        token = _tenant_token(self.user, self.a.id)
        with _shared_mode():
            with self.assertRaises(PermissionError):
                _decode_token(token)
            with bind_call_tenant(McpTenant(id=self.a.id, subdomain="kind-a", name="kind-a")):
                with self.assertRaises(PermissionError):
                    _decode_token(token)

    def test_token_with_both_claims_rejected_everywhere(self):
        from rest_framework_simplejwt.tokens import AccessToken
        from apps.mcp_server.auth import _decode_token

        both = AccessToken.for_user(self.user)
        both["mcp_user_scope"] = True
        both["mcp_tenant_id"] = self.a.id
        with _shared_mode():
            with self.assertRaises(PermissionError):
                _decode_token(str(both))
        _bind_tenant(self.a)
        with self.assertRaises(PermissionError):
            _decode_token(str(both))

    def test_service_and_portal_tokens_rejected_on_shared_host(self):
        from rest_framework_simplejwt.tokens import AccessToken
        from apps.mcp_server.auth import _decode_token
        from apps.mcp_server.http.service_key import _mint_service_access_token

        with _shared_mode():
            for token in (_mint_service_access_token(self.user, self.a.id), str(AccessToken.for_user(self.user))):
                with self.subTest(token=token[:12]), self.assertRaises(PermissionError):
                    _decode_token(token)

    def test_user_token_pair_claims(self):
        from rest_framework_simplejwt.tokens import AccessToken, RefreshToken
        from apps.mcp_server.oauth.tokens import mcp_user_jwt_pair_for_user

        refresh, access = mcp_user_jwt_pair_for_user(self.user)
        for token in (AccessToken(str(access)), RefreshToken(str(refresh))):
            self.assertIs(token["mcp_user_scope"], True)
            self.assertIsNone(token.get("mcp_tenant_id"))
            self.assertEqual(int(token["user_id"]), self.user.id)

    def _require_member_in_a(self):
        from apps.mcp_server.auth import require_member, set_request_token
        from apps.mcp_server.tenant_context import McpTenant, bind_call_tenant

        set_request_token(_user_token(self.user))
        with _shared_mode(), bind_call_tenant(McpTenant(id=self.a.id, subdomain="kind-a", name="kind-a")):
            return require_member(self.a.id)

    def test_require_member_rechecks_database_after_token_issue(self):
        user, tenant = self._require_member_in_a()
        self.assertEqual((user.id, tenant.id), (self.user.id, self.a.id))

        changes = (
            (TenantMembership.objects.filter(user=self.user, tenant=self.a), "is_active"),
            (Tenant.objects.filter(pk=self.a.pk), "is_active"),
            (Tenant.objects.filter(pk=self.a.pk), "mcp_enabled"),
            (User.objects.filter(pk=self.user.pk), "is_active"),
        )
        for qs, field in changes:
            with self.subTest(change=f"{qs.model.__name__}.{field}"):
                qs.update(**{field: False})
                with self.assertRaises(PermissionError):
                    self._require_member_in_a()
                qs.update(**{field: True})
        self._require_member_in_a()


# ---------------------------------------------------------------------------
# Steps 4–5 — `company` on tools, filtering on the shared host, list_my_companies
# ---------------------------------------------------------------------------


@override_settings(PORTAL_SHARED_HOST=SHARED, BASE_DOMAIN="kolberg.uz")
class SharedHostToolFilteringTests(TestCase):
    """User: admin in A (requests on), requester in B (tasks on, requests off)."""

    def setUp(self):
        self.user = User.objects.create_user(username="filt-shared")
        self.a = _tenant("fs-a", name="Alpha", modules=("requests",))
        self.b = _tenant("fs-b", name="Beta", modules=("tasks",))
        self.foreign = _tenant("fs-foreign", modules=("requests",))
        _member(self.user, self.a, TenantUserRole.ROLE_ADMIN)
        _member(self.user, self.b, TenantUserRole.ROLE_REQUESTER)

    def tearDown(self):
        _reset_context()

    def _call(self, name, arguments):
        from asgiref.sync import async_to_sync
        from apps.mcp_server.auth import set_request_token
        from apps.mcp_server.server import mcp

        set_request_token(_user_token(self.user))
        with _shared_mode():
            return async_to_sync(mcp.call_tool)(name, arguments)

    def _list(self):
        from asgiref.sync import async_to_sync
        from apps.mcp_server.auth import set_request_token
        from apps.mcp_server.server import mcp

        set_request_token(_user_token(self.user))
        with _shared_mode():
            return {t.name: t for t in async_to_sync(mcp.list_tools)()}

    def test_tools_list_is_union_over_companies_with_company_param(self):
        tools = self._list()
        for name in ("list_my_companies", "get_current_tenant", "list_requests", "list_my_tasks",
                     "list_user_roles", "list_assistant_actions"):
            self.assertIn(name, tools)
        self.assertNotIn("list_budgets", tools)
        self.assertIn("company", tools["list_requests"].input_schema["properties"])
        self.assertNotIn("company", tools["list_my_companies"].input_schema.get("properties", {}))

    def test_call_runs_in_the_chosen_company(self):
        from apps.mcp_server.tenant_context import _current

        for value, expected in (("fs-b", "fs-b"), ("FS-A", "fs-a"), (self.b.id, "fs-b")):
            with self.subTest(company=value):
                text = _text(self._call("get_current_tenant", {"company": value}))
                self.assertIn(f'"{expected}"', text)
        self.assertIsNone(_current.get())

    def test_tool_without_module_in_chosen_company_is_unknown(self):
        from mcp.server.mcpserver.exceptions import ToolError

        with self.assertRaisesRegex(ToolError, "^Unknown tool: list_requests$"):
            self._call("list_requests", {"company": "fs-b"})
        self.assertNotIn('"error"', _text(self._call("list_requests", {"company": "fs-a"})))

    def test_admin_tools_only_where_admin(self):
        from mcp.server.mcpserver.exceptions import ToolError

        for name in ("list_user_roles", "list_assistant_actions"):
            with self.subTest(tool=name):
                with self.assertRaisesRegex(ToolError, f"^Unknown tool: {name}$"):
                    self._call(name, {"company": "fs-b"})
                self.assertNotIn('"error"', _text(self._call(name, {"company": "fs-a"})))

    def test_company_required_with_two_companies(self):
        from mcp.server.mcpserver.exceptions import ToolError

        with self.assertRaisesRegex(ToolError, "company is required: one of fs-a, fs-b"):
            self._call("get_current_tenant", {})

    def test_foreign_company_refused(self):
        from mcp.server.mcpserver.exceptions import ToolError

        with self.assertRaisesRegex(ToolError, 'Company "fs-foreign" is not available'):
            self._call("list_requests", {"company": "fs-foreign"})

    def test_unknown_tool_name_stays_unknown(self):
        from mcp.server.mcpserver.exceptions import ToolError

        with self.assertRaisesRegex(ToolError, "^Unknown tool: nope$"):
            self._call("nope", {})

    def test_list_my_companies_needs_no_company(self):
        import json

        # A list result is one text block per item.
        rows = [json.loads(c.text) for c in self._call("list_my_companies", {}).content]
        self.assertEqual(
            rows,
            [
                {"id": self.a.id, "subdomain": "fs-a", "name": "Alpha", "roles": ["admin"]},
                {"id": self.b.id, "subdomain": "fs-b", "name": "Beta", "roles": ["requester"]},
            ],
        )

    def test_batched_visibility_equals_union_per_company(self):
        from apps.mcp_server.access import visible_tools, visible_tools_in_tenants
        from apps.mcp_server.server import TOOL_ACCESS

        ids = [self.a.id, self.b.id, self.foreign.id]
        expected = set()
        for tenant_id in ids:
            expected |= visible_tools(TOOL_ACCESS, user_id=self.user.id, tenant_id=tenant_id)
        self.assertEqual(visible_tools_in_tenants(TOOL_ACCESS, user_id=self.user.id, tenant_ids=ids), expected)
        self.assertEqual(visible_tools_in_tenants(TOOL_ACCESS, user_id=self.user.id, tenant_ids=[self.foreign.id]), set())
        self.assertEqual(visible_tools_in_tenants(TOOL_ACCESS, user_id=self.user.id, tenant_ids=[]), set())
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assertEqual(visible_tools_in_tenants(TOOL_ACCESS, user_id=self.user.id, tenant_ids=ids), set())

    def test_tools_list_queries_do_not_grow_with_companies(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as two:
            self._list()
        for i in range(3):
            _member(self.user, _tenant(f"fs-more-{i}", modules=("tasks",)), TenantUserRole.ROLE_ADMIN)
        with CaptureQueriesContext(connection) as five:
            self._list()
        self.assertEqual(len(five), len(two))

    def test_tenant_host_schemas_have_no_company(self):
        from asgiref.sync import async_to_sync
        from apps.mcp_server.auth import set_request_token
        from apps.mcp_server.server import mcp

        _bind_tenant(self.a)
        set_request_token(_tenant_token(self.user, self.a.id))
        tools = async_to_sync(mcp.list_tools)()
        self.assertTrue(tools)
        for tool in tools:
            with self.subTest(tool=tool.name):
                self.assertNotIn("company", tool.input_schema.get("properties", {}))
                self.assertNotIn("company", tool.input_schema.get("required", []))


@override_settings(PORTAL_SHARED_HOST=SHARED, MCP_ASSISTANT_COMMENT_PER_TENANT_DAY=1)
class SharedHostAssistantLimitsTests(TestCase):
    """Journal rows and daily ceilings of assistant actions belong to the chosen company."""

    REFRESH = "apps.modules.telegram_approvals.services.refresh_request_messages"

    def setUp(self):
        from apps.mcp_server.tests import _fresh_mcp_http_app

        _fresh_mcp_http_app()
        self.addCleanup(_fresh_mcp_http_app)
        self.user = User.objects.create_user(username="asst-shared")
        self.a = _tenant("al-a", modules=("requests",))
        self.c = _tenant("al-c", modules=("requests",))
        for tenant in (self.a, self.c):
            _member(self.user, tenant, TenantUserRole.ROLE_ADMIN)

    def tearDown(self):
        _reset_context()

    def _request(self, tenant):
        from apps.modules.requests.models import Request

        return Request.objects.create(
            tenant=tenant, created_by=self.user, requester=self.user, category="Office",
            amount=Decimal("100"), currency="UZS", status=Request.STATUS_PROGRESS_1, billing_date=date(2026, 1, 15),
        )

    def _comment(self, tenant):
        from asgiref.sync import async_to_sync
        from apps.mcp_server.auth import set_request_token
        from apps.mcp_server.server import mcp

        set_request_token(_user_token(self.user))
        with _shared_mode():
            return _text(async_to_sync(mcp.call_tool)(
                "add_request_comment",
                {"company": tenant.subdomain, "request_id": self._request(tenant).id, "body": "hi"},
            ))

    @patch(REFRESH)
    def test_log_and_limit_follow_chosen_company(self, _refresh):
        from apps.mcp_server.models import AssistantActionLog

        self.assertNotIn('"error"', self._comment(self.a))
        self.assertNotIn('"error"', self._comment(self.c))  # A's ceiling is not C's
        self.assertIn("Comment limit reached", self._comment(self.a))
        rows = AssistantActionLog.objects.filter(action=AssistantActionLog.ACTION_ADD_COMMENT)
        self.assertEqual(sorted(rows.values_list("tenant_id", flat=True)), sorted([self.a.id, self.a.id, self.c.id]))
        self.assertEqual(rows.filter(tenant=self.c).count(), 1)


class ListMyCompaniesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="lmc-user")
        self.a = _tenant("lmc-a", name="Alpha")
        self.b = _tenant("lmc-b", name="Beta")
        _member(self.user, self.a, TenantUserRole.ROLE_DIRECTOR, TenantUserRole.ROLE_ADMIN)
        _member(self.user, self.b)
        _member(self.user, _tenant("lmc-off", mcp_enabled=False))
        _member(self.user, _tenant("lmc-inactive", is_active=False))
        _member(self.user, _tenant("lmc-left"), active=False)
        _tenant("lmc-foreign")

    def tearDown(self):
        _reset_context()

    def test_shared_host_lists_only_available_companies(self):
        from apps.mcp_server import server
        from apps.mcp_server.auth import set_request_token

        set_request_token(_user_token(self.user))
        with _shared_mode():
            rows = server.list_my_companies()
        self.assertEqual(
            rows,
            [
                {"id": self.a.id, "subdomain": "lmc-a", "name": "Alpha", "roles": ["admin", "director"]},
                {"id": self.b.id, "subdomain": "lmc-b", "name": "Beta", "roles": []},
            ],
        )

    def test_shared_host_roles_in_one_query_whatever_the_number_of_companies(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from apps.mcp_server import server
        from apps.mcp_server.auth import set_request_token

        set_request_token(_user_token(self.user))
        with _shared_mode(), CaptureQueriesContext(connection) as two:
            server.list_my_companies()
        for i in range(3):
            _member(self.user, _tenant(f"lmc-more-{i}"), TenantUserRole.ROLE_ACCOUNTANT)
        with _shared_mode(), CaptureQueriesContext(connection) as five:
            rows = server.list_my_companies()
        self.assertEqual(len(rows), 5)
        self.assertEqual(len(five), len(two))

    def test_tenant_host_lists_only_that_company(self):
        from apps.mcp_server import server
        from apps.mcp_server.auth import set_request_token

        _bind_tenant(self.b)
        set_request_token(_tenant_token(self.user, self.b.id))
        self.assertEqual(server.list_my_companies(), [{"id": self.b.id, "subdomain": "lmc-b", "name": "Beta", "roles": []}])

    def test_tenant_host_non_member_gets_error(self):
        from apps.mcp_server import server
        from apps.mcp_server.auth import set_request_token

        outsider = User.objects.create_user(username="lmc-outsider")
        _bind_tenant(self.a)
        set_request_token(_tenant_token(outsider, self.a.id))
        self.assertIn("error", server.list_my_companies()[0])


# ---------------------------------------------------------------------------
# Step 6 — OAuth provider, 401 hint and service keys on the shared host
# ---------------------------------------------------------------------------


@override_settings(**_SHARED_SETTINGS)
class SharedHostOAuthProviderTests(TestCase):
    def setUp(self):
        from apps.mcp_server.oauth.models import OAuthClient

        self.user = User.objects.create_user(username="sh-prov-user")
        self.a = _tenant("shp-a")
        _member(self.user, self.a)
        OAuthClient.objects.create(
            client_id="c1", redirect_uris=[_REDIRECT],
            grant_types=["authorization_code", "refresh_token"], response_types=["code"],
        )

    def tearDown(self):
        _reset_context()

    def _client(self):
        from mcp.shared.auth import OAuthClientInformationFull

        return OAuthClientInformationFull(client_id="c1", redirect_uris=[_REDIRECT])

    def _params(self, resource=None):
        from mcp.server.auth.provider import AuthorizationParams

        return AuthorizationParams(
            state="st", scopes=["mcp"], code_challenge="A" * 43, redirect_uri=_REDIRECT,
            redirect_uri_provided_explicitly=True, resource=resource,
        )

    def _code(self, tenant_id):
        from apps.mcp_server.oauth.provider import create_authorization_code

        return create_authorization_code(
            client_id="c1", user_id=self.user.id, tenant_id=tenant_id, redirect_uri=_REDIRECT,
            redirect_uri_provided_explicitly=True, code_challenge="A" * 43, code_challenge_method="S256",
            scopes=["mcp"], state="st",
        )

    def test_authorize_on_shared_host_signs_no_tenant(self):
        from asgiref.sync import async_to_sync
        from django.core import signing
        from apps.mcp_server.oauth.provider import KolbergOAuthProvider

        for resource in (None, SHARED_BASE, SHARED_BASE + "/"):
            with self.subTest(resource=resource), _shared_mode():
                url = async_to_sync(KolbergOAuthProvider().authorize)(self._client(), self._params(resource))
                self.assertTrue(url.startswith(f"{SHARED_BASE}/login/?t="), url)
                params = signing.loads(url.split("t=", 1)[1], salt=_SIGN_SALT)
                self.assertIn("tenant_id", params)
                self.assertIsNone(params["tenant_id"])

    def test_authorize_rejects_foreign_resource(self):
        from asgiref.sync import async_to_sync
        from mcp.server.auth.provider import AuthorizeError
        from apps.mcp_server.oauth.provider import KolbergOAuthProvider

        with _shared_mode():
            for resource in ("https://shp-a.kolberg.uz/mcp", "https://evil.example/mcp"):
                with self.subTest(resource=resource), self.assertRaises(AuthorizeError):
                    async_to_sync(KolbergOAuthProvider().authorize)(self._client(), self._params(resource))
        _bind_tenant(self.a)
        with self.assertRaises(AuthorizeError):
            async_to_sync(KolbergOAuthProvider().authorize)(self._client(), self._params(SHARED_BASE))

    def test_redirect_uri_allowlist(self):
        from apps.mcp_server.oauth.redirects import is_allowed_shared_redirect_uri

        for uri in (_REDIRECT, "https://claude.com/api/mcp/auth_callback", "https://chatgpt.com/connector/cb",
                    "http://127.0.0.1:33418/callback", "http://localhost:6274/oauth/callback", "http://[::1]:8080/cb",
                    "https://CLAUDE.AI/cb"):
            with self.subTest(uri=uri):
                self.assertTrue(is_allowed_shared_redirect_uri(uri))
        for uri in ("https://evil.example/cb", "http://claude.ai/cb", "https://claude.ai.evil.example/cb",
                    "https://evil.claude.ai.example/cb", "https://claude.ai@evil.example/cb",
                    "https://x:y@claude.ai/cb", "https://sub.claude.ai/cb", "javascript://claude.ai/cb",
                    "ftp://127.0.0.1/cb", "https://claude.ai:bad/cb", "", "/relative"):
            with self.subTest(uri=uri):
                self.assertFalse(is_allowed_shared_redirect_uri(uri))

    def test_register_client_with_foreign_redirect_refused_on_shared_host(self):
        from asgiref.sync import async_to_sync
        from mcp.server.auth.provider import RegistrationError
        from mcp.shared.auth import OAuthClientInformationFull
        from apps.mcp_server.oauth.models import OAuthClient
        from apps.mcp_server.oauth.provider import KolbergOAuthProvider

        provider = KolbergOAuthProvider()
        evil = OAuthClientInformationFull(client_id="evil", redirect_uris=[_REDIRECT, "https://evil.example/cb"])
        with _shared_mode(), self.assertRaises(RegistrationError) as ctx:
            async_to_sync(provider.register_client)(evil)
        self.assertEqual(ctx.exception.error, "invalid_redirect_uri")
        self.assertFalse(OAuthClient.objects.filter(client_id="evil").exists())

        good = OAuthClientInformationFull(client_id="good", redirect_uris=[_REDIRECT, "http://127.0.0.1:9/cb"])
        with _shared_mode():
            async_to_sync(provider.register_client)(good)
        self.assertTrue(OAuthClient.objects.filter(client_id="good").exists())

        # Tenant hosts are unchanged.
        _bind_tenant(self.a)
        async_to_sync(provider.register_client)(evil)
        self.assertTrue(OAuthClient.objects.filter(client_id="evil").exists())

    def test_authorize_with_foreign_redirect_refused_on_shared_host(self):
        from asgiref.sync import async_to_sync
        from mcp.server.auth.provider import AuthorizationParams, AuthorizeError
        from mcp.shared.auth import OAuthClientInformationFull
        from apps.mcp_server.oauth.provider import KolbergOAuthProvider

        # A client registered on a tenant host is visible on the shared host too.
        evil_uri = "https://evil.example/cb"
        client = OAuthClientInformationFull(client_id="c1", redirect_uris=[evil_uri])
        params = AuthorizationParams(
            state="st", scopes=["mcp"], code_challenge="A" * 43, redirect_uri=evil_uri,
            redirect_uri_provided_explicitly=True, resource=SHARED_BASE,
        )
        with _shared_mode(), self.assertRaises(AuthorizeError) as ctx:
            async_to_sync(KolbergOAuthProvider().authorize)(client, params)
        self.assertEqual(ctx.exception.error, "unauthorized_client")

    def test_refresh_rotation_logs_blacklist_failure(self):
        from asgiref.sync import async_to_sync
        from apps.mcp_server.oauth import provider as provider_module
        from apps.mcp_server.oauth.tokens import mcp_user_jwt_pair_for_user

        provider = provider_module.KolbergOAuthProvider()
        user_refresh, _ = mcp_user_jwt_pair_for_user(self.user)
        with _shared_mode():
            refresh = async_to_sync(provider.load_refresh_token)(self._client(), str(user_refresh))
            with patch.object(provider_module.django_apps, "is_installed", return_value=True), patch(
                "rest_framework_simplejwt.tokens.RefreshToken.blacklist", side_effect=RuntimeError("db"), create=True
            ), self.assertLogs("apps.mcp_server.oauth.provider", level="ERROR") as logs:
                renewed = async_to_sync(provider.exchange_refresh_token)(self._client(), refresh, ["mcp"])
        self.assertTrue(renewed.access_token)
        self.assertIn("could not blacklist", logs.output[0])

    def test_codes_do_not_cross_hosts(self):
        from asgiref.sync import async_to_sync
        from apps.mcp_server.oauth.provider import KolbergOAuthProvider

        provider = KolbergOAuthProvider()
        shared_code = self._code(None)
        tenant_code = self._code(self.a.id)
        _bind_tenant(self.a)
        self.assertIsNone(async_to_sync(provider.load_authorization_code)(self._client(), shared_code))
        with _shared_mode():
            self.assertIsNone(async_to_sync(provider.load_authorization_code)(self._client(), tenant_code))

    def test_exchange_and_refresh_issue_user_tokens(self):
        from asgiref.sync import async_to_sync
        from rest_framework_simplejwt.tokens import AccessToken, RefreshToken
        from apps.mcp_server.oauth.provider import KolbergOAuthProvider

        provider = KolbergOAuthProvider()
        code = self._code(None)
        with _shared_mode():
            loaded = async_to_sync(provider.load_authorization_code)(self._client(), code)
            self.assertIsNone(loaded.tenant_id)
            token = async_to_sync(provider.exchange_authorization_code)(self._client(), loaded)
            refresh = async_to_sync(provider.load_refresh_token)(self._client(), token.refresh_token)
            self.assertIsNone(refresh.tenant_id)
            renewed = async_to_sync(provider.exchange_refresh_token)(self._client(), refresh, ["mcp"])
        for oauth_token in (token, renewed):
            for jwt in (AccessToken(oauth_token.access_token), RefreshToken(oauth_token.refresh_token)):
                self.assertIs(jwt["mcp_user_scope"], True)
                self.assertIsNone(jwt.get("mcp_tenant_id"))
                self.assertEqual(int(jwt["user_id"]), self.user.id)

    def test_tenantless_grant_refused_outside_shared_host(self):
        from asgiref.sync import async_to_sync
        from mcp.server.auth.provider import TokenError
        from apps.mcp_server.oauth.provider import KolbergAuthCode, KolbergOAuthProvider

        code = KolbergAuthCode(
            code="x", client_id="c1", scopes=["mcp"], expires_at=9999999999.0, code_challenge="A" * 43,
            redirect_uri=_REDIRECT, redirect_uri_provided_explicitly=True, user_id=self.user.id, tenant_id=None,
        )
        _bind_tenant(self.a)
        with self.assertRaises(TokenError):
            async_to_sync(KolbergOAuthProvider().exchange_authorization_code)(self._client(), code)

    def test_refresh_tokens_do_not_cross_hosts(self):
        from asgiref.sync import async_to_sync
        from apps.mcp_server.oauth.provider import KolbergOAuthProvider
        from apps.mcp_server.oauth.tokens import mcp_jwt_pair_for_user, mcp_user_jwt_pair_for_user

        provider = KolbergOAuthProvider()
        user_refresh, _ = mcp_user_jwt_pair_for_user(self.user)
        tenant_refresh, _ = mcp_jwt_pair_for_user(self.user, self.a.id)
        _bind_tenant(self.a)
        self.assertIsNone(async_to_sync(provider.load_refresh_token)(self._client(), str(user_refresh)))
        with _shared_mode():
            self.assertIsNone(async_to_sync(provider.load_refresh_token)(self._client(), str(tenant_refresh)))

    def test_access_token_loaded_by_kind(self):
        from asgiref.sync import async_to_sync
        from apps.mcp_server.oauth.provider import KolbergOAuthProvider

        provider = KolbergOAuthProvider()
        with _shared_mode():
            self.assertIsNotNone(async_to_sync(provider.load_access_token)(_user_token(self.user)))
            self.assertIsNone(async_to_sync(provider.load_access_token)(_tenant_token(self.user, self.a.id)))
        _bind_tenant(self.a)
        self.assertIsNone(async_to_sync(provider.load_access_token)(_user_token(self.user)))

    def test_unauthorized_points_to_shared_host_metadata(self):
        from asgiref.sync import async_to_sync
        from apps.mcp_server.http.middleware import with_mcp_resource_metadata

        sent = []

        async def unauthorized(scope, receive, send):
            await send({"type": "http.response.start", "status": 401, "headers": []})

        async def send(message):
            sent.append(message)

        with _shared_mode():
            async_to_sync(with_mcp_resource_metadata(unauthorized))({"type": "http"}, None, send)
        header = dict(sent[0]["headers"])[b"www-authenticate"].decode()
        self.assertIn(f'resource_metadata="https://{SHARED}/.well-known/oauth-protected-resource"', header)

    def test_service_key_refused_on_shared_host_only(self):
        import json
        from asgiref.sync import async_to_sync
        from apps.mcp_server.http.service_key import reject_service_key_on_shared_host

        reached = []

        async def inner(scope, receive, send):
            reached.append(True)
            await send({"type": "http.response.start", "status": 200, "headers": []})

        scope = {"type": "http", "headers": [(b"x-service-key", b"anything")]}
        sent = []

        async def send(message):
            sent.append(message)

        with _shared_mode():
            async_to_sync(reject_service_key_on_shared_host(inner))(scope, None, send)
        self.assertEqual(reached, [])
        self.assertEqual(sent[0]["status"], 401)
        self.assertEqual(
            json.loads(sent[1]["body"]),
            {"error": "Service keys work only on company hosts: https://<subdomain>.kolberg.uz/mcp"},
        )

        sent.clear()
        _bind_tenant(self.a)
        async_to_sync(reject_service_key_on_shared_host(inner))(scope, None, send)
        self.assertEqual(reached, [True])
        self.assertEqual(sent[0]["status"], 200)


# ---------------------------------------------------------------------------
# Step 7 — /mcp/login/ on the shared host
# ---------------------------------------------------------------------------


@override_settings(**_SHARED_SETTINGS)
class SharedHostMcpLoginViewTests(TestCase):
    def setUp(self):
        from apps.mcp_server.oauth.models import OAuthClient

        # "Aaa" sorts first but has no Telegram OTP: the code must go via "Bbb".
        self.no_otp = _tenant("shl-a", name="Aaa", otp=False)
        self.with_otp = _tenant("shl-b", name="Bbb", otp=True)
        self.alice = User.objects.create_user(username="shl-alice", password="x")
        _member(self.alice, self.no_otp)
        _member(self.alice, self.with_otp)
        OAuthClient.objects.create(client_id="c1", redirect_uris=[_REDIRECT])

    def _post(self, data, host=SHARED):
        return self.client.post("/mcp/login/", data, HTTP_HOST=host)

    def test_login_page_renders_with_tenantless_params(self):
        r = self.client.get(f"/mcp/login/?t={_signed(None)}", HTTP_HOST=SHARED)
        self.assertEqual(r.status_code, 200)

    def test_signed_params_do_not_cross_hosts(self):
        r = self.client.get(f"/mcp/login/?t={_signed(self.with_otp.id)}", HTTP_HOST=SHARED)
        self.assertEqual(r.status_code, 400)
        r = self.client.get(f"/mcp/login/?t={_signed(None)}", HTTP_HOST="shl-b.kolberg.uz")
        self.assertEqual(r.status_code, 400)

    def test_signed_params_with_foreign_redirect_refused(self):
        r = self.client.get(f"/mcp/login/?t={_signed(None, 'https://evil.example/cb')}", HTTP_HOST=SHARED)
        self.assertEqual(r.status_code, 400)

    @patch("apps.accounts.otp.verify_otp")
    def test_foreign_redirect_gets_no_code(self, _verify):
        from apps.mcp_server.oauth.models import OAuthAuthorizationCode

        t = _signed(None, "https://evil.example/cb")
        r = self._post({"t": t, "step": "otp", "username": "shl-alice", "otp": "123456"})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(OAuthAuthorizationCode.objects.exists())

    def test_login_page_names_client_and_redirect_host(self):
        from apps.mcp_server.oauth.models import OAuthClient

        OAuthClient.objects.filter(client_id="c1").update(client_name="<i>Claude</i>")
        r = self.client.get(f"/mcp/login/?t={_signed(None)}", HTTP_HOST=SHARED)
        self.assertContains(r, "&lt;i&gt;Claude&lt;/i&gt;")
        self.assertNotContains(r, "<i>Claude</i>")
        self.assertContains(r, "<strong>claude.ai</strong>", html=False)

    @patch("apps.accounts.otp.send_otp")
    def test_otp_message_names_client_and_redirect_host(self, mock_send):
        from apps.mcp_server.oauth.models import OAuthClient

        OAuthClient.objects.filter(client_id="c1").update(client_name="Claude")
        self._post({"t": _signed(None), "step": "username", "username": "shl-alice"})
        self.assertEqual(mock_send.call_args.kwargs["purpose"], "Подключение MCP-клиента «Claude» → claude.ai")

    @override_settings(MCP_SHARED_HOST_ENABLED=False)
    def test_switch_off_is_404(self):
        r = self.client.get(f"/mcp/login/?t={_signed(None)}", HTTP_HOST=SHARED)
        self.assertEqual(r.status_code, 404)

    @override_settings(MCP_HTTP_ENABLED=False)
    def test_mcp_off_is_404(self):
        r = self.client.get(f"/mcp/login/?t={_signed(None)}", HTTP_HOST=SHARED)
        self.assertEqual(r.status_code, 404)

    @patch("apps.accounts.otp.send_otp")
    def test_code_goes_via_bot_of_resolve_mcp_otp_tenant(self, mock_send):
        r = self._post({"t": _signed(None), "step": "username", "username": "shl-alice"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(mock_send.call_args.kwargs["tenant"].id, self.with_otp.id)

    @patch("apps.accounts.otp.send_otp")
    def test_no_company_with_telegram_code_shows_error(self, mock_send):
        bob = User.objects.create_user(username="shl-bob", password="x")
        _member(bob, self.no_otp)
        r = self._post({"t": _signed(None), "step": "username", "username": "shl-bob"})
        self.assertContains(r, "Нет компании с включённым входом по коду Telegram")
        mock_send.assert_not_called()

    @patch("apps.accounts.otp.send_otp")
    def test_unknown_user_and_user_without_mcp_company_get_no_code(self, mock_send):
        loner = User.objects.create_user(username="shl-loner", password="x")
        off_only = User.objects.create_user(username="shl-off-only", password="x")
        _member(off_only, _tenant("shl-off", name="Off", mcp_enabled=False, otp=True))
        left = User.objects.create_user(username="shl-left", password="x")
        _member(left, self.with_otp, active=False)
        cases = (
            ("nobody", "Пользователь не найден."),
            ("shl-loner", "Нет доступа к MCP ни в одной компании."),
            ("shl-off-only", "Нет доступа к MCP ни в одной компании."),
            ("shl-left", "Нет доступа к MCP ни в одной компании."),
        )
        for username, error in cases:
            with self.subTest(username=username):
                r = self._post({"t": _signed(None), "step": "username", "username": username})
                self.assertContains(r, error)
        mock_send.assert_not_called()

    @patch("apps.accounts.otp.verify_otp")
    def test_valid_otp_redirects_with_tenantless_code(self, mock_verify):
        from apps.mcp_server.oauth.models import OAuthAuthorizationCode

        r = self._post({"t": _signed(None), "step": "otp", "username": "shl-alice", "otp": "123456"})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r["Location"].startswith(f"{_REDIRECT}?code="))
        self.assertEqual(mock_verify.call_args.kwargs["tenant"].id, self.with_otp.id)
        record = OAuthAuthorizationCode.objects.get()
        self.assertIsNone(record.tenant_id)
        self.assertEqual(record.user_id, self.alice.id)

    @patch("apps.accounts.otp.verify_otp")
    def test_wrong_otp_creates_no_code(self, mock_verify):
        from apps.accounts.otp import OtpError
        from apps.mcp_server.oauth.models import OAuthAuthorizationCode

        mock_verify.side_effect = OtpError("Неверный или истёкший код.")
        r = self._post({"t": _signed(None), "step": "otp", "username": "shl-alice", "otp": "000000"})
        self.assertContains(r, "Неверный или истёкший код.")
        self.assertFalse(OAuthAuthorizationCode.objects.exists())


# ---------------------------------------------------------------------------
# Step 8 — config.asgi.application on the shared host
# ---------------------------------------------------------------------------


@contextmanager
def _keep_test_db_connection():
    """Like django.test.Client: a request through the real ASGI handler must not close the test DB connection."""
    from django.core.signals import request_finished, request_started
    from django.db import close_old_connections

    request_started.disconnect(close_old_connections)
    request_finished.disconnect(close_old_connections)
    try:
        yield
    finally:
        request_started.connect(close_old_connections)
        request_finished.connect(close_old_connections)


def _asgi(host, path, *, method="GET", headers=(), query=b"", mcp_app=None, body=b""):
    import asyncio
    import json
    from asgiref.sync import async_to_sync
    from config.asgi import application

    sent = []
    incoming = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if incoming:
            return incoming.pop(0)
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "method": method, "path": path, "raw_path": path.encode(), "root_path": "",
        "query_string": query, "scheme": "https", "headers": [(b"host", host.encode())] + list(headers),
    }
    with _keep_test_db_connection():
        if mcp_app is None:
            async_to_sync(application)(scope, receive, send)
        else:
            with patch("apps.mcp_server.http.app.get_mcp_asgi_app", return_value=mcp_app):
                async_to_sync(application)(scope, receive, send)
    status = sent[0]["status"]
    resp_headers = dict(sent[0].get("headers") or [])
    raw = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    try:
        return status, json.loads(raw), resp_headers
    except ValueError:
        return status, raw, resp_headers


_AS_PATHS = (
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-authorization-server/mcp",
    "/mcp/.well-known/oauth-authorization-server",
)
_PR_PATHS = (
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
    "/mcp/.well-known/oauth-protected-resource",
    "/mcp/.well-known/oauth-protected-resource/mcp",
)


@override_settings(**_SHARED_SETTINGS)
class SharedHostMcpAsgiTests(TestCase):
    def setUp(self):
        self.tenant = _tenant("sha-a")

    def test_discovery_points_to_shared_host(self):
        for path in _AS_PATHS:
            with self.subTest(path=path):
                status, body, _ = _asgi(SHARED, path)
                self.assertEqual(status, 200)
                self.assertEqual(body["issuer"], SHARED_BASE)
                self.assertEqual(body["authorization_endpoint"], f"{SHARED_BASE}/authorize")
                self.assertEqual(body["token_endpoint"], f"{SHARED_BASE}/token")
                self.assertEqual(body["registration_endpoint"], f"{SHARED_BASE}/register")
        for path in _PR_PATHS:
            with self.subTest(path=path):
                status, body, _ = _asgi(SHARED, path)
                self.assertEqual(status, 200)
                self.assertEqual(body["resource"], SHARED_BASE)
                self.assertEqual(body["authorization_servers"], [SHARED_BASE])

    @override_settings(PORTAL_SHARED_HOST="")
    def test_404_without_shared_host(self):
        for path in ("/.well-known/oauth-protected-resource", "/mcp/token"):
            with self.subTest(path=path):
                self.assertEqual(_asgi(SHARED, path)[0], 404)

    @override_settings(MCP_HTTP_ENABLED=False)
    def test_404_when_mcp_http_off(self):
        self.assertEqual(_asgi(SHARED, "/.well-known/oauth-protected-resource")[0], 404)

    @override_settings(MCP_SHARED_HOST_ENABLED=False)
    def test_404_when_shared_switch_off_and_tenant_host_unaffected(self):
        for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server",
                     "/mcp", "/mcp/token", "/mcp/login/"):
            with self.subTest(path=path):
                self.assertEqual(_asgi(SHARED, path)[0], 404)
        status, body, _ = _asgi("sha-a.kolberg.uz", "/.well-known/oauth-protected-resource")
        self.assertEqual(status, 200)
        self.assertEqual(body["resource"], "https://sha-a.kolberg.uz/mcp")

    def test_origin(self):
        path = "/.well-known/oauth-protected-resource"
        self.assertEqual(_asgi(SHARED, path, headers=[(b"origin", b"https://evil.example")])[0], 403)
        self.assertEqual(_asgi(SHARED, path, headers=[(b"origin", b"https://sha-a.kolberg.uz")])[0], 403)
        for origin in (b"https://claude.ai", f"https://{SHARED}".encode()):
            with self.subTest(origin=origin):
                self.assertEqual(_asgi(SHARED, path, headers=[(b"origin", origin)])[0], 200)

    def test_mcp_path_reaches_app_in_shared_mode_without_tenant(self):
        from apps.mcp_server.tenant_context import _current, is_shared_host_mode

        seen = {}

        async def fake_mcp(scope, receive, send):
            seen.update(path=scope["path"], root_path=scope["root_path"], shared=is_shared_host_mode(),
                        tenant=_current.get())
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})

        status, _, _ = _asgi(SHARED, "/mcp/token", mcp_app=fake_mcp)
        self.assertEqual(status, 200)
        self.assertEqual(seen, {"path": "/token", "root_path": "/mcp", "shared": True, "tenant": None})

    def test_real_app_requires_auth_with_shared_hint(self):
        headers = [(b"content-type", b"application/json"), (b"accept", b"application/json, text/event-stream")]
        status, _, resp_headers = _asgi(SHARED, "/mcp/", method="POST", headers=headers, body=b"{}")
        self.assertEqual(status, 401)
        self.assertIn(
            f"https://{SHARED}/.well-known/oauth-protected-resource", resp_headers[b"www-authenticate"].decode()
        )

    def test_real_app_refuses_service_key(self):
        credential, raw_key = _provision(self.tenant)
        headers = [
            (b"content-type", b"application/json"),
            (b"accept", b"application/json, text/event-stream"),
            (b"x-service-key", raw_key.encode()),
        ]
        status, body, _ = _asgi(SHARED, "/mcp/", method="POST", headers=headers, body=b"{}")
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "Service keys work only on company hosts: https://<subdomain>.kolberg.uz/mcp"})
        credential.refresh_from_db()
        self.assertIsNone(credential.last_used_at)

    def test_login_page_via_asgi(self):
        status, _, _ = _asgi(SHARED, "/mcp/login/", query=f"t={_signed(None)}".encode())
        self.assertEqual(status, 200)

    def test_non_mcp_paths_unchanged(self):
        self.assertEqual(_asgi(SHARED, "/api/portal/config/")[0], 200)


def _provision(tenant):
    """(credential, raw key) of a service key bound to `tenant`."""
    from apps.mcp_server.services import provision_service_credential

    return provision_service_credential("shared-host-test", [tenant.id])


@override_settings(**_SHARED_SETTINGS)
class SharedHostEndToEndOAuthFlowTests(TestCase):
    """register → authorize → /mcp/login/ (OTP) → token → tools/list → list_my_companies →
    calls with `company`, through config.asgi.application with the SDK lifespan running."""

    REFRESH = "apps.modules.telegram_approvals.services.refresh_request_messages"

    def setUp(self):
        self.a = _tenant("e2s-a", name="Alpha", modules=("requests",), otp=True)
        self.b = _tenant("e2s-b", name="Beta", modules=("tasks",))
        self.user = User.objects.create_user(username="e2s-user", password="x")
        _member(self.user, self.a, TenantUserRole.ROLE_ADMIN)
        _member(self.user, self.b, TenantUserRole.ROLE_REQUESTER)

    def tearDown(self):
        _reset_context()

    @patch(REFRESH)
    @patch("apps.accounts.otp.verify_otp")
    def test_full_connector_flow_on_shared_host(self, _verify, _refresh):
        from asgiref.sync import async_to_sync

        with _keep_test_db_connection():
            async_to_sync(self._flow)()

    def _login(self, location):
        from urllib.parse import parse_qs, urlsplit

        t = parse_qs(urlsplit(location).query)["t"][0]
        r = self.client.post(
            "/mcp/login/", {"t": t, "step": "otp", "username": "e2s-user", "otp": "123456"}, HTTP_HOST=SHARED
        )
        self.assertEqual(r.status_code, 302, r.content)
        return parse_qs(urlsplit(r["Location"]).query)["code"][0]

    def _request_in_a(self):
        from apps.modules.requests.models import Request

        return Request.objects.create(
            tenant=self.a, created_by=self.user, requester=self.user, category="Office", amount=Decimal("100"),
            currency="UZS", status=Request.STATUS_PROGRESS_1, billing_date=date(2026, 1, 15),
        ).id

    async def _flow(self):
        import asyncio
        import base64
        import hashlib
        import json
        import secrets

        from asgiref.sync import sync_to_async

        from apps.mcp_server.models import AssistantActionLog
        from apps.mcp_server.tests import _asgi_request, _rpc_payload
        from config.asgi import application

        to_app: asyncio.Queue = asyncio.Queue()
        from_app: asyncio.Queue = asyncio.Queue()

        async def lifespan_receive():
            return await to_app.get()

        async def lifespan_send(message):
            await from_app.put(message)

        lifespan = asyncio.ensure_future(
            application({"type": "lifespan", "asgi": {"version": "3.0"}}, lifespan_receive, lifespan_send)
        )
        await to_app.put({"type": "lifespan.startup"})
        started = await asyncio.wait_for(from_app.get(), timeout=30)
        self.assertEqual(started["type"], "lifespan.startup.complete", started)
        try:
            async def call(method, path, host=SHARED, **kw):
                return await _asgi_request(application, host, method, path, **kw)

            r = await call("POST", "/mcp/register", json_body={
                "client_name": "e2e-shared", "redirect_uris": [_REDIRECT],
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            })
            self.assertEqual(r.status_code, 201, r.text)
            client_id = r.json()["client_id"]

            r = await call("POST", "/mcp/register", json_body={
                "client_name": "phish", "redirect_uris": ["https://evil.example/cb"],
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            })
            self.assertEqual(r.status_code, 400, r.text)
            self.assertEqual(r.json()["error"], "invalid_redirect_uri")

            verifier = secrets.token_urlsafe(48)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            r = await call("GET", "/mcp/authorize", params={
                "response_type": "code", "client_id": client_id, "redirect_uri": _REDIRECT,
                "code_challenge": challenge, "code_challenge_method": "S256",
                "state": "st", "scope": "mcp", "resource": SHARED_BASE,
            })
            self.assertEqual(r.status_code, 302, r.text)
            location = r.headers["location"]
            self.assertTrue(location.startswith(f"{SHARED_BASE}/login/?t="), location)

            code = await sync_to_async(self._login, thread_sensitive=True)(location)

            r = await call("POST", "/mcp/token", form={
                "grant_type": "authorization_code", "code": code, "redirect_uri": _REDIRECT,
                "client_id": client_id, "code_verifier": verifier, "resource": SHARED_BASE,
            })
            self.assertEqual(r.status_code, 200, r.text)
            access = r.json()["access_token"]
            from rest_framework_simplejwt.tokens import AccessToken

            claims = await sync_to_async(AccessToken, thread_sensitive=True)(access)
            self.assertIs(claims["mcp_user_scope"], True)
            self.assertIsNone(claims.get("mcp_tenant_id"))

            headers = {
                "Authorization": f"Bearer {access}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            }

            async def rpc(rpc_id, method, params, host=SHARED, hdrs=None):
                return await call("POST", "/mcp/", host=host, headers=hdrs or headers, json_body={
                    "jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params,
                })

            async def tool(rpc_id, name, arguments):
                r = await rpc(rpc_id, "tools/call", {"name": name, "arguments": arguments})
                self.assertEqual(r.status_code, 200, r.text)
                result = _rpc_payload(r)["result"]
                return result, "".join(c.get("text", "") for c in result["content"])

            r = await rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                            "clientInfo": {"name": "e2e", "version": "1"}})
            self.assertEqual(r.status_code, 200, r.text)

            r = await rpc(2, "tools/list", {})
            self.assertEqual(r.status_code, 200, r.text)
            tools = {t["name"]: t for t in _rpc_payload(r)["result"]["tools"]}
            for name in ("list_my_companies", "list_requests", "list_my_tasks", "add_request_comment"):
                self.assertIn(name, tools)
            self.assertIn("company", tools["list_requests"]["inputSchema"]["properties"])

            result, text = await tool(3, "list_my_companies", {})
            self.assertFalse(result.get("isError"), result)
            rows = [json.loads(c["text"]) for c in result["content"]]  # one text block per list item
            self.assertEqual([c["subdomain"] for c in rows], ["e2s-a", "e2s-b"])

            result, text = await tool(4, "get_current_tenant", {"company": "e2s-b"})
            self.assertFalse(result.get("isError"), result)
            self.assertIn('"e2s-b"', text)

            result, text = await tool(5, "list_requests", {"company": "e2s-b"})
            self.assertTrue(result.get("isError"), result)
            self.assertIn("Unknown tool: list_requests", text)

            result, text = await tool(6, "list_requests", {})
            self.assertTrue(result.get("isError"), result)
            self.assertIn("company is required: one of e2s-a, e2s-b", text)

            request_id = await sync_to_async(self._request_in_a, thread_sensitive=True)()
            result, text = await tool(7, "add_request_comment", {"company": "e2s-a", "request_id": request_id, "body": "hi"})
            self.assertFalse(result.get("isError"), result)
            self.assertNotIn('"error"', text)
            log_tenants = await sync_to_async(
                lambda: list(AssistantActionLog.objects.values_list("tenant_id", flat=True)), thread_sensitive=True
            )()
            self.assertEqual(log_tenants, [self.a.id])

            # Criterion 10: a tenant token of A works neither on host B nor on the shared host,
            # and the user token does not work on a tenant host.
            tenant_token = await sync_to_async(_tenant_token, thread_sensitive=True)(self.user, self.a.id)
            tenant_headers = {**headers, "Authorization": f"Bearer {tenant_token}"}
            r = await rpc(8, "tools/list", {}, hdrs=tenant_headers)
            self.assertEqual(r.status_code, 401)
            r = await rpc(9, "tools/list", {}, host="e2s-b.kolberg.uz", hdrs=tenant_headers)
            self.assertEqual(r.status_code, 401)
            r = await rpc(10, "tools/list", {}, host="e2s-a.kolberg.uz")
            self.assertEqual(r.status_code, 401)
            r = await rpc(11, "tools/list", {}, host="e2s-a.kolberg.uz", hdrs=tenant_headers)
            self.assertEqual(r.status_code, 200, r.text)
        finally:
            await to_app.put({"type": "lifespan.shutdown"})
            await asyncio.wait_for(from_app.get(), timeout=30)
            await asyncio.wait_for(lifespan, timeout=30)


# ---------------------------------------------------------------------------
# Step 9 — tenant hosts unchanged
# ---------------------------------------------------------------------------


@override_settings(**_SHARED_SETTINGS)
class TenantHostUnchangedTests(TestCase):
    def setUp(self):
        from apps.mcp_server.oauth.models import OAuthClient

        self.tenant = _tenant("thu-a", modules=("requests",))
        self.user = User.objects.create_user(username="thu-user", password="x")
        _member(self.user, self.tenant, TenantUserRole.ROLE_REQUESTER)
        OAuthClient.objects.create(client_id="c1", redirect_uris=[_REDIRECT])

    def tearDown(self):
        _reset_context()

    def test_discovery_on_tenant_host(self):
        status, body, _ = _asgi("thu-a.kolberg.uz", "/.well-known/oauth-authorization-server")
        self.assertEqual(status, 200)
        self.assertEqual(body["issuer"], "https://thu-a.kolberg.uz/mcp")

    def test_login_on_tenant_host_signs_tenant(self):
        from asgiref.sync import async_to_sync
        from django.core import signing
        from mcp.server.auth.provider import AuthorizationParams
        from mcp.shared.auth import OAuthClientInformationFull
        from apps.mcp_server.oauth.provider import KolbergOAuthProvider

        _bind_tenant(self.tenant)
        url = async_to_sync(KolbergOAuthProvider().authorize)(
            OAuthClientInformationFull(client_id="c1", redirect_uris=[_REDIRECT]),
            AuthorizationParams(state="st", scopes=["mcp"], code_challenge="A" * 43, redirect_uri=_REDIRECT,
                                redirect_uri_provided_explicitly=True, resource="https://thu-a.kolberg.uz/mcp"),
        )
        self.assertTrue(url.startswith("https://thu-a.kolberg.uz/mcp/login/?t="), url)
        self.assertEqual(signing.loads(url.split("t=", 1)[1], salt=_SIGN_SALT)["tenant_id"], self.tenant.id)
        r = self.client.get(f"/mcp/login/?t={_signed(self.tenant.id)}", HTTP_HOST="thu-a.kolberg.uz")
        self.assertEqual(r.status_code, 200)

    def test_tools_without_company_and_get_current_tenant(self):
        from asgiref.sync import async_to_sync
        from apps.mcp_server.auth import set_request_token
        from apps.mcp_server.server import mcp

        _bind_tenant(self.tenant)
        set_request_token(_tenant_token(self.user, self.tenant.id))
        names = {t.name for t in async_to_sync(mcp.list_tools)()}
        self.assertIn("list_my_companies", names)
        self.assertIn("list_requests", names)
        text = _text(async_to_sync(mcp.call_tool)("get_current_tenant", {}))
        self.assertIn('"thu-a"', text)

    def test_service_key_still_works_on_tenant_host(self):
        from asgiref.sync import async_to_sync
        from apps.mcp_server.http.service_key import reject_service_key_on_shared_host, with_service_key_auth
        _, raw_key = _provision(self.tenant)
        seen = {}

        async def inner(scope, receive, send):
            seen["auth"] = dict(scope["headers"]).get(b"authorization", b"").decode()
            await send({"type": "http.response.start", "status": 200, "headers": []})

        sent = []

        async def send(message):
            sent.append(message)

        _bind_tenant(self.tenant)
        app = reject_service_key_on_shared_host(with_service_key_auth(inner))
        async_to_sync(app)({"type": "http", "headers": [(b"x-service-key", raw_key.encode())]}, None, send)
        self.assertEqual(sent[0]["status"], 200)
        self.assertTrue(seen["auth"].startswith("Bearer "))
