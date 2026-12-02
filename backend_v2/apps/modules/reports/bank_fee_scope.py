from datetime import date

from django.db.models import Exists, F, OuterRef, Q, Value
from django.db.models.functions import Replace

from apps.modules.bank_expenses.models import BankExpense
from apps.modules.requests.bank_expense_classifier import (
    ACCOUNT_SEPARATORS,
    BANK_FEE,
    BANK_FEE_PREFIX_GROUP,
    BANK_FEE_PREFIXES,
    classify_bank_expense,
)
from apps.modules.requests.expense_compliance import annotate_bank_expense_compliance
from apps.modules.requests.models import Request
from apps.modules.requests.payment_type_families import bank_like_payment_types
from apps.modules.wallets.models import BankAccount

BANK_FEE_PNL_LABEL = "Комиссии банка"
BANK_FEE_PNL_SOURCE = "bank_fee"


def _compact_vendor_account():
    """Same separators as ``counterparty_prefix`` so the pre-filter never drops a bank_fee row."""
    expr = F("vendor__account_number")
    for separator in ACCOUNT_SEPARATORS:
        expr = Replace(expr, Value(separator), Value(""))
    return expr


def report_bank_fee_expenses(*, tenant, start: date) -> list[BankExpense]:
    """Bank fee rows (UZS, controlled accounts) that count towards P&L as «Комиссии банка».

    A row is skipped when a paid bank request already covers it: either the regular
    `has_paid_request` match (ref or doc_no+year with the same amount) or a paid request
    linked by `expense_ref` with any amount. A request linked only by doc_no+year with a
    different amount is not detected (known limitation, see report_bank_expense_classes).
    """
    paid_ref_request = Request.objects.filter(
        tenant=tenant,
        status=Request.STATUS_PAYED,
        payment_type__in=bank_like_payment_types(),
        expense_ref_target=Request.EXPENSE_REF_TARGET_BANK,
        expense_ref_id=OuterRef("id"),
    )
    qs = (
        BankExpense.objects.filter(
            tenant_id=tenant.id,
            doc_date__gte=start,
            wallet__currency="UZS",
            wallet__bank_account__account_type=BankAccount.AccountType.CONTROLLED,
            vendor__isnull=False,
        )
        .annotate(_vendor_account_compact=_compact_vendor_account())
    )
    prefix_q = Q()
    for prefix in (*sorted(BANK_FEE_PREFIXES), BANK_FEE_PREFIX_GROUP):
        prefix_q |= Q(_vendor_account_compact__startswith=prefix)
    qs = qs.filter(prefix_q)
    qs = annotate_bank_expense_compliance(qs, tenant=tenant).annotate(
        has_paid_ref_request=Exists(paid_ref_request)
    )
    rows = qs.select_related("vendor", "wallet__bank_account").order_by("doc_date", "id")
    return [
        be
        for be in rows
        if not be.has_paid_request
        and not be.has_paid_ref_request
        and classify_bank_expense(tenant=tenant, expense=be) == BANK_FEE
    ]
