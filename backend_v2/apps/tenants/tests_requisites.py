"""Company requisites: validation, Django admin card, MCP get_tenant_info. All values are fake."""

from datetime import date
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse

from apps.tenants.admin import TenantAdmin, TenantRequisitesForm, TenantRequisitesInline
from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantRequisites, TenantUserRole

FAKE_INN = "123456789"
FAKE_MFO = "00000"
FAKE_ACCOUNT = "20208000000000000001"


class TenantsMigrationsInSyncTests(TestCase):
    def test_no_missing_migrations_for_tenants(self):
        out = StringIO()
        try:
            call_command("makemigrations", "tenants", "--check", "--dry-run", stdout=out, stderr=out)
        except SystemExit:
            self.fail(f"tenants models and migrations are out of sync:\n{out.getvalue()}")


class TenantRequisitesValidationTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Test Co", subdomain="req-test")

    def test_every_field_is_optional(self):
        TenantRequisites(tenant=self.tenant).full_clean()

    def test_wrong_length_or_non_digits_rejected(self):
        for field, value in (
            ("inn", "12345678"),
            ("inn", "12345678a"),
            ("bank_mfo", "0000"),
            ("bank_account", FAKE_ACCOUNT[:-1]),
        ):
            with self.subTest(field=field, value=value):
                with self.assertRaises(ValidationError) as ctx:
                    TenantRequisites(tenant=self.tenant, **{field: value}).full_clean()
                self.assertEqual(list(ctx.exception.message_dict), [field])


class TenantRequisitesAdminTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Test Co", subdomain="req-admin")

    def _form(self, **data):
        return TenantRequisitesForm(data=data, instance=TenantRequisites(tenant=self.tenant))

    def test_spaces_pasted_from_documents_are_removed(self):
        form = self._form(
            inn="123 456 789", bank_mfo=" 00000 ", bank_account="2020 8000 0000 0000 0001", phone="+998 00 000 00 00"
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        row = TenantRequisites.objects.get(tenant=self.tenant)
        self.assertEqual((row.inn, row.bank_mfo, row.bank_account), (FAKE_INN, FAKE_MFO, FAKE_ACCOUNT))
        self.assertEqual(row.phone, "+998 00 000 00 00")

    def test_too_long_number_is_a_form_error(self):
        form = self._form(inn="1234567890")
        self.assertFalse(form.is_valid())
        self.assertIn("inn", form.errors)

    def test_company_card_shows_every_editable_field(self):
        self.assertIn(TenantRequisitesInline, TenantAdmin.inlines)
        shown = {name for _title, opts in TenantRequisitesInline.fieldsets for name in opts["fields"]}
        stored = {f.name for f in TenantRequisites._meta.concrete_fields} - {"id", "tenant"}
        self.assertEqual(shown, stored)

    def _formset(self, **data):
        from django.contrib import admin as django_admin

        request = RequestFactory().post("/")
        request.user = get_user_model().objects.create_superuser(username="root", password="x")
        inline = TenantRequisitesInline(Tenant, django_admin.site)
        payload = {
            "requisites-TOTAL_FORMS": "1",
            "requisites-INITIAL_FORMS": "0",
            "requisites-MIN_NUM_FORMS": "0",
            "requisites-MAX_NUM_FORMS": "1",
            **{f"requisites-0-{key}": value for key, value in data.items()},
        }
        return inline.get_formset(request, self.tenant)(data=payload, instance=self.tenant)

    def test_inline_saves_filled_requisites(self):
        formset = self._formset(full_name="Test Co LLC", inn="123 456 789")
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        self.assertEqual(self.tenant.requisites.inn, FAKE_INN)

    def test_inline_left_empty_creates_nothing(self):
        formset = self._formset()
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        self.assertFalse(TenantRequisites.objects.exists())


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class TenantAdminPageTests(TestCase):
    """The whole admin page: an error in the requisites must not leave a half-saved company."""

    def setUp(self):
        Tenant.objects.create(name="Host Co", subdomain="req-host")
        self.client = Client(HTTP_HOST="req-host.example.com")
        self.client.force_login(get_user_model().objects.create_superuser(username="root", password="x"))

    def _payload(self, *, inn, modules=("requests",)):
        return {
            "name": "Page Co",
            "subdomain": "req-page",
            "is_active": "on",
            "enabled_modules": list(modules),
            "requisites-TOTAL_FORMS": "1",
            "requisites-INITIAL_FORMS": "0",
            "requisites-MIN_NUM_FORMS": "0",
            "requisites-MAX_NUM_FORMS": "1",
            "requisites-0-inn": inn,
            "memberships-TOTAL_FORMS": "0",
            "memberships-INITIAL_FORMS": "0",
            "memberships-MIN_NUM_FORMS": "0",
            "memberships-MAX_NUM_FORMS": "1000",
        }

    def test_bad_inn_does_not_create_company_and_retry_succeeds(self):
        url = reverse("admin:tenants_tenant_add")
        response = self.client.post(url, self._payload(inn="12345678"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Должно быть ровно 9 цифр.")
        self.assertFalse(Tenant.objects.filter(subdomain="req-page").exists())

        response = self.client.post(url, self._payload(inn="123 456 789"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Tenant.objects.get(subdomain="req-page").requisites.inn, FAKE_INN)

    def test_bad_inn_does_not_change_modules_of_existing_company(self):
        tenant = Tenant.objects.create(name="Page Co", subdomain="req-page")
        TenantModuleConfig.objects.create(tenant=tenant, module_key="requests", is_enabled=True)
        url = reverse("admin:tenants_tenant_change", args=[tenant.pk])
        response = self.client.post(url, self._payload(inn="12345678", modules=()))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(TenantModuleConfig.objects.get(tenant=tenant, module_key="requests").is_enabled)


class TenantInfoRequisitesMcpTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Test Co", subdomain="req-mcp")
        self.other = Tenant.objects.create(name="Other Co", subdomain="req-mcp-other")

    def _info(self, tenant):
        from apps.mcp_server.tools import tenant_config

        with patch.object(tenant_config, "require_admin_or_director", return_value=(None, tenant)):
            return tenant_config.get_tenant_info(tenant.id)

    def test_returns_only_own_requisites(self):
        TenantRequisites.objects.create(tenant=self.tenant, inn=FAKE_INN, registration_date=date(2020, 1, 2))
        requisites = self._info(self.tenant)["requisites"]
        self.assertEqual(requisites["inn"], FAKE_INN)
        self.assertEqual(requisites["registration_date"], "2020-01-02")
        self.assertIsNone(self._info(self.other)["requisites"])

    def test_cleared_requisites_are_null(self):
        TenantRequisites.objects.create(tenant=self.tenant)
        self.assertIsNone(self._info(self.tenant)["requisites"])

    def test_every_stored_field_is_returned(self):
        TenantRequisites.objects.create(tenant=self.tenant, inn=FAKE_INN)
        stored = {f.name for f in TenantRequisites._meta.concrete_fields} - {"id", "tenant", "updated_at"}
        self.assertEqual(set(self._info(self.tenant)["requisites"]), stored)


class TenantInfoRequisitesRolesTests(TestCase):
    """The real token, membership and role checks, nothing mocked."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Test Co", subdomain="req-roles", mcp_enabled=True)
        self.other = Tenant.objects.create(name="Other Co", subdomain="req-roles-other", mcp_enabled=True)
        TenantRequisites.objects.create(tenant=self.tenant, inn=FAKE_INN)

    def tearDown(self):
        from apps.mcp_server.auth import set_request_token
        from apps.mcp_server.tenant_context import set_current_tenant

        set_request_token("")
        set_current_tenant(None)

    def _info_as(self, username, *, role, role_tenant):
        from apps.mcp_server.auth import set_request_token
        from apps.mcp_server.tests import _bind_tenant, _mcp_access_token
        from apps.mcp_server.tools.tenant_config import get_tenant_info

        user = get_user_model().objects.create_user(username=username)
        TenantMembership.objects.create(tenant=self.tenant, user=user, is_active=True)
        TenantUserRole.objects.create(tenant=role_tenant, user=user, role=role)
        _bind_tenant(self.tenant)
        set_request_token(_mcp_access_token(user, self.tenant.id))
        return get_tenant_info(self.tenant.id)

    def test_own_director_reads_requisites(self):
        info = self._info_as("req-director", role=TenantUserRole.ROLE_DIRECTOR, role_tenant=self.tenant)
        self.assertEqual(info["requisites"]["inn"], FAKE_INN)

    def test_accountant_is_refused(self):
        with self.assertRaisesRegex(PermissionError, "Admin or Director role required"):
            self._info_as("req-accountant", role=TenantUserRole.ROLE_ACCOUNTANT, role_tenant=self.tenant)

    def test_director_of_another_company_is_refused(self):
        with self.assertRaisesRegex(PermissionError, "Admin or Director role required"):
            self._info_as("req-foreign", role=TenantUserRole.ROLE_DIRECTOR, role_tenant=self.other)
