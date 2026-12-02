"""Read-only report on bank expense classes by counterparty account (requests.bank_expense_classifier).

Prints, per tenant:
  1. count and sum per class (bank_fee / own_transfer / request_required / unclassified);
  2. vendors with a 20208 account: own company or not, and why;
  3. P&L delta: bank fees without a paid request that now go to «Комиссии банка»;
  4. double-count candidates: such fees with a paid request matched only by doc_no + year (other amount);
  5. request_required rows without a paid request that a tenant rule used to exempt (rule index shown).

Writes nothing. Use --date-from equal to the P&L start_month to compare block 3 with the report.
Block 3 does not look at the tenant's P&L payment types: the report adds fees only when
«Перечисление» is among them.

Not detected by block 4: a paid request for bank services that is not linked to the fee rows at
all (neither expense_ref nor doc_no + year). P&L then counts both the request and every fee row;
such requests have to be found by hand (vendor = the bank, purpose «комиссия» / «банковское
обслуживание»).

Examples:
    python manage.py report_bank_expense_classes --tenant=lemonfit
    python manage.py report_bank_expense_classes --tenant=1 --tenant=neuron --date-from=2026-01-01
"""

from __future__ import annotations

import datetime
from collections import defaultdict
from decimal import Decimal

from django.core.management.base import BaseCommand

from apps.modules.bank_expenses.models import BankExpense
from apps.modules.reports.bank_fee_scope import report_bank_fee_expenses
from apps.modules.requests.bank_expense_classifier import (
    BANK_EXPENSE_CLASSES,
    REQUEST_REQUIRED,
    SETTLEMENT_ACCOUNT_PREFIX,
    classify_bank_expense,
    counterparty_prefix,
    normalize_company_name,
    normalize_inn,
    own_company_identity,
)
from apps.modules.requests.command_options import add_tenant_arguments, parse_date, resolve_tenants
from apps.modules.requests.expense_compliance import annotate_bank_expense_compliance
from apps.modules.requests.models import Request, RequestApprovalPaymentTypeConfig
from apps.modules.requests.payment_type_families import bank_like_payment_types
from apps.modules.requests.request_required import RULE_FIELD_OPTIONS, _rule_matches_expense
from apps.modules.vendors.models import Vendor

UNCLASSIFIED = "unclassified"
EARLIEST_DATE = datetime.date(1900, 1, 1)


class Command(BaseCommand):
    help = "Read-only report on bank expense classes by counterparty account. Writes nothing."

    def add_arguments(self, parser):
        add_tenant_arguments(parser)
        parser.add_argument("--date-from", help="Only bank expenses with doc_date on/after this date (YYYY-MM-DD).")

    def handle(self, *args, **options):
        date_from = parse_date(options.get("date_from"))
        for tenant in resolve_tenants(options):
            self._report_tenant(tenant=tenant, date_from=date_from)

    def _report_tenant(self, *, tenant, date_from):
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING(f"[{tenant.subdomain}] {tenant.name} (id={tenant.id})"))
        qs = BankExpense.objects.filter(tenant=tenant)
        if date_from:
            qs = qs.filter(doc_date__gte=date_from)
        rows = list(
            annotate_bank_expense_compliance(qs, tenant=tenant)
            .select_related("vendor", "wallet__bank_account")
            .order_by("doc_date", "id")
        )
        self._block_classes(tenant=tenant, rows=rows)
        self._block_settlement_vendors(tenant=tenant)
        fees = report_bank_fee_expenses(tenant=tenant, start=date_from or EARLIEST_DATE)
        self._block_pnl_delta(fees=fees, date_from=date_from)
        self._block_double_count(tenant=tenant, fees=fees)
        self._block_rule_exempted(tenant=tenant, rows=rows)

    def _block_classes(self, *, tenant, rows):
        self.stdout.write("1. Классы банковских расходов:")
        counts: dict[str, int] = defaultdict(int)
        sums: dict[str, Decimal] = defaultdict(Decimal)
        for be in rows:
            key = classify_bank_expense(tenant=tenant, expense=be) or UNCLASSIFIED
            counts[key] += 1
            sums[key] += Decimal(be.debit_turnover)
        for key in (*BANK_EXPENSE_CLASSES, UNCLASSIFIED):
            self.stdout.write(f"   {key}: {counts[key]} строк, {sums[key]}")

    def _block_settlement_vendors(self, *, tenant):
        self.stdout.write(f"2. Вендоры со счётом {SETTLEMENT_ACCOUNT_PREFIX}:")
        identity = own_company_identity(tenant)
        self.stdout.write(f"   своя компания: имена={sorted(identity.names)} ИНН={sorted(identity.inns)}")
        vendors = Vendor.objects.filter(tenant=tenant).exclude(account_number__isnull=True).order_by("name", "id")
        for vendor in vendors:
            if counterparty_prefix(vendor.account_number) != SETTLEMENT_ACCOUNT_PREFIX:
                continue
            if normalize_company_name(vendor.name) in identity.names:
                verdict = "own_transfer (имя совпало)"
            elif normalize_inn(vendor.inn) and normalize_inn(vendor.inn) in identity.inns:
                verdict = "own_transfer (ИНН совпал)"
            else:
                verdict = "request_required (чужая компания)"
            self.stdout.write(f"   vendor id={vendor.id} {vendor.name!r} ИНН={vendor.inn or '—'}: {verdict}")

    def _block_pnl_delta(self, *, fees, date_from):
        total = sum((Decimal(be.debit_turnover) for be in fees), start=Decimal("0"))
        since = date_from.isoformat() if date_from else "начала"
        self.stdout.write(f"3. Дельта P&L «Комиссии банка» с {since}: {len(fees)} строк, {total}")

    def _block_double_count(self, *, tenant, fees):
        self.stdout.write("4. Кандидаты на двойной учёт (оплаченная заявка по doc_no + году с другой суммой):")
        doc_nos = {be.doc_no for be in fees if be.doc_no}
        by_doc: dict[tuple[str, int], list[Request]] = defaultdict(list)
        if doc_nos:
            requests_qs = Request.objects.filter(
                tenant=tenant,
                status=Request.STATUS_PAYED,
                payment_type__in=bank_like_payment_types(),
                expense_id__in=doc_nos,
            ).order_by("id")
            for req in requests_qs:
                by_doc[(str(req.expense_id), req.expense_year)].append(req)
        found = 0
        for be in fees:
            for req in by_doc.get((be.doc_no, be.expense_year), []):
                found += 1
                self.stdout.write(
                    f"   BankExpense id={be.id} doc_no={be.doc_no} {be.doc_date} сумма={be.debit_turnover} "
                    f"↔ заявка id={req.id} сумма={req.amount}"
                )
        if not found:
            self.stdout.write("   нет")

    def _block_rule_exempted(self, *, tenant, rows):
        self.stdout.write("5. Обязательные строки без оплаченной заявки, которые раньше срезало правило тенанта:")
        pt_cfg = (
            RequestApprovalPaymentTypeConfig.objects.filter(
                config__tenant=tenant, payment_type=Request.PAYMENT_TYPE_TRANSFER
            )
            .order_by("id")
            .first()
        )
        rules = pt_cfg.request_not_required_rules if pt_cfg else []
        rules = rules if isinstance(rules, list) else []
        allowed_fields = set(RULE_FIELD_OPTIONS.get(Request.PAYMENT_TYPE_TRANSFER, ()))
        found = 0
        for be in rows:
            if be.has_paid_request or classify_bank_expense(tenant=tenant, expense=be) != REQUEST_REQUIRED:
                continue
            for index, rule in enumerate(rules):
                if not _rule_matches_expense(rule=rule, expense_obj=be, allowed_fields=allowed_fields):
                    continue
                found += 1
                self.stdout.write(
                    f"   BankExpense id={be.id} {be.doc_date} сумма={be.debit_turnover} "
                    f"vendor={getattr(be.vendor, 'name', '—')!r}: правило #{index} "
                    f"({rule.get('field')} {rule.get('operator') or 'eq'} {rule.get('value')!r})"
                )
                break
        if not found:
            self.stdout.write("   нет")
