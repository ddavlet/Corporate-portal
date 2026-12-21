"""
Create the telegram_deliveries table (TelegramDelivery journal of keyed Telegram sends).

Written by hand: the state is exactly what makemigrations would produce for the model; the
database side uses CREATE TABLE / CREATE INDEX IF NOT EXISTS so a re-run after a partial deploy
is safe. Column types, FK constraints (DEFERRABLE INITIALLY DEFERRED) and index names match what
Django's PostgreSQL schema editor would create. The table is new and empty.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("telegram_approvals", "0006_drop_redundant_indexes"),
        ("tenants", "0026_tenant_payroll_payout_mode"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.CreateModel(
                    name="TelegramDelivery",
                    fields=[
                        ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                        ("idempotency_key", models.CharField(max_length=200, unique=True)),
                        ("key_base", models.CharField(max_length=200)),
                        ("kind", models.CharField(blank=True, max_length=50)),
                        ("status", models.CharField(
                            choices=[
                                ("queued", "Queued in gateway"),
                                ("failed_temporary", "Temporary failure"),
                                ("failed_permanent", "Permanent failure"),
                                ("delivered", "Delivered"),
                                ("resolved", "Resolved"),
                            ],
                            max_length=20,
                        )),
                        ("action", models.CharField(max_length=50)),
                        ("recipient_id", models.CharField(max_length=100)),
                        ("external_user_id", models.BigIntegerField(blank=True, null=True)),
                        ("payload", models.JSONField(blank=True, default=dict)),
                        ("link_object_id", models.CharField(blank=True, max_length=64)),
                        ("binder", models.CharField(blank=True, max_length=200)),
                        ("error_code", models.IntegerField(blank=True, null=True)),
                        ("last_error", models.TextField(blank=True)),
                        ("attempts", models.PositiveIntegerField(default=0)),
                        ("next_check_at", models.DateTimeField(blank=True, null=True)),
                        ("alerted_at", models.DateTimeField(blank=True, null=True)),
                        ("created_at", models.DateTimeField(auto_now_add=True)),
                        ("updated_at", models.DateTimeField(auto_now=True)),
                        (
                            "link_content_type",
                            models.ForeignKey(
                                blank=True,
                                db_index=False,
                                null=True,
                                on_delete=django.db.models.deletion.SET_NULL,
                                related_name="+",
                                to="contenttypes.contenttype",
                            ),
                        ),
                        (
                            "telegram_message",
                            models.ForeignKey(
                                blank=True,
                                null=True,
                                on_delete=django.db.models.deletion.SET_NULL,
                                related_name="deliveries",
                                to="telegram_approvals.telegrammessage",
                            ),
                        ),
                        (
                            "tenant",
                            models.ForeignKey(
                                db_index=False,
                                on_delete=django.db.models.deletion.CASCADE,
                                related_name="telegram_deliveries",
                                to="tenants.tenant",
                            ),
                        ),
                    ],
                    options={
                        "db_table": "telegram_deliveries",
                        "indexes": [
                            models.Index(fields=["tenant", "created_at"], name="tgdelivery_tenant_created_idx"),
                            models.Index(fields=["status", "next_check_at"], name="tgdelivery_status_check_idx"),
                            models.Index(fields=["key_base"], name="tgdelivery_key_base_idx"),
                            models.Index(fields=["link_content_type", "link_object_id"], name="tgdelivery_link_idx"),
                        ],
                    },
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    sql="""
                        CREATE TABLE IF NOT EXISTS telegram_deliveries (
                            id                bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                            idempotency_key   varchar(200) NOT NULL UNIQUE,
                            key_base          varchar(200) NOT NULL,
                            kind              varchar(50) NOT NULL,
                            status            varchar(20) NOT NULL,
                            action            varchar(50) NOT NULL,
                            recipient_id      varchar(100) NOT NULL,
                            external_user_id  bigint NULL,
                            payload           jsonb NOT NULL,
                            link_object_id    varchar(64) NOT NULL,
                            binder            varchar(200) NOT NULL,
                            error_code        integer NULL,
                            last_error        text NOT NULL,
                            attempts          integer NOT NULL CHECK ("attempts" >= 0),
                            next_check_at     timestamp with time zone NULL,
                            alerted_at        timestamp with time zone NULL,
                            created_at        timestamp with time zone NOT NULL,
                            updated_at        timestamp with time zone NOT NULL,
                            link_content_type_id integer NULL
                                CONSTRAINT telegram_deliveries_link_content_type_id_f4a5263b_fk_django_co
                                REFERENCES django_content_type (id)
                                DEFERRABLE INITIALLY DEFERRED,
                            telegram_message_id bigint NULL
                                CONSTRAINT telegram_deliveries_telegram_message_id_3da40d82_fk_telegram_
                                REFERENCES telegram_messages (id)
                                DEFERRABLE INITIALLY DEFERRED,
                            tenant_id bigint NOT NULL
                                CONSTRAINT telegram_deliveries_tenant_id_0e9232b4_fk_tenants_tenant_id
                                REFERENCES tenants_tenant (id)
                                DEFERRABLE INITIALLY DEFERRED
                        );
                        CREATE INDEX IF NOT EXISTS telegram_deliveries_idempotency_key_77f891d0_like
                            ON telegram_deliveries (idempotency_key varchar_pattern_ops);
                        CREATE INDEX IF NOT EXISTS telegram_deliveries_telegram_message_id_3da40d82
                            ON telegram_deliveries (telegram_message_id);
                        CREATE INDEX IF NOT EXISTS tgdelivery_tenant_created_idx
                            ON telegram_deliveries (tenant_id, created_at);
                        CREATE INDEX IF NOT EXISTS tgdelivery_status_check_idx
                            ON telegram_deliveries (status, next_check_at);
                        CREATE INDEX IF NOT EXISTS tgdelivery_key_base_idx
                            ON telegram_deliveries (key_base);
                        CREATE INDEX IF NOT EXISTS tgdelivery_link_idx
                            ON telegram_deliveries (link_content_type_id, link_object_id);
                    """,
                    reverse_sql="DROP TABLE IF EXISTS telegram_deliveries;",
                ),
            ],
        ),
    ]
