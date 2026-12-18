"""
Portal form rules for an admin edit of a request (admin_request_edit.plan_request_update).

The admin edit writes with update() and never goes through PortalRequestSerializer.validate;
this module repeats the serializer's checks of the values it would refuse, on the FINAL values
of the request (the edited ones over the stored ones). The serializer itself is not changed.

A rule runs only when one of its inputs is part of the edit, so an unrelated edit (a
description, a date) is not blocked by older data the portal accepted at the time.

- payment_type: available for the tenant (investment mode) and enabled by the request form config;
- vendor_ref: its kind matches the payment type (cash vendor for cash, transfer vendor otherwise);
- contract_ref: the contracts module is on, the contract is accepted and belongs to vendor_ref;
  a payment type with contracts_required needs both a vendor and a contract;
- wallet_ref: a bank wallet for invest_transfer, otherwise a cash register in the request currency;
- amortization_months: from 1 to 6.

portal_rule_error returns "<field>: <reason>" for the first broken rule, or None.
This module does not import apps.mcp_server.
"""

from __future__ import annotations

from typing import Any

from apps.modules.requests.models import Request
from apps.modules.requests.payment_type_families import canonical_payment_type

AMORTIZATION_MONTHS_MAX = 6


def _final(request_obj: Request, attrs: dict, name: str) -> Any:
    return attrs[name] if name in attrs else getattr(request_obj, name)


def _vendor_kind(payment_type: str) -> str:
    from apps.modules.vendors.models import Vendor

    if canonical_payment_type(payment_type) == Request.PAYMENT_TYPE_CASH:
        return Vendor.KIND_CASH
    return Vendor.KIND_TRANSFER


def _payment_type_config(tenant, payment_type: str):
    """(form config exists, config row of the payment type or None)."""
    from apps.modules.requests.models import RequestFormConfig, RequestFormPaymentTypeConfig

    cfg = RequestFormConfig.objects.filter(tenant=tenant).first()
    if cfg is None or not payment_type:
        return False, None
    return True, RequestFormPaymentTypeConfig.objects.filter(config=cfg, payment_type=payment_type).first()


def _payment_type_error(tenant, payment_type: str) -> str | None:
    from apps.modules.requests.payment_type_policies import is_payment_type_available

    if not is_payment_type_available(tenant=tenant, payment_type=payment_type):
        return "payment_type: not available for this company (investment mode is off)"
    has_cfg, pt_cfg = _payment_type_config(tenant, payment_type)
    if has_cfg and (pt_cfg is None or not pt_cfg.is_enabled):
        return "payment_type: disabled by the request form configuration"
    return None


def _vendor_error(payment_type: str, vendor) -> str | None:
    if vendor is not None and payment_type and vendor.kind != _vendor_kind(payment_type):
        return f"vendor_ref: vendor kind '{vendor.kind}' does not match payment type '{payment_type}'"
    return None


def _contract_error(*, tenant, payment_type: str, vendor, contract, contract_changed: bool) -> str | None:
    from apps.modules.contracts.models import Contract
    from apps.modules.contracts.services import tenant_has_contracts_module

    if not tenant_has_contracts_module(tenant=tenant):
        # The portal drops contract_ref when the module is off; an admin edit must not set it.
        if contract is not None and contract_changed:
            return "contract_ref: the contracts module is off for this company"
        return None
    if contract is not None:
        if vendor is not None and contract.vendor_id != vendor.id:
            return "contract_ref: the contract belongs to another vendor"
        if contract.contract_status != Contract.STATUS_ACCEPTED:
            return "contract_ref: the contract is not accepted"
    _, pt_cfg = _payment_type_config(tenant, payment_type)
    if pt_cfg is not None and pt_cfg.contracts_required:
        if vendor is None:
            return "contract_ref: this payment type needs a vendor and a contract (vendor_ref is empty)"
        if contract is None:
            return "contract_ref: a contract is required for this payment type"
    return None


def _wallet_error(*, payment_type: str, currency: str, wallet) -> str | None:
    from apps.modules.wallets.models import Wallet

    if wallet is None:
        return None
    if payment_type == Request.PAYMENT_TYPE_INVEST_TRANSFER:
        if wallet.wallet_type != Wallet.Type.BANK:
            return "wallet_ref: an investment transfer needs a bank wallet"
        return None
    if wallet.wallet_type != Wallet.Type.CASH:
        return "wallet_ref: only a cash register (cash wallet) can be chosen"
    if currency and wallet.currency != currency:
        return f"wallet_ref: the cash register currency {wallet.currency} differs from the request currency {currency}"
    return None


def _amortization_error(months) -> str | None:
    if months is None or not 1 <= int(months) <= AMORTIZATION_MONTHS_MAX:
        return f"amortization_months: must be between 1 and {AMORTIZATION_MONTHS_MAX}"
    return None


def portal_rule_error(*, tenant, request_obj: Request, attrs: dict) -> str | None:
    """The first portal rule the edited request would break ("<field>: <reason>"), or None.

    attrs: model field name -> new value (model instances for FKs), changed fields only.
    """
    changed = set(attrs)
    payment_type = _final(request_obj, attrs, "payment_type")
    vendor = _final(request_obj, attrs, "vendor_ref")
    contract = _final(request_obj, attrs, "contract_ref")
    wallet = _final(request_obj, attrs, "wallet_ref")
    currency = _final(request_obj, attrs, "currency")

    checks = []
    if "payment_type" in changed:
        checks.append(lambda: _payment_type_error(tenant, payment_type))
    if changed & {"vendor_ref", "payment_type"}:
        checks.append(lambda: _vendor_error(payment_type, vendor))
    if changed & {"contract_ref", "vendor_ref", "payment_type"}:
        checks.append(lambda: _contract_error(
            tenant=tenant, payment_type=payment_type, vendor=vendor, contract=contract,
            contract_changed="contract_ref" in changed,
        ))
    if changed & {"wallet_ref", "currency", "payment_type"}:
        checks.append(lambda: _wallet_error(payment_type=payment_type, currency=currency, wallet=wallet))
    if "amortization_months" in changed:
        checks.append(lambda: _amortization_error(attrs["amortization_months"]))
    for check in checks:
        error = check()
        if error:
            return error
    return None
