from __future__ import annotations
import logging
import threading

from django.db import transaction

from apps.modules.requests.models import Request

logger = logging.getLogger(__name__)


def _start_sender(target) -> None:
    """Send in a thread, so a web request does not wait for n8n.

    Not a daemon: a cron command (delivery reconcile, card re-send) may be what closed the last
    step, and its process must not exit before the event is sent (10 s to connect and 10 s to read at most).
    """
    threading.Thread(target=target, daemon=False).start()


def notify_request_payed(*, request_obj: Request) -> None:
    from django.conf import settings
    from apps.modules.n8n_integration.views import _build_n8n_url, _n8n_session
    from apps.tenants.integration_settings import get_n8n_integration_settings

    tenant = request_obj.tenant
    if not getattr(settings, "BASE_DOMAIN", ""):
        logger.warning("notify_request_payed: BASE_DOMAIN not configured, skipping")
        return

    token = get_n8n_integration_settings(tenant=tenant).integration_token
    if not token:
        logger.warning(
            "notify_request_payed: no integration token for tenant=%s, skipping",
            tenant.subdomain,
        )
        return

    url, host_override, transport = _build_n8n_url(tenant, "/n8n/events/new-payed-request")
    headers = {
        "Content-Type": "application/json",
        "X-N8N-Integration-Token": token,
        "X-Tenant": tenant.subdomain,
    }
    if host_override:
        headers["Host"] = host_override

    payload = {
        "id": request_obj.id,
        "title": request_obj.title,
        "amount": str(request_obj.amount),
        "currency": request_obj.currency,
        "payment_type": request_obj.payment_type,
        "payment_purpose": request_obj.payment_purpose,
        "description": request_obj.description,
        "category": request_obj.category,
        "company_payer": request_obj.company_payer,
        "vendor": request_obj.vendor,
        "vendor_ref_id": request_obj.vendor_ref_id,
        "billing_date": request_obj.billing_date.isoformat() if request_obj.billing_date else None,
        "payed_at": request_obj.payed_at,
        "status": request_obj.status,
        "tenant": tenant.subdomain,
    }

    subdomain = tenant.subdomain
    request_id = request_obj.id

    def _send():
        try:
            resp = _n8n_session.post(url, json=payload, headers=headers, timeout=10)
            if resp.status_code >= 400:
                logger.warning(
                    "notify_request_payed: tenant=%s request_id=%s transport=%s status=%s body=%s",
                    subdomain, request_id, transport, resp.status_code, resp.text[:200],
                )
            else:
                logger.info(
                    "notify_request_payed: tenant=%s request_id=%s transport=%s status=%s",
                    subdomain, request_id, transport, resp.status_code,
                )
        except Exception as exc:
            logger.warning(
                "notify_request_payed failed: tenant=%s request_id=%s error=%s",
                subdomain, request_id, exc,
            )

    # The PAYED status is saved inside the approval transaction; n8n may call
    # back right away (e.g. intercompany cash receipt), so send only after commit.
    transaction.on_commit(lambda: _start_sender(_send))


def notify_cash_withdrawal_received(*, receipt) -> None:
    """Tell n8n a cash withdrawal was received into a register, so it posts the cash-movement message."""
    from django.conf import settings
    from django.utils import timezone
    from apps.modules.n8n_integration.views import _build_n8n_url, _n8n_session
    from apps.modules.wallets.services import wallet_balance_payload
    from apps.tenants.integration_settings import get_n8n_integration_settings

    tenant = receipt.tenant
    if not getattr(settings, "BASE_DOMAIN", ""):
        logger.warning("notify_cash_withdrawal_received: BASE_DOMAIN not configured, skipping")
        return
    token = get_n8n_integration_settings(tenant=tenant).integration_token
    if not token:
        logger.warning(
            "notify_cash_withdrawal_received: no integration token for tenant=%s, skipping", tenant.subdomain
        )
        return

    url, host_override, transport = _build_n8n_url(tenant, "/n8n/events/new-cash-revenue")
    headers = {
        "Content-Type": "application/json",
        "X-N8N-Integration-Token": token,
        "X-Tenant": tenant.subdomain,
    }
    if host_override:
        headers["Host"] = host_override

    revenue = receipt.cash_revenue
    wallet = receipt.wallet
    request_obj = receipt.request
    try:
        balance = wallet_balance_payload(wallet=wallet).get("current_balance")
    except Exception:
        logger.exception("notify_cash_withdrawal_received: balance failed wallet_id=%s", wallet.pk)
        balance = None
    confirmed_by = receipt.confirmed_by
    payload = {
        "event": "cash_withdrawal_received",
        "cash_revenue_id": revenue.pk if revenue else None,
        "external_id": revenue.external_id if revenue else "",
        "amount": str(receipt.amount),
        "currency": receipt.currency,
        "revenue_at": timezone.localtime(revenue.revenue_at).isoformat() if revenue and revenue.revenue_at else None,
        "wallet_id": wallet.pk,
        "wallet_name": (wallet.cash_register.name if wallet.cash_register_id else "") or wallet.currency,
        "wallet_balance": balance,
        "confirmed_by": ((confirmed_by.full_name or confirmed_by.username) if confirmed_by else ""),
        "request": {
            "id": request_obj.id,
            "title": request_obj.title,
            "payment_type": request_obj.payment_type,
            "payment_purpose": request_obj.payment_purpose,
            "category": request_obj.category,
            "description": request_obj.description,
            "vendor": request_obj.vendor,
            "company_payer": request_obj.company_payer,
            "payed_at": request_obj.payed_at,
            "billing_date": request_obj.billing_date.isoformat() if request_obj.billing_date else None,
        },
        "tenant": tenant.subdomain,
    }
    subdomain = tenant.subdomain
    receipt_id = receipt.pk

    def _send():
        try:
            resp = _n8n_session.post(url, json=payload, headers=headers, timeout=10)
            if resp.status_code >= 400:
                logger.warning(
                    "notify_cash_withdrawal_received: tenant=%s receipt_id=%s transport=%s status=%s body=%s",
                    subdomain, receipt_id, transport, resp.status_code, resp.text[:200],
                )
            else:
                logger.info(
                    "notify_cash_withdrawal_received: tenant=%s receipt_id=%s transport=%s status=%s",
                    subdomain, receipt_id, transport, resp.status_code,
                )
        except Exception as exc:
            logger.warning(
                "notify_cash_withdrawal_received failed: tenant=%s receipt_id=%s error=%s",
                subdomain, receipt_id, exc,
            )

    _start_sender(_send)


def notify_invest_return_confirmed(*, invest_return) -> None:
    """Tell n8n an investor payout was confirmed, so a tenant's workflow can post an informational message.

    A tenant without this webhook in n8n is the normal case (404): logged at INFO, not treated as an error.
    """
    from django.conf import settings
    from apps.modules.n8n_integration.views import _build_n8n_url, _n8n_session
    from apps.tenants.integration_settings import get_n8n_integration_settings

    tenant = invest_return.tenant
    if not getattr(settings, "BASE_DOMAIN", ""):
        logger.warning("notify_invest_return_confirmed: BASE_DOMAIN not configured, skipping")
        return
    token = get_n8n_integration_settings(tenant=tenant).integration_token
    if not token:
        logger.warning(
            "notify_invest_return_confirmed: no integration token for tenant=%s, skipping", tenant.subdomain
        )
        return

    url, host_override, transport = _build_n8n_url(tenant, "/n8n/events/new-invest-return-confirmed")
    headers = {
        "Content-Type": "application/json",
        "X-N8N-Integration-Token": token,
        "X-Tenant": tenant.subdomain,
    }
    if host_override:
        headers["Host"] = host_override

    payload = {
        "event": "invest_return_confirmed",
        "id": invest_return.pk,
        "sum": str(invest_return.sum),
        "currency": invest_return.currency,
        "type": invest_return.type,
        "type_label": invest_return.get_type_display(),
        "recipient": invest_return.recipient,
        "recipient_label": invest_return.get_recipient_display(),
        # DEPRECATED: invest companies removed; keys kept (null/"") until n8n workflow
        # guYSA1o3WlGT4tMB stops reading them.
        "company_id": None,
        "company": "",
        "date": invest_return.date.isoformat() if invest_return.date else None,
        "billing_date": invest_return.billing_date.isoformat() if invest_return.billing_date else None,
        "comment": invest_return.comment,
        "payout_schedule_id": invest_return.payout_schedule_id,
        "tenant": tenant.subdomain,
    }
    subdomain = tenant.subdomain
    invest_return_id = invest_return.pk

    def _send():
        try:
            resp = _n8n_session.post(url, json=payload, headers=headers, timeout=10)
            if resp.status_code == 404:
                logger.info(
                    "notify_invest_return_confirmed: no n8n webhook for tenant=%s invest_return_id=%s transport=%s",
                    subdomain, invest_return_id, transport,
                )
            elif resp.status_code >= 400:
                logger.warning(
                    "notify_invest_return_confirmed: tenant=%s invest_return_id=%s transport=%s status=%s body=%s",
                    subdomain, invest_return_id, transport, resp.status_code, resp.text[:200],
                )
            else:
                logger.info(
                    "notify_invest_return_confirmed: tenant=%s invest_return_id=%s transport=%s status=%s",
                    subdomain, invest_return_id, transport, resp.status_code,
                )
        except Exception as exc:
            logger.warning(
                "notify_invest_return_confirmed failed: tenant=%s invest_return_id=%s error=%s",
                subdomain, invest_return_id, exc,
            )

    _start_sender(_send)
