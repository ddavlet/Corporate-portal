"""Move legacy n8n request files (`file_link` = `https://<subdomain>.kolberg.uz/getfile?filename=requests/<name>`)
from a copy of the SFTP folder into portal storage, as regular request attachments.

The source folder is expected to look like `<source>/<subdomain>/requests/<name>`. Nothing is
removed from it. Already transferred requests no longer have a getfile link, so re-runs skip them.

With --report-dir and --apply the command keeps a journal there:
- migrated.tsv  — appended after each committed transfer:
  request_id, tenant, old file_link, source path (real on-disk name), new storage path;
- deletable.txt — rewritten at the end: source paths from the whole journal that no remaining
  getfile request (any tenant, deleted included) still resolves to.

Run without --apply first to preview, then with --apply to write.

Examples:
    python manage.py migrate_sftp_request_files --source=/tmp/sftp_import
    python manage.py migrate_sftp_request_files --source=/tmp/sftp_import --tenant=neuron --apply \
        --report-dir=/app/media/_sftp_migration
"""

from __future__ import annotations

import logging
import os
from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from apps.modules.requests.sftp_request_files import (
    SftpTransferSkip,
    find_same_name_attachment,
    legacy_requests_queryset,
    parse_legacy_link,
    planned_storage_path,
    relink_to_attachment,
    resolve_request_file,
    source_paths_still_needed,
    transfer_legacy_file,
)
from apps.tenants.models import Tenant

logger = logging.getLogger(__name__)

REASON_ERROR = "ошибка"
MIGRATED_JOURNAL = "migrated.tsv"
DELETABLE_LIST = "deletable.txt"


class Command(BaseCommand):
    help = "Transfer legacy n8n getfile attachments of requests from an SFTP folder copy into portal storage."

    def add_arguments(self, parser):
        parser.add_argument("--source", required=True, help="Folder with <subdomain>/requests/<file> layout.")
        parser.add_argument("--tenant", help="Only requests of this tenant (subdomain).")
        parser.add_argument(
            "--report-dir",
            dest="report_dir",
            help=f"With --apply: keep {MIGRATED_JOURNAL} and {DELETABLE_LIST} in this folder (created if missing).",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write changes. Without this flag the command only prints a report.",
        )

    def handle(self, *args, **options):
        apply_changes: bool = options["apply"]
        source = options["source"]
        if not os.path.isdir(source):
            raise CommandError(f"--source is not a directory: {source}")
        report_dir = options.get("report_dir")
        tenant = None
        if options.get("tenant"):
            tenant = Tenant.objects.filter(subdomain=options["tenant"]).first()
            if tenant is None:
                raise CommandError(f"Unknown tenant: {options['tenant']}")
        if report_dir and apply_changes:
            os.makedirs(report_dir, exist_ok=True)

        total = 0
        moved = 0
        relinked = 0
        journal_rows = 0
        handled_ids: list[int] = []
        planned_source_paths: set[str] = set()
        skipped: Counter[str] = Counter()

        for req in list(legacy_requests_queryset(tenant=tenant)):
            total += 1
            subdomain = req.tenant.subdomain if req.tenant_id else "-"
            old_link = req.file_link
            try:
                source_path = parse_legacy_link(old_link).rel_path
            except SftpTransferSkip:
                source_path = old_link
            try:
                match = resolve_request_file(source=source, request_obj=req)
                source_path = match.source_rel_path
                existing = find_same_name_attachment(request_obj=req, match=match)
                if existing is not None:
                    if apply_changes:
                        target_path = relink_to_attachment(request_obj=req, attachment=existing)
                        status = "перепривязан к существующему вложению"
                    else:
                        target_path = existing.file_path
                        status = "будет перепривязан к существующему вложению"
                    relinked += 1
                else:
                    if apply_changes:
                        target_path = transfer_legacy_file(request_obj=req, match=match)
                        status = "перенесён"
                    else:
                        target_path = planned_storage_path(request_obj=req, match=match)
                        attachments_count = req.attachments.count()
                        status = "будет перенесён" + (
                            f" (уже вложений: {attachments_count})" if attachments_count else ""
                        )
                        planned_source_paths.add(match.source_rel_path)
                    moved += 1
            except SftpTransferSkip as skip:
                skipped[skip.reason] += 1
                self._row(req.pk, subdomain, f"пропущен: {skip}", source_path, "-")
                continue
            except Exception as exc:
                logger.exception("migrate_sftp_request_files: request %s failed", req.pk)
                skipped[REASON_ERROR] += 1
                self._row(req.pk, subdomain, f"пропущен: {REASON_ERROR}: {exc!r}", source_path, "-")
                continue
            handled_ids.append(req.pk)
            self._row(req.pk, subdomain, status, source_path, target_path)
            if apply_changes and report_dir and status == "перенесён":
                # The request's transaction has already committed (the command runs in autocommit).
                journal_rows += self._append_journal(
                    report_dir, [str(req.pk), subdomain, old_link, match.source_rel_path, target_path]
                )

        self.stdout.write("")
        self.stdout.write(f"Всего заявок с getfile-ссылкой: {total}")
        self.stdout.write(self.style.SUCCESS(f"{'Перенесено' if apply_changes else 'Будет перенесено'}: {moved}"))
        self.stdout.write(
            f"{'Перепривязано' if apply_changes else 'Будет перепривязано'} к существующему вложению: {relinked}"
        )
        self.stdout.write(f"Пропущено: {sum(skipped.values())}")
        for reason, count in sorted(skipped.items()):
            self.stdout.write(f"  {reason}: {count}")
        if report_dir:
            self._report_deletable(
                report_dir=report_dir,
                source=source,
                apply_changes=apply_changes,
                journal_rows=journal_rows,
                handled_ids=handled_ids,
                planned_source_paths=planned_source_paths,
            )
        if not apply_changes:
            self.stdout.write(self.style.WARNING("Dry run complete — no changes made. Re-run with --apply to write."))

    def _row(self, request_id, subdomain, status, source_path, target_path):
        self.stdout.write(f"{request_id} | {subdomain} | {status} | {source_path} → {target_path}")

    def _append_journal(self, report_dir: str, columns: list[str]) -> int:
        path = os.path.join(report_dir, MIGRATED_JOURNAL)
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write("\t".join(columns) + "\n")
        except OSError:
            logger.exception("migrate_sftp_request_files: cannot append request %s to %s", columns[0], path)
            self.stderr.write(f"Не удалось дописать в {path}: заявка {columns[0]} перенесена, но не записана в журнал")
            return 0
        return 1

    @staticmethod
    def _journal_source_paths(report_dir: str) -> set[str]:
        path = os.path.join(report_dir, MIGRATED_JOURNAL)
        if not os.path.exists(path):
            return set()
        paths: set[str] = set()
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                columns = line.rstrip("\n").split("\t")
                if len(columns) >= 4 and columns[3]:
                    paths.add(columns[3])
        return paths

    def _report_deletable(
        self, *, report_dir, source, apply_changes, journal_rows, handled_ids, planned_source_paths
    ) -> None:
        migrated = self._journal_source_paths(report_dir)
        if not apply_changes:
            migrated |= planned_source_paths
        # In dry-run the handled requests still carry getfile links; treat them as already moved.
        needed = source_paths_still_needed(source=source, exclude_request_ids=handled_ids)
        deletable = sorted(migrated - needed)
        kept = sorted(migrated & needed)

        deletable_path = os.path.join(report_dir, DELETABLE_LIST)
        if apply_changes:
            self.stdout.write(f"Записано строк в {os.path.join(report_dir, MIGRATED_JOURNAL)}: {journal_rows}")
            with open(deletable_path, "w", encoding="utf-8") as fh:
                fh.writelines(f"{path}\n" for path in deletable)
            self.stdout.write(f"Строк в {deletable_path}: {len(deletable)}")
        else:
            self.stdout.write(f"Было бы строк в {deletable_path}: {len(deletable)}")
        if kept:
            self.stdout.write(f"Исключены из {DELETABLE_LIST} — на них ещё ссылаются getfile-заявки: {len(kept)}")
            for path in kept:
                self.stdout.write(f"  {path}")
