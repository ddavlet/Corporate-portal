"""
Owner alerts about Telegram messages that were not delivered (cron ``alert_undelivered_telegram``).

What is reported, once per journal row (``TelegramDelivery.alerted_at``, no time window;
``retry_failed_invest_cards`` clears it on a row it reopens):

- ``failed_permanent``: at the next run, nobody re-sends such a message any more;
- ``queued`` / ``failed_temporary`` older than ``STUCK_AFTER``: the gateway gives up after 7 days,
  so a row that is still open a day later is stuck;
- an approval card without a trace: pending on the current step for ``TRACELESS_AFTER``, no
  Telegram message and no journal row of its key (the gateway is not configured, the approver is
  switched off). It gets a marker row, kind ``undelivered-card``, only to carry ``alerted_at``. The
  marker has its own key: under the card key it would block the automatic re-send forever.

A card whose approval is decided, or got a newer card, is marked without a message. Each tenant gets
one message per run through its own bot; cards are listed, other messages are counted by kind.
``alerted_at`` is set when a recipient's message was accepted, or when there are no recipients (log
only). When everybody refused, the rows stay unmarked and the alert is repeated, but a recipient whose
alert was refused is left alone for ``REFUSED_PAUSE``. A company whose bot token is missing or malformed
cannot be alerted through its own bot: its failures stay unmarked and are written to the log.

HTTP runs outside any transaction: do not call it inside transaction.atomic().
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html import escape
from importlib import import_module

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.utils import timezone

from apps.modules.requests.approval_redispatch import iter_requests_with_unsent_approvals
from apps.modules.requests.integration_settings import get_requests_messaging_gateway_settings
from apps.modules.requests.models import Approval
from apps.modules.telegram_approvals.binders import _is_stale
from apps.modules.telegram_approvals.delivery_keys import (
    INVEST_RETURN_APPROVAL_KIND,
    PROJECT_INVESTMENT_APPROVAL_KIND,
    REQ_APPROVAL_KIND,
    key_base,
    make_delivery_key,
)
from apps.modules.telegram_approvals.delivery_reconcile import BINDER_ERROR_PREFIX
from apps.modules.telegram_approvals.models import TelegramDelivery
from apps.modules.telegram_approvals.services import (
    TelegramDispatcher,
    _resolve_gateway_url_for_tenant,
    approval_card_delivery_key,
    get_tenant_bot_token,
)
from apps.tenants.models import Tenant

logger = logging.getLogger(__name__)

INVEST_MODULE = "apps.modules.investments.approval_redispatch"

# The gateway retries for 7 days (TG_GATEWAY_OUTBOX_MAX_AGE_SECONDS); one more day for the last reconcile.
STUCK_AFTER = timedelta(days=8)
TRACELESS_AFTER = timedelta(days=1)
REFUSED_PAUSE = timedelta(hours=24)
MAX_CARD_LINES = 20
# Telegram allows 4096 characters; the reserve covers emoji counted as two.
MAX_TEXT_LENGTH = 4000
MAX_NAME_LENGTH = 60
# The gateway takes other tokens past its outbox and answers with an error that looks temporary.
_BOT_TOKEN_RE = re.compile(r"\d{1,32}:[A-Za-z0-9_-]{1,128}")

ALERT_KIND = "delivery-alert"
UNDELIVERED_CARD_KIND = "undelivered-card"

_CARD_LABELS = {
    REQ_APPROVAL_KIND: "Заявка",
    INVEST_RETURN_APPROVAL_KIND: "Выплата",
    PROJECT_INVESTMENT_APPROVAL_KIND: "Вложение",
}
_CARD_KINDS = {*_CARD_LABELS, UNDELIVERED_CARD_KIND}

_OTHER_LABELS = {
    "ai-answer": "ответы ИИ-помощника",
    "ai-confirm": "ответы ИИ-помощника",
    "card-auto-req": "автозаявки по картам",
    "card-topup": "пополнения карт",
    "cash-wd-alert": "выдача наличных",
    "cash-wd-card": "выдача наличных",
    "cash-wd-reply": "выдача наличных",
    "cashdesk-msg": "касса",
    "cmd-reply": "ответы на команды",
    "draft": "черновики заявок",
    "invest-payout-log": "напоминания о выплатах",
    "invest-report": "отчёты инвесторам",
    "kb-alert": "алерты Капиталбанка",
    "mcp-action": "сообщения помощника",
    "note": "заметки",
    "task": "задачи",
}

# Part of the gateway error (lower case) -> reason for the owner; the first match wins.
_REASONS = (
    ("ambiguous", "ответ Telegram потерян, сообщение могло дойти"),
    ("bot was blocked", "бот заблокирован получателем"),
    ("initiate conversation", "получатель не нажал /start у бота"),
    ("user is deactivated", "аккаунт Telegram удалён"),
    ("chat not found", "чат не найден или получатель не нажал /start"),
    ("kicked", "бот удалён из группы"),
    ("not a member", "бот не состоит в группе"),
)
# Telegram answers these codes to a wrong and to an empty or malformed bot token.
_BAD_TOKEN_CODES = (401, 404)


@dataclass
class AlertStats:
    tenants: int = 0
    cards: int = 0
    other: int = 0
    # Rows marked without a message: the approval does not need the card any more.
    silent: int = 0
    sent: int = 0
    errors: int = 0
    seconds: float = 0.0
    texts: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"alert_undelivered tenants={self.tenants} cards={self.cards} other={self.other} "
            f"silent={self.silent} sent={self.sent} errors={self.errors} seconds={self.seconds:.2f}"
        )


@dataclass(frozen=True)
class _Entry:
    row: TelegramDelivery
    # Line of the card in the message; empty for messages that are only counted.
    line: str = ""


def _load_investments():
    try:
        return import_module(INVEST_MODULE)
    except Exception:
        logger.warning("alert_undelivered: investments module is not available, its cards wait", exc_info=True)
        return None


def _esc(value) -> str:
    return escape(str(value), quote=False)


def _clip(value) -> str:
    # One line: a name with line breaks must not look like another line of the alert.
    text = " ".join(str(value or "").split())
    return text if len(text) <= MAX_NAME_LENGTH else f"{text[:MAX_NAME_LENGTH - 1]}…"


def _failure_reason(row: TelegramDelivery) -> str:
    if row.kind == UNDELIVERED_CARD_KIND:
        return row.last_error
    if row.status != TelegramDelivery.STATUS_FAILED_PERMANENT:
        return f"не доставлено за {STUCK_AFTER.days} дней"
    error = (row.last_error or "").lower()
    for needle, reason in _REASONS:
        if needle in error:
            return reason
    if row.error_code in _BAD_TOKEN_CODES:
        return "токен бота не задан или неверный"
    return f"отказ Telegram, код {row.error_code}" if row.error_code else "отказ Telegram-шлюза"


def _card_line(row: TelegramDelivery, approval, *, label: str, record_id: int) -> str:
    user = approval.approver_user
    approver = _clip(user.full_name) or _clip(user.username)
    return f"• {label} №{record_id} — {_esc(approver)}: {_esc(_failure_reason(row))}"


def _journal_rows(*, tenant, now: datetime):
    waiting = (TelegramDelivery.STATUS_QUEUED, TelegramDelivery.STATUS_FAILED_TEMPORARY)
    return (
        TelegramDelivery.objects.filter(tenant=tenant, alerted_at__isnull=True)
        .filter(
            Q(status=TelegramDelivery.STATUS_FAILED_PERMANENT)
            | Q(status__in=waiting, created_at__lt=now - STUCK_AFTER)
        )
        # Reopened by retry_failed_invest_cards: the reconcile job binds the card or gives up within hours.
        .exclude(status__in=waiting, last_error__startswith=BINDER_ERROR_PREFIX)
        # An alert about an undelivered alert would never end.
        .exclude(kind=ALERT_KIND)
        # The newest first: a long list is cut at the end.
        .order_by("-pk")
    )


def _journal_entry(row: TelegramDelivery, *, invest) -> _Entry | None:
    """The entry of a journal row; None when its approval does not need the card any more."""
    if row.kind not in _CARD_KINDS:
        return _Entry(row)
    approval = row.link
    if approval is None:
        return None
    if isinstance(approval, Approval):
        label, record_id = _CARD_LABELS[REQ_APPROVAL_KIND], approval.request_id
        stale = _is_stale(request_obj=approval.request, approval=approval)
    elif invest is None:
        raise LookupError("investments module is not available")
    else:
        flow = invest.flow_of(approval)
        label, record_id = _CARD_LABELS[flow.kind], flow.parent_id(approval)
        stale = invest.card_is_stale(flow=flow, approval=approval)
    # A later card (a resend, another recipient, a restored bot) reached the chat.
    message = approval.telegram_message
    if stale or (message is not None and message.sent_at >= row.created_at):
        return None
    return _Entry(row, _card_line(row, approval, label=label, record_id=record_id))


def _traceless_reason(*, tenant, approver_active: bool) -> str:
    if not approver_active:
        return "согласующий отключён в компании"
    if not _resolve_gateway_url_for_tenant(tenant):
        return "Telegram-шлюз не настроен"
    return "карточка не отправлялась, причина в логе"


def _marker_key(*, tenant, kind: str, approval) -> str:
    return make_delivery_key(tenant.pk, UNDELIVERED_CARD_KIND, kind, approval.pk)


def _marker_row(*, tenant, kind: str, approval, reason: str, dry_run: bool) -> TelegramDelivery:
    key = _marker_key(tenant=tenant, kind=kind, approval=approval)
    fields = {
        "tenant": tenant,
        "key_base": key_base(key),
        "kind": UNDELIVERED_CARD_KIND,
        "status": TelegramDelivery.STATUS_FAILED_PERMANENT,
        "action": UNDELIVERED_CARD_KIND,
        "recipient_id": str(approval.approver_recipient_id or ""),
        "external_user_id": approval.approver_external_user_id,
        "link_content_type": ContentType.objects.get_for_model(approval),
        "link_object_id": str(approval.pk),
        "last_error": reason,
    }
    if dry_run:
        return TelegramDelivery(idempotency_key=key, **fields)
    return TelegramDelivery.objects.get_or_create(idempotency_key=key, defaults=fields)[0]


def _traceless_entries(*, tenant, invest, now: datetime, dry_run: bool, stats: AlertStats) -> list[_Entry]:
    """Cards that wait for a day and left no journal row; creates their marker rows."""
    quiet_since = now - TRACELESS_AFTER
    groups = [
        (
            REQ_APPROVAL_KIND,
            None,
            iter_requests_with_unsent_approvals(tenant_ids=[tenant.pk], quiet_since=quiet_since),
        )
    ]
    if invest is not None:
        groups += [
            (
                flow.kind,
                flow,
                invest.iter_records_with_unsent_cards(flow=flow, tenant_ids=[tenant.pk], quiet_since=quiet_since),
            )
            for flow in invest.FLOW_BY_GROUP.values()
        ]
    marked = set(
        TelegramDelivery.objects.filter(tenant=tenant, kind=UNDELIVERED_CARD_KIND).values_list(
            "idempotency_key", flat=True
        )
    )
    entries: list[_Entry] = []
    for kind, flow, found in groups:
        try:
            for record, approvals in found:
                for approval in approvals:
                    if _marker_key(tenant=tenant, kind=kind, approval=approval) in marked:
                        continue
                    card_key = approval_card_delivery_key(approval, tenant_id=tenant.pk, kind=kind)
                    if TelegramDelivery.objects.filter(idempotency_key=card_key).exists():
                        continue
                    active = flow is None or invest.recipient_may_get_card(flow=flow, approval=approval)
                    reason = _traceless_reason(tenant=tenant, approver_active=active)
                    row = _marker_row(tenant=tenant, kind=kind, approval=approval, reason=reason, dry_run=dry_run)
                    line = _card_line(row, approval, label=_CARD_LABELS[kind], record_id=record.pk)
                    entries.append(_Entry(row, line))
        except Exception:
            stats.errors += 1
            logger.exception("alert_undelivered: card search failed tenant_id=%s kind=%s", tenant.pk, kind)
    # The newest first, as in the journal.
    return entries[::-1]


def _build_text(*, tenant, entries: list[_Entry]) -> str:
    # Several failed sends of one card (resends) make one line.
    cards = list(dict.fromkeys(entry.line for entry in entries if entry.line))
    other = Counter(
        _OTHER_LABELS.get(entry.row.kind, entry.row.kind or "прочее") for entry in entries if not entry.line
    )

    def render(shown: int) -> str:
        lines = ["🔴 <b>Не доставлено в Telegram</b>", f"Компания: {_esc(_clip(tenant.name))}"]
        if cards:
            lines += ["", f"<b>Карточки согласования: {len(cards)}</b>", *cards[:shown]]
            if len(cards) > shown:
                lines.append(f"и ещё {len(cards) - shown}")
        if other:
            lines += ["", f"<b>Другие сообщения: {sum(other.values())}</b>"]
            lines += [f"• {_esc(label)}: {count}" for label, count in sorted(other.items())]
        return "\n".join(lines)

    shown = min(len(cards), MAX_CARD_LINES)
    text = render(shown)
    while len(text) > MAX_TEXT_LENGTH and shown > 0:
        shown -= 1
        text = render(shown)
    return text


def _refused_recently(*, tenant, recipient_id: str, now: datetime) -> bool:
    return TelegramDelivery.objects.filter(
        tenant=tenant,
        kind=ALERT_KIND,
        recipient_id=recipient_id,
        status=TelegramDelivery.STATUS_FAILED_PERMANENT,
        created_at__gt=now - REFUSED_PAUSE,
    ).exists()


def _send_alert(*, tenant, text: str, rows: list[TelegramDelivery], now: datetime) -> bool:
    """True when a recipient's message was accepted, or when there is nobody to write to."""
    recipients = settings.TELEGRAM_DELIVERY_ALERT_CHAT_IDS
    if not recipients:
        logger.warning("alert_undelivered: no alert recipients, log only tenant_id=%s", tenant.pk)
        return True
    if not _BOT_TOKEN_RE.fullmatch(get_tenant_bot_token(tenant)):
        logger.error("alert_undelivered: bot token is missing or malformed, alert not sent tenant_id=%s", tenant.pk)
        return False
    hour = timezone.localtime(now).strftime("%Y%m%d%H")
    # The gateway answers a known key with its first message whatever the text is. The digest keeps
    # a second run of the same hour with other rows from being taken for that message.
    digest = hashlib.sha256(",".join(str(row.pk) for row in rows).encode()).hexdigest()[:12]
    accepted = False
    for recipient_id in recipients:
        if _refused_recently(tenant=tenant, recipient_id=recipient_id, now=now):
            logger.warning("alert_undelivered: recipient refused within a day, skipped tenant_id=%s", tenant.pk)
            continue
        try:
            outcome = TelegramDispatcher(tenant).deliver(
                action=get_requests_messaging_gateway_settings(tenant=tenant).send_action,
                recipient_id=recipient_id,
                text=text,
                idempotency_key=make_delivery_key(tenant.pk, ALERT_KIND, hour, digest, "to", recipient_id),
                kind=ALERT_KIND,
            )
        except Exception:
            logger.exception("alert_undelivered: send failed tenant_id=%s", tenant.pk)
            continue
        if outcome.accepted:
            accepted = True
        else:
            logger.error("alert_undelivered: alert refused tenant_id=%s outcome=%s", tenant.pk, outcome.outcome)
    return accepted


def _mark_alerted(rows: list[TelegramDelivery], *, now: datetime) -> None:
    TelegramDelivery.objects.filter(pk__in=[row.pk for row in rows], alerted_at__isnull=True).update(alerted_at=now)


def _alert_tenant(*, tenant, invest, now: datetime, dry_run: bool, stats: AlertStats) -> None:
    entries: list[_Entry] = []
    silent: list[TelegramDelivery] = []
    for row in _journal_rows(tenant=tenant, now=now):
        try:
            entry = _journal_entry(row, invest=invest)
        except Exception:
            stats.errors += 1
            logger.exception("alert_undelivered: row failed id=%s tenant_id=%s", row.pk, tenant.pk)
            continue
        if entry is None:
            silent.append(row)
        else:
            entries.append(entry)
    entries += _traceless_entries(tenant=tenant, invest=invest, now=now, dry_run=dry_run, stats=stats)

    stats.silent += len(silent)
    if silent and not dry_run:
        _mark_alerted(silent, now=now)
    if not entries:
        return
    stats.tenants += 1
    cards = sum(1 for entry in entries if entry.line)
    stats.cards += cards
    stats.other += len(entries) - cards
    text = _build_text(tenant=tenant, entries=entries)
    if dry_run:
        stats.texts.append(text)
        return
    rows = [entry.row for entry in entries]
    for row in rows:
        logger.error(
            "undelivered telegram message id=%s tenant_id=%s kind=%s status=%s error_code=%s link_id=%s",
            row.pk,
            tenant.pk,
            row.kind,
            row.status,
            row.error_code,
            row.link_object_id,
        )
    if _send_alert(tenant=tenant, text=text, rows=rows, now=now):
        stats.sent += bool(settings.TELEGRAM_DELIVERY_ALERT_CHAT_IDS)
        _mark_alerted(rows, now=now)
    else:
        stats.errors += 1


def alert_undelivered(*, dry_run: bool = False) -> AlertStats:
    """Report undelivered messages of every active tenant. ``dry_run`` writes and sends nothing."""
    now = timezone.now()
    stats = AlertStats()
    invest = _load_investments()
    for tenant in Tenant.objects.filter(is_active=True).order_by("pk"):
        try:
            _alert_tenant(tenant=tenant, invest=invest, now=now, dry_run=dry_run, stats=stats)
        except Exception:
            stats.errors += 1
            logger.exception("alert_undelivered: tenant failed tenant_id=%s", tenant.pk)
    stats.seconds = (timezone.now() - now).total_seconds()
    return stats
