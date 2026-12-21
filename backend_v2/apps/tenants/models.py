from django.conf import settings
from django.core.validators import RegexValidator
from django.db import models

from apps.tenants.security import decrypt_secret, encrypt_secret


class Tenant(models.Model):
    name = models.CharField(max_length=120)
    subdomain = models.SlugField(max_length=60, unique=True)
    is_active = models.BooleanField(default=True)
    telegram_otp_enabled = models.BooleanField(default=False)
    telegram_bot_token_enc = models.TextField(blank=True, default="")
    telegram_bot_username = models.CharField(max_length=128, blank=True, default="")
    mcp_enabled = models.BooleanField(default=False)

    # Cash expense `external_id`: optional prefix before zero-padded numeric part (e.g. "1-", or empty).
    cash_expense_external_id_prefix = models.CharField(max_length=32, default="1-")
    cash_expense_external_id_digit_width = models.PositiveSmallIntegerField(default=9)

    # Payroll document `doc_id` (matched from request `expense_id`): prefix + zero-padded numeric part.
    payroll_doc_id_prefix = models.CharField(max_length=32, default="1-")
    payroll_doc_id_digit_width = models.PositiveSmallIntegerField(default=9)

    # If enabled, creating a payroll accrual (natively or via n8n import) also
    # auto-creates a single linked payment Request for the whole document.
    create_payment_request_on_payroll_accrual = models.BooleanField(default=False)

    PAYROLL_PAYOUT_MODE_PORTAL = "portal"
    PAYROLL_PAYOUT_MODE_LEGACY = "legacy"
    PAYROLL_PAYOUT_MODE_CHOICES = [
        (PAYROLL_PAYOUT_MODE_PORTAL, "Через портал"),
        (PAYROLL_PAYOUT_MODE_LEGACY, "Как раньше"),
    ]
    # portal: salary is paid out via cash expenses created from the accrual
    # (partial payouts, request auto-PAYED at 100%); legacy: payment step in Telegram.
    payroll_payout_mode = models.CharField(
        max_length=16, choices=PAYROLL_PAYOUT_MODE_CHOICES, default=PAYROLL_PAYOUT_MODE_LEGACY
    )

    def set_telegram_bot_token(self, token: str) -> None:
        self.telegram_bot_token_enc = encrypt_secret(token.strip())

    def get_telegram_bot_token(self) -> str:
        return decrypt_secret(self.telegram_bot_token_enc).strip()

    def __str__(self) -> str:
        return f"{self.subdomain} ({self.name})"


class TenantMembership(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, db_index=False)
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="memberships")
    is_active = models.BooleanField(default=True)

    class Meta:
        unique_together = [("user", "tenant")]

    def __str__(self) -> str:
        return f"{self.user_id} -> {self.tenant_id}"


class TenantModuleConfig(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="module_configs", db_index=False)
    module_key = models.CharField(max_length=100)
    is_enabled = models.BooleanField(default=False)

    class Meta:
        unique_together = [("tenant", "module_key")]

    def __str__(self) -> str:
        return f"{self.tenant_id}::{self.module_key}={self.is_enabled}"


class TenantUserRole(models.Model):
    ROLE_REQUESTER = "requester"
    ROLE_APPROVER = "approver"
    ROLE_ADMIN = "admin"
    ROLE_DIRECTOR = "director"
    ROLE_CASHIER = "cashier"
    ROLE_ACCOUNTANT = "accountant"
    ROLE_INVESTOR = "investor"

    ROLE_CHOICES = [
        (ROLE_REQUESTER, ROLE_REQUESTER),
        (ROLE_APPROVER, ROLE_APPROVER),
        (ROLE_ADMIN, ROLE_ADMIN),
        (ROLE_DIRECTOR, ROLE_DIRECTOR),
        (ROLE_CASHIER, ROLE_CASHIER),
        (ROLE_ACCOUNTANT, ROLE_ACCOUNTANT),
        (ROLE_INVESTOR, ROLE_INVESTOR),
    ]

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="tenant_user_roles", db_index=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tenant_roles")
    role = models.CharField(max_length=30, choices=ROLE_CHOICES)

    class Meta:
        unique_together = [("tenant", "user", "role")]

    def __str__(self) -> str:
        return f"{self.tenant_id}::{self.user_id}::{self.role}"


class TenantUserPreference(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="user_preferences", db_index=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tenant_preferences")
    key = models.CharField(max_length=120)
    value = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("tenant", "user", "key")]

    def __str__(self) -> str:
        return f"{self.tenant_id}::{self.user_id}::{self.key}"


class TenantIntegrationConfig(models.Model):
    tenant = models.OneToOneField(Tenant, on_delete=models.CASCADE, related_name="integration_config")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="updated_tenant_integration_configs",
        null=True,
        blank=True,
    )

    n8n_integration_token_enc = models.TextField(blank=True, default="")
    requests_file_gateway_token_enc = models.TextField(blank=True, default="")
    telegram_oidc_client_id = models.CharField(max_length=120, blank=True, default="")
    telegram_oidc_client_secret_enc = models.TextField(blank=True, default="")
    telegram_oidc_redirect_uri = models.TextField(blank=True, default="")

    messaging_gateway_feedback_recipient_id = models.BigIntegerField(null=True, blank=True)
    messaging_gateway_feedback_action = models.CharField(max_length=100, blank=True, default="")

    # Full n8n Chat Trigger URL, e.g. https://dev.kolberg.uz/webhook/<id>/chat
    request_ai_chat_webhook_url = models.TextField(blank=True, default="")

    class Meta:
        db_table = "tenant_integration_configs"

    def set_n8n_integration_token(self, token: str) -> None:
        self.n8n_integration_token_enc = encrypt_secret((token or "").strip())

    def get_n8n_integration_token(self) -> str:
        return decrypt_secret(self.n8n_integration_token_enc).strip()

    def set_requests_file_gateway_token(self, token: str) -> None:
        self.requests_file_gateway_token_enc = encrypt_secret((token or "").strip())

    def get_requests_file_gateway_token(self) -> str:
        return decrypt_secret(self.requests_file_gateway_token_enc).strip()

    def set_telegram_oidc_client_secret(self, secret: str) -> None:
        self.telegram_oidc_client_secret_enc = encrypt_secret((secret or "").strip())

    def get_telegram_oidc_client_secret(self) -> str:
        return decrypt_secret(self.telegram_oidc_client_secret_enc).strip()


def _digits_validator(length: int) -> RegexValidator:
    return RegexValidator(rf"\A[0-9]{{{length}}}\Z", f"Должно быть ровно {length} цифр.")


class TenantRequisites(models.Model):
    """
    Legal and bank details of the company, as printed in documents. One legal entity per tenant.

    `bank_account` is the settlement account shown to counterparties; balances and statements
    live on `wallets.BankAccount` and are not linked to it. Do not add identity document data
    of the director (passport number, PINFL, birth date) here.
    """

    tenant = models.OneToOneField(Tenant, on_delete=models.CASCADE, related_name="requisites")

    full_name = models.CharField("Полное название", max_length=255, blank=True, default="")
    short_name = models.CharField("Краткое название", max_length=255, blank=True, default="")
    legal_form = models.CharField("Организационно-правовая форма", max_length=120, blank=True, default="")
    inn = models.CharField("ИНН (STIR)", max_length=9, blank=True, default="", validators=[_digits_validator(9)])

    region = models.CharField("Регион", max_length=120, blank=True, default="")
    district = models.CharField("Район", max_length=120, blank=True, default="")
    address = models.CharField("Адрес", max_length=500, blank=True, default="")
    phone = models.CharField("Телефон компании", max_length=50, blank=True, default="")

    ifut_code = models.CharField("ИФУТ (ОКЭД)", max_length=20, blank=True, default="")
    okonx_code = models.CharField("ОКОНХ", max_length=20, blank=True, default="")
    ktut_code = models.CharField("КТУТ (ОКПО)", max_length=20, blank=True, default="")

    registration_date = models.DateField("Дата регистрации", null=True, blank=True)
    registration_number = models.CharField("Номер регистрации", max_length=50, blank=True, default="")
    registration_authority = models.CharField("Кем зарегистрировано", max_length=255, blank=True, default="")

    bank_name = models.CharField("Название банка", max_length=255, blank=True, default="")
    bank_mfo = models.CharField("МФО банка", max_length=5, blank=True, default="", validators=[_digits_validator(5)])
    bank_account = models.CharField(
        "Расчётный счёт", max_length=20, blank=True, default="", validators=[_digits_validator(20)]
    )

    director_name = models.CharField("ФИО руководителя", max_length=255, blank=True, default="")
    director_position = models.CharField("Должность руководителя", max_length=120, blank=True, default="")

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tenant_requisites"

    def __str__(self) -> str:
        return f"{self.tenant_id}::requisites"
