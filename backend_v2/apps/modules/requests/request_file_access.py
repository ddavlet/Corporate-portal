"""
Access rules for request files served by the portal (`/api/files/download/`, `/api/files/gateway/`).

A file is served only if it belongs to a request of the current tenant that the user may see.
"""

from __future__ import annotations

from urllib.parse import parse_qs, quote, urlsplit

from apps.modules.requests.models import Request, RequestAttachment
from apps.modules.requests.request_visibility import filter_requests_visible_to_user
from apps.modules.requests.sftp_request_files import SftpTransferSkip, parse_legacy_link

# The only host legacy n8n file links still point to (checked in production data on 2026-12-22).
# The tenant's gateway token is sent there, so never widen this to a pattern or to a client value.
LEGACY_FILE_HOSTS = frozenset({"lemonfit2.kolberg.uz"})
LEGACY_FILE_PATH = "/getfile"


def _visible_requests(*, tenant, user):
    return filter_requests_visible_to_user(Request.objects.filter(tenant=tenant), tenant=tenant, user=user)


def visible_attachment_exists(*, tenant, user, file_path: str) -> bool:
    """
    The stored file is an attachment of a request the user may see.

    Only RequestAttachment rows count (they are written by the server); `Request.file_link` does not:
    it is plain text that has been writable through the API.
    """
    return RequestAttachment.objects.filter(
        tenant=tenant, file_path=file_path, request__in=_visible_requests(tenant=tenant, user=user)
    ).exists()


def visible_file_link_exists(*, tenant, user, file_link: str) -> bool:
    return _visible_requests(tenant=tenant, user=user).filter(file_link=file_link).exists()


def legacy_file_url(raw_url: str) -> str | None:
    """
    Upstream URL for a legacy n8n file link, or None if the link is not one of ours.

    The URL is rebuilt from checked parts instead of passing the client string on, so a URL that
    parsers read differently (userinfo, port, backslash) cannot reach another host.
    """
    if "\x00" in raw_url:  # PostgreSQL rejects NUL in the later file_link lookup
        return None
    try:
        parts = urlsplit(raw_url)
        if parts.scheme != "https" or parts.netloc not in LEGACY_FILE_HOSTS or parts.path != LEGACY_FILE_PATH:
            return None
        parse_legacy_link(raw_url)  # `filename` must be a safe path under requests/
    except (SftpTransferSkip, ValueError):
        return None
    filename = parse_qs(parts.query)["filename"][0].strip()
    return f"https://{parts.netloc}{LEGACY_FILE_PATH}?filename={quote(filename, safe='/')}"
