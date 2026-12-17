"""Tests for the attach_sftp_request_files management command."""

import io
import os
import shutil
import tempfile
from datetime import date
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from apps.modules.requests.models import Request, RequestAttachment
from apps.tenants.models import Tenant

User = get_user_model()

SUBDOMAIN = "sftpattach"
OTHER_SUBDOMAIN = "sftpattach-other"


class AttachSftpRequestFilesCommandTests(TestCase):
    def setUp(self):
        media_root = tempfile.mkdtemp(prefix="sftp_attach_media_")
        self.addCleanup(shutil.rmtree, media_root, True)
        media_override = self.settings(MEDIA_ROOT=media_root)
        media_override.enable()
        self.addCleanup(media_override.disable)

        self.source = tempfile.mkdtemp(prefix="sftp_attach_import_")
        self.addCleanup(shutil.rmtree, self.source, True)
        self.work_dir = tempfile.mkdtemp(prefix="sftp_attach_work_")
        self.addCleanup(shutil.rmtree, self.work_dir, True)
        self.report_dir = os.path.join(self.work_dir, "_sftp_migration")

        self.user = User.objects.create_user(username="sftp-attach-author", full_name="Автор", password="x")
        self.tenant = Tenant.objects.create(name="Нейрон", subdomain=SUBDOMAIN, is_active=True)
        self.other_tenant = Tenant.objects.create(name="Другой", subdomain=OTHER_SUBDOMAIN, is_active=True)

    def _request(self, *, tenant=None, file_link=None) -> Request:
        req = Request.objects.create(
            tenant=tenant or self.tenant, created_by=self.user, amount="1000.00", currency="UZS",
            payment_type=Request.PAYMENT_TYPE_TRANSFER, urgency=Request.URGENCY_NORMAL,
            billing_date=date(2026, 1, 15), status=Request.STATUS_PAYED, file_link=file_link,
        )
        # Request.save() rewrites title from the tenant; keep a custom one to prove save() is not called.
        Request.all_objects.filter(pk=req.pk).update(title="Старый заголовок")
        return Request.all_objects.select_related("tenant").get(pk=req.pk)

    def _source_file(self, req: Request, name: str, *, gap: float = 10, folder: str = SUBDOMAIN,
                     content: bytes = b"%PDF-1.4 orphan") -> str:
        directory = os.path.join(self.source, folder, "requests")
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, name)
        with open(path, "wb") as fh:
            fh.write(content)
        stamp = req.created_at.timestamp() + gap
        os.utime(path, (stamp, stamp))
        return path

    def _map(self, pairs) -> str:
        path = os.path.join(self.work_dir, "map.tsv")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("# request_id\tpath\n\n")
            fh.writelines(f"{rid}\t{rel}\n" for rid, rel in pairs)
        return path

    def _run(self, pairs, **options) -> str:
        out = StringIO()
        call_command(
            "attach_sftp_request_files", source=self.source, map=self._map(pairs),
            stdout=out, stderr=StringIO(), **options,
        )
        return out.getvalue()

    def test_dry_run_changes_nothing(self):
        req = self._request()
        self._source_file(req, "Счёт 1.pdf")

        out = self._run([(req.pk, f"{SUBDOMAIN}/requests/Счёт 1.pdf")], report_dir=self.report_dir)

        req.refresh_from_db()
        self.assertIsNone(req.file_link)
        self.assertFalse(RequestAttachment.objects.filter(request=req).exists())
        self.assertFalse(default_storage.exists(f"requests/{self.tenant.id}/{req.id}/Счёт 1.pdf"))
        self.assertFalse(os.path.exists(self.report_dir))
        self.assertIn(f"{req.pk} | {SUBDOMAIN} | будет прикреплён (+10 с)", out)
        self.assertIn("Будет прикреплено: 1", out)

    def test_apply_attaches_file_and_changes_only_file_link(self):
        req = self._request()
        source_path = self._source_file(req, "Счёт 1.pdf", content=b"%PDF-1.4 twelve")
        before = Request.all_objects.filter(pk=req.pk).values().get()

        out = self._run([(req.pk, f"{SUBDOMAIN}/requests/Счёт 1.pdf")], apply=True, report_dir=self.report_dir)

        expected_path = f"requests/{self.tenant.id}/{req.id}/Счёт 1.pdf"
        after = Request.all_objects.filter(pk=req.pk).values().get()
        self.assertEqual(after["file_link"], expected_path)
        self.assertEqual({k: v for k, v in after.items() if k != "file_link"},
                         {k: v for k, v in before.items() if k != "file_link"})
        attachment = RequestAttachment.objects.get(request=req)
        self.assertEqual(attachment.file_path, expected_path)
        self.assertEqual(attachment.file_name, "Счёт 1.pdf")
        self.assertEqual(attachment.tenant_id, self.tenant.id)
        self.assertEqual(attachment.created_by_id, self.user.id)
        self.assertEqual(attachment.size_bytes, len(b"%PDF-1.4 twelve"))
        with default_storage.open(expected_path, "rb") as fh:
            self.assertEqual(fh.read(), b"%PDF-1.4 twelve")
        self.assertTrue(os.path.exists(source_path))
        self.assertIn("Прикреплено: 1", out)
        with open(os.path.join(self.report_dir, "attached.tsv"), encoding="utf-8") as fh:
            self.assertEqual(
                fh.read().splitlines(),
                ["\t".join([str(req.pk), SUBDOMAIN, f"{SUBDOMAIN}/requests/Счёт 1.pdf", expected_path, "10"])],
            )

    def test_second_run_skips_request_that_already_has_file(self):
        req = self._request()
        self._source_file(req, "a.pdf")
        pairs = [(req.pk, f"{SUBDOMAIN}/requests/a.pdf")]
        self._run(pairs, apply=True)

        out = self._run(pairs, apply=True)

        self.assertIn("у заявки уже есть файл", out)
        self.assertEqual(RequestAttachment.objects.filter(request=req).count(), 1)

    def test_skips_request_with_empty_link_but_existing_attachment(self):
        req = self._request(file_link="")
        RequestAttachment.objects.create(
            request=req, tenant_id=self.tenant.id, created_by_id=self.user.id,
            file_path="requests/x/y/old.pdf", file_name="old.pdf", content_type="application/pdf", size_bytes=1,
        )
        self._source_file(req, "a.pdf")

        out = self._run([(req.pk, f"{SUBDOMAIN}/requests/a.pdf")], apply=True)

        self.assertIn("у заявки уже есть файл: вложение", out)
        self.assertEqual(RequestAttachment.objects.filter(request=req).count(), 1)

    def test_skips_file_uploaded_long_after_request(self):
        req = self._request()
        self._source_file(req, "late.pdf", gap=600)

        out = self._run([(req.pk, f"{SUBDOMAIN}/requests/late.pdf")], apply=True)

        req.refresh_from_db()
        self.assertIsNone(req.file_link)
        self.assertIn("время файла не совпадает с созданием заявки: +600 с", out)

    def test_skips_file_older_than_request(self):
        req = self._request()
        self._source_file(req, "early.pdf", gap=-60)

        out = self._run([(req.pk, f"{SUBDOMAIN}/requests/early.pdf")], apply=True)

        self.assertIn("время файла не совпадает с созданием заявки: -60 с", out)
        self.assertFalse(RequestAttachment.objects.filter(request=req).exists())

    def test_max_gap_seconds_widens_the_window(self):
        req = self._request()
        self._source_file(req, "late.pdf", gap=600)

        out = self._run([(req.pk, f"{SUBDOMAIN}/requests/late.pdf")], apply=True, max_gap_seconds=900)

        self.assertIn("прикреплён (+600 с)", out)
        self.assertTrue(RequestAttachment.objects.filter(request=req).exists())

    def test_skips_folder_of_another_tenant(self):
        req = self._request(tenant=self.other_tenant)
        self._source_file(req, "a.pdf", folder=SUBDOMAIN)

        out = self._run([(req.pk, f"{SUBDOMAIN}/requests/a.pdf")], apply=True)

        self.assertIn(f"ссылка на чужой тенант: {SUBDOMAIN} ≠ {OTHER_SUBDOMAIN}", out)
        self.assertFalse(RequestAttachment.objects.filter(request=req).exists())

    def test_legacy_folder_alias_is_accepted(self):
        tenant = Tenant.objects.create(name="Lemon One", subdomain="lemonone", is_active=True)
        req = self._request(tenant=tenant)
        self._source_file(req, "a.pdf", folder="lemonfit")

        out = self._run([(req.pk, "lemonfit/requests/a.pdf")], apply=True)

        self.assertIn("Прикреплено: 1", out)
        req.refresh_from_db()
        self.assertEqual(req.file_link, f"requests/{tenant.id}/{req.id}/a.pdf")

    def test_rejects_unsafe_and_malformed_paths(self):
        req = self._request()
        outside = os.path.join(self.work_dir, "secret.pdf")
        with open(outside, "wb") as fh:
            fh.write(b"secret")
        os.makedirs(os.path.join(self.source, SUBDOMAIN, "requests"), exist_ok=True)
        os.symlink(outside, os.path.join(self.source, SUBDOMAIN, "requests", "link.pdf"))

        cases = {
            f"{SUBDOMAIN}/requests/../../secret.pdf": "путь выходит за пределы source",
            f"/{SUBDOMAIN}/requests/a.pdf": "путь выходит за пределы source",
            f"{SUBDOMAIN}/agreements/a.pdf": "путь не вида",
            f"{SUBDOMAIN}/requests/link.pdf": "путь выходит за пределы source",
            f"{SUBDOMAIN}/requests/missing.pdf": "файл не найден",
        }
        for rel_path, reason in cases.items():
            with self.subTest(rel_path=rel_path):
                out = self._run([(req.pk, rel_path)], apply=True)
                self.assertIn(reason, out)
        self.assertFalse(RequestAttachment.objects.filter(request=req).exists())

    def test_unknown_request_is_skipped(self):
        out = self._run([(999999, f"{SUBDOMAIN}/requests/a.pdf")], apply=True)

        self.assertIn("заявка не найдена", out)

    def test_duplicates_in_map_abort_before_any_change(self):
        first = self._request()
        second = self._request()
        self._source_file(first, "a.pdf")

        with self.assertRaises(CommandError):
            self._run([(first.pk, f"{SUBDOMAIN}/requests/a.pdf"), (second.pk, f"{SUBDOMAIN}/requests/a.pdf")],
                      apply=True)
        with self.assertRaises(CommandError):
            self._run([(first.pk, f"{SUBDOMAIN}/requests/a.pdf"), (first.pk, f"{SUBDOMAIN}/requests/b.pdf")],
                      apply=True)
        self.assertFalse(RequestAttachment.objects.exists())

    def test_malformed_map_line_aborts(self):
        path = os.path.join(self.work_dir, "bad.tsv")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("abc\tneuron/requests/a.pdf\n")

        with self.assertRaises(CommandError):
            call_command("attach_sftp_request_files", source=self.source, map=path, stdout=StringIO())

    def test_reads_map_from_stdin(self):
        req = self._request()
        self._source_file(req, "a.pdf")
        out = StringIO()

        with patch("sys.stdin", io.StringIO(f"{req.pk}\t{SUBDOMAIN}/requests/a.pdf\n")):
            call_command("attach_sftp_request_files", source=self.source, map="-", apply=True, stdout=out)

        self.assertIn("Прикреплено: 1", out.getvalue())
        self.assertTrue(RequestAttachment.objects.filter(request=req).exists())

    def test_deleted_request_is_handled_too(self):
        req = self._request()
        self._source_file(req, "a.pdf")
        Request.all_objects.filter(pk=req.pk).update(status=Request.STATUS_DELETED)

        out = self._run([(req.pk, f"{SUBDOMAIN}/requests/a.pdf")], apply=True)

        self.assertIn("Прикреплено: 1", out)
        self.assertIn("(+10 с, заявка удалена)", out)

    def test_rejects_symlink_inside_source_into_another_folder(self):
        req = self._request()
        other = self._request(tenant=self.other_tenant)
        target = self._source_file(other, "foreign.pdf", folder=OTHER_SUBDOMAIN)
        os.makedirs(os.path.join(self.source, SUBDOMAIN, "requests"), exist_ok=True)
        os.symlink(target, os.path.join(self.source, SUBDOMAIN, "requests", "x.pdf"))

        out = self._run([(req.pk, f"{SUBDOMAIN}/requests/x.pdf")], apply=True)

        self.assertIn("в пути есть символическая ссылка", out)
        self.assertFalse(RequestAttachment.objects.exists())

    def test_skips_file_still_used_by_getfile_request(self):
        req = self._request()
        self._source_file(req, "a.pdf")
        self._request(file_link=f"https://{SUBDOMAIN}.kolberg.uz/getfile?filename=requests/a.pdf")

        out = self._run([(req.pk, f"{SUBDOMAIN}/requests/a.pdf")], apply=True)

        self.assertIn("файл уже относится к другой заявке", out)
        self.assertFalse(RequestAttachment.objects.filter(request=req).exists())

    def test_skips_file_already_in_migration_journal(self):
        req = self._request()
        self._source_file(req, "a.pdf")
        os.makedirs(self.report_dir)
        with open(os.path.join(self.report_dir, "migrated.tsv"), "w", encoding="utf-8") as fh:
            fh.write(f"1\t{SUBDOMAIN}\told-link\t{SUBDOMAIN}/requests/a.pdf\trequests/1/1/a.pdf\n")

        out = self._run([(req.pk, f"{SUBDOMAIN}/requests/a.pdf")], apply=True, report_dir=self.report_dir)

        self.assertIn("файл уже относится к другой заявке", out)
        self.assertFalse(RequestAttachment.objects.filter(request=req).exists())

    def test_small_negative_gap_is_accepted_and_shown_with_sign(self):
        req = self._request()
        self._source_file(req, "a.pdf", gap=-3)

        out = self._run([(req.pk, f"{SUBDOMAIN}/requests/a.pdf")])

        self.assertIn("будет прикреплён (-3 с)", out)

    def test_max_gap_seconds_out_of_range_aborts(self):
        req = self._request()
        for value in (-1, 3601):
            with self.subTest(value=value), self.assertRaises(CommandError):
                self._run([(req.pk, f"{SUBDOMAIN}/requests/a.pdf")], max_gap_seconds=value)
