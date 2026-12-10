"""Mini App attachments of auto-created card requests: /api/requests/<id>/card-auto-review/attachments/."""

import shutil
import tempfile
from unittest.mock import patch

from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.modules.requests.card_expense_auto_request_notify import notify_card_auto_requests
from apps.modules.requests.card_expense_auto_requests import process_card_expense_auto_request
from apps.modules.requests.models import Request, RequestAttachment, RequestComment
from apps.modules.requests.services import MAX_ATTACHMENTS_PER_REQUEST, store_request_attachment
from apps.modules.requests.tests_card_expense_auto_request_notify import CardAutoRequestNotifyTestMixin
from apps.modules.telegram_approvals.services import TelegramDispatcher
from apps.tenants.models import TenantUserRole

MEDIA_ROOT = tempfile.mkdtemp(prefix="card_auto_review_media_")


def _pdf(name="chek.pdf", content=b"%PDF-1.4 test"):
    return SimpleUploadedFile(name=name, content=content, content_type="application/pdf")


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"], MEDIA_ROOT=MEDIA_ROOT)
class CardAutoRequestAttachmentApiTests(CardAutoRequestNotifyTestMixin, TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA_ROOT, ignore_errors=True)

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.recipient = self._member("alisher", chat_id=111)
        self.second = self._member("dilnoza", chat_id=222)
        self.config.notify_users.set([self.recipient, self.second])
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

    def _url(self, attachment_id=None):
        base = f"/api/requests/{self.request_obj.pk}/card-auto-review/attachments/"
        return f"{base}{attachment_id}/" if attachment_id else base

    def _upload(self, upload=None, user=None):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                self._url(), {"file": upload or _pdf()}, format="multipart", **self._headers(user or self.recipient)
            )

    def _delete(self, attachment_id, user=None):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.delete(self._url(attachment_id), **self._headers(user or self.recipient))

    def test_recipient_uploads_file_to_payed_auto_request(self):
        response = self._upload()

        self.assertEqual(response.status_code, 201, response.content)
        self.request_obj.refresh_from_db()
        self.assertEqual(self.request_obj.status, Request.STATUS_PAYED)
        attachment = RequestAttachment.objects.get(request=self.request_obj)
        self.assertEqual(attachment.created_by_id, self.recipient.pk)
        self.assertEqual(attachment.file_name, "chek.pdf")
        self.assertTrue(default_storage.exists(attachment.file_path))
        self.assertEqual(self.request_obj.file_link, attachment.file_path)
        rows = response.json()["attachments"]
        self.assertEqual([(r["file_name"], r["can_delete"]) for r in rows], [("chek.pdf", True)])
        self.assertTrue(
            RequestComment.objects.filter(request=self.request_obj, body="Добавлено вложение: chek.pdf").exists()
        )
        self.assertIn("Вложения: 1", self.edit.call_args.kwargs["text"])

    def test_review_get_lists_attachments_and_limits(self):
        self._upload()

        response = self.client.get(
            f"/api/requests/{self.request_obj.pk}/card-auto-review/", **self._headers(self.second)
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["options"]["attachment_limits"]["max_files"], MAX_ATTACHMENTS_PER_REQUEST)
        self.assertEqual(data["attachments"][0]["created_by_full_name"], "Alisher")
        self.assertFalse(data["attachments"][0]["can_delete"])

    def test_stranger_cannot_upload(self):
        stranger = self._member("stranger", chat_id=333)

        response = self._upload(user=stranger)

        self.assertEqual(response.status_code, 403)
        self.assertFalse(RequestAttachment.objects.exists())

    def test_missing_file_is_rejected(self):
        response = self.client.post(self._url(), {}, format="multipart", **self._headers(self.recipient))

        self.assertEqual(response.status_code, 400)
        self.assertIn("file", response.json())

    def test_unsupported_type_is_rejected(self):
        response = self._upload(SimpleUploadedFile("virus.exe", b"x", content_type="application/octet-stream"))

        self.assertEqual(response.status_code, 400)
        self.assertFalse(RequestAttachment.objects.exists())

    def test_file_limit_is_enforced(self):
        for i in range(MAX_ATTACHMENTS_PER_REQUEST):
            store_request_attachment(request_obj=self.request_obj, upload=_pdf(f"f{i}.pdf"), user=self.recipient)

        response = self._upload(_pdf("extra.pdf"))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(RequestAttachment.objects.filter(request=self.request_obj).count(), MAX_ATTACHMENTS_PER_REQUEST)

    def test_closed_request_refuses_files(self):
        Request.objects.filter(pk=self.request_obj.pk).update(status=Request.STATUS_REJECTED)

        response = self._upload()

        self.assertEqual(response.status_code, 400)
        self.assertFalse(RequestAttachment.objects.exists())

    def test_deleted_request_is_not_found(self):
        Request.objects.filter(pk=self.request_obj.pk).update(status=Request.STATUS_DELETED)

        response = self._upload()

        self.assertEqual(response.status_code, 404)
        self.assertFalse(RequestAttachment.objects.exists())

    def test_owner_deletes_own_file(self):
        attachment_id = self._upload().json()["attachments"][0]["id"]
        file_path = RequestAttachment.objects.get(pk=attachment_id).file_path

        response = self._delete(attachment_id)

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["attachments"], [])
        self.assertFalse(RequestAttachment.objects.filter(pk=attachment_id).exists())
        self.assertFalse(default_storage.exists(file_path))
        self.request_obj.refresh_from_db()
        self.assertIsNone(self.request_obj.file_link)
        self.assertTrue(
            RequestComment.objects.filter(request=self.request_obj, body="Удалено вложение: chek.pdf").exists()
        )

    def test_other_recipient_cannot_delete_foreign_file(self):
        attachment_id = self._upload().json()["attachments"][0]["id"]

        response = self._delete(attachment_id, user=self.second)

        self.assertEqual(response.status_code, 403)
        self.assertTrue(RequestAttachment.objects.filter(pk=attachment_id).exists())

    def test_admin_deletes_any_file(self):
        attachment_id = self._upload().json()["attachments"][0]["id"]
        admin = self._member("boss", chat_id=444)
        TenantUserRole.objects.create(tenant=self.tenant, user=admin, role=TenantUserRole.ROLE_ADMIN)

        response = self._delete(attachment_id, user=admin)

        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(RequestAttachment.objects.filter(pk=attachment_id).exists())

    def test_delete_unknown_attachment_is_not_found(self):
        response = self._delete(999999)

        self.assertEqual(response.status_code, 404)
