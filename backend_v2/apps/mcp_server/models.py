from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils import timezone


class McpServiceCredential(models.Model):
    """A long-lived, tenant-scoped API key for non-human MCP callers.

    Resolves to a real `service_user` with an active TenantMembership and an
    admin TenantUserRole in every one of `tenants` (see
    apps/mcp_server/services.py::sync_tenant_access). That is what lets every
    existing tool and every require_module_access/require_admin_access check
    work for a service caller with zero changes to tools/*.py — the service
    caller genuinely is a tenant admin, just not a human.
    """

    key_prefix = models.CharField(max_length=16, unique=True, db_index=True)
    key_hash = models.CharField(max_length=255)
    name = models.CharField(max_length=255)
    service_user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="mcp_service_credential",
    )
    tenants = models.ManyToManyField(
        "tenants.Tenant", related_name="mcp_service_credentials", blank=True
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "mcp_service_credential"

    def __str__(self) -> str:
        return f"{self.name} ({self.key_prefix})"


class AssistantActionLog(models.Model):
    """One row per call of a writing assistant tool (resend, message, notify_me, comment).

    Written by apps/mcp_server/assistant_actions.py::action_log. delivery_attempted=True means
    the call reached its side effect (gateway send or comment); the row is reserved before it,
    and daily limits count these rows. Never stores bot tokens, chat ids or gateway payloads.
    """

    ACTION_RESEND_REQUEST_CARD = "resend_request_card"
    ACTION_RESEND_INVEST_RETURN_CARD = "resend_invest_return_card"
    ACTION_RESEND_PROJECT_INVESTMENT_CARD = "resend_project_investment_card"
    ACTION_SEND_MESSAGE = "send_message"
    ACTION_ADD_COMMENT = "add_comment"
    ACTION_NOTIFY_ME = "notify_me"
    ACTION_CHOICES = [
        (ACTION_RESEND_REQUEST_CARD, ACTION_RESEND_REQUEST_CARD),
        (ACTION_RESEND_INVEST_RETURN_CARD, ACTION_RESEND_INVEST_RETURN_CARD),
        (ACTION_RESEND_PROJECT_INVESTMENT_CARD, ACTION_RESEND_PROJECT_INVESTMENT_CARD),
        (ACTION_SEND_MESSAGE, ACTION_SEND_MESSAGE),
        (ACTION_ADD_COMMENT, ACTION_ADD_COMMENT),
        (ACTION_NOTIFY_ME, ACTION_NOTIFY_ME),
    ]

    RESULT_OK = "ok"
    RESULT_ERROR = "error"
    RESULT_LIMITED = "limited"
    RESULT_CHOICES = [
        (RESULT_OK, RESULT_OK),
        (RESULT_ERROR, RESULT_ERROR),
        (RESULT_LIMITED, RESULT_LIMITED),
    ]

    CHANNEL_USER = "user"
    CHANNEL_SERVICE_KEY = "service_key"
    CHANNEL_CHOICES = [
        (CHANNEL_USER, CHANNEL_USER),
        (CHANNEL_SERVICE_KEY, CHANNEL_SERVICE_KEY),
    ]

    TARGET_REQUEST = "request"
    TARGET_INVEST_RETURN = "invest_return"
    TARGET_PROJECT_INVESTMENT = "project_investment"
    TARGET_USER = "user"
    TARGET_CHOICES = [
        (TARGET_REQUEST, TARGET_REQUEST),
        (TARGET_INVEST_RETURN, TARGET_INVEST_RETURN),
        (TARGET_PROJECT_INVESTMENT, TARGET_PROJECT_INVESTMENT),
        (TARGET_USER, TARGET_USER),
    ]

    tenant = models.ForeignKey(
        "tenants.Tenant",
        on_delete=models.CASCADE,
        related_name="assistant_action_logs",
        db_index=False,
    )
    created_at = models.DateTimeField(default=timezone.now)
    action = models.CharField(max_length=40, choices=ACTION_CHOICES)
    result = models.CharField(max_length=10, choices=RESULT_CHOICES)
    actor_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    channel = models.CharField(max_length=20, choices=CHANNEL_CHOICES)
    credential_name = models.CharField(max_length=255, blank=True)
    target_type = models.CharField(max_length=30, choices=TARGET_CHOICES)
    target_id = models.IntegerField(null=True, blank=True)
    approval_id = models.IntegerField(null=True, blank=True)
    recipient_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    telegram_message_id = models.BigIntegerField(null=True, blank=True)
    delivery_attempted = models.BooleanField(default=False)
    text = models.TextField(blank=True)
    error = models.CharField(max_length=500, blank=True)

    class Meta:
        db_table = "mcp_assistant_action_log"
        indexes = [
            models.Index(fields=["tenant", "created_at"], name="mcp_aal_tenant_created_idx"),
            models.Index(
                fields=["tenant", "target_type", "target_id", "created_at"],
                name="mcp_aal_tenant_target_idx",
            ),
            models.Index(
                fields=["tenant", "action", "recipient_user", "created_at"],
                name="mcp_aal_tenant_recipient_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.action} {self.result} ({self.target_type} {self.target_id})"
