"""Attachments added to an auto-created card request from the Telegram Mini App.

The portal's own upload refuses files on PAYED requests; auto-requests are always PAYED, so the people
allowed to review one (see card_expense_auto_review.get_reviewable_request) get this narrow path instead.
It reuses the portal's file limits and storage. Each user may delete only the files they added
(tenant admins: any file added here or in the portal).
"""

from __future__ import annotations

import logging

from django.core.files.storage import default_storage
from django.db import transaction
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.modules.corporate_card.auto_request_config import user_display_name
from apps.modules.requests.card_expense_auto_request_notify import refresh_card_auto_request_messages
from apps.modules.requests.models import Request, RequestAttachment, RequestComment
from apps.modules.requests.services import (
    ALLOWED_ATTACHMENT_EXTENSIONS,
    MAX_ATTACHMENT_SIZE_BYTES,
    MAX_ATTACHMENTS_PER_REQUEST,
    store_request_attachment,
    validate_request_attachment_uploads,
)

logger = logging.getLogger(__name__)

CLOSED_MESSAGE = "Заявка закрыта: вложения больше не меняются."


def attachment_limits() -> dict:
    return {
        "max_files": MAX_ATTACHMENTS_PER_REQUEST,
        "max_size_bytes": MAX_ATTACHMENT_SIZE_BYTES,
        "extensions": sorted(ALLOWED_ATTACHMENT_EXTENSIONS),
    }


def attachments_payload(request_obj, *, user, is_admin: bool) -> list[dict]:
    rows = (
        RequestAttachment.objects.filter(request=request_obj)
        .select_related("created_by")
        .order_by("created_at", "id")
    )
    return [
        {
            "id": a.id,
            "file_name": a.file_name,
            "size_bytes": a.size_bytes,
            "file_path": a.file_path,
            "created_at": a.created_at,
            "created_by_full_name": user_display_name(a.created_by),
            "can_delete": is_admin or a.created_by_id == user.pk,
        }
        for a in rows
    ]


def _ensure_open(locked: Request) -> None:
    if locked.status != Request.STATUS_PAYED:
        raise ValidationError({"detail": CLOSED_MESSAGE})


def _refresh_messages(request_obj) -> None:
    try:
        refresh_card_auto_request_messages(request_obj)
    except Exception:
        logger.exception("card_auto_review: cannot refresh Telegram messages request_id=%s", request_obj.pk)


def add_attachment(*, request_obj: Request, user, upload) -> RequestAttachment:
    if upload is None:
        raise ValidationError({"file": "Выберите файл."})
    with transaction.atomic():
        # Row lock keeps two parallel uploads from passing the per-request file limit together.
        locked = Request.objects.select_for_update(of=("self",)).select_related("tenant").get(pk=request_obj.pk)
        _ensure_open(locked)
        validate_request_attachment_uploads(
            [upload],
            existing_count=RequestAttachment.objects.filter(request=locked).count(),
        )
        attachment = store_request_attachment(request_obj=locked, upload=upload, user=user)
        RequestComment.objects.create(
            request=locked, created_by=user, body=f"Добавлено вложение: {attachment.file_name}"
        )
    _refresh_messages(locked)
    return attachment


def _delete_stored_file(file_path: str, *, attachment_id: int, request_id: int) -> None:
    if not file_path or not default_storage.exists(file_path):
        return
    try:
        default_storage.delete(file_path)
    except Exception:
        logger.exception(
            "card_auto_review: cannot delete file_path=%s attachment_id=%s request_id=%s",
            file_path,
            attachment_id,
            request_id,
        )


def delete_attachment(*, request_obj: Request, user, attachment_id: int, is_admin: bool) -> None:
    with transaction.atomic():
        locked = Request.objects.select_for_update(of=("self",)).get(pk=request_obj.pk)
        _ensure_open(locked)
        attachment = RequestAttachment.objects.filter(pk=attachment_id, request=locked).first()
        if attachment is None:
            raise NotFound("Вложение не найдено.")
        if not is_admin and attachment.created_by_id != user.pk:
            raise PermissionDenied("Удалить можно только свой файл.")
        file_path, file_name = attachment.file_path, attachment.file_name
        attachment.delete()
        if locked.file_link and locked.file_link == file_path:
            locked.file_link = (
                RequestAttachment.objects.filter(request=locked)
                .order_by("created_at", "id")
                .values_list("file_path", flat=True)
                .first()
            )
            locked.save(update_fields=["file_link"])
        RequestComment.objects.create(request=locked, created_by=user, body=f"Удалено вложение: {file_name}")
        transaction.on_commit(
            lambda: _delete_stored_file(file_path, attachment_id=attachment_id, request_id=locked.pk)
        )
    _refresh_messages(locked)
