from django import forms
from django.contrib import admin
from django.db import router, transaction

from apps.modules.registry import list_modules
from apps.common.admin_labels import register_portal, set_portal_labels
from apps.tenants.models import (
    Tenant,
    TenantIntegrationConfig,
    TenantMembership,
    TenantModuleConfig,
    TenantRequisites,
    TenantUserRole,
)
from apps.tenants.shared_host import validate_subdomain_not_reserved
from apps.tenants.views import sync_telegram_bot_commands


def _module_choices():
    mods = list_modules()
    return [(m["module_key"], f'{m["display_name"]} ({m["module_key"]})') for m in mods]


class TenantAdminForm(forms.ModelForm):
    telegram_bot_token = forms.CharField(
        label="Telegram bot token (for OTP)",
        required=False,
        widget=forms.PasswordInput(render_value=True),
        help_text="Stored encrypted in DB. Leave empty to keep current token.",
    )
    telegram_bot_username = forms.CharField(
        label="Telegram bot username (for Login Widget)",
        required=False,
        help_text="Without @ prefix, for example: my_company_bot",
    )
    enabled_modules = forms.MultipleChoiceField(
        label="Enabled modules",
        required=False,
        widget=forms.CheckboxSelectMultiple,
        choices=_module_choices,
        help_text="Modules enabled for this tenant (tenant-level toggle).",
    )

    class Meta:
        model = Tenant
        fields = [
            "name",
            "subdomain",
            "is_active",
            "mcp_enabled",
            "telegram_otp_enabled",
            "telegram_bot_token",
            "telegram_bot_username",
            "enabled_modules",
        ]

    def clean_subdomain(self):
        value = self.cleaned_data.get("subdomain")
        # An existing tenant keeps its slug editable; only new/changed slugs are checked.
        if not (self.instance and self.instance.pk and self.instance.subdomain == value):
            validate_subdomain_not_reserved(value)
        return value

    def clean(self):
        cleaned = super().clean()
        enabled = set(cleaned.get("enabled_modules") or [])
        if "contracts" in enabled and "vendors" not in enabled:
            raise forms.ValidationError(
                {"enabled_modules": "Модуль «Договоры» требует включённый модуль «Поставщики»."}
            )
        return cleaned

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            enabled = set(
                TenantModuleConfig.objects.filter(tenant=self.instance, is_enabled=True).values_list("module_key", flat=True)
            )
            self.fields["enabled_modules"].initial = sorted(enabled)
            self.fields["telegram_bot_token"].initial = self.instance.get_telegram_bot_token()
            self.fields["telegram_bot_username"].initial = self.instance.telegram_bot_username

    @transaction.atomic
    def save(self, commit=True):
        tenant = super().save(commit=commit)
        if tenant.pk is None:
            # Django admin calls ModelForm.save(commit=False) first; module upserts
            # below require a persisted tenant FK.
            tenant.save()
        token = (self.cleaned_data.get("telegram_bot_token") or "").strip()
        bot_username = (self.cleaned_data.get("telegram_bot_username") or "").strip().lstrip("@")
        if token:
            tenant.set_telegram_bot_token(token)
        tenant.telegram_bot_username = bot_username
        if commit:
            tenant.save(update_fields=["telegram_bot_token_enc", "telegram_bot_username"])
            if token:
                sync_telegram_bot_commands(tenant)

        enabled_keys = set(self.cleaned_data.get("enabled_modules") or [])
        all_keys = [k for (k, _label) in _module_choices()]

        # Upsert all module rows so the UI is stable and predictable.
        for key in all_keys:
            TenantModuleConfig.objects.update_or_create(
                tenant=tenant,
                module_key=key,
                defaults={"is_enabled": key in enabled_keys},
            )
        return tenant


class TenantMembershipInline(admin.TabularInline):
    model = TenantMembership
    extra = 0
    autocomplete_fields = ("user",)
    fields = ("user", "is_active")


class DigitsField(forms.CharField):
    """Numbers are pasted from documents with spaces ("310 000 001"); the model checks the length."""

    def to_python(self, value):
        return "".join(super().to_python(value).split())


class TenantRequisitesForm(forms.ModelForm):
    inn = DigitsField(label="ИНН (STIR)", required=False)
    bank_mfo = DigitsField(label="МФО банка", required=False)
    bank_account = DigitsField(label="Расчётный счёт", required=False)

    class Meta:
        model = TenantRequisites
        exclude = ("tenant",)


class TenantRequisitesInline(admin.StackedInline):
    model = TenantRequisites
    form = TenantRequisitesForm
    can_delete = False
    readonly_fields = ("updated_at",)
    fieldsets = (
        (None, {"fields": ("full_name", "short_name", "legal_form", "inn")}),
        ("Адрес и телефон", {"fields": ("region", "district", "address", "phone")}),
        ("Коды", {"fields": ("ifut_code", "okonx_code", "ktut_code")}),
        ("Регистрация", {"fields": ("registration_date", "registration_number", "registration_authority")}),
        ("Банк", {"fields": ("bank_name", "bank_mfo", "bank_account")}),
        ("Руководитель", {"fields": ("director_name", "director_position", "updated_at")}),
    )


@admin.register(Tenant)
class TenantAdmin(admin.ModelAdmin):
    form = TenantAdminForm
    list_display = ("id", "subdomain", "name", "is_active", "mcp_enabled", "telegram_otp_enabled")
    list_filter = ("is_active", "mcp_enabled", "telegram_otp_enabled")
    search_fields = ("subdomain", "name")
    ordering = ("subdomain",)
    # Roles: portal Settings ▸ Настройки пользователей (tenant admin).
    inlines = [TenantRequisitesInline, TenantMembershipInline]
    fields = (
        "name",
        "subdomain",
        "is_active",
        # MCP connector at https://<subdomain>.<BASE_DOMAIN>/mcp (docs/MCP_SERVER.md).
        "mcp_enabled",
        "telegram_otp_enabled",
        "telegram_bot_token",
        "telegram_bot_username",
        "enabled_modules",
    )

    def render_change_form(self, request, context, *args, **kwargs):
        response = super().render_change_form(request, context, *args, **kwargs)
        if request.method == "POST":
            # The page is shown again because of errors, but TenantAdminForm.save(commit=False) has
            # already written the tenant and its modules: undo that, nothing must be saved.
            # Runs inside changeform_view's atomic block; the response renders after it.
            transaction.set_rollback(True, using=router.db_for_write(self.model))
        return response


@admin.register(TenantUserRole)
class TenantUserRoleAdmin(admin.ModelAdmin):
    list_display = ("id", "tenant", "user", "role")
    list_filter = ("role", "tenant")
    search_fields = ("tenant__subdomain", "tenant__name", "user__username", "user__email")
    autocomplete_fields = ("tenant", "user")


class TenantModuleConfigAdmin(admin.ModelAdmin):
    list_display = ("id", "tenant", "module_key", "is_enabled")
    list_filter = ("tenant", "is_enabled", "module_key")
    autocomplete_fields = ("tenant",)
    search_fields = ("module_key",)


class TenantIntegrationConfigAdmin(admin.ModelAdmin):
    list_display = ("id", "tenant", "updated_at", "updated_by")
    autocomplete_fields = ("tenant",)
    raw_id_fields = ("updated_by",)


set_portal_labels(Tenant, "Компания", "Компании")
set_portal_labels(TenantRequisites, "Реквизиты компании", "Реквизиты компании")
set_portal_labels(TenantMembership, "Участник компании", "Участники компании")
set_portal_labels(TenantUserRole, "Роль пользователя", "Пользователи и роли")
register_portal(TenantModuleConfig, "Модуль компании", "Модули компании", TenantModuleConfigAdmin)
register_portal(
    TenantIntegrationConfig,
    "Настройки компании",
    "Настройки компании",
    TenantIntegrationConfigAdmin,
)

