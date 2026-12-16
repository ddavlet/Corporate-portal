"""
One-off transfer of legacy request files from the n8n SFTP folder into portal storage.

Legacy n8n requests keep `Request.file_link` as
`https://<subdomain>.kolberg.uz/getfile?filename=requests/<name>`; the file itself lives in the
SFTP folder as `<source>/<subdomain>/requests/<name>`. Transfer stores the file the same way as
an uploaded attachment (`store_request_attachment`): storage path, RequestAttachment row and a
storage-relative `file_link`.

Used by the `migrate_sftp_request_files` management command.
"""

from __future__ import annotations

import logging
import mimetypes
import os
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from django.core.files import File
from django.core.files.storage import default_storage
from django.db import transaction

from apps.modules.requests.models import Request, RequestAttachment
from apps.modules.requests.services import request_attachment_storage_path, sanitize_attachment_filename

logger = logging.getLogger(__name__)

GETFILE_MARKER = "/getfile?"
REQUESTS_PREFIX = "requests/"

SKIP_NO_FILENAME = "в ссылке нет параметра filename"
SKIP_BAD_HOST = "не удалось определить поддомен из ссылки"
SKIP_FOREIGN_TENANT = "ссылка на чужой тенант"
SKIP_NO_REQUESTS_PREFIX = "filename не начинается с requests/"
SKIP_UNSAFE_PATH = "путь выходит за пределы source"
SKIP_CONTROL_CHARS = "перевод строки или табуляция в имени"
SKIP_NOT_FOUND = "файл не найден"
SKIP_AMBIGUOUS = "несколько кандидатов"
SKIP_LINK_CHANGED = "file_link изменился во время переноса"

# n8n getfile links keep the tenant's subdomain from before the rename; the SFTP folder keeps it too.
LEGACY_SUBDOMAIN_ALIASES = {
    "lemonfit": "lemonone",
    "lemonfit2": "lemonaqua",
}

_SUBDOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_WHITESPACE_RE = re.compile(r"\s+")
_CONTROL_CHARS = ("\t", "\n", "\r")


class SftpTransferSkip(Exception):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class LegacyLink:
    subdomain: str
    rel_path: str  # expected path relative to source, e.g. "neuron/requests/X.pdf"


@dataclass(frozen=True)
class LegacyFileMatch:
    subdomain: str
    source_rel_path: str  # real on-disk name relative to source, e.g. "neuron/requests/X.pdf"
    absolute_path: str
    filename: str  # NFC, sanitized name used in portal storage and RequestAttachment.file_name


def legacy_requests_queryset(*, tenant=None):
    # all_objects: deleted requests keep their legacy link too and must not point at n8n forever.
    qs = Request.all_objects.filter(file_link__contains=GETFILE_MARKER).select_related("tenant").order_by("id")
    if tenant is not None:
        qs = qs.filter(tenant=tenant)
    return qs


def _has_control_chars(value: str) -> bool:
    return any(ch in value for ch in _CONTROL_CHARS)


def parse_legacy_link(file_link: str) -> LegacyLink:
    """`https://neuron.kolberg.uz/getfile?filename=requests/X.pdf` -> neuron, `neuron/requests/X.pdf`."""
    raw = (file_link or "").strip()
    if _has_control_chars(raw):
        raise SftpTransferSkip(SKIP_CONTROL_CHARS, "в ссылке")
    parts = urlsplit(raw)
    filenames = parse_qs(parts.query).get("filename") or []
    filename = (filenames[0] if filenames else "").strip()
    if not filename:
        raise SftpTransferSkip(SKIP_NO_FILENAME)
    if _has_control_chars(filename):
        raise SftpTransferSkip(SKIP_CONTROL_CHARS, "в filename")
    subdomain = (parts.hostname or "").split(".", 1)[0]
    if not _SUBDOMAIN_RE.match(subdomain):
        raise SftpTransferSkip(SKIP_BAD_HOST, parts.hostname or "")
    if "\x00" in filename or "\\" in filename or filename.startswith("/"):
        raise SftpTransferSkip(SKIP_UNSAFE_PATH, filename)
    if any(segment in ("", ".", "..") for segment in filename.split("/")):
        raise SftpTransferSkip(SKIP_UNSAFE_PATH, filename)
    if not filename.startswith(REQUESTS_PREFIX):
        raise SftpTransferSkip(SKIP_NO_REQUESTS_PREFIX, filename)
    return LegacyLink(subdomain=subdomain, rel_path=f"{subdomain}/{filename}")


def _is_inside(path: str, root: str) -> bool:
    return os.path.commonpath([os.path.realpath(path), root]) == root


def _name_key(name: str) -> str:
    return _WHITESPACE_RE.sub(" ", unicodedata.normalize("NFC", name)).strip()


def find_legacy_file(*, source: str, file_link: str) -> LegacyFileMatch:
    """
    Exact match first; otherwise a single file in the same directory whose name is equal after
    Unicode NFC normalization and whitespace collapsing. Zero or several candidates -> skip.
    Symlinks leading outside source are rejected.
    """
    root = os.path.realpath(source)
    link = parse_legacy_link(file_link)
    expected = os.path.join(root, *link.rel_path.split("/"))
    if not _is_inside(expected, root):
        raise SftpTransferSkip(SKIP_UNSAFE_PATH, link.rel_path)

    directory, expected_name = os.path.split(expected)
    found_name = expected_name if os.path.isfile(expected) else None
    if found_name is None and os.path.isdir(directory):
        key = _name_key(expected_name)
        candidates = sorted(
            entry.name
            for entry in os.scandir(directory)
            if entry.is_file() and _name_key(entry.name) == key
        )
        if len(candidates) > 1:
            raise SftpTransferSkip(SKIP_AMBIGUOUS, ", ".join(candidates))
        if candidates:
            found_name = candidates[0]
    if found_name is None:
        raise SftpTransferSkip(SKIP_NOT_FOUND, link.rel_path)
    if _has_control_chars(found_name):
        raise SftpTransferSkip(SKIP_CONTROL_CHARS, "в имени файла на диске")

    absolute_path = os.path.join(directory, found_name)
    if not _is_inside(absolute_path, root):
        raise SftpTransferSkip(SKIP_UNSAFE_PATH, link.rel_path)
    return LegacyFileMatch(
        subdomain=link.subdomain,
        source_rel_path=os.path.relpath(absolute_path, root).replace(os.sep, "/"),
        absolute_path=absolute_path,
        filename=sanitize_attachment_filename(File(None, name=unicodedata.normalize("NFC", found_name))),
    )


def resolve_request_file(*, source: str, request_obj: Request) -> LegacyFileMatch:
    """find_legacy_file plus a guard that the link points at the request's own tenant folder.

    The link subdomain may be an old one (LEGACY_SUBDOMAIN_ALIASES); the file is still looked up
    in the folder named after the link subdomain.
    """
    link = parse_legacy_link(request_obj.file_link)
    tenant_subdomain = request_obj.tenant.subdomain if request_obj.tenant_id else ""
    if link.subdomain != tenant_subdomain and LEGACY_SUBDOMAIN_ALIASES.get(link.subdomain) != tenant_subdomain:
        raise SftpTransferSkip(SKIP_FOREIGN_TENANT, f"{link.subdomain} ≠ {tenant_subdomain}")
    return find_legacy_file(source=source, file_link=request_obj.file_link)


def find_same_name_attachment(*, request_obj: Request, match: LegacyFileMatch) -> RequestAttachment | None:
    for attachment in RequestAttachment.objects.filter(request=request_obj).order_by("created_at", "id"):
        if unicodedata.normalize("NFC", attachment.file_name or "") == match.filename:
            return attachment
    return None


def planned_storage_path(*, request_obj: Request, match: LegacyFileMatch) -> str:
    return request_attachment_storage_path(request_obj=request_obj, filename=match.filename)


def _switch_file_link(*, request_obj: Request, old_link: str, new_link: str) -> None:
    # QuerySet.update: Request.save() rewrites title; only file_link must change here.
    updated = Request.all_objects.filter(pk=request_obj.pk, file_link=old_link).update(file_link=new_link)
    if updated != 1:
        raise SftpTransferSkip(SKIP_LINK_CHANGED)


def relink_to_attachment(*, request_obj: Request, attachment: RequestAttachment) -> str:
    """Point file_link at an attachment the request already has (no new file, no new row)."""
    _switch_file_link(request_obj=request_obj, old_link=request_obj.file_link, new_link=attachment.file_path)
    request_obj.file_link = attachment.file_path
    return attachment.file_path


def transfer_legacy_file(*, request_obj: Request, match: LegacyFileMatch) -> str:
    """
    Copy the file into storage, create RequestAttachment and switch file_link to the stored path
    in one transaction. Returns the storage path. On failure the stored copy is removed again.
    """
    old_link = request_obj.file_link
    saved_name = None
    try:
        with transaction.atomic():
            with open(match.absolute_path, "rb") as fh:
                saved_name = default_storage.save(
                    planned_storage_path(request_obj=request_obj, match=match),
                    File(fh, name=match.filename),
                )
            RequestAttachment.objects.create(
                request=request_obj,
                tenant_id=request_obj.tenant_id,
                created_by_id=request_obj.created_by_id,
                file_path=saved_name,
                file_name=match.filename,
                content_type=mimetypes.guess_type(match.filename)[0] or "",
                size_bytes=default_storage.size(saved_name),
            )
            _switch_file_link(request_obj=request_obj, old_link=old_link, new_link=saved_name)
    except BaseException:
        if saved_name:
            _remove_orphan(saved_name, request_id=request_obj.pk)
        raise
    request_obj.file_link = saved_name
    return saved_name


def _remove_orphan(saved_name: str, *, request_id: int) -> None:
    # Only the copy written by this transfer is removed; the source file is never touched.
    try:
        default_storage.delete(saved_name)
    except Exception:
        logger.exception("sftp transfer: failed to remove orphan %s of request %s", saved_name, request_id)


def source_paths_still_needed(*, source: str, exclude_request_ids=()) -> set[str]:
    """Source paths that remaining getfile requests (every tenant, deleted included) still resolve to."""
    needed: set[str] = set()
    for request_obj in legacy_requests_queryset().exclude(pk__in=list(exclude_request_ids)):
        try:
            needed.add(find_legacy_file(source=source, file_link=request_obj.file_link).source_rel_path)
        except SftpTransferSkip:
            continue
    return needed
