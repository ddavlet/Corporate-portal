"""OTP codes come from a CSPRNG (secrets), not from the predictable `random` module."""

import re
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from apps.accounts import otp
from apps.tenants.models import Tenant, TenantMembership

User = get_user_model()


class OtpCodeGenerationTests(SimpleTestCase):
    def test_code_has_otp_digits_and_only_digits(self):
        for _ in range(50):
            code = otp._generate_code()
            self.assertEqual(len(code), otp.OTP_DIGITS)
            self.assertTrue(code.isdigit(), code)

    def test_leading_zeros_are_kept(self):
        with patch("apps.accounts.otp.secrets.randbelow", return_value=7) as randbelow:
            code = otp._generate_code()
        randbelow.assert_called_once_with(10**otp.OTP_DIGITS)
        self.assertEqual(code, "7".zfill(otp.OTP_DIGITS))

    def test_random_module_is_not_used(self):
        with patch("random.randint", side_effect=AssertionError("random.randint must not be used")):
            code = otp._generate_code()
        self.assertEqual(len(code), otp.OTP_DIGITS)


class SendOtpCodeSourceTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name="Acme", subdomain="acme-otp-gen", is_active=True, telegram_otp_enabled=True
        )
        self.tenant.set_telegram_bot_token("123456:OTP_TEST_BOT_TOKEN")
        self.tenant.save(update_fields=["telegram_bot_token_enc"])
        self.user = User.objects.create_user(username="otp_gen_user", password="x")
        self.user.telegram_chat_id = 777002
        self.user.save(update_fields=["telegram_chat_id"])
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, is_active=True)

    @patch("apps.accounts.otp.post_messaging_gateway", return_value={"ok": True})
    def test_send_otp_uses_secrets_code(self, gw_mock):
        with (
            patch("random.randint", side_effect=AssertionError("random.randint must not be used")),
            patch("apps.accounts.otp.secrets.randbelow", return_value=42),
        ):
            otp.send_otp(user=self.user, tenant=self.tenant)

        text = gw_mock.call_args.kwargs["payload"]["text"]
        sent = re.search(r"<code>(\d+)</code>", text).group(1)
        self.assertEqual(sent, "42".zfill(otp.OTP_DIGITS))
