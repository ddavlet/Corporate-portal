"""Access to request files: /api/files/download/ (portal storage) and /api/files/gateway/ (legacy n8n links)."""

import shutil
import tempfile
from datetime import date
from decimal import Decimal
from unittest.mock import Mock, patch

import requests as http_requests
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from apps.modules.requests.models import Approval, Request, RequestAttachment
from apps.modules.requests.services import store_request_attachment
from apps.tenants.models import (
    Tenant,
    TenantIntegrationConfig,
    TenantMembership,
    TenantModuleConfig,
    TenantUserRole,
)

User = get_user_model()

MEDIA_ROOT = tempfile.mkdtemp(prefix="request_file_access_media_")
DOWNLOAD_URL = "/api/files/download/"
GATEWAY_URL = "/api/files/gateway/"
UPSTREAM_GET = "apps.modules.requests.views.requests.get"
LEGACY_LINK = "https://lemonfit2.kolberg.uz/getfile?filename=requests/%D0%A7%D0%B5%D0%BA_1.pdf"
PDF = b"%PDF-1.4 \xff\xfe\x00 binary"


class RequestFileAccessTestBase(APITestCase):
    def setUp(self):
        self.tenant = self._tenant("alpha")
        self.other_tenant = self._tenant("beta")
        self.admin = self._member("alpha_admin", TenantUserRole.ROLE_ADMIN)
        self.requester = self._member("alpha_req", TenantUserRole.ROLE_REQUESTER)
        self.other_admin = self._member("beta_admin", TenantUserRole.ROLE_ADMIN, tenant=self.other_tenant)

    def _tenant(self, subdomain):
        tenant = Tenant.objects.create(name=subdomain, subdomain=subdomain, is_active=True)
        TenantModuleConfig.objects.create(tenant=tenant, module_key="requests", is_enabled=True)
        return tenant

    def _member(self, username, role, tenant=None):
        tenant = tenant or self.tenant
        user = User.objects.create_user(username=username, password="x")
        TenantMembership.objects.create(tenant=tenant, user=user, is_active=True)
        TenantUserRole.objects.create(tenant=tenant, user=user, role=role)
        return user

    def _request(self, *, tenant=None, requester=None, **extra):
        requester = requester or self.requester
        return Request.objects.create(
            tenant=tenant or self.tenant,
            created_by=requester,
            requester=requester,
            amount=Decimal("100"),
            currency="UZS",
            billing_date=date(2026, 1, 15),
            **{"payment_type": Request.PAYMENT_TYPE_CASH, "status": Request.STATUS_PROGRESS_1, **extra},
        )

    def _get(self, url, path, user, *, host="alpha.example.com"):
        self.client.force_authenticate(user)
        return self.client.get(url, {"path": path}, HTTP_HOST=host)


@override_settings(BASE_DOMAIN="example.com", N8N_INTEGRATION_TOKEN="", ALLOWED_HOSTS=["*"], MEDIA_ROOT=MEDIA_ROOT)
class FileDownloadAccessTests(RequestFileAccessTestBase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA_ROOT, ignore_errors=True)

    def setUp(self):
        super().setUp()
        self.request_obj = self._request()
        upload = SimpleUploadedFile("Счёт 1.pdf", PDF, content_type="application/pdf")
        self.path = store_request_attachment(
            request_obj=self.request_obj, upload=upload, user=self.requester
        ).file_path

    def _download(self, user, *, path=None, host="alpha.example.com"):
        return self._get(DOWNLOAD_URL, path or self.path, user, host=host)

    def _assert_file(self, res):
        self.assertEqual(res.status_code, 200)
        self.assertEqual(b"".join(res.streaming_content), PDF)

    def test_requester_and_admin_download_the_file(self):
        self._assert_file(self._download(self.requester))
        self._assert_file(self._download(self.admin))

    def test_url_from_the_request_card_works(self):
        self.client.force_authenticate(self.requester)
        card = self.client.get(f"/api/requests/{self.request_obj.pk}/", HTTP_HOST="alpha.example.com")
        for url in (card.data["file_link"], card.data["attachments"][0]["url"]):
            with self.subTest(url=url):
                self._assert_file(self.client.get(url, HTTP_HOST="alpha.example.com"))

    def test_other_company_cannot_download_the_file(self):
        res = self._download(self.other_admin, host="beta.example.com")
        self.assertEqual(res.status_code, 404)

    def test_user_without_membership_cannot_download_on_the_company_host(self):
        self.assertEqual(self._download(self.other_admin).status_code, 403)

    def test_file_link_text_gives_no_access_to_a_foreign_file(self):
        self._request(tenant=self.other_tenant, requester=self.other_admin, file_link=self.path)
        res = self._download(self.other_admin, host="beta.example.com")
        self.assertEqual(res.status_code, 404)

    def test_stored_file_without_attachment_row_is_not_served(self):
        RequestAttachment.objects.all().delete()
        self.assertEqual(self._download(self.admin).status_code, 404)

    def test_another_requester_cannot_download_the_file(self):
        stranger = self._member("alpha_req2", TenantUserRole.ROLE_REQUESTER)
        self.assertEqual(self._download(stranger).status_code, 404)

    def test_only_the_assigned_approver_downloads_the_file(self):
        approver = self._member("alpha_appr", TenantUserRole.ROLE_APPROVER)
        self.assertEqual(self._download(approver).status_code, 404)
        Approval.objects.create(request=self.request_obj, approver_user=approver, step=1)
        self._assert_file(self._download(approver))

    def test_finance_roles_see_only_their_payment_types(self):
        cashier = self._member("alpha_cashier", TenantUserRole.ROLE_CASHIER)
        accountant = self._member("alpha_acc", TenantUserRole.ROLE_ACCOUNTANT)
        self._assert_file(self._download(cashier))
        self.assertEqual(self._download(accountant).status_code, 404)

    def test_role_without_requests_module_is_forbidden(self):
        investor = self._member("alpha_inv", TenantUserRole.ROLE_INVESTOR)
        self.assertEqual(self._download(investor).status_code, 403)

    def test_file_of_a_deleted_request_is_not_served(self):
        Request.all_objects.filter(pk=self.request_obj.pk).update(status=Request.STATUS_DELETED)
        self.assertEqual(self._download(self.admin).status_code, 404)

    def test_path_traversal_is_rejected(self):
        for path in ("../secret", "requests/../../secret", "/etc/passwd", "contracts/1/a.pdf"):
            with self.subTest(path=path):
                self.assertEqual(self._download(self.admin, path=path).status_code, 400)

    def test_anonymous_is_rejected(self):
        res = self.client.get(DOWNLOAD_URL, {"path": self.path}, HTTP_HOST="alpha.example.com")
        self.assertEqual(res.status_code, 401)

    @override_settings(PORTAL_SHARED_HOST="app.example.com")
    def test_shared_host_uses_the_selected_company(self):
        TenantMembership.objects.create(tenant=self.other_tenant, user=self.admin, is_active=True)
        TenantUserRole.objects.create(
            tenant=self.other_tenant, user=self.admin, role=TenantUserRole.ROLE_ADMIN
        )
        headers = {
            "HTTP_HOST": "app.example.com",
            "HTTP_AUTHORIZATION": f"Bearer {RefreshToken.for_user(self.admin).access_token}",
        }
        own = self.client.get(DOWNLOAD_URL, {"path": self.path}, HTTP_X_TENANT="alpha", **headers)
        self._assert_file(own)
        foreign = self.client.get(DOWNLOAD_URL, {"path": self.path}, HTTP_X_TENANT="beta", **headers)
        self.assertEqual(foreign.status_code, 404)


@override_settings(BASE_DOMAIN="example.com", N8N_INTEGRATION_TOKEN="", ALLOWED_HOSTS=["*"])
class FileGatewayAccessTests(RequestFileAccessTestBase):
    def setUp(self):
        super().setUp()
        self.config = TenantIntegrationConfig.objects.create(tenant=self.tenant)
        self.config.set_requests_file_gateway_token("fake-gateway-token")
        self.config.save()
        patcher = patch(UPSTREAM_GET, return_value=self._upstream())
        self.upstream_get = patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _upstream(status_code=200, headers=None):
        headers = headers or {"Content-Type": "application/pdf", "Content-Disposition": "inline"}
        return Mock(status_code=status_code, content=PDF, headers=headers)

    def _fetch(self, user, link=LEGACY_LINK, **kwargs):
        return self._get(GATEWAY_URL, link, user, **kwargs)

    def test_legacy_link_of_a_visible_request_is_served(self):
        self._request(file_link=LEGACY_LINK)

        res = self._fetch(self.requester)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.content, PDF)
        self.assertEqual(res["Content-Type"], "application/pdf")
        self.assertEqual(res["Content-Disposition"], "attachment")
        self.upstream_get.assert_called_once()
        self.assertEqual(self.upstream_get.call_args.args, (LEGACY_LINK,))
        self.assertEqual(
            self.upstream_get.call_args.kwargs["headers"], {"Authorization": "Bearer fake-gateway-token"}
        )
        self.assertIs(self.upstream_get.call_args.kwargs["allow_redirects"], False)

    def test_token_is_never_sent_to_another_address(self):
        links = (
            "https://evil.example/getfile?filename=requests/a.pdf",
            "http://lemonfit2.kolberg.uz/getfile?filename=requests/a.pdf",
            "http://169.254.169.254/latest/meta-data/",
            "http://backend_v2:8000/getfile?filename=requests/a.pdf",
            "https://lemonfit2.kolberg.uz.evil.example/getfile?filename=requests/a.pdf",
            "https://lemonfit2.kolberg.uz@evil.example/getfile?filename=requests/a.pdf",
            "https://evil.example\\@lemonfit2.kolberg.uz/getfile?filename=requests/a.pdf",
            "https://lemonfit2.kolberg.uz:8443/getfile?filename=requests/a.pdf",
            "https://lemonfit2.kolberg.uz/webhook/other?filename=requests/a.pdf",
            "https://lemonfit2.kolberg.uz/getfile?filename=requests/../../secret",
            "https://lemonfit2.kolberg.uz/getfile?filename=other/a.pdf",
            "https://lemonfit2.kolberg.uz/getfile",
            "https://[broken/getfile?filename=requests/a.pdf",
        )
        for link in links:
            with self.subTest(link=link):
                # Even a link stored on the user's own request does not open another address.
                self._request(file_link=link)
                self.assertEqual(self._fetch(self.requester, link).status_code, 400)
        self.upstream_get.assert_not_called()

    def test_nul_character_is_rejected(self):
        self.assertEqual(self._fetch(self.requester, f"{LEGACY_LINK}#\x00").status_code, 400)
        self.upstream_get.assert_not_called()

    def test_link_that_is_not_on_a_visible_request_is_not_fetched(self):
        self.assertEqual(self._fetch(self.admin).status_code, 404)
        self._request(file_link=LEGACY_LINK)
        stranger = self._member("alpha_req2", TenantUserRole.ROLE_REQUESTER)
        self.assertEqual(self._fetch(stranger).status_code, 404)
        self.assertEqual(self._fetch(self.other_admin, host="beta.example.com").status_code, 404)
        self.upstream_get.assert_not_called()

    def test_redirect_and_upstream_errors_become_502(self):
        self._request(file_link=LEGACY_LINK)
        for code in (302, 401, 500):
            with self.subTest(code=code):
                self.upstream_get.return_value = self._upstream(code, {"Location": "https://evil.example/"})
                res = self._fetch(self.requester)
                self.assertEqual(res.status_code, 502)
                self.assertNotIn("Location", res)

    def test_upstream_not_found_and_network_failure(self):
        self._request(file_link=LEGACY_LINK)
        self.upstream_get.return_value = self._upstream(404)
        self.assertEqual(self._fetch(self.requester).status_code, 404)
        self.upstream_get.side_effect = http_requests.ConnectionError("down")
        self.assertEqual(self._fetch(self.requester).status_code, 502)

    def test_missing_token_is_reported_without_a_fetch(self):
        self._request(file_link=LEGACY_LINK)
        self.config.set_requests_file_gateway_token("")
        self.config.save()
        self.assertEqual(self._fetch(self.requester).status_code, 503)
        self.upstream_get.assert_not_called()


@override_settings(BASE_DOMAIN="example.com", N8N_INTEGRATION_TOKEN="", ALLOWED_HOSTS=["*"])
class FileLinkIsServerOnlyTests(RequestFileAccessTestBase):
    def test_client_cannot_set_file_link_on_create(self):
        self.client.force_authenticate(self.requester)
        res = self.client.post(
            "/api/requests/",
            {
                "amount": 10,
                "currency": "UZS",
                "payment_type": Request.PAYMENT_TYPE_CASH,
                "urgency": Request.URGENCY_NORMAL,
                "billing_date": "2026-01-01",
                "file_link": "requests/2/1/foreign.pdf",
            },
            format="json",
            HTTP_HOST="alpha.example.com",
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.assertFalse(Request.objects.get(pk=res.data["id"]).file_link)

    def test_admin_edit_does_not_overwrite_file_link(self):
        # The admin edit form sends every field back, `file_link` as the rewritten /api/files/ URL.
        request_obj = self._request(status=Request.STATUS_DRAFT, file_link="requests/1/1/a.pdf")
        self.client.force_authenticate(self.admin)
        res = self.client.patch(
            f"/api/requests/{request_obj.pk}/",
            {
                "requester": self.requester.pk,
                "file_link": "https://alpha.example.com/api/files/download/?path=requests%2F1%2F1%2Fa.pdf",
            },
            format="json",
            HTTP_HOST="alpha.example.com",
        )
        self.assertEqual(res.status_code, 200, res.content)
        request_obj.refresh_from_db()
        self.assertEqual(request_obj.file_link, "requests/1/1/a.pdf")
