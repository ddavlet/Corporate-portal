"""Tests for the migrate_sftp_request_files management command."""

import os
import shutil
import tempfile
import unicodedata
from datetime import date
from io import StringIO
from unittest.mock import patch
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.test import TestCase

from apps.modules.requests.models import Request, RequestAttachment
from apps.modules.requests.sftp_request_files import (
    LEGACY_SUBDOMAIN_ALIASES,
    SftpTransferSkip,
    resolve_request_file,
    transfer_legacy_file,
)
from apps.tenants.models import Tenant

User = get_user_model()

SUBDOMAIN = "sftpcmd"
OTHER_SUBDOMAIN = "sftpcmd-other"


def _link(filename: str, subdomain: str = SUBDOMAIN) -> str:
    return f"https://{subdomain}.kolberg.uz/getfile?filename={quote(filename, safe='')}"


class MigrateSftpRequestFilesCommandTests(TestCase):
    def setUp(self):
        media_root = tempfile.mkdtemp(prefix="sftp_request_files_media_")
        self.addCleanup(shutil.rmtree, media_root, True)
        media_override = self.settings(MEDIA_ROOT=media_root)
        media_override.enable()
        self.addCleanup(media_override.disable)

        self.source = tempfile.mkdtemp(prefix="sftp_import_")
        self.addCleanup(shutil.rmtree, self.source, True)
        os.makedirs(os.path.join(self.source, SUBDOMAIN, "requests"))
        self.report_dir = os.path.join(tempfile.mkdtemp(prefix="sftp_report_"), "_sftp_migration")
        self.addCleanup(shutil.rmtree, os.path.dirname(self.report_dir), True)

        self.user = User.objects.create_user(username="sftp-cmd-author", full_name="Автор", password="x")
        self.tenant = Tenant.objects.create(name="Нейрон", subdomain=SUBDOMAIN, is_active=True)
        self.other_tenant = Tenant.objects.create(name="Другой", subdomain=OTHER_SUBDOMAIN, is_active=True)

    def _source_file(self, name: str, content: bytes = b"%PDF-1.4 legacy") -> str:
        path = os.path.join(self.source, SUBDOMAIN, "requests", name)
        with open(path, "wb") as fh:
            fh.write(content)
        return path

    def _request(self, file_link: str, *, tenant=None, status=Request.STATUS_PAYED) -> Request:
        req = Request.objects.create(
            tenant=tenant or self.tenant, created_by=self.user, amount="1000.00", currency="UZS",
            payment_type=Request.PAYMENT_TYPE_TRANSFER, urgency=Request.URGENCY_NORMAL,
            billing_date=date(2025, 3, 1), status=status, file_link=file_link,
        )
        # Request.save() rewrites title from the tenant; keep a custom one to prove save() is not called.
        Request.all_objects.filter(pk=req.pk).update(title="Старый заголовок")
        return Request.all_objects.select_related("tenant").get(pk=req.pk)

    def _run(self, **options) -> str:
        out = StringIO()
        call_command("migrate_sftp_request_files", source=self.source, stdout=out, stderr=StringIO(), **options)
        return out.getvalue()

    def _report_file(self, name: str) -> list[str]:
        with open(os.path.join(self.report_dir, name), encoding="utf-8") as fh:
            return fh.read().splitlines()

    def test_dry_run_changes_nothing(self):
        self._source_file("Счёт 1.pdf")
        req = self._request(_link("requests/Счёт 1.pdf"))

        out = self._run(report_dir=self.report_dir)

        req.refresh_from_db()
        self.assertEqual(req.file_link, _link("requests/Счёт 1.pdf"))
        self.assertFalse(RequestAttachment.objects.filter(request=req).exists())
        self.assertFalse(default_storage.exists(f"requests/{self.tenant.id}/{req.id}/Счёт 1.pdf"))
        self.assertFalse(os.path.exists(self.report_dir))
        self.assertIn(f"{req.pk} | {SUBDOMAIN} | будет перенесён | {SUBDOMAIN}/requests/Счёт 1.pdf", out)
        self.assertIn("Будет перенесено: 1", out)
        self.assertIn("Было бы строк в", out)
        self.assertIn("deletable.txt: 1", out)

    def test_apply_moves_file_and_changes_only_file_link(self):
        source_path = self._source_file("Счёт 1.pdf", b"%PDF-1.4 twelve")
        req = self._request(_link("requests/Счёт 1.pdf"))
        before = Request.all_objects.filter(pk=req.pk).values().get()

        out = self._run(apply=True, report_dir=self.report_dir)

        expected_path = f"requests/{self.tenant.id}/{req.id}/Счёт 1.pdf"
        after = Request.all_objects.filter(pk=req.pk).values().get()
        self.assertEqual(after["file_link"], expected_path)
        self.assertEqual({k: v for k, v in after.items() if k != "file_link"},
                         {k: v for k, v in before.items() if k != "file_link"})
        attachment = RequestAttachment.objects.get(request=req)
        self.assertEqual(attachment.file_path, expected_path)
        self.assertEqual(attachment.file_name, "Счёт 1.pdf")
        self.assertEqual(attachment.created_by_id, self.user.id)
        self.assertEqual(attachment.tenant_id, self.tenant.id)
        self.assertEqual(attachment.content_type, "application/pdf")
        self.assertEqual(attachment.size_bytes, len(b"%PDF-1.4 twelve"))
        with default_storage.open(expected_path, "rb") as fh:
            self.assertEqual(fh.read(), b"%PDF-1.4 twelve")
        self.assertTrue(os.path.exists(source_path))
        self.assertIn(f"| перенесён | {SUBDOMAIN}/requests/Счёт 1.pdf → {expected_path}", out)
        self.assertEqual(
            self._report_file("migrated.tsv"),
            ["\t".join([str(req.pk), SUBDOMAIN, _link("requests/Счёт 1.pdf"),
                        f"{SUBDOMAIN}/requests/Счёт 1.pdf", expected_path])],
        )
        self.assertEqual(self._report_file("deletable.txt"), [f"{SUBDOMAIN}/requests/Счёт 1.pdf"])

    def test_second_run_is_idempotent(self):
        self._source_file("a.pdf")
        req = self._request(_link("requests/a.pdf"))
        self._run(apply=True, report_dir=self.report_dir)

        out = self._run(apply=True, report_dir=self.report_dir)

        self.assertIn("Всего заявок с getfile-ссылкой: 0", out)
        self.assertEqual(RequestAttachment.objects.filter(request=req).count(), 1)
        req.refresh_from_db()
        self.assertEqual(req.file_link, f"requests/{self.tenant.id}/{req.id}/a.pdf")
        self.assertEqual(len(self._report_file("migrated.tsv")), 1)
        # deletable.txt is rebuilt from the whole journal, including previous runs.
        self.assertEqual(self._report_file("deletable.txt"), [f"{SUBDOMAIN}/requests/a.pdf"])

    def test_finds_nfd_name_with_extra_spaces_and_stores_it_as_nfc(self):
        nfc_name = unicodedata.normalize("NFC", "Йод акт.pdf")
        disk_name = unicodedata.normalize("NFD", "Йод  акт.pdf")
        self._source_file(disk_name)
        req = self._request(_link(f"requests/{nfc_name}"))

        self._run(apply=True, report_dir=self.report_dir)

        attachment = RequestAttachment.objects.get(request=req)
        nfc_disk_name = unicodedata.normalize("NFC", disk_name)
        self.assertEqual(attachment.file_name, nfc_disk_name)
        self.assertEqual(attachment.file_path, f"requests/{self.tenant.id}/{req.id}/{nfc_disk_name}")
        self.assertEqual(self._report_file("deletable.txt"), [f"{SUBDOMAIN}/requests/{disk_name}"])

    def test_ambiguous_candidates_are_skipped(self):
        self._source_file("Йод  акт.pdf")
        self._source_file("Йод   акт.pdf")
        req = self._request(_link("requests/Йод акт.pdf"))

        out = self._run(apply=True)

        self.assertFalse(RequestAttachment.objects.filter(request=req).exists())
        self.assertIn("пропущен: несколько кандидатов", out)

    def test_missing_file_is_skipped(self):
        req = self._request(_link("requests/нет такого.pdf"))

        out = self._run(apply=True)

        req.refresh_from_db()
        self.assertEqual(req.file_link, _link("requests/нет такого.pdf"))
        self.assertFalse(RequestAttachment.objects.filter(request=req).exists())
        self.assertIn(f"{req.pk} | {SUBDOMAIN} | пропущен: файл не найден", out)
        self.assertIn("  файл не найден: 1", out)

    def test_path_traversal_is_skipped(self):
        req = self._request(_link("../../etc/passwd"))

        out = self._run(apply=True)

        req.refresh_from_db()
        self.assertEqual(req.file_link, _link("../../etc/passwd"))
        self.assertFalse(RequestAttachment.objects.filter(request=req).exists())
        self.assertIn("пропущен: путь выходит за пределы source", out)

    def test_symlink_outside_source_is_skipped(self):
        outside_dir = tempfile.mkdtemp(prefix="sftp_outside_")
        self.addCleanup(shutil.rmtree, outside_dir, True)
        outside_file = os.path.join(outside_dir, "secret.pdf")
        with open(outside_file, "wb") as fh:
            fh.write(b"secret")
        os.symlink(outside_file, os.path.join(self.source, SUBDOMAIN, "requests", "evil.pdf"))
        req = self._request(_link("requests/evil.pdf"))

        out = self._run(apply=True)

        self.assertFalse(RequestAttachment.objects.filter(request=req).exists())
        self.assertIn("пропущен: путь выходит за пределы source", out)

    def test_link_to_foreign_tenant_is_skipped(self):
        self._source_file("a.pdf")
        req = self._request(_link("requests/a.pdf"), tenant=self.other_tenant)

        out = self._run(apply=True)

        self.assertFalse(RequestAttachment.objects.filter(request=req).exists())
        self.assertIn(f"{req.pk} | {OTHER_SUBDOMAIN} | пропущен: ссылка на чужой тенант", out)

    def test_legacy_subdomain_alias_maps_link_to_renamed_tenant(self):
        legacy = "sftpcmd-legacy"
        os.makedirs(os.path.join(self.source, legacy, "requests"))
        with open(os.path.join(self.source, legacy, "requests", "old.pdf"), "wb") as fh:
            fh.write(b"%PDF-1.4 old host")
        req = self._request(_link("requests/old.pdf", subdomain=legacy))
        foreign = self._request(_link("requests/old.pdf", subdomain=legacy), tenant=self.other_tenant)

        with patch.dict(LEGACY_SUBDOMAIN_ALIASES, {legacy: SUBDOMAIN}):
            out = self._run(apply=True, report_dir=self.report_dir)

        req.refresh_from_db()
        self.assertEqual(req.file_link, f"requests/{self.tenant.pk}/{req.pk}/old.pdf")
        self.assertTrue(RequestAttachment.objects.filter(request=req, file_name="old.pdf").exists())
        self.assertIn(f"{foreign.pk} | {OTHER_SUBDOMAIN} | пропущен: ссылка на чужой тенант", out)
        self.assertFalse(RequestAttachment.objects.filter(request=foreign).exists())

    def test_production_legacy_subdomain_aliases(self):
        self.assertEqual(LEGACY_SUBDOMAIN_ALIASES, {"lemonfit": "lemonone", "lemonfit2": "lemonaqua"})

    def test_filename_without_requests_prefix_is_skipped(self):
        open(os.path.join(self.source, SUBDOMAIN, "a.pdf"), "wb").close()
        req = self._request(_link("a.pdf"))

        out = self._run(apply=True)

        self.assertFalse(RequestAttachment.objects.filter(request=req).exists())
        self.assertIn("пропущен: filename не начинается с requests/", out)

    def test_existing_attachment_with_same_name_is_relinked_without_duplicate(self):
        self._source_file(unicodedata.normalize("NFD", "Йод.pdf"))
        req = self._request(_link("requests/Йод.pdf"))
        existing = RequestAttachment.objects.create(
            request=req, tenant=self.tenant, created_by=self.user,
            file_path=f"requests/{self.tenant.id}/{req.id}/Йод.pdf", file_name="Йод.pdf",
        )

        out = self._run(apply=True, report_dir=self.report_dir)

        self.assertEqual(RequestAttachment.objects.filter(request=req).count(), 1)
        req.refresh_from_db()
        self.assertEqual(req.file_link, existing.file_path)
        self.assertIn("перепривязан к существующему вложению", out)
        self.assertFalse(os.path.exists(os.path.join(self.report_dir, "migrated.tsv")))

    def test_deleted_request_is_transferred(self):
        self._source_file("a.pdf")
        req = self._request(_link("requests/a.pdf"), status=Request.STATUS_DELETED)

        self._run(apply=True)

        self.assertTrue(RequestAttachment.objects.filter(request=req).exists())
        req = Request.all_objects.get(pk=req.pk)
        self.assertEqual(req.file_link, f"requests/{self.tenant.id}/{req.id}/a.pdf")
        self.assertEqual(req.status, Request.STATUS_DELETED)

    def test_deletable_excludes_paths_still_referenced_by_other_requests(self):
        self._source_file("a.pdf")
        self._source_file("b.pdf")
        self._request(_link("requests/a.pdf"))
        self._request(_link("requests/b.pdf"))
        # Not processed with --tenant=SUBDOMAIN, still points at the same source file a.pdf.
        self._request(_link("requests/a.pdf"), tenant=self.other_tenant)

        out = self._run(apply=True, tenant=SUBDOMAIN, report_dir=self.report_dir)

        self.assertEqual(len(self._report_file("migrated.tsv")), 2)
        self.assertEqual(self._report_file("deletable.txt"), [f"{SUBDOMAIN}/requests/b.pdf"])
        self.assertIn("ещё ссылаются getfile-заявки: 1", out)
        self.assertIn(f"  {SUBDOMAIN}/requests/a.pdf", out)

    def test_failed_attachment_create_rolls_back_and_removes_copy(self):
        self._source_file("a.pdf")
        req = self._request(_link("requests/a.pdf"))
        match = resolve_request_file(source=self.source, request_obj=req)

        with patch.object(RequestAttachment.objects, "create", side_effect=RuntimeError("db down")):
            with self.assertRaises(RuntimeError):
                transfer_legacy_file(request_obj=req, match=match)

        self._assert_rolled_back(req)

    def test_changed_file_link_rolls_back_and_removes_copy(self):
        self._source_file("a.pdf")
        req = self._request(_link("requests/a.pdf"))
        match = resolve_request_file(source=self.source, request_obj=req)
        req.file_link = _link("requests/stale.pdf")  # update(file_link=<stale>) matches 0 rows

        with self.assertRaises(SftpTransferSkip):
            transfer_legacy_file(request_obj=req, match=match)

        self._assert_rolled_back(req)

    def _assert_rolled_back(self, req):
        self.assertFalse(default_storage.exists(f"requests/{self.tenant.id}/{req.id}/a.pdf"))
        self.assertFalse(RequestAttachment.objects.filter(request_id=req.pk).exists())
        self.assertEqual(Request.all_objects.get(pk=req.pk).file_link, _link("requests/a.pdf"))

    def test_tenant_filter_limits_requests(self):
        self._source_file("a.pdf")
        self._request(_link("requests/a.pdf", subdomain=OTHER_SUBDOMAIN), tenant=self.other_tenant)

        out = self._run(apply=True, tenant=SUBDOMAIN)

        self.assertIn("Всего заявок с getfile-ссылкой: 0", out)
        self.assertFalse(RequestAttachment.objects.exists())
