# backend_v2/apps/mcp_server/admin.py
from django.contrib import admin

from apps.common.admin_labels import set_portal_labels
from apps.mcp_server.models import AssistantActionLog


@admin.register(AssistantActionLog)
class AssistantActionLogAdmin(admin.ModelAdmin):
    """Read-only audit trail of assistant write tools (apps/mcp_server/assistant_actions.py)."""

    list_display = (
        "id", "created_at", "tenant", "action", "phase", "result", "channel", "actor_user",
        "target_type", "target_id", "recipient_user", "delivery_attempted",
    )
    list_filter = ("action", "phase", "result", "channel")
    list_select_related = ("tenant", "actor_user", "recipient_user")
    ordering = ("-created_at", "-id")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


set_portal_labels(AssistantActionLog, "Действие ассистента", "Действия ассистента")
