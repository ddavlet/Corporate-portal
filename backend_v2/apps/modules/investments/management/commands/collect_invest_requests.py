"""
Вручную собрать заявку на вложение на основании любых заявок на расход.

В портале во вложение собираются только согласованные и ещё не оплаченные инвест-заявки;
эта команда добирает остальные: любой тип оплаты, любой рабочий статус (на согласовании,
согласована, оплачена). Вложение создаётся так же, как сбор в портале: связи с заявками,
комментарии в заявках, цепочка согласования с карточками в Telegram.

Способ внесения по умолчанию: наличные из инвест-кассы → cash, безналичные → bank_transfer;
смесь и наличные из обычной кассы требуют --funding-method. Собранную заявку, которая ещё
на согласовании, согласующие уже не смогут отклонить (команда предупреждает). Дата вложения — дата оплаты заявок (самая поздняя), иначе
сегодня, либо --date. Без --apply только показывает, что будет создано; без --requests —
список оплаченных инвест-заявок тенанта, не собранных во вложение.

Examples:
    python manage.py collect_invest_requests --tenant=lemonhavo
    python manage.py collect_invest_requests --tenant=lemonhavo --requests=9567
    python manage.py collect_invest_requests --tenant=lemonhavo --requests=9567 --apply
    python manage.py collect_invest_requests --tenant=lemonhavo --requests=9600,9601 \
        --funding-method=bank_transfer --date=2026-12-01 --apply
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from rest_framework.exceptions import ValidationError

from apps.modules.investments.funding import get_enabled_funding_config, has_active_project_approval_chain
from apps.modules.investments.funding_pool import (
    MANUAL_COLLECT_EXCLUDED_STATUSES,
    MANUAL_COLLECT_IN_APPROVAL_STATUSES,
    build_default_comment,
    collect_requests_into_investments_manually,
    default_funding_method,
    default_investment_date,
    eligible_manual_requests,
)
from apps.modules.investments.models import ProjectInvestment, ProjectInvestmentRequestLink
from apps.modules.requests.models import Request
from apps.tenants.models import Tenant

SYSTEM_USER_PK = 1
_INVEST_PAYMENT_TYPES = (Request.PAYMENT_TYPE_INVEST_CASH, Request.PAYMENT_TYPE_INVEST_TRANSFER)
_METHOD_LABELS = {
    ProjectInvestment.FundingMethod.CASH: "наличные",
    ProjectInvestment.FundingMethod.BANK_TRANSFER: "перечисление",
}


def _resolve_tenant(ref: str) -> Tenant:
    ref = str(ref).strip()
    tenant = Tenant.objects.filter(**({"id": int(ref)} if ref.isdigit() else {"subdomain": ref})).first()
    if tenant is None:
        raise CommandError(f"Tenant {ref!r} not found.")
    return tenant


def _parse_request_ids(value: str | None) -> list[int]:
    if not value:
        return []
    ids: list[int] = []
    for part in str(value).split(","):
        part = part.strip().lstrip("#№")
        if not part:
            continue
        if not part.isdigit():
            raise CommandError(f"Неверный --requests {value!r}: ожидается «9567,9566».")
        ids.append(int(part))
    return list(dict.fromkeys(ids))


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise CommandError(f"Неверный --date {value!r}: ожидается ГГГГ-ММ-ДД.") from exc


def _resolve_user(ref: str | None):
    User = get_user_model()
    if not ref:
        user = User.objects.filter(pk=SYSTEM_USER_PK).first()
    else:
        ref = str(ref).strip()
        user = User.objects.filter(**({"pk": int(ref)} if ref.isdigit() else {"username": ref})).first()
    if user is None:
        raise CommandError(f"Пользователь {ref or SYSTEM_USER_PK!r} не найден.")
    return user


def _wallet_name(r: Request) -> str:
    wallet = r.wallet_ref
    if wallet is None:
        return "—"
    register = getattr(wallet, "cash_register", None)
    account = getattr(wallet, "bank_account", None)
    return (getattr(register, "name", None) or getattr(account, "label", None) or wallet.currency or "—")


def _request_line(r: Request) -> str:
    return (
        f"  №{r.id}  {r.amount} {r.currency}  {r.payment_type}  статус {r.status}  "
        f"оплачена {r.payed_at or '—'}  кошелёк «{_wallet_name(r)}»  {(r.vendor or '').strip() or '—'}"
    )


class Command(BaseCommand):
    help = (
        "Вручную собрать заявку на вложение (с согласованием) на основании любых заявок на расход. "
        "Dry-run по умолчанию."
    )

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True, help="Tenant id or subdomain.")
        parser.add_argument("--requests", help="Номера заявок через запятую: «9567,9566».")
        parser.add_argument(
            "--funding-method",
            choices=ProjectInvestment.FundingMethod.values,
            help="cash или bank_transfer (по умолчанию — по типу оплаты заявок).",
        )
        parser.add_argument("--date", help="Дата вложения ГГГГ-ММ-ДД (по умолчанию — дата оплаты заявок).")
        parser.add_argument("--comment", default="", help="Комментарий вложения (по умолчанию — как в портале).")
        parser.add_argument("--user", help="Автор вложения: id или username (по умолчанию — «Система», pk=1).")
        parser.add_argument("--apply", action="store_true", help="Создать вложение.")

    def handle(self, *args, **options):
        tenant = _resolve_tenant(options["tenant"])
        cfg = get_enabled_funding_config(tenant)
        if cfg is None:
            raise CommandError(f"[{tenant.subdomain}] Инвестиционный режим выключен: вложение создаётся в портале.")

        request_ids = _parse_request_ids(options.get("requests"))
        if not request_ids:
            self._print_uncollected_payed(tenant, cfg)
            if options["apply"]:
                raise CommandError("Для --apply укажите --requests.")
            return

        eligible_by_id = {r.id: r for r in eligible_manual_requests(tenant=tenant).filter(id__in=request_ids).select_related("wallet_ref__cash_register", "wallet_ref__bank_account")}
        unavailable = [i for i in request_ids if i not in eligible_by_id]
        if unavailable:
            for request_id in unavailable:
                self.stderr.write(f"  №{request_id}: {self._unavailable_reason(tenant, request_id)}")
            raise CommandError("Есть заявки, недоступные для сбора; ничего не создано.")

        selected = sorted((eligible_by_id[i] for i in request_ids), key=lambda x: (x.submitted_at, x.id))
        cash_wallet_ids = {w.id for w in cfg.funding_cash_wallets()}
        funding_method = options.get("funding_method") or default_funding_method(
            selected, cash_wallet_ids=cash_wallet_ids
        )
        if funding_method is None:
            raise CommandError(
                "Способ внесения не определить: смесь наличных и безналичных или наличные не из инвест-кассы. "
                "Укажите --funding-method (cash — приход в инвест-кассу при подтверждении)."
            )
        investment_date = _parse_date(options.get("date"))

        groups: "OrderedDict[str, list[Request]]" = OrderedDict()
        for r in selected:
            groups.setdefault(r.currency, []).append(r)

        apply_changes: bool = options["apply"]
        comment = (options.get("comment") or "").strip()
        self.stdout.write(self.style.SUCCESS(
            f"[{tenant.subdomain}] {'Создаю' if apply_changes else 'Будет создано'}: {len(groups)} вложени(е/я), "
            f"способ — {_METHOD_LABELS[funding_method]}"
        ))
        for currency, group in groups.items():
            total = sum((r.amount for r in group), Decimal("0"))
            on_date = investment_date or default_investment_date(group)
            self.stdout.write(f"- {total} {currency}, дата {on_date}; {comment or build_default_comment(group)}")
            for r in group:
                self.stdout.write(_request_line(r))
            if funding_method == ProjectInvestment.FundingMethod.CASH:
                wallet = cfg.cash_wallet_for_currency(currency)
                where = getattr(getattr(wallet, "cash_register", None), "name", None) or "—"
                self.stdout.write(self.style.WARNING(
                    f"  При подтверждении будет приход {total} {currency} в инвест-кассу «{where}»."
                ))

        in_approval = [r for r in selected if r.status in MANUAL_COLLECT_IN_APPROVAL_STATUSES]
        if in_approval:
            numbers = ", ".join(f"№{r.id}" for r in in_approval)
            self.stdout.write(self.style.WARNING(
                f"Внимание: {numbers} ещё на согласовании. После сбора отклонить или удалить их нельзя, "
                "пока вложение не отклонят."
            ))

        if not has_active_project_approval_chain(tenant):
            self.stdout.write(self.style.WARNING("Внимание: цепочка согласования вложений не настроена."))

        if not apply_changes:
            self.stdout.write("Dry-run: ничего не записано. Добавьте --apply.")
            return

        user = _resolve_user(options.get("user"))
        try:
            investments = collect_requests_into_investments_manually(
                tenant=tenant,
                user=user,
                funding_method=funding_method,
                request_ids=request_ids,
                comment=comment,
                investment_date=investment_date,
            )
        except ValidationError as exc:
            raise CommandError(str(exc.detail)) from exc
        for investment in investments:
            self.stdout.write(self.style.SUCCESS(
                f"Создана заявка на вложение №{investment.id}: {investment.amount} {investment.currency}, "
                f"дата {investment.date}; согласование запущено."
            ))

    def _print_uncollected_payed(self, tenant, cfg) -> None:
        qs = eligible_manual_requests(tenant=tenant).filter(
            status=Request.STATUS_PAYED, payment_type__in=_INVEST_PAYMENT_TYPES
        )
        if cfg.enabled_at is not None:
            qs = qs.filter(submitted_at__gte=cfg.enabled_at)
        rows = list(qs.select_related("wallet_ref__cash_register", "wallet_ref__bank_account"))
        self.stdout.write(f"[{tenant.subdomain}] Оплаченные инвест-заявки без вложения: {len(rows)}")
        for r in rows:
            self.stdout.write(_request_line(r))
        self.stdout.write("Собрать можно и любую другую заявку на расход: --requests=<номера>.")

    @staticmethod
    def _unavailable_reason(tenant, request_id: int) -> str:
        # all_objects: основной менеджер скрывает удалённые заявки, а причина нужна и для них.
        r = Request.all_objects.filter(tenant=tenant, pk=request_id).first()
        if r is None:
            return "не найдена в этом тенанте"
        if r.status in MANUAL_COLLECT_EXCLUDED_STATUSES:
            return f"статус {r.status}: черновик, отклонённая и удалённая заявки не собираются"
        linked = (
            ProjectInvestmentRequestLink.objects.filter(request_id=r.pk)
            .order_by("-project_investment_id")
            .values_list("project_investment_id", flat=True)
            .first()
        )
        if linked is not None:
            return f"уже собрана во вложение №{linked}"
        return "недоступна для сбора"
