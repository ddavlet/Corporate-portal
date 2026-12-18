from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils import timezone


class AssistantActionLog(models.Model):
    """One row per call of a writing assistant tool (resend, message, notify_me, comment,
    reject, user message, expense link, user search, confirmed request edits).

    Written by apps/mcp_server/assistant_actions.py::action_log. delivery_attempted=True means
    the call reached its side effect (gateway send or comment); the row is reserved before it,
    and daily limits count these rows. Never stores bot tokens, chat ids or gateway payloads.
    phase: preview (dry_run, nothing changed) or execute for tools with dry_run; empty otherwise.
    Request edits keep their request states in AssistantRequestSnapshot; an undo points to the
    undone row through parent_action.
    """

    ACTION_RESEND_REQUEST_CARD = "resend_request_card"
    ACTION_RESEND_INVEST_RETURN_CARD = "resend_invest_return_card"
    ACTION_RESEND_PROJECT_INVESTMENT_CARD = "resend_project_investment_card"
    ACTION_SEND_MESSAGE = "send_message"
    ACTION_ADD_COMMENT = "add_comment"
    ACTION_NOTIFY_ME = "notify_me"
    ACTION_REJECT_REQUEST = "reject_request"
    ACTION_SEND_USER_MESSAGE = "send_user_message"
    ACTION_LINK_EXPENSE = "link_expense"
    ACTION_FIND_USER = "find_user"
    # Confirmed request edits (apps/mcp_server/tools/assistant_request_edits.py).
    ACTION_UPDATE_REQUEST = "update_request"
    ACTION_UNLINK_EXPENSE = "unlink_expense"
    ACTION_UNDO_ACTION = "undo_action"
    ACTION_SET_REQUEST_STATUS = "set_request_status"
    ACTION_SET_APPROVAL_DECISION = "set_approval_decision"
    ACTION_DELETE_REQUEST = "delete_request"
    ACTION_MERGE_REQUESTS = "merge_requests"
    ACTION_CHOICES = [
        (ACTION_RESEND_REQUEST_CARD, ACTION_RESEND_REQUEST_CARD),
        (ACTION_RESEND_INVEST_RETURN_CARD, ACTION_RESEND_INVEST_RETURN_CARD),
        (ACTION_RESEND_PROJECT_INVESTMENT_CARD, ACTION_RESEND_PROJECT_INVESTMENT_CARD),
        (ACTION_SEND_MESSAGE, ACTION_SEND_MESSAGE),
        (ACTION_ADD_COMMENT, ACTION_ADD_COMMENT),
        (ACTION_NOTIFY_ME, ACTION_NOTIFY_ME),
        (ACTION_REJECT_REQUEST, ACTION_REJECT_REQUEST),
        (ACTION_SEND_USER_MESSAGE, ACTION_SEND_USER_MESSAGE),
        (ACTION_LINK_EXPENSE, ACTION_LINK_EXPENSE),
        (ACTION_FIND_USER, ACTION_FIND_USER),
        (ACTION_UPDATE_REQUEST, ACTION_UPDATE_REQUEST),
        (ACTION_UNLINK_EXPENSE, ACTION_UNLINK_EXPENSE),
        (ACTION_UNDO_ACTION, ACTION_UNDO_ACTION),
        (ACTION_SET_REQUEST_STATUS, ACTION_SET_REQUEST_STATUS),
        (ACTION_SET_APPROVAL_DECISION, ACTION_SET_APPROVAL_DECISION),
        (ACTION_DELETE_REQUEST, ACTION_DELETE_REQUEST),
        (ACTION_MERGE_REQUESTS, ACTION_MERGE_REQUESTS),
    ]
    # Every confirmed request edit counts towards one daily ceiling per company (undo included);
    # deletes and merges have their own smaller ceiling on top of it.
    EDIT_ACTIONS = (
        ACTION_UPDATE_REQUEST,
        ACTION_UNLINK_EXPENSE,
        ACTION_UNDO_ACTION,
        ACTION_SET_REQUEST_STATUS,
        ACTION_SET_APPROVAL_DECISION,
        ACTION_DELETE_REQUEST,
        ACTION_MERGE_REQUESTS,
    )
    DELETE_MERGE_ACTIONS = (
        ACTION_DELETE_REQUEST,
        ACTION_MERGE_REQUESTS,
    )

    PHASE_PREVIEW = "preview"
    PHASE_EXECUTE = "execute"
    PHASE_CHOICES = [
        (PHASE_PREVIEW, PHASE_PREVIEW),
        (PHASE_EXECUTE, PHASE_EXECUTE),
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
    # Service keys were removed; the value stays for rows written before that.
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
    # db_default keeps inserts of the previous image working after a rollback.
    phase = models.CharField(max_length=10, choices=PHASE_CHOICES, blank=True, default="", db_default="")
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
    # undo_assistant_action: the action this row undoes.
    parent_action = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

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


class AssistantRequestSnapshot(models.Model):
    """State of one request before and after a confirmed assistant edit (one row per request).

    Written by apps/mcp_server/request_edit_actions.py::journaled_edit in the transaction of the
    edit and its journal row. before/after are apps/mcp_server/request_snapshots.py states;
    the hashes cover only fields that reading a request or refreshing its cards never change.
    effects_state tracks external effects run after commit (notify=true): undo is refused
    while they are pending or failed.
    """

    EFFECTS_NONE = "none"
    EFFECTS_PENDING = "pending"
    EFFECTS_DONE = "done"
    EFFECTS_FAILED = "failed"
    EFFECTS_CHOICES = [
        (EFFECTS_NONE, EFFECTS_NONE),
        (EFFECTS_PENDING, EFFECTS_PENDING),
        (EFFECTS_DONE, EFFECTS_DONE),
        (EFFECTS_FAILED, EFFECTS_FAILED),
    ]

    tenant = models.ForeignKey(
        "tenants.Tenant",
        on_delete=models.CASCADE,
        related_name="+",
        db_index=False,
    )
    action_log = models.ForeignKey(
        AssistantActionLog,
        on_delete=models.CASCADE,
        related_name="request_snapshots",
        db_index=False,
    )
    # No FK: the snapshot must outlive any change of the request row.
    request_id = models.BigIntegerField()
    before = models.JSONField()
    after = models.JSONField(null=True, blank=True)
    before_hash = models.CharField(max_length=64)
    after_hash = models.CharField(max_length=64, blank=True, default="")
    effects_state = models.CharField(
        max_length=10,
        choices=EFFECTS_CHOICES,
        default=EFFECTS_NONE,
        db_default=EFFECTS_NONE,
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "mcp_assistant_request_snapshot"
        constraints = [
            models.UniqueConstraint(fields=["action_log", "request_id"], name="mcp_ars_action_request_uniq"),
        ]
        indexes = [
            models.Index(fields=["tenant", "request_id", "created_at"], name="mcp_ars_tenant_request_idx"),
        ]

    def __str__(self) -> str:
        return f"snapshot request {self.request_id} (action {self.action_log_id})"


class AssistantConfirmToken(models.Model):
    """A used confirmation token of a confirmed assistant edit (apps/mcp_server/edit_tokens.py).

    Tokens are stateless until used: the row is written together with the edit, and the unique
    token_hash makes a second execution with the same token fail. Only the SHA-256 of the token
    is stored.
    """

    tenant = models.ForeignKey(
        "tenants.Tenant",
        on_delete=models.CASCADE,
        related_name="+",
    )
    actor_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    tool = models.CharField(max_length=40)
    token_hash = models.CharField(max_length=64, unique=True)
    used_at = models.DateTimeField(default=timezone.now)
    action_log = models.ForeignKey(
        AssistantActionLog,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "mcp_assistant_confirm_token"

    def __str__(self) -> str:
        return f"{self.tool} token (action {self.action_log_id})"
