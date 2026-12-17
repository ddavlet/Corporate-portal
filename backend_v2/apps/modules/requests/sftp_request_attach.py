"""
Attach orphan n8n SFTP files to requests that never got a file link.

Early n8n requests were imported into the portal without `file_link`, while their files stayed in
the SFTP folder (`<source>/<subdomain>/requests/<name>`). The owner confirms request ↔ file pairs
(matched by upload time); this module checks each pair again and stores the file the same way as
an uploaded attachment, reusing `transfer_legacy_file`.

Guards for every pair:
- the path is `<folder>/requests/<name>`, stays inside source, has no symlinks and names an existing
  regular file that no other request uses (getfile link or earlier transfer);
- the folder belongs to the request's tenant (directly or via LEGACY_SUBDOMAIN_ALIASES);
- the request has neither a file link nor attachments;
- the file was written to SFTP right after the request was created (mtime − created_at within
  [-MIN_GAP_SECONDS, max_gap_seconds]).

Used by the `attach_sftp_request_files` management command.
"""

from __future__ import annotations

import os
import unicodedata

from django.core.files import File

from apps.modules.requests.models import Request, RequestAttachment
from apps.modules.requests.services import sanitize_attachment_filename
from apps.modules.requests.sftp_request_files import (
    LEGACY_SUBDOMAIN_ALIASES,
    SKIP_CONTROL_CHARS,
    SKIP_FOREIGN_TENANT,
    SKIP_NOT_FOUND,
    SKIP_UNSAFE_PATH,
    LegacyFileMatch,
    SftpTransferSkip,
    _has_control_chars,
    _is_inside,
)

SKIP_BAD_PATH = "путь не вида <папка>/requests/<файл>"
SKIP_HAS_FILE = "у заявки уже есть файл"
SKIP_TIME_MISMATCH = "время файла не совпадает с созданием заявки"
SKIP_SYMLINK = "в пути есть символическая ссылка"
SKIP_TAKEN = "файл уже относится к другой заявке"

# The file may be stamped a few seconds before created_at (clock skew between n8n and the DB).
MIN_GAP_SECONDS = 5
DEFAULT_MAX_GAP_SECONDS = 120
MAX_GAP_SECONDS_LIMIT = 3600


def find_source_file(*, source: str, rel_path: str) -> LegacyFileMatch:
    """`neuron/requests/X.pdf` -> the exact file in source (no name normalization, no symlinks out)."""
    if _has_control_chars(rel_path):
        raise SftpTransferSkip(SKIP_CONTROL_CHARS, "в пути")
    if "\x00" in rel_path or "\\" in rel_path or rel_path.startswith("/"):
        raise SftpTransferSkip(SKIP_UNSAFE_PATH, rel_path)
    segments = rel_path.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        raise SftpTransferSkip(SKIP_UNSAFE_PATH, rel_path)
    if len(segments) != 3 or segments[1] != "requests":
        raise SftpTransferSkip(SKIP_BAD_PATH, rel_path)

    root = os.path.realpath(source)
    absolute_path = os.path.join(root, *segments)
    if not _is_inside(absolute_path, root):
        raise SftpTransferSkip(SKIP_UNSAFE_PATH, rel_path)
    # No symlinks anywhere on the path: a link inside source could point into another tenant's folder.
    if os.path.lexists(absolute_path) and os.path.realpath(absolute_path) != absolute_path:
        raise SftpTransferSkip(SKIP_SYMLINK, rel_path)
    if not os.path.isfile(absolute_path):
        raise SftpTransferSkip(SKIP_NOT_FOUND, rel_path)
    return LegacyFileMatch(
        subdomain=segments[0],
        source_rel_path=rel_path,
        absolute_path=absolute_path,
        filename=sanitize_attachment_filename(File(None, name=unicodedata.normalize("NFC", segments[2]))),
    )


def check_pair(*, request_obj: Request, match: LegacyFileMatch, max_gap_seconds: int) -> int:
    """Raise SftpTransferSkip if the file must not be attached to the request; return the gap in seconds."""
    tenant_subdomain = request_obj.tenant.subdomain if request_obj.tenant_id else ""
    folder = match.subdomain
    if folder != tenant_subdomain and LEGACY_SUBDOMAIN_ALIASES.get(folder) != tenant_subdomain:
        raise SftpTransferSkip(SKIP_FOREIGN_TENANT, f"{folder} ≠ {tenant_subdomain}")
    if request_obj.file_link:
        raise SftpTransferSkip(SKIP_HAS_FILE, "ссылка")
    if RequestAttachment.objects.filter(request=request_obj).exists():
        raise SftpTransferSkip(SKIP_HAS_FILE, "вложение")
    gap = os.path.getmtime(match.absolute_path) - request_obj.created_at.timestamp()
    if not -MIN_GAP_SECONDS <= gap <= max_gap_seconds:
        raise SftpTransferSkip(SKIP_TIME_MISMATCH, f"{gap:+.0f} с")
    return round(gap)
