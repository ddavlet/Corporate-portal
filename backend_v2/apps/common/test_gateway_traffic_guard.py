from unittest.mock import patch

import requests
from django.conf import settings
from django.test import SimpleTestCase
from requests.adapters import HTTPAdapter

from apps.modules.telegram_approvals.services import post_messaging_gateway
from config import gateway_test_guard
from config.gateway_test_guard import RealGatewayCallInTests


def _ok_response():
    resp = requests.models.Response()
    resp.status_code = 200
    resp._content = b"ok"
    return resp


class GatewayTrafficGuardTests(SimpleTestCase):
    """Guards prod: post-deploy tests run with the live gateway URLs in env (gateway_logs 404 bursts)."""

    def test_gateway_urls_are_empty_under_tests(self):
        self.assertEqual(settings.MESSAGING_GATEWAY_SEND_URL, "")
        self.assertEqual(settings.MESSAGING_GATEWAY_ADMIN_URL, "")

    def test_guard_is_installed_on_http_adapter(self):
        self.assertIs(HTTPAdapter.send, gateway_test_guard._guarded_send)

    def test_request_to_gateway_host_is_blocked(self):
        for url in (
            "http://tg_gateway:8080/v1/messaging/send",
            "http://tg-gateway:8080/v1/messaging/send",
            "http://TG_GATEWAY:8080/v1/messaging/commands/set",
        ):
            with self.subTest(url=url), patch.object(gateway_test_guard, "_original_send") as real_send:
                with self.assertRaises(RealGatewayCallInTests) as ctx:
                    requests.post(url, json={"action": "send"}, timeout=1)
                self.assertIsInstance(ctx.exception, requests.ConnectionError)
                real_send.assert_not_called()

    def test_request_to_other_host_passes_through(self):
        prepared = requests.Request("GET", "http://example.invalid/ping").prepare()
        with patch.object(gateway_test_guard, "_original_send", return_value=_ok_response()) as real_send:
            resp = HTTPAdapter().send(prepared, timeout=1)
        real_send.assert_called_once()
        self.assertEqual(resp.status_code, 200)

    def test_post_messaging_gateway_is_noop_without_url(self):
        with patch("apps.modules.telegram_approvals.services.requests.post") as mocked_post:
            result = post_messaging_gateway(tenant=None, payload={"action": "send_interactive"})
        self.assertIsNone(result)
        mocked_post.assert_not_called()

    def test_repeated_install_does_not_wrap_twice(self):
        original = gateway_test_guard._original_send
        gateway_test_guard.install()
        self.assertIs(HTTPAdapter.send, gateway_test_guard._guarded_send)
        self.assertIs(gateway_test_guard._original_send, original)
        self.assertFalse(getattr(original, "_gateway_test_guard", False))
