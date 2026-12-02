from __future__ import annotations

from typing import Any

from apps.modules.requests.models import Request, RequestApprovalPaymentTypeConfig
from apps.modules.wallets.models import BankAccount


RULE_OPERATOR_EQ = "eq"
RULE_OPERATOR_CONTAINS_ALL_WORDS = "contains_all_words"

RULE_OPERATOR_CHOICES: tuple[str, ...] = (RULE_OPERATOR_EQ, RULE_OPERATOR_CONTAINS_ALL_WORDS)

RULE_FIELD_OPTIONS: dict[str, tuple[str, ...]] = {
    Request.PAYMENT_TYPE_CASH: ("title",),
    Request.PAYMENT_TYPE_PAYROLL: ("title",),
    Request.PAYMENT_TYPE_TRANSFER: ("payment_purpose", "category", "vendor"),
    Request.PAYMENT_TYPE_TOPUP: ("payment_purpose", "category", "vendor"),
    Request.PAYMENT_TYPE_CARD: ("payment_purpose", "category"),
    Request.PAYMENT_TYPE_INVEST_CASH: ("title",),
    Request.PAYMENT_TYPE_INVEST_TRANSFER: ("payment_purpose", "category", "vendor"),
}


def request_not_required_field_options_for_payment_type(payment_type: str) -> list[str]:
    return list(RULE_FIELD_OPTIONS.get(payment_type, ()))


def is_uncontrolled_bank_expense(expense_obj: Any) -> bool:
    """True when the expense sits on an informational/service bank account (never raises).

    Only BankExpense rows are inspected, so cash/card expenses never touch `.wallet` (no extra query).
    """
    from apps.modules.bank_expenses.models import BankExpense

    if not isinstance(expense_obj, BankExpense):
        return False
    wallet = getattr(expense_obj, "wallet", None)
    bank_account = getattr(wallet, "bank_account", None)
    account_type = getattr(bank_account, "account_type", None)
    if account_type is None:
        return False
    return account_type != BankAccount.AccountType.CONTROLLED


def _bank_expense_class_required(*, tenant, expense_obj: Any) -> bool | None:
    """Counterparty-account class decides for bank rows, tenant rules are not applied.

    None for non-bank objects and unclassified bank rows (no vendor or account) — legacy rules apply.
    """
    from apps.modules.bank_expenses.models import BankExpense
    from apps.modules.requests.bank_expense_classifier import REQUEST_REQUIRED, classify_bank_expense

    if not isinstance(expense_obj, BankExpense):
        return None
    expense_class = classify_bank_expense(tenant=tenant, expense=expense_obj)
    if expense_class is None:
        return None
    return expense_class == REQUEST_REQUIRED


def is_request_required_for_expense(*, tenant, payment_type: str, expense_obj: Any) -> bool:
    """
    Request is required by default.
    It becomes not required when at least one tenant rule matches the expense row,
    or when the expense is on an informational/service bank account.
    Bank rows with a counterparty account are decided by its class (requests.bank_expense_classifier).
    """
    if is_uncontrolled_bank_expense(expense_obj):
        return False
    classified_required = _bank_expense_class_required(tenant=tenant, expense_obj=expense_obj)
    if classified_required is not None:
        return classified_required
    pt_cfg = (
        RequestApprovalPaymentTypeConfig.objects.filter(
            config__tenant=tenant,
            payment_type=payment_type,
        )
        .order_by("id")
        .first()
    )
    if not pt_cfg:
        return True
    rules = pt_cfg.request_not_required_rules or []
    if not isinstance(rules, list):
        return True
    allowed_fields = set(RULE_FIELD_OPTIONS.get(payment_type, ()))
    for rule in rules:
        if not _rule_matches_expense(rule=rule, expense_obj=expense_obj, allowed_fields=allowed_fields):
            continue
        return False
    return True


def _match_eq(*, actual: str, value: str) -> bool:
    return actual == value


def _match_contains_all_words(*, actual: str, value: str) -> bool:
    words = [word.strip().lower() for word in value.split(",") if word.strip()]
    if not words:
        return False
    actual_lower = actual.lower()
    return all(word in actual_lower for word in words)


RULE_OPERATOR_MATCHERS: dict[str, Any] = {
    RULE_OPERATOR_EQ: _match_eq,
    RULE_OPERATOR_CONTAINS_ALL_WORDS: _match_contains_all_words,
}


def _rule_matches_expense(*, rule: Any, expense_obj: Any, allowed_fields: set[str]) -> bool:
    if not isinstance(rule, dict):
        return False
    field = str(rule.get("field") or "").strip()
    operator = str(rule.get("operator") or RULE_OPERATOR_EQ).strip().lower()
    value = str(rule.get("value") or "").strip()
    if not field or not value:
        return False
    if field not in allowed_fields:
        return False
    matcher = RULE_OPERATOR_MATCHERS.get(operator)
    if matcher is None:
        return False

    actual_raw = _extract_expense_field_value(expense_obj=expense_obj, field=field)
    actual = str(actual_raw if actual_raw is not None else "").strip()
    return matcher(actual=actual, value=value)


def _extract_expense_field_value(*, expense_obj: Any, field: str) -> Any:
    payload = getattr(expense_obj, "payload", None)
    payload_obj = payload if isinstance(payload, dict) else {}
    if field == "payment_purpose":
        if getattr(expense_obj, "payment_purpose", None) is not None:
            return getattr(expense_obj, "payment_purpose")
        return payload_obj.get("payment_purpose") or payload_obj.get("purpose")
    if field == "category":
        return (
            payload_obj.get("category")
            or payload_obj.get("cathegory")
            or payload_obj.get("cat")
            or payload_obj.get("cat_name")
        )
    if field == "vendor":
        vendor = getattr(expense_obj, "vendor", None)
        return getattr(vendor, "name", None)
    return getattr(expense_obj, field, None)
