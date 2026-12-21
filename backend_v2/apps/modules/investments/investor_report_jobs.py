"""Weekly investor report: scheduled (hourly backend_cron), manual and test sends.

Each tenant's report goes to its own Telegram group via the tenant's bot (TelegramDispatcher),
so the message lands in TelegramMessage/TelegramMessageHistory; InvestReportDispatch is the
journal and the dedup key for scheduled sends.

A report the gateway accepted but has not sent yet is SENT too, with DELIVERY_QUEUED_NOTE in
``error``: ``_already_sent`` must see it, or the next run sends a second report. The binder adds
the Telegram message and clears the note.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.modules.investments.investor_report import build_investor_report
from apps.modules.investments.investor_report_formatter import format_investor_report
from apps.modules.investments.models import InvestReportConfig, InvestReportDispatch
from apps.modules.requests.integration_settings import get_requests_messaging_gateway_settings
from apps.modules.telegram_approvals.binders import BIND_ALREADY, BIND_BOUND
from apps.modules.telegram_approvals.delivery_keys import make_delivery_key, new_event_nonce
from apps.modules.telegram_approvals.services import DELIVERY_QUEUED_NOTE, TelegramDispatcher
from apps.tenants.models import Tenant

logger = logging.getLogger(__name__)

MODULE_KEY = "investments"
NOT_DELIVERED_ERROR = "Сообщение не доставлено: gateway не принял отправку (бот не в группе или gateway недоступен)."
NO_CHAT_ERROR = "Telegram-группа не выбрана или отключена."
INTERRUPTED_ERROR = "Отправка прервана."
DELIVERY_KIND = "invest-report"
BINDER = "apps.modules.investments.investor_report_jobs.bind_report_dispatch"


def render_report(*, tenant, config, today: dt.date) -> str:
    report = build_investor_report(tenant=tenant, today=today, config=config)
    return format_investor_report(report, tenant_name=tenant.name)


def group_recipient_id(config) -> str | None:
    chat = getattr(config, "telegram_chat", None) if config is not None else None
    if chat is None or not chat.is_active:
        return None
    return str(chat.chat_id)


def bind_report_dispatch(dispatch: InvestReportDispatch, telegram_message) -> str:
    """Link a report the gateway delivered later and clear the note (``TelegramDelivery.binder``)."""
    bound = InvestReportDispatch.objects.filter(pk=dispatch.pk, telegram_message__isnull=True).update(
        status=InvestReportDispatch.Status.SENT, telegram_message=telegram_message, error=""
    )
    return BIND_BOUND if bound else BIND_ALREADY


def report_delivery_key(*, tenant, today: dt.date, kind: str) -> str:
    """Scheduled: ``invest-report:{tenant}:{date}``, one per day; ``:g{n}`` after n failures of the day,
    because the gateway never repeats a failed key. Manual and test sends: a nonce.

    The scheduled key is deterministic on purpose: the send runs inside the transaction that locks
    the config, so a rollback loses the journal rows, but the next run repeats the same key and the
    gateway answers with the first message.
    """
    if kind != InvestReportDispatch.Kind.SCHEDULED:
        return make_delivery_key(tenant.pk, DELIVERY_KIND, tenant.pk, kind, new_event_nonce())
    failures = InvestReportDispatch.objects.filter(
        tenant=tenant, report_date=today, kind=kind, status=InvestReportDispatch.Status.FAILED
    ).count()
    generation = (f"g{failures}",) if failures else ()
    return make_delivery_key(tenant.pk, DELIVERY_KIND, tenant.pk, today.isoformat(), *generation)


def _deliver_report(dispatch: InvestReportDispatch, *, key: str) -> None:
    """Send the text of ``dispatch`` and set its status (not saved)."""
    tenant = dispatch.tenant
    outcome = TelegramDispatcher(tenant).deliver(
        action=get_requests_messaging_gateway_settings(tenant=tenant).send_action,
        recipient_id=dispatch.chat_id,
        text=dispatch.text,
        idempotency_key=key,
        kind=DELIVERY_KIND,
        link=dispatch,
        binder=BINDER,
    )
    if not outcome.accepted:
        dispatch.error = NOT_DELIVERED_ERROR
        logger.error(
            "investor_report: not delivered tenant_id=%s recipient=%s kind=%s",
            tenant.pk,
            dispatch.chat_id,
            dispatch.kind,
        )
        return
    dispatch.status = InvestReportDispatch.Status.SENT
    dispatch.telegram_message = outcome.telegram_message
    dispatch.error = "" if outcome.delivered or outcome.sent_unbound else DELIVERY_QUEUED_NOTE


def send_report(
    *, tenant, config, today: dt.date, kind: str, recipient_id: str | None, user=None
) -> InvestReportDispatch:
    """Build, send and journal one report. Never raises on build/send errors: they become ``failed``."""
    dispatch = InvestReportDispatch(
        tenant=tenant,
        report_date=today,
        kind=kind,
        status=InvestReportDispatch.Status.FAILED,
        chat_id=recipient_id or "",
        created_by=user,
    )
    if not recipient_id:
        dispatch.error = NO_CHAT_ERROR
        logger.error("investor_report: no recipient tenant_id=%s kind=%s", tenant.pk, kind)
    else:
        try:
            dispatch.text = render_report(tenant=tenant, config=config, today=today)
            key = report_delivery_key(tenant=tenant, today=today, kind=kind)
            # Saved before the send: the delivery journal links to this row.
            dispatch.error = INTERRUPTED_ERROR
            dispatch.save()
            _deliver_report(dispatch, key=key)
        except Exception as exc:
            logger.exception("investor_report: send failed tenant_id=%s recipient=%s kind=%s", tenant.pk, recipient_id, kind)
            dispatch.error = f"{type(exc).__name__}: {exc}"
    dispatch.save()
    return dispatch


def _enabled_tenant_ids() -> set[int]:
    from apps.tenants.models import TenantModuleConfig

    return set(
        TenantModuleConfig.objects.filter(module_key=MODULE_KEY, is_enabled=True).values_list("tenant_id", flat=True)
    )


def due_report_configs(*, local_now: dt.datetime, tenant_subdomain: str | None = None) -> list[InvestReportConfig]:
    configs = InvestReportConfig.objects.filter(
        is_active=True,
        tenant__is_active=True,
        tenant_id__in=_enabled_tenant_ids(),
        weekday=local_now.weekday(),
        send_hour=local_now.hour,
    ).select_related("tenant", "telegram_chat")
    if tenant_subdomain:
        configs = configs.filter(tenant__subdomain=tenant_subdomain)
    return list(configs.order_by("tenant_id"))


def _already_sent(*, tenant_id: int, today: dt.date) -> bool:
    return InvestReportDispatch.objects.filter(
        tenant_id=tenant_id,
        report_date=today,
        kind=InvestReportDispatch.Kind.SCHEDULED,
        status=InvestReportDispatch.Status.SENT,
    ).exists()


def _send_scheduled(*, config_id: int, today: dt.date) -> InvestReportDispatch | None:
    # Row lock serialises overlapping cron runs: the second one sees the «sent» row and skips.
    with transaction.atomic():
        config = (
            InvestReportConfig.objects.select_for_update(of=("self",))
            .select_related("tenant", "telegram_chat")
            .get(pk=config_id)
        )
        if _already_sent(tenant_id=config.tenant_id, today=today):
            return None
        return send_report(
            tenant=config.tenant,
            config=config,
            today=today,
            kind=InvestReportDispatch.Kind.SCHEDULED,
            recipient_id=group_recipient_id(config),
        )


def process_due_reports(*, now_dt: dt.datetime | None = None, tenant_subdomain: str | None = None) -> int:
    """Send scheduled reports due this hour (Asia/Tashkent). Returns the number sent."""
    local_now = timezone.localtime(now_dt or timezone.now())
    today = local_now.date()
    sent = 0
    for config in due_report_configs(local_now=local_now, tenant_subdomain=tenant_subdomain):
        try:
            dispatch = _send_scheduled(config_id=config.pk, today=today)
        except IntegrityError:
            logger.warning("investor_report: duplicate scheduled send skipped tenant_id=%s date=%s", config.tenant_id, today)
            continue
        except Exception:
            logger.exception("investor_report: tenant crashed tenant_id=%s", config.tenant_id)
            continue
        if dispatch is not None and dispatch.status == InvestReportDispatch.Status.SENT:
            sent += 1
    return sent


@dataclass(frozen=True)
class DryRunReport:
    tenant: Tenant
    chat_id: str | None
    is_due: bool
    text: str
    error: str = ""


def dry_run_reports(*, now_dt: dt.datetime | None = None, tenant_subdomain: str | None = None) -> list[DryRunReport]:
    """
    Texts for every active tenant with the module on (saved config or defaults), regardless of
    is_active/weekday/hour — to compare with n8n before switching. Sends and writes nothing.
    """
    local_now = timezone.localtime(now_dt or timezone.now())
    today = local_now.date()
    tenants = Tenant.objects.filter(is_active=True, pk__in=_enabled_tenant_ids()).order_by("id")
    if tenant_subdomain:
        tenants = tenants.filter(subdomain=tenant_subdomain)
    configs = {
        c.tenant_id: c
        for c in InvestReportConfig.objects.filter(tenant__in=tenants).select_related("telegram_chat")
    }
    due_ids = {c.tenant_id for c in due_report_configs(local_now=local_now, tenant_subdomain=tenant_subdomain)}
    out = []
    for tenant in tenants:
        config = configs.get(tenant.pk)
        try:
            text, error = render_report(tenant=tenant, config=config, today=today), ""
        except Exception as exc:
            logger.exception("investor_report: dry-run failed tenant_id=%s", tenant.pk)
            text, error = "", f"{type(exc).__name__}: {exc}"
        out.append(
            DryRunReport(
                tenant=tenant,
                chat_id=group_recipient_id(config),
                is_due=tenant.pk in due_ids and not _already_sent(tenant_id=tenant.pk, today=today),
                text=text,
                error=error,
            )
        )
    return out
