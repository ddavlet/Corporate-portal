# backend_v2/apps/mcp_server/admin.py
from django.contrib import admin

from apps.common.admin_labels import set_portal_labels
from apps.mcp_server.models import AssistantActionLog, AssistantConfirmToken, AssistantRequestSnapshot


@admin.register(AssistantActionLog)
class AssistantActionLogAdmin(admin.ModelAdmin):
    """Read-only audit trail of assistant write tools (apps/mcp_server/assistant_actions.py)."""

    list_display = (
        "id", "created_at", "tenant", "action", "phase", "result", "channel", "actor_user",
        "target_type", "target_id", "recipient_user", "delivery_attempted", "parent_action",
    )
    list_filter = ("action", "phase", "result", "channel")
    list_select_related = ("tenant", "actor_user", "recipient_user", "parent_action")
    ordering = ("-created_at", "-id")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class _ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AssistantRequestSnapshot)
class AssistantRequestSnapshotAdmin(_ReadOnlyAdmin):
    """Read-only request states before/after confirmed assistant edits (request_edit_actions.py)."""

    list_display = ("id", "created_at", "tenant", "action_log", "request_id", "effects_state")
    list_filter = ("effects_state",)
    list_select_related = ("tenant", "action_log")
    ordering = ("-created_at", "-id")


@admin.register(AssistantConfirmToken)
class AssistantConfirmTokenAdmin(_ReadOnlyAdmin):
    """Read-only used confirmation tokens (only their SHA-256 is stored, edit_tokens.py)."""

    list_display = ("id", "used_at", "tenant", "tool", "actor_user", "action_log")
    list_filter = ("tool",)
    list_select_related = ("tenant", "actor_user", "action_log")
    ordering = ("-used_at", "-id")


set_portal_labels(AssistantActionLog, "Действие ассистента", "Действия ассистента")
set_portal_labels(AssistantRequestSnapshot, "Снимок заявки ассистента", "Снимки заявок ассистента")
set_portal_labels(AssistantConfirmToken, "Токен подтверждения ассистента", "Токены подтверждения ассистента")
