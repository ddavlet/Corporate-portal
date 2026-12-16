"""
Django login view for the MCP OAuth flow.

URL: https://<tenant>.<BASE_DOMAIN>/mcp/login/?t=<signed_params>

The signed params carry tenant_id; it must match the host tenant, and the user
must be an active member of it. The OTP is delivered via that tenant's bot.

URL: https://<PORTAL_SHARED_HOST>/mcp/login/?t=<signed_params> (SharedHostMcpLoginView)

The signed tenant_id must be None; the user needs at least one MCP company. The OTP
goes via the bot of resolve_mcp_otp_tenant(user); the authorization code has no tenant.

Two-step flow:
  Step 1 — username form  → triggers OTP via Telegram
  Step 2 — OTP form       → verifies code, creates authorization code, redirects to client
"""

from __future__ import annotations

from urllib.parse import urlencode

from django.core import signing
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBadRequest
from django.shortcuts import render
from django.views import View

from apps.mcp_server.routing import mcp_http_enabled, mcp_shared_host_enabled

_SIGN_SALT = "mcp-oauth-authorize"
_SIGN_MAX_AGE = 600  # 10 min
_CLIENT_NAME_MAX_CHARS = 64


def _decode_params(t: str) -> dict | None:
    try:
        return signing.loads(t, salt=_SIGN_SALT, max_age=_SIGN_MAX_AGE)
    except signing.BadSignature:
        return None


def _is_member(user, tenant) -> bool:
    from apps.tenants.models import TenantMembership

    return TenantMembership.objects.filter(user=user, tenant=tenant, is_active=True).exists()


class McpLoginView(View):
    template_name = "mcp_oauth/login.html"

    def dispatch(self, request, *args, **kwargs):
        tenant = getattr(request, "tenant", None)
        if not mcp_http_enabled() or tenant is None or not tenant.mcp_enabled:
            raise Http404()
        return super().dispatch(request, *args, **kwargs)

    no_access_error = "Нет доступа к этой компании."

    # Hooks overridden by SharedHostMcpLoginView; on a tenant host everything is request.tenant.
    def _code_tenant_id(self, request) -> int | None:
        return request.tenant.id

    def _has_access(self, request, user) -> bool:
        return _is_member(user, request.tenant)

    def _otp_tenant(self, request, user):
        return request.tenant

    def _params_for_tenant(self, request, t: str) -> dict | None:
        params = _decode_params(t)
        if not params or "tenant_id" not in params or params["tenant_id"] != self._code_tenant_id(request):
            return None
        return params

    def _client_context(self, params: dict) -> dict:
        """Who asks for access and where the code goes: shown on the page and in the OTP message."""
        from apps.mcp_server.oauth.models import OAuthClient
        from apps.mcp_server.oauth.redirects import redirect_host

        name = (
            OAuthClient.objects.filter(client_id=params.get("client_id"))
            .values_list("client_name", flat=True)
            .first()
        )
        return {
            "client_name": (name or "").strip()[:_CLIENT_NAME_MAX_CHARS] or "без названия",
            "redirect_host": redirect_host(params.get("redirect_uri", "")),
        }

    def _otp_purpose(self, params: dict) -> str:
        ctx = self._client_context(params)
        return f"Подключение MCP-клиента «{ctx['client_name']}» → {ctx['redirect_host']}"

    def _render(self, request, params: dict, context: dict) -> HttpResponse:
        return render(request, self.template_name, {**self._client_context(params), **context})

    def get(self, request: HttpRequest) -> HttpResponse:
        t = request.GET.get("t", "")
        params = self._params_for_tenant(request, t)
        if not params:
            return HttpResponseBadRequest("Invalid or expired authorization request.")
        return self._render(request, params, {"t": t, "step": "username"})

    def post(self, request: HttpRequest) -> HttpResponse:
        t = request.POST.get("t", "")
        params = self._params_for_tenant(request, t)
        if not params:
            return HttpResponseBadRequest("Invalid or expired authorization request.")

        step = request.POST.get("step", "username")

        if step == "username":
            return self._handle_username(request, t, params)
        if step == "otp":
            return self._handle_otp(request, t, params)
        return HttpResponseBadRequest("Unknown step.")

    # ------------------------------------------------------------------

    def _handle_username(self, request, t, params):
        username = request.POST.get("username", "").strip()
        if not username:
            return self._render(request, params, {
                "t": t, "step": "username", "error": "Введите имя пользователя."
            })

        from apps.accounts.models import User
        from apps.accounts.otp import OtpError, send_otp

        try:
            user = User.objects.get(username=username, is_active=True)
        except User.DoesNotExist:
            return self._render(request, params, {
                "t": t, "step": "username", "error": "Пользователь не найден."
            })

        if not self._has_access(request, user):
            return self._render(request, params, {
                "t": t, "step": "username", "error": self.no_access_error
            })

        ip = request.META.get("HTTP_X_REAL_IP") or request.META.get("REMOTE_ADDR") or ""
        try:
            send_otp(
                user=user, tenant=self._otp_tenant(request, user), ip=ip, purpose=self._otp_purpose(params)
            )
        except OtpError as exc:
            return self._render(request, params, {
                "t": t, "step": "username", "error": str(exc),
            })

        return self._render(request, params, {
            "t": t, "step": "otp", "username": username,
        })

    def _handle_otp(self, request, t, params):
        username = request.POST.get("username", "").strip()
        otp_code = request.POST.get("otp", "").strip()

        from apps.accounts.models import User
        from apps.accounts.otp import OtpError, verify_otp

        try:
            user = User.objects.get(username=username, is_active=True)
        except User.DoesNotExist:
            return self._render(request, params, {
                "t": t, "step": "username", "error": "Пользователь не найден."
            })

        if not self._has_access(request, user):
            return self._render(request, params, {
                "t": t, "step": "username", "error": self.no_access_error
            })

        try:
            verify_otp(user=user, code=otp_code, tenant=self._otp_tenant(request, user))
        except OtpError as exc:
            return self._render(request, params, {
                "t": t, "step": "otp", "username": username,
                "error": str(exc),
            })

        # OTP verified — create authorization code and redirect
        from apps.mcp_server.oauth.provider import create_authorization_code

        code = create_authorization_code(
            client_id=params["client_id"],
            user_id=user.id,
            tenant_id=self._code_tenant_id(request),
            redirect_uri=params["redirect_uri"],
            redirect_uri_provided_explicitly=params["redirect_uri_provided_explicitly"],
            code_challenge=params["code_challenge"],
            code_challenge_method="S256",
            scopes=params.get("scopes") or [],
            state=params.get("state") or "",
        )

        qs = urlencode({"code": code, "state": params.get("state") or ""})
        return HttpResponse(
            status=302,
            headers={"Location": f"{params['redirect_uri']}?{qs}"},
        )


class SharedHostMcpLoginView(McpLoginView):
    """/mcp/login/ on the shared portal host: no tenant; access to any MCP company is enough."""

    no_access_error = "Нет доступа к MCP ни в одной компании."
    no_otp_tenant_error = (
        "Нет компании с включённым входом по коду Telegram. "
        "Попросите администратора включить вход по коду в одной из ваших компаний с MCP."
    )

    def dispatch(self, request, *args, **kwargs):
        if (
            not mcp_http_enabled()
            or not mcp_shared_host_enabled()
            or not getattr(request, "portal_shared_host", False)
        ):
            raise Http404()
        return View.dispatch(self, request, *args, **kwargs)

    def _code_tenant_id(self, request) -> int | None:
        return None

    def _params_for_tenant(self, request, t: str) -> dict | None:
        from apps.mcp_server.oauth.redirects import is_allowed_shared_redirect_uri

        params = super()._params_for_tenant(request, t)
        if not params or not is_allowed_shared_redirect_uri(params.get("redirect_uri", "")):
            return None
        return params

    def _has_access(self, request, user) -> bool:
        from apps.mcp_server.companies import available_companies

        return bool(available_companies(user.id))

    def _otp_tenant(self, request, user):
        from apps.accounts.otp import OtpError, resolve_mcp_otp_tenant

        try:
            return resolve_mcp_otp_tenant(user)
        except OtpError as exc:
            raise OtpError(self.no_otp_tenant_error) from exc


_tenant_login_view = McpLoginView.as_view()
_shared_host_login_view = SharedHostMcpLoginView.as_view()


def mcp_login_view(request, *args, **kwargs):
    """/mcp/login/: the shared portal host (SharedHostTenantMiddleware) or a tenant host."""
    if getattr(request, "portal_shared_host", False):
        return _shared_host_login_view(request, *args, **kwargs)
    return _tenant_login_view(request, *args, **kwargs)
