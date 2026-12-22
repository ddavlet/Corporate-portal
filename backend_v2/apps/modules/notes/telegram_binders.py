"""Binder of delivered notes (``TelegramDelivery.binder``), see telegram_approvals.binders."""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from apps.modules.notes.models import Note
from apps.modules.telegram_approvals.binders import bind_notification
from apps.modules.telegram_approvals.models import Notification


def bind_note(note: Note, telegram_message) -> str:
    """Record the Notification and mark the note sent."""
    with transaction.atomic():
        result = bind_notification(note, telegram_message, tenant=note.tenant, kind=Notification.KIND_NOTE)
        Note.objects.filter(pk=note.pk).exclude(delivery_status=Note.DELIVERY_SENT).update(
            delivery_status=Note.DELIVERY_SENT, sent_at=timezone.now(), delivery_error=""
        )
    return result
