from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("mcp_server", "0001_initial"),
        ("tenants", "0026_tenant_payroll_payout_mode"),
    ]

    operations = [
        migrations.CreateModel(
            name="AssistantActionLog",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "action",
                    models.CharField(
                        choices=[
                            ("resend_request_card", "resend_request_card"),
                            ("resend_invest_return_card", "resend_invest_return_card"),
                            ("resend_project_investment_card", "resend_project_investment_card"),
                            ("send_message", "send_message"),
                            ("add_comment", "add_comment"),
                            ("notify_me", "notify_me"),
                        ],
                        max_length=40,
                    ),
                ),
                (
                    "result",
                    models.CharField(
                        choices=[("ok", "ok"), ("error", "error"), ("limited", "limited")],
                        max_length=10,
                    ),
                ),
                (
                    "channel",
                    models.CharField(
                        choices=[("user", "user"), ("service_key", "service_key")],
                        max_length=20,
                    ),
                ),
                ("credential_name", models.CharField(blank=True, max_length=255)),
                (
                    "target_type",
                    models.CharField(
                        choices=[
                            ("request", "request"),
                            ("invest_return", "invest_return"),
                            ("project_investment", "project_investment"),
                            ("user", "user"),
                        ],
                        max_length=30,
                    ),
                ),
                ("target_id", models.IntegerField(blank=True, null=True)),
                ("approval_id", models.IntegerField(blank=True, null=True)),
                ("telegram_message_id", models.BigIntegerField(blank=True, null=True)),
                ("delivery_attempted", models.BooleanField(default=False)),
                ("text", models.TextField(blank=True)),
                ("error", models.CharField(blank=True, max_length=500)),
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
                    "recipient_user",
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
                        db_index=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="assistant_action_logs",
                        to="tenants.tenant",
                    ),
                ),
            ],
            options={
                "db_table": "mcp_assistant_action_log",
                "indexes": [
                    models.Index(fields=["tenant", "created_at"], name="mcp_aal_tenant_created_idx"),
                    models.Index(
                        fields=["tenant", "target_type", "target_id", "created_at"],
                        name="mcp_aal_tenant_target_idx",
                    ),
                    models.Index(
                        fields=["tenant", "action", "recipient_user", "created_at"],
                        name="mcp_aal_tenant_recipient_idx",
                    ),
                ],
            },
        ),
    ]
