import re

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models

from apps.tenants.models import Tenant


class TelegramMessage(models.Model):
    """Sent Telegram message linked to a document in any module (task, approval, note, etc.)."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="telegram_messages", db_index=False)
    recipient_id = models.CharField(max_length=50)
    external_user_id = models.BigIntegerField(null=True, blank=True)
    message_id = models.BigIntegerField()
    sent_at = models.DateTimeField()

    # Resend tracking: mutated in-place when the card is re-sent.
    resend_count = models.PositiveSmallIntegerField(default=0)
    last_resend_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "telegram_messages"
        indexes = [
            models.Index(fields=["tenant", "recipient_id"], name="tgmsg_tenant_recipient_idx"),
            models.Index(fields=["message_id"], name="tgmsg_message_id_idx"),
        ]

    def __str__(self):
        return f"TelegramMessage(id={self.pk}, message_id={self.message_id}, recipient={self.recipient_id})"


class TelegramMessageHistory(models.Model):
    """
    Immutable audit log of every gateway action taken on a TelegramMessage.

    One row per action: send, edit, deactivate, resend_old (deactivation of old card during
    resend), resend_new (new card sent during resend), callback (Telegram button press),
    delete. Records the exact payload sent to the gateway and the response received, with
    bot_token redacted so the table is safe for developer inspection.
    """

    ACTION_SEND = "send"
    ACTION_EDIT = "edit"
    ACTION_DEACTIVATE = "deactivate"
    ACTION_RESEND_OLD = "resend_old"
    ACTION_RESEND_NEW = "resend_new"
    ACTION_CALLBACK = "callback"
    ACTION_DELETE = "delete"
    ACTION_CHOICES = [
        (ACTION_SEND, "Send (initial dispatch)"),
        (ACTION_EDIT, "Edit (card updated)"),
        (ACTION_DEACTIVATE, "Deactivate (buttons removed)"),
        (ACTION_RESEND_OLD, "Resend — old card deactivated"),
        (ACTION_RESEND_NEW, "Resend — new card sent"),
        (ACTION_CALLBACK, "Callback (button pressed in Telegram)"),
        (ACTION_DELETE, "Delete"),
    ]

    telegram_message = models.ForeignKey(
        TelegramMessage,
        on_delete=models.CASCADE,
        related_name="history",
        db_index=False,
    )
    action = models.CharField(max_length=20, choices=ACTION_CHOICES)

    # Telegram message_id at the moment of this action (old id for resend_old, new id for resend_new).
    message_id = models.BigIntegerField(null=True, blank=True)
    recipient_id = models.CharField(max_length=50, blank=True)
    external_user_id = models.BigIntegerField(null=True, blank=True)

    # Rendered content snapshot.
    text = models.TextField(blank=True)
    buttons = models.JSONField(null=True, blank=True)

    # Gateway round-trip — bot_token is always redacted before storage.
    request_payload = models.JSONField(null=True, blank=True)
    response_payload = models.JSONField(null=True, blank=True)

    success = models.BooleanField(default=True)
    error_message = models.TextField(blank=True)

    # Who triggered this action.
    actor_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="telegram_message_history_actions",
    )
    actor_external_user_id = models.BigIntegerField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "telegram_message_history"
        indexes = [
            models.Index(fields=["telegram_message", "created_at"], name="tgmsghistory_msg_created_idx"),
            models.Index(fields=["message_id"], name="tgmsghistory_message_id_idx"),
            models.Index(fields=["action"], name="tgmsghistory_action_idx"),
        ]
        ordering = ["created_at"]

    def __str__(self):
        return f"TelegramMessageHistory(id={self.pk}, action={self.action}, message_id={self.message_id})"


class Notification(models.Model):
    """Outbound notification that was sent via Telegram (drafts, portal feedback, etc.).

    Unlike Approval/Task links (OneToOne to TelegramMessage), notifications use a
    GenericForeignKey so the same model can reference Request, PortalFeedback, or any
    future source object. This makes every dispatched Telegram message traceable in
    the TelegramMessages table for debugging.
    """

    KIND_DRAFT = "draft"
    KIND_PORTAL_FEEDBACK = "portal_feedback"
    KIND_NOTE = "note"
    KIND_CHOICES = [
        (KIND_DRAFT, "Draft request notification"),
        (KIND_PORTAL_FEEDBACK, "Portal feedback delivery"),
        (KIND_NOTE, "Note delivery"),
    ]

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="notifications", db_index=False)
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    telegram_message = models.OneToOneField(
        TelegramMessage,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="notification",
    )

    # Generic reference to the source object (Request, PortalFeedback, etc.)
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, db_index=False)
    object_id = models.PositiveIntegerField()
    source_object = GenericForeignKey("content_type", "object_id")

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "notifications"
        indexes = [
            models.Index(fields=["tenant", "kind", "created_at"], name="notif_tenant_kind_created_idx"),
            models.Index(fields=["content_type", "object_id"], name="notif_source_idx"),
        ]

    def __str__(self):
        return f"Notification(id={self.pk}, kind={self.kind}, source={self.content_type}:{self.object_id})"


DELIVERY_BINDER_PREFIXES = ("apps.modules.", "apps.mcp_server.")
_DOTTED_PATH = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+$")


def validate_delivery_binder(value: str) -> None:
    """A binder is empty or a dotted path inside apps.modules / apps.mcp_server."""
    if not value:
        return
    if not _DOTTED_PATH.match(value) or not value.startswith(DELIVERY_BINDER_PREFIXES):
        raise ValueError(f"TelegramDelivery.binder is not an allowed dotted path: {value!r}")


class TelegramDelivery(models.Model):
    """
    Journal of keyed sends (idempotency_key) that did not end with a delivered message right away.

    One row per key: queued (gateway answered 202), failed_temporary, failed_permanent. A later
    send with the same key that returns message_id moves the row to delivered. ``payload`` never
    holds bot_token. ``binder`` is the dotted path of the function that links a delivered message
    to its domain object (executed by the reconcile job, not here).
    """

    STATUS_QUEUED = "queued"
    STATUS_FAILED_TEMPORARY = "failed_temporary"
    STATUS_FAILED_PERMANENT = "failed_permanent"
    STATUS_DELIVERED = "delivered"
    STATUS_RESOLVED = "resolved"
    STATUS_CHOICES = [
        (STATUS_QUEUED, "Queued in gateway"),
        (STATUS_FAILED_TEMPORARY, "Temporary failure"),
        (STATUS_FAILED_PERMANENT, "Permanent failure"),
        (STATUS_DELIVERED, "Delivered"),
        (STATUS_RESOLVED, "Resolved"),
    ]

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="telegram_deliveries", db_index=False)
    idempotency_key = models.CharField(max_length=200, unique=True)
    key_base = models.CharField(max_length=200)
    kind = models.CharField(max_length=50, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    action = models.CharField(max_length=50)
    recipient_id = models.CharField(max_length=100)
    external_user_id = models.BigIntegerField(null=True, blank=True)
    payload = models.JSONField(default=dict, blank=True)

    link_content_type = models.ForeignKey(
        ContentType,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        db_index=False,
    )
    link_object_id = models.CharField(max_length=64, blank=True)
    link = GenericForeignKey("link_content_type", "link_object_id")
    binder = models.CharField(max_length=200, blank=True)

    telegram_message = models.ForeignKey(
        TelegramMessage,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="deliveries",
    )
    error_code = models.IntegerField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    attempts = models.PositiveIntegerField(default=0)
    next_check_at = models.DateTimeField(null=True, blank=True)
    alerted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "telegram_deliveries"
        indexes = [
            models.Index(fields=["tenant", "created_at"], name="tgdelivery_tenant_created_idx"),
            models.Index(fields=["status", "next_check_at"], name="tgdelivery_status_check_idx"),
            models.Index(fields=["key_base"], name="tgdelivery_key_base_idx"),
            models.Index(fields=["link_content_type", "link_object_id"], name="tgdelivery_link_idx"),
        ]

    def save(self, *args, **kwargs):
        validate_delivery_binder(self.binder)
        if isinstance(self.payload, dict) and "bot_token" in self.payload:
            self.payload = {k: v for k, v in self.payload.items() if k != "bot_token"}
        super().save(*args, **kwargs)

    def __str__(self):
        return f"TelegramDelivery(id={self.pk}, key={self.idempotency_key}, status={self.status})"


class TelegramChatRegistry(models.Model):
    """Auto-discovered chat encountered by the bot. Global (not tenant-scoped)."""

    chat_id = models.CharField(max_length=50, unique=True)
    chat_type = models.CharField(max_length=20, blank=True)   # private/group/supergroup/channel
    name = models.CharField(max_length=255, blank=True)       # title or first_name + last_name
    username = models.CharField(max_length=100, blank=True)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "telegram_chat_registry"
        ordering = ["-last_seen_at"]

    def __str__(self):
        return f"TelegramChatRegistry(chat_id={self.chat_id}, type={self.chat_type}, name={self.name!r})"


class TelegramEvent(models.Model):
    """Raw Telegram event log — every incoming update and every outgoing dispatch."""

    DIRECTION_INCOMING = "incoming"
    DIRECTION_OUTGOING = "outgoing"
    DIRECTION_CHOICES = [
        (DIRECTION_INCOMING, "Incoming"),
        (DIRECTION_OUTGOING, "Outgoing"),
    ]

    chat_registry = models.ForeignKey(
        TelegramChatRegistry,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="events",
    )
    # Denormalized for fast filtering without a JOIN
    chat_id = models.CharField(max_length=50, blank=True)
    event_type = models.CharField(max_length=50)     # message, edited_message, callback_query, send, …
    direction = models.CharField(max_length=10, choices=DIRECTION_CHOICES)
    timestamp = models.DateTimeField()
    payload = models.JSONField()

    # Extracted for searchability — populated from the raw payload at write time
    update_id = models.BigIntegerField(null=True, blank=True)
    sender_id = models.BigIntegerField(null=True, blank=True)  # from.id
    message_id_tg = models.BigIntegerField(null=True, blank=True)
    message_text = models.TextField(blank=True)

    class Meta:
        db_table = "telegram_events"
        ordering = ["-timestamp"]
        indexes = [
            models.Index(fields=["chat_id", "timestamp"], name="tgevent_chat_ts_idx"),
            models.Index(fields=["event_type", "direction"], name="tgevent_type_dir_idx"),
            models.Index(fields=["sender_id"], name="tgevent_sender_idx"),
            models.Index(fields=["update_id"], name="tgevent_update_id_idx"),
        ]

    def __str__(self):
        return f"TelegramEvent(id={self.pk}, type={self.event_type}, dir={self.direction}, chat={self.chat_id})"


class TenantTelegramChat(models.Model):
    """Telegram group chat registered for a tenant. Used as a shared destination for notifications and approvals."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="telegram_chats", db_index=False)
    name = models.CharField(max_length=100)
    chat_id = models.CharField(max_length=50)
    is_active = models.BooleanField(default=True)
    # nullable to allow auto-migrated entries that have no known creator
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_telegram_chats",
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    last_edit_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tenant_telegram_chats"
        unique_together = [("tenant", "chat_id")]
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.chat_id})"
