"""Attach owner-confirmed SFTP files to requests that have no file at all.

The map lists one pair per line: `<request_id>\\t<folder>/requests/<file name>` (path relative to
--source, the real on-disk name). Empty lines and lines starting with `#` are ignored. `--map=-`
reads it from stdin. A request or a path listed twice aborts the run before any change.

Every pair is checked again (see apps.modules.requests.sftp_request_attach) and the file is stored
like an uploaded attachment: copy in portal storage, RequestAttachment row, file_link. Nothing is
removed from --source.

With --report-dir and --apply, each committed transfer is appended to attached.tsv:
request_id, tenant, source path, new storage path, seconds between request creation and upload.

Examples:
    python manage.py attach_sftp_request_files --source=/tmp/sftp_import --map=/tmp/map.tsv
    python manage.py attach_sftp_request_files --source=/tmp/sftp_import --map=- --apply \
        --report-dir=/app/media/_sftp_migration < map.tsv
"""

from __future__ import annotations

import logging
import os
import sys
from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from apps.modules.requests.models import Request
from apps.modules.requests.sftp_request_attach import (
    DEFAULT_MAX_GAP_SECONDS,
    MAX_GAP_SECONDS_LIMIT,
    SKIP_TAKEN,
    check_pair,
    find_source_file,
)
from apps.modules.requests.sftp_request_files import (
    SftpTransferSkip,
    planned_storage_path,
    source_paths_still_needed,
    transfer_legacy_file,
)

logger = logging.getLogger(__name__)

REASON_ERROR = "ошибка"
REASON_NO_REQUEST = "заявка не найдена"
ATTACHED_JOURNAL = "attached.tsv"
MIGRATED_JOURNAL = "migrated.tsv"  # journal of migrate_sftp_request_files: column 4 is the source path


def parse_map(lines) -> list[tuple[int, str]]:
    pairs: list[tuple[int, str]] = []
    for number, raw in enumerate(lines, start=1):
        line = raw.rstrip("\r\n")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        columns = line.split("\t")
        if len(columns) != 2 or not columns[0].strip().isdigit() or not columns[1]:
            raise CommandError(f"Строка {number} карты не вида <id заявки>\\t<путь>: {line!r}")
        pairs.append((int(columns[0].strip()), columns[1]))
    request_dups = [rid for rid, count in Counter(rid for rid, _ in pairs).items() if count > 1]
    path_dups = [path for path, count in Counter(path for _, path in pairs).items() if count > 1]
    if request_dups or path_dups:
        raise CommandError(
            f"В карте повторы — заявки: {sorted(request_dups)}, файлы: {sorted(path_dups)}. Ничего не изменено."
        )
    return pairs


class Command(BaseCommand):
    help = "Attach owner-confirmed SFTP files (request_id → path map) to requests without a file."

    def add_arguments(self, parser):
        parser.add_argument("--source", required=True, help="Folder with <subdomain>/requests/<file> layout.")
        parser.add_argument("--map", required=True, help="TSV file with request_id<TAB>path lines, or - for stdin.")
        parser.add_argument(
            "--max-gap-seconds",
            dest="max_gap_seconds",
            type=int,
            default=DEFAULT_MAX_GAP_SECONDS,
            help=f"Longest allowed time from request creation to file upload (default {DEFAULT_MAX_GAP_SECONDS}).",
        )
        parser.add_argument(
            "--report-dir",
            dest="report_dir",
            help=f"With --apply: append {ATTACHED_JOURNAL} in this folder (created if missing).",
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
        max_gap_seconds = options["max_gap_seconds"]
        if not 0 <= max_gap_seconds <= MAX_GAP_SECONDS_LIMIT:
            raise CommandError(f"--max-gap-seconds must be within 0..{MAX_GAP_SECONDS_LIMIT}")
        pairs = self._read_map(options["map"])
        report_dir = options.get("report_dir")
        taken_paths = source_paths_still_needed(source=source)
        if report_dir:
            taken_paths |= self._journal_source_paths(report_dir)
        if report_dir and apply_changes:
            os.makedirs(report_dir, exist_ok=True)

        requests = Request.all_objects.select_related("tenant").in_bulk([rid for rid, _ in pairs])
        attached = 0
        journal_rows = 0
        skipped: Counter[str] = Counter()
        for request_id, rel_path in pairs:
            req = requests.get(request_id)
            if req is None:
                skipped[REASON_NO_REQUEST] += 1
                self._row(request_id, "-", f"пропущен: {REASON_NO_REQUEST}", rel_path, "-")
                continue
            subdomain = req.tenant.subdomain if req.tenant_id else "-"
            deleted_note = ", заявка удалена" if req.status == Request.STATUS_DELETED else ""
            try:
                if rel_path in taken_paths:
                    raise SftpTransferSkip(SKIP_TAKEN, rel_path)
                match = find_source_file(source=source, rel_path=rel_path)
                gap = check_pair(request_obj=req, match=match, max_gap_seconds=max_gap_seconds)
                if apply_changes:
                    target_path = transfer_legacy_file(request_obj=req, match=match)
                    status = f"прикреплён ({gap:+d} с{deleted_note})"
                else:
                    target_path = planned_storage_path(request_obj=req, match=match)
                    status = f"будет прикреплён ({gap:+d} с{deleted_note})"
            except SftpTransferSkip as skip:
                skipped[skip.reason] += 1
                self._row(request_id, subdomain, f"пропущен: {skip}", rel_path, "-")
                continue
            except Exception as exc:
                logger.exception("attach_sftp_request_files: request %s failed", request_id)
                skipped[REASON_ERROR] += 1
                self._row(request_id, subdomain, f"пропущен: {REASON_ERROR}: {exc!r}", rel_path, "-")
                continue
            attached += 1
            self._row(request_id, subdomain, status, rel_path, target_path)
            if apply_changes and report_dir:
                journal_rows += self._append_journal(
                    report_dir, [str(request_id), subdomain, rel_path, target_path, str(gap)]
                )

        self.stdout.write("")
        self.stdout.write(f"Пар в карте: {len(pairs)}")
        self.stdout.write(self.style.SUCCESS(f"{'Прикреплено' if apply_changes else 'Будет прикреплено'}: {attached}"))
        self.stdout.write(f"Пропущено: {sum(skipped.values())}")
        for reason, count in sorted(skipped.items()):
            self.stdout.write(f"  {reason}: {count}")
        if apply_changes and report_dir:
            self.stdout.write(f"Записано строк в {os.path.join(report_dir, ATTACHED_JOURNAL)}: {journal_rows}")
        if not apply_changes:
            self.stdout.write(self.style.WARNING("Dry run complete — no changes made. Re-run with --apply to write."))

    @staticmethod
    def _read_map(map_path: str) -> list[tuple[int, str]]:
        if map_path == "-":
            return parse_map(sys.stdin)
        if not os.path.isfile(map_path):
            raise CommandError(f"--map is not a file: {map_path}")
        with open(map_path, encoding="utf-8") as fh:
            return parse_map(fh)

    @staticmethod
    def _journal_source_paths(report_dir: str) -> set[str]:
        paths: set[str] = set()
        for name, column in ((MIGRATED_JOURNAL, 3), (ATTACHED_JOURNAL, 2)):
            path = os.path.join(report_dir, name)
            if not os.path.exists(path):
                continue
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    columns = line.rstrip("\n").split("\t")
                    if len(columns) > column and columns[column]:
                        paths.add(columns[column])
        return paths

    def _row(self, request_id, subdomain, status, source_path, target_path):
        self.stdout.write(f"{request_id} | {subdomain} | {status} | {source_path} → {target_path}")

    def _append_journal(self, report_dir: str, columns: list[str]) -> int:
        path = os.path.join(report_dir, ATTACHED_JOURNAL)
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write("\t".join(columns) + "\n")
        except OSError:
            logger.exception("attach_sftp_request_files: cannot append request %s to %s", columns[0], path)
            self.stderr.write(f"Не удалось дописать в {path}: заявка {columns[0]} обработана, но не записана в журнал")
            return 0
        return 1
