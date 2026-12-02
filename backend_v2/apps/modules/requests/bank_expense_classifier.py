"""Bank expense classes by the first 5 digits of the counterparty account (``vendor.account_number``).

- ``bank_fee``: bank fees (16401, 16413, 452xx) — no request needed, P&L line «Комиссии банка».
- ``own_transfer``: transfers between own accounts (22613, 29896, 20208 of the tenant's own company).
- ``request_required``: everything else, including 20208 of a third party.
- ``None``: no vendor or the account has fewer than 5 digits — callers keep the legacy logic.

"Own company" is derived without schema changes: the normalized tenant name plus the values of
``{"field": "vendor", "operator": "eq"}`` rules of the tenant's bank payment types, and the INNs of the
tenant's vendors whose normalized name is one of those names. Bank account links, wallet bank accounts
and the account type are deliberately not consulted here. Any vendor named in such a rule is
treated as the own company, a third party too: the rule editor (RequestApprovalConfigPage) warns
about it.

Vendor data that feeds the classification (account prefix, own company name or INN) may be set
by admin and director only, see ``vendor_exempts_request`` and the vendors API.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from apps.modules.requests.models import RequestApprovalPaymentTypeConfig
from apps.modules.requests.payment_type_families import bank_like_payment_types
from apps.modules.vendors.models import Vendor

logger = logging.getLogger(__name__)

BANK_FEE = "bank_fee"
OWN_TRANSFER = "own_transfer"
REQUEST_REQUIRED = "request_required"
BANK_EXPENSE_CLASSES: tuple[str, ...] = (BANK_FEE, OWN_TRANSFER, REQUEST_REQUIRED)

COUNTERPARTY_PREFIX_LENGTH = 5
MIN_INN_DIGITS = 9
BANK_FEE_PREFIXES: frozenset[str] = frozenset({"16401", "16413"})
BANK_FEE_PREFIX_GROUP = "452"
OWN_TRANSFER_PREFIXES: frozenset[str] = frozenset({"22613", "29896"})
SETTLEMENT_ACCOUNT_PREFIX = "20208"

_ORG_FORMS: frozenset[str] = frozenset({"ооо", "ooo", "мчж", "mchj", "xk", "ok", "ао", "ип", "llc"})
_NON_WORD_RE = re.compile(r"[\W_]+", re.UNICODE)
_NON_DIGIT_RE = re.compile(r"\D+")
# Characters dropped from an account number before taking the prefix. The SQL pre-filter of
# reports.bank_fee_scope strips exactly the same set, so both sides agree on every row.
ACCOUNT_SEPARATORS: tuple[str, ...] = (
    " ", "\t", "\n", "\r", "\x0b", "\x0c", " ", " ", " ", "-", ".",
)
_ACCOUNT_SEPARATORS_RE = re.compile("[" + re.escape("".join(ACCOUNT_SEPARATORS)) + "]+")

_VENDOR_RULE_FIELD = "vendor"
_VENDOR_RULE_OPERATOR = "eq"

_IDENTITY_ATTR = "_own_company_identity"
_CLASS_ATTR = "_bank_expense_class"
_UNSET = object()


@dataclass(frozen=True)
class OwnCompanyIdentity:
    names: frozenset[str]
    inns: frozenset[str]


def normalize_company_name(name: Any) -> str:
    text = str(name or "").casefold().replace("ё", "е")
    words = [w for w in _NON_WORD_RE.split(text) if w and w not in _ORG_FORMS]
    return " ".join(words)


def normalize_inn(value: Any) -> str:
    """Digits of the INN, or "" for placeholders.

    Imported vendors often carry "0" (or another short or one-digit-repeated stub) instead of a real
    INN; such a value would match every other stub vendor and make strangers look like the own
    company. A real INN has at least 9 digits (9 for a legal entity, 14 for a PINFL).
    """
    digits = _NON_DIGIT_RE.sub("", str(value or ""))
    if len(digits) < MIN_INN_DIGITS or len(set(digits)) == 1:
        return ""
    return digits


def counterparty_prefix(account_no: Any) -> str | None:
    compact = _ACCOUNT_SEPARATORS_RE.sub("", str(account_no or ""))
    prefix = compact[:COUNTERPARTY_PREFIX_LENGTH]
    if len(prefix) < COUNTERPARTY_PREFIX_LENGTH or not prefix.isdigit():
        return None
    return prefix


def _vendor_rule_names(tenant) -> set[str]:
    """Values of ``vendor eq`` rules from the first config (by id) of each bank payment type."""
    first_rules_by_pt: dict[str, Any] = {}
    rows = (
        RequestApprovalPaymentTypeConfig.objects.filter(
            config__tenant=tenant,
            payment_type__in=bank_like_payment_types(),
        )
        .order_by("id")
        .values_list("payment_type", "request_not_required_rules")
    )
    for payment_type, rules in rows:
        first_rules_by_pt.setdefault(payment_type, rules)
    names: set[str] = set()
    for rules in first_rules_by_pt.values():
        if not isinstance(rules, list):
            continue
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            if str(rule.get("field") or "").strip() != _VENDOR_RULE_FIELD:
                continue
            operator = str(rule.get("operator") or _VENDOR_RULE_OPERATOR).strip().lower()
            if operator != _VENDOR_RULE_OPERATOR:
                continue
            names.add(normalize_company_name(rule.get("value")))
    return names


def _load_own_company_identity(tenant) -> OwnCompanyIdentity:
    names = _vendor_rule_names(tenant)
    names.add(normalize_company_name(getattr(tenant, "name", "")))
    names.discard("")
    inns: set[str] = set()
    if names:
        for name, inn in Vendor.objects.filter(tenant=tenant).values_list("name", "inn"):
            normalized_inn = normalize_inn(inn)
            if normalized_inn and normalize_company_name(name) in names:
                inns.add(normalized_inn)
    return OwnCompanyIdentity(names=frozenset(names), inns=frozenset(inns))


def own_company_identity(tenant) -> OwnCompanyIdentity:
    """Cached on the tenant instance (two queries on the first call, none afterwards)."""
    cached = getattr(tenant, _IDENTITY_ATTR, None)
    if isinstance(cached, OwnCompanyIdentity):
        return cached
    identity = _load_own_company_identity(tenant)
    setattr(tenant, _IDENTITY_ATTR, identity)
    return identity


def is_own_company_vendor(*, tenant, vendor) -> bool:
    if tenant is None or vendor is None:
        return False
    try:
        identity = own_company_identity(tenant)
        name = normalize_company_name(getattr(vendor, "name", ""))
        if name and name in identity.names:
            return True
        inn = normalize_inn(getattr(vendor, "inn", ""))
        return bool(inn) and inn in identity.inns
    except Exception:
        logger.exception("bank_expense_classifier: own company check failed tenant_id=%s", getattr(tenant, "id", None))
        return False


def vendor_exempts_request(*, tenant, vendor) -> bool:
    """True when the vendor's data can lift the request requirement from bank rows.

    That is a bank fee / own transfer account prefix, or a vendor recognized as the own company
    (its name or INN feeds ``own_company_identity``). Such vendor data is managed by admin and
    director only.
    """
    prefix = counterparty_prefix(getattr(vendor, "account_number", None))
    if prefix is not None and _class_for_prefix(prefix, tenant=tenant, vendor=vendor) != REQUEST_REQUIRED:
        return True
    return is_own_company_vendor(tenant=tenant, vendor=vendor)


def _class_for_prefix(prefix: str, *, tenant, vendor) -> str:
    if prefix in BANK_FEE_PREFIXES or prefix.startswith(BANK_FEE_PREFIX_GROUP):
        return BANK_FEE
    if prefix in OWN_TRANSFER_PREFIXES:
        return OWN_TRANSFER
    if prefix == SETTLEMENT_ACCOUNT_PREFIX and is_own_company_vendor(tenant=tenant, vendor=vendor):
        return OWN_TRANSFER
    return REQUEST_REQUIRED


def _classify(*, tenant, expense) -> str | None:
    if getattr(expense, "vendor_id", None) is None:
        return None
    vendor = getattr(expense, "vendor", None)
    prefix = counterparty_prefix(getattr(vendor, "account_number", None))
    if prefix is None:
        return None
    return _class_for_prefix(prefix, tenant=tenant, vendor=vendor)


def classify_bank_expense(*, tenant, expense) -> str | None:
    """Class of a BankExpense row; memoized on the instance (``None`` is memoized too)."""
    memo = getattr(expense, _CLASS_ATTR, _UNSET)
    if memo is not _UNSET:
        return memo
    try:
        result = _classify(tenant=tenant, expense=expense)
    except Exception:
        logger.exception("bank_expense_classifier: classification failed expense_id=%s", getattr(expense, "pk", None))
        return None
    setattr(expense, _CLASS_ATTR, result)
    return result
