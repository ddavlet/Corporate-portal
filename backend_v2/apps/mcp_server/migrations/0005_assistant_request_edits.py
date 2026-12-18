from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):
    """Confirmed request edits by the assistant: journal actions, request snapshots, used tokens.

    Additive only: `action` gets new choices (no schema change), `parent_action` is a nullable
    FK, and two new tables are created. Rows written by the previous image stay valid after a
    rollback; nothing is backfilled or removed.
    """

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("mcp_server", "0004_assistantactionlog_phase"),
        ("tenants", "0026_tenant_payroll_payout_mode"),
    ]

    operations = [
        migrations.AddField(
            model_name="assistantactionlog",
            name="parent_action",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="mcp_server.assistantactionlog",
            ),
        ),
        migrations.AlterField(
            model_name="assistantactionlog",
            name="action",
            field=models.CharField(
                choices=[
                    ("resend_request_card", "resend_request_card"),
                    ("resend_invest_return_card", "resend_invest_return_card"),
                    ("resend_project_investment_card", "resend_project_investment_card"),
                    ("send_message", "send_message"),
                    ("add_comment", "add_comment"),
                    ("notify_me", "notify_me"),
                    ("reject_request", "reject_request"),
                    ("send_user_message", "send_user_message"),
                    ("link_expense", "link_expense"),
                    ("find_user", "find_user"),
                    ("update_request", "update_request"),
                    ("unlink_expense", "unlink_expense"),
                    ("undo_action", "undo_action"),
                    ("set_request_status", "set_request_status"),
                    ("set_approval_decision", "set_approval_decision"),
                    ("delete_request", "delete_request"),
                    ("merge_requests", "merge_requests"),
                ],
                max_length=40,
            ),
        ),
        migrations.CreateModel(
            name="AssistantRequestSnapshot",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("request_id", models.BigIntegerField()),
                ("before", models.JSONField()),
                ("after", models.JSONField(blank=True, null=True)),
                ("before_hash", models.CharField(max_length=64)),
                ("after_hash", models.CharField(blank=True, default="", max_length=64)),
                (
                    "effects_state",
                    models.CharField(
                        choices=[
                            ("none", "none"),
                            ("pending", "pending"),
                            ("done", "done"),
                            ("failed", "failed"),
                        ],
                        db_default="none",
                        default="none",
                        max_length=10,
                    ),
                ),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "action_log",
                    models.ForeignKey(
                        db_index=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="request_snapshots",
                        to="mcp_server.assistantactionlog",
                    ),
                ),
                (
                    "tenant",
                    models.ForeignKey(
                        db_index=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="tenants.tenant",
                    ),
                ),
            ],
            options={
                "db_table": "mcp_assistant_request_snapshot",
                "indexes": [
                    models.Index(
                        fields=["tenant", "request_id", "created_at"],
                        name="mcp_ars_tenant_request_idx",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("action_log", "request_id"),
                        name="mcp_ars_action_request_uniq",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="AssistantConfirmToken",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("tool", models.CharField(max_length=40)),
                ("token_hash", models.CharField(max_length=64, unique=True)),
                ("used_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "action_log",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="mcp_server.assistantactionlog",
                    ),
                ),
                (
                    "actor_user",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "tenant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="tenants.tenant",
                    ),
                ),
            ],
            options={
                "db_table": "mcp_assistant_confirm_token",
            },
        ),
    ]
