"""OTP sends via messaging gateway; bot token is tenant-scoped."""

import logging
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase

from apps.tenants.models import Tenant, TenantMembership, TenantUserRole

User = get_user_model()


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class OtpMessagingGatewayTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name="Acme",
            subdomain="acme",
            is_active=True,
            telegram_otp_enabled=True,
        )
        self.tenant.set_telegram_bot_token("123456:OTP_TEST_BOT_TOKEN")
        self.tenant.save(update_fields=["telegram_bot_token_enc"])

        self.user = User.objects.create_user(username="otp_user", password="x")
        self.user.telegram_chat_id = 777001
        self.user.save(update_fields=["telegram_chat_id"])

        TenantMembership.objects.create(tenant=self.tenant, user=self.user, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.user, role=TenantUserRole.ROLE_REQUESTER)

    def _host(self):
        return {"HTTP_HOST": "acme.example.com"}

    @patch("apps.accounts.views_otp.post_messaging_gateway")
    def test_otp_request_uses_messaging_gateway_send_payload(self, gw_mock):
        gw_mock.return_value = {"ok": True, "message_id": 42}

        res = self.client.post(
            "/api/auth/otp/request/",
            {"username": "otp_user"},
            format="json",
            **self._host(),
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.content)
        gw_mock.assert_called_once()
        kwargs = gw_mock.call_args.kwargs
        self.assertEqual(kwargs["tenant"], self.tenant)
        payload = kwargs["payload"]
        self.assertEqual(payload["action"], "send")
        self.assertEqual(payload["recipient_id"], "777001")
        self.assertEqual(payload["format"], "html")
        self.assertEqual(payload["bot_token"], "123456:OTP_TEST_BOT_TOKEN")
        self.assertIn("<code>", payload["text"])

    @patch("apps.accounts.views_otp.post_messaging_gateway")
    def test_otp_request_returns_503_when_gateway_fails(self, gw_mock):
        gw_mock.return_value = None

        res = self.client.post(
            "/api/auth/otp/request/",
            {"username": "otp_user"},
            format="json",
            **self._host(),
        )
        self.assertEqual(res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE, res.content)

    @patch("apps.accounts.otp.post_messaging_gateway")
    def test_shared_send_otp_appends_escaped_purpose(self, gw_mock):
        from apps.accounts.otp import send_otp

        gw_mock.return_value = {"ok": True}
        send_otp(user=self.user, tenant=self.tenant, ip="1.2.3.4", purpose="Подключение «<b>x</b>» → claude.ai")
        text = gw_mock.call_args.kwargs["payload"]["text"]
        self.assertIn("<code>", text)
        self.assertIn("Подключение «&lt;b&gt;x&lt;/b&gt;» → claude.ai", text)
        self.assertNotIn("<b>x</b>", text)

        gw_mock.reset_mock()
        other = User.objects.create_user(username="otp_user_2", password="x")
        other.telegram_chat_id = 777002
        other.save(update_fields=["telegram_chat_id"])
        TenantMembership.objects.create(tenant=self.tenant, user=other, is_active=True)
        send_otp(user=other, tenant=self.tenant, ip="1.2.3.4")
        self.assertTrue(gw_mock.call_args.kwargs["payload"]["text"].endswith("Срок действия — 5 минут."))


class OtpAdminDiagnosticLoggingTests(APITestCase):
    """Проверяет, что сбой при отправке OTP-диагностики администраторам логируется, а не глотается тихо."""

    def setUp(self):
        self.tenant = Tenant.objects.create(
            name="DiagTenant",
            subdomain="diagtenant",
            is_active=True,
        )
        self.admin = User.objects.create_user(username="diag_otp_admin", password="x")
        self.admin.telegram_chat_id = 99991
        self.admin.save(update_fields=["telegram_chat_id"])
        TenantMembership.objects.create(tenant=self.tenant, user=self.admin, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.admin, role=TenantUserRole.ROLE_ADMIN)

    @patch("apps.accounts.views_otp._send_otp_via_gateway")
    def test_diagnostic_send_failure_is_logged_not_swallowed(self, mock_send):
        from apps.accounts.views_otp import _notify_tenant_admins

        mock_send.side_effect = RuntimeError("gateway exploded")

        with self.assertLogs("apps.accounts.views_otp", level=logging.ERROR) as log_ctx:
            # Не должно поднимать исключение — auth flow должен продолжиться
            _notify_tenant_admins(
                tenant=self.tenant,
                bot_token="fake-token",
                text="test diagnostic message",
            )

        self.assertTrue(
            any("OTP admin diagnostic send failed" in msg for msg in log_ctx.output),
            f"Expected log message not found in: {log_ctx.output}",
        )
        self.assertTrue(
            any(str(self.tenant.pk) in msg for msg in log_ctx.output),
            f"Tenant pk not found in log output: {log_ctx.output}",
        )
        self.assertTrue(
            any(str(self.admin.pk) in msg for msg in log_ctx.output),
            f"Admin pk not found in log output: {log_ctx.output}",
        )
