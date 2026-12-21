# Hand-written (branch-only model): creates tenant_requisites, touches no existing table.

import django.core.validators
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("tenants", "0026_tenant_payroll_payout_mode"),
    ]

    operations = [
        migrations.CreateModel(
            name="TenantRequisites",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "tenant",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="requisites",
                        to="tenants.tenant",
                    ),
                ),
                (
                    "full_name",
                    models.CharField(
                        max_length=255,
                        blank=True,
                        default="",
                        verbose_name="Полное название",
                    ),
                ),
                (
                    "short_name",
                    models.CharField(
                        max_length=255,
                        blank=True,
                        default="",
                        verbose_name="Краткое название",
                    ),
                ),
                (
                    "legal_form",
                    models.CharField(
                        max_length=120,
                        blank=True,
                        default="",
                        verbose_name="Организационно-правовая форма",
                    ),
                ),
                (
                    "inn",
                    models.CharField(
                        max_length=9,
                        blank=True,
                        default="",
                        validators=[
                            django.core.validators.RegexValidator(
                                "\\A[0-9]{9}\\Z", "Должно быть ровно 9 цифр."
                            )
                        ],
                        verbose_name="ИНН (STIR)",
                    ),
                ),
                (
                    "region",
                    models.CharField(
                        max_length=120,
                        blank=True,
                        default="",
                        verbose_name="Регион",
                    ),
                ),
                (
                    "district",
                    models.CharField(
                        max_length=120,
                        blank=True,
                        default="",
                        verbose_name="Район",
                    ),
                ),
                (
                    "address",
                    models.CharField(
                        max_length=500,
                        blank=True,
                        default="",
                        verbose_name="Адрес",
                    ),
                ),
                (
                    "phone",
                    models.CharField(
                        max_length=50,
                        blank=True,
                        default="",
                        verbose_name="Телефон компании",
                    ),
                ),
                (
                    "ifut_code",
                    models.CharField(
                        max_length=20,
                        blank=True,
                        default="",
                        verbose_name="ИФУТ (ОКЭД)",
                    ),
                ),
                (
                    "okonx_code",
                    models.CharField(
                        max_length=20,
                        blank=True,
                        default="",
                        verbose_name="ОКОНХ",
                    ),
                ),
                (
                    "ktut_code",
                    models.CharField(
                        max_length=20,
                        blank=True,
                        default="",
                        verbose_name="КТУТ (ОКПО)",
                    ),
                ),
                (
                    "registration_date",
                    models.DateField(
                        null=True,
                        blank=True,
                        verbose_name="Дата регистрации",
                    ),
                ),
                (
                    "registration_number",
                    models.CharField(
                        max_length=50,
                        blank=True,
                        default="",
                        verbose_name="Номер регистрации",
                    ),
                ),
                (
                    "registration_authority",
                    models.CharField(
                        max_length=255,
                        blank=True,
                        default="",
                        verbose_name="Кем зарегистрировано",
                    ),
                ),
                (
                    "bank_name",
                    models.CharField(
                        max_length=255,
                        blank=True,
                        default="",
                        verbose_name="Название банка",
                    ),
                ),
                (
                    "bank_mfo",
                    models.CharField(
                        max_length=5,
                        blank=True,
                        default="",
                        validators=[
                            django.core.validators.RegexValidator(
                                "\\A[0-9]{5}\\Z", "Должно быть ровно 5 цифр."
                            )
                        ],
                        verbose_name="МФО банка",
                    ),
                ),
                (
                    "bank_account",
                    models.CharField(
                        max_length=20,
                        blank=True,
                        default="",
                        validators=[
                            django.core.validators.RegexValidator(
                                "\\A[0-9]{20}\\Z", "Должно быть ровно 20 цифр."
                            )
                        ],
                        verbose_name="Расчётный счёт",
                    ),
                ),
                (
                    "director_name",
                    models.CharField(
                        max_length=255,
                        blank=True,
                        default="",
                        verbose_name="ФИО руководителя",
                    ),
                ),
                (
                    "director_position",
                    models.CharField(
                        max_length=120,
                        blank=True,
                        default="",
                        verbose_name="Должность руководителя",
                    ),
                ),
                (
                    "updated_at",
                    models.DateTimeField(
                        auto_now=True,
                    ),
                ),
            ],
            options={
                "db_table": "tenant_requisites",
            },
        ),
    ]
