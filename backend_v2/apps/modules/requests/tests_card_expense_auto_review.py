"""Mini App review of auto-created card requests: GET/POST /api/requests/<id>/card-auto-review/."""

from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.modules.requests.card_expense_auto_requests import process_card_expense_auto_request
from apps.modules.requests.card_expense_auto_request_notify import notify_card_auto_requests
from apps.modules.requests.models import (
    CardAutoRequestNotification,
    Request,
    RequestComment,
    RequestPaymentPurposeConfig,
)
from apps.modules.requests.tests_card_expense_auto_request_notify import CardAutoRequestNotifyTestMixin
from apps.modules.requests.tests_card_expense_auto_requests import PURPOSE
from apps.modules.telegram_approvals.services import TelegramDispatcher
from apps.modules.vendors.models import Vendor
from apps.tenants.models import Tenant, TenantModuleConfig, TenantUserRole


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class CardAutoRequestReviewApiTests(CardAutoRequestNotifyTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.recipient = self._member("alisher", chat_id=111)
        self.config.vendor_ref = None
        self.config.save(update_fields=["vendor_ref"])
        self.config.notify_users.set([self.recipient])
        self.food = RequestPaymentPurposeConfig.objects.create(
            payment_type_config=self.purpose_config.payment_type_config,
            name="Продукты",
            category="Питание",
            is_active=True,
        )
        result = process_card_expense_auto_request(self._expense().pk)
        with self.captureOnCommitCallbacks(execute=True):
            notify_card_auto_requests([result.request_id])
        self.request_obj = Request.objects.get(pk=result.request_id)
        edit_patcher = patch.object(TelegramDispatcher, "edit", return_value=object())
        self.edit = edit_patcher.start()
        self.addCleanup(edit_patcher.stop)

    def _headers(self, user):
        token = str(RefreshToken.for_user(user).access_token)
        return {"HTTP_HOST": "cardauto.example.com", "HTTP_AUTHORIZATION": f"Bearer {token}"}

    def _url(self, pk=None):
        return f"/api/requests/{pk or self.request_obj.pk}/card-auto-review/"

    def _get(self, user):
        return self.client.get(self._url(), **self._headers(user))

    def _post(self, data, user=None):
        return self.client.post(self._url(), data, format="json", **self._headers(user or self.recipient))

    def test_recipient_gets_request_options_and_comments(self):
        response = self._get(self.recipient)

        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["request"]["id"], self.request_obj.pk)
        self.assertIsNone(data["request"]["vendor_ref_id"])
        self.assertEqual(data["request"]["payment_purpose"], PURPOSE)
        self.assertEqual({p["name"] for p in data["options"]["payment_purposes"]}, {PURPOSE, "Продукты"})
        self.assertIn({"id": self.vendor.pk, "name": "Meta Ads"}, data["options"]["vendors"])
        self.assertEqual(data["reviewed_by_name"], "")
        self.assertEqual(len(data["comments"]), 1)  # the system comment

    def test_other_member_is_forbidden_and_admin_is_allowed(self):
        stranger = self._member("stranger", chat_id=999)
        admin = self._member("boss")
        TenantUserRole.objects.create(tenant=self.tenant, user=admin, role=TenantUserRole.ROLE_ADMIN)

        self.assertEqual(self._get(stranger).status_code, 403)
        self.assertEqual(self._post({"confirm": True}, user=stranger).status_code, 403)
        self.assertEqual(self._get(admin).status_code, 200)

    def test_recipient_removed_from_tenant_is_forbidden(self):
        self.tenant.memberships.filter(user=self.recipient).update(is_active=False)

        self.assertEqual(self._get(self.recipient).status_code, 403)

    def test_request_without_notifications_is_not_found(self):
        other = Request.objects.create(
            tenant=self.tenant,
            created_by=self.system,
            requester=self.system,
            title="manual",
            amount=1,
            currency="UZS",
            payment_type=Request.PAYMENT_TYPE_CARD,
            status=Request.STATUS_PAYED,
            billing_date=self.request_obj.billing_date,
        )

        response = self.client.get(self._url(other.pk), **self._headers(self.recipient))

        self.assertEqual(response.status_code, 404)

    def test_post_changes_vendor_and_purpose_comments_and_marks_reviewed(self):
        response = self._post(
            {"vendor_ref_id": self.vendor.pk, "payment_purpose": "Продукты", "comment": "Закупка для кухни"}
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.request_obj.refresh_from_db()
        self.assertEqual(self.request_obj.vendor_ref_id, self.vendor.pk)
        self.assertEqual(self.request_obj.vendor, "Meta Ads")
        self.assertEqual(self.request_obj.payment_purpose, "Продукты")
        self.assertEqual(self.request_obj.category, "Питание")
        self.assertEqual(self.request_obj.status, Request.STATUS_PAYED)
        bodies = list(RequestComment.objects.filter(request=self.request_obj).values_list("body", flat=True))
        self.assertIn(f"Изменено: поставщик: не указан → Meta Ads; назначение: {PURPOSE} → Продукты", bodies)
        self.assertIn("Закупка для кухни", bodies)
        notification = CardAutoRequestNotification.objects.get(request=self.request_obj)
        self.assertEqual(notification.reviewed_by_id, self.recipient.pk)
        self.assertIsNotNone(notification.reviewed_at)
        self.assertEqual(response.json()["reviewed_by_name"], "Alisher")
        self.edit.assert_called_once()
        self.assertIn("Поставщик: Meta Ads", self.edit.call_args.kwargs["text"])

    def test_confirm_only_marks_reviewed_without_changes(self):
        response = self._post({"confirm": True})

        self.assertEqual(response.status_code, 200, response.content)
        self.request_obj.refresh_from_db()
        self.assertEqual(self.request_obj.payment_purpose, PURPOSE)
        self.assertEqual(RequestComment.objects.filter(request=self.request_obj).count(), 1)
        self.assertTrue(
            CardAutoRequestNotification.objects.filter(request=self.request_obj, reviewed_by=self.recipient).exists()
        )

    def test_empty_post_is_rejected(self):
        response = self._post({"payment_purpose": PURPOSE, "comment": "  "})

        self.assertEqual(response.status_code, 400)
        self.assertFalse(CardAutoRequestNotification.objects.filter(reviewed_by__isnull=False).exists())

    def test_inactive_purpose_is_rejected(self):
        self.food.is_active = False
        self.food.save(update_fields=["is_active"])

        response = self._post({"payment_purpose": "Продукты"})

        self.assertEqual(response.status_code, 400)
        self.assertIn("payment_purpose", response.json())
        self.request_obj.refresh_from_db()
        self.assertEqual(self.request_obj.payment_purpose, PURPOSE)

    def test_vendor_of_another_tenant_is_rejected(self):
        other_tenant = Tenant.objects.create(name="Other", subdomain="othercard", is_active=True)
        foreign = Vendor.objects.create(
            tenant=other_tenant, kind=Vendor.KIND_TRANSFER, name="Foreign", inn="987654321", created_by=self.system
        )

        response = self._post({"vendor_ref_id": foreign.pk})

        self.assertEqual(response.status_code, 400)
        self.assertIn("vendor_ref_id", response.json())

    def test_clearing_vendor_is_allowed(self):
        self._post({"vendor_ref_id": self.vendor.pk})

        response = self._post({"vendor_ref_id": None})

        self.assertEqual(response.status_code, 200, response.content)
        self.request_obj.refresh_from_db()
        self.assertIsNone(self.request_obj.vendor_ref_id)
        self.assertEqual(self.request_obj.vendor, "")

    def test_module_disabled_is_forbidden(self):
        TenantModuleConfig.objects.filter(tenant=self.tenant, module_key="corporate_card").update(is_enabled=False)

        self.assertEqual(self._get(self.recipient).status_code, 403)
