"""Исправление способа внесения у заявок на вложение — для команды fix_invest_funding_method.

Случай: вложение оформили «переводом на счёт», а инвестор передал наличные (или наоборот).
В портале способ собранного вложения не меняется, а приход в инвест-кассу создаётся только
в момент подтверждения — поэтому для уже подтверждённого вложения нужна эта операция.

- → «наличные»: меняется способ; если вложение подтверждено — создаётся приход «Вложение
  инвестора» в инвест-кассу валюты вложения (тем же кодом, что при обычном подтверждении).
  Неподтверждённое получит приход само, когда его подтвердят.
- → «перечисление»: только если прихода по вложению в кассе нет — удалять данные операция не умеет.

В заявки-основания пишется комментарий от «Системы»; у вложения на согласовании обновляются
карточки согласующих. Повторный запуск ничего не меняет, но досоздаёт приход, если вложение
подтверждено «наличными» без прихода (например, подтвердили одновременно со сменой способа).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from apps.modules.cashier.models import CashRevenue
from apps.modules.investments.funding import get_enabled_funding_config, wallet_label
from apps.modules.investments.funding_pool import _system_user, investment_has_cash_revenue
from apps.modules.investments.funding_revenue import ensure_investor_cash_revenue
from apps.modules.investments.models import (
    ProjectInvestment,
    ProjectInvestmentApproval,
    ProjectInvestmentRequestLink,
)
from apps.modules.requests.models import RequestComment

logger = logging.getLogger(__name__)

# Окно поиска похожих приходов вокруг даты вложения (возможный дубль ручного прихода).
SIMILAR_REVENUE_WINDOW = timedelta(days=30)


class FundingMethodFixError(ValueError):
    """Неверные параметры или вложение, которое так исправить нельзя."""


@dataclass(frozen=True)
class FundingMethodFix:
    id: int
    amount: str
    currency: str
    confirmed: bool
    old_method: str | None
    new_method: str
    # Создать приход в инвест-кассу (вложение подтверждено, прихода ещё нет).
    create_revenue: bool
    cash_wallet_label: str
    request_ids: tuple[int, ...]
    # Причины, по которым создание прихода требует --force (возможный дубль учёта наличных).
    warnings: tuple[str, ...] = ()

    @property
    def method_changes(self) -> bool:
        return self.old_method != self.new_method

    @property
    def is_noop(self) -> bool:
        return not self.method_changes and not self.create_revenue


def method_label(method: str | None) -> str:
    if method in ProjectInvestment.FundingMethod.values:
        return ProjectInvestment.FundingMethod(method).label
    return method or "не указан"


def _revenue_warnings(investment: ProjectInvestment, wallet) -> tuple[str, ...]:
    """Признаки того, что наличные по вложению уже могли быть учтены в кассе другим путём."""
    warnings: list[str] = []
    if not ProjectInvestmentApproval.objects.filter(project_investment=investment).exists():
        # Подтверждённые без согласования — импорт n8n: сигнал им приход намеренно не создаёт.
        warnings.append("вложение без согласования (импорт n8n?) — приход по нему мог быть учтён иначе")
    similar = list(
        CashRevenue.objects.filter(
            tenant_id=investment.tenant_id,
            wallet=wallet,
            total_sum=investment.amount,
            revenue_at__date__gte=investment.date - SIMILAR_REVENUE_WINDOW,
            revenue_at__date__lte=investment.date + SIMILAR_REVENUE_WINDOW,
        )
        .exclude(payload__has_key="project_investment_id")
        .order_by("revenue_at")
        .values_list("id", flat=True)
    )
    if similar:
        ids = ", ".join(str(i) for i in similar)
        warnings.append(f"в этой кассе уже есть приход на ту же сумму рядом с датой вложения (id {ids})")
    return tuple(warnings)


def _plan_one(investment: ProjectInvestment, *, new_method: str, cfg) -> FundingMethodFix:
    prefix = f"Вложение №{investment.id}"
    rejected = ProjectInvestmentApproval.objects.filter(
        project_investment=investment, decision=ProjectInvestmentApproval.DECISION_REJECTED
    ).exists()
    if rejected:
        raise FundingMethodFixError(f"{prefix} отклонено при согласовании: способ внесения не меняется.")

    has_revenue = investment_has_cash_revenue(investment)
    create_revenue = False
    cash_label = ""
    warnings: tuple[str, ...] = ()
    if new_method == ProjectInvestment.FundingMethod.CASH:
        wallet = cfg.cash_wallet_for_currency(investment.currency) if cfg is not None else None
        if wallet is None:
            raise FundingMethodFixError(
                f"{prefix}: нет инвест-кассы в валюте {investment.currency} "
                "(или инвестиционный режим выключен) — наличными провести нельзя."
            )
        cash_label = wallet_label(wallet)
        create_revenue = investment.confirmed and not has_revenue
        warnings = _revenue_warnings(investment, wallet) if create_revenue else ()
    elif has_revenue:
        revenue_id = (
            CashRevenue.objects.filter(
                tenant_id=investment.tenant_id, payload__project_investment_id=investment.pk
            )
            .values_list("id", flat=True)
            .first()
        )
        raise FundingMethodFixError(
            f"{prefix}: в инвест-кассе уже есть приход по нему (id {revenue_id}). "
            "Удалять приход команда не умеет — сначала уберите его вручную."
        )

    request_ids = tuple(
        ProjectInvestmentRequestLink.objects.filter(project_investment=investment)
        .order_by("id")
        .values_list("request_id", flat=True)
    )
    return FundingMethodFix(
        id=investment.id,
        amount=str(investment.amount),
        currency=investment.currency,
        confirmed=investment.confirmed,
        old_method=investment.funding_method,
        new_method=new_method,
        create_revenue=create_revenue,
        cash_wallet_label=cash_label,
        request_ids=request_ids,
        warnings=warnings,
    )


def _investments(*, tenant, ids: list[int], lock: bool) -> list[ProjectInvestment]:
    if not ids:
        raise FundingMethodFixError("Укажите номера заявок на вложение.")
    qs = ProjectInvestment.objects.filter(tenant=tenant, id__in=ids).order_by("id")
    if lock:
        qs = qs.select_for_update()
    rows = list(qs)
    missing = sorted(set(ids) - {row.id for row in rows})
    if missing:
        numbers = ", ".join(f"№{i}" for i in missing)
        raise FundingMethodFixError(f"Заявки на вложение не найдены в тенанте {tenant.subdomain}: {numbers}.")
    return rows


def _check_method(new_method: str) -> None:
    if new_method not in ProjectInvestment.FundingMethod.values:
        allowed = ", ".join(ProjectInvestment.FundingMethod.values)
        raise FundingMethodFixError(f"Неизвестный способ внесения {new_method!r}. Допустимо: {allowed}.")


def plan_funding_method_fixes(*, tenant, ids: list[int], new_method: str) -> list[FundingMethodFix]:
    """Что изменится; ничего не записывает. Ошибка по любому вложению — ошибка всего набора."""
    _check_method(new_method)
    cfg = get_enabled_funding_config(tenant)
    return [_plan_one(inv, new_method=new_method, cfg=cfg) for inv in _investments(tenant=tenant, ids=ids, lock=False)]


def _comment_body(fix: FundingMethodFix, revenue: CashRevenue | None) -> str:
    if fix.method_changes:
        parts = [
            f"Способ внесения заявки на вложение №{fix.id} исправлен: "
            f"{method_label(fix.old_method)} → {method_label(fix.new_method)}."
        ]
    else:
        parts = [f"По заявке на вложение №{fix.id} ({method_label(fix.new_method)}) добавлен недостающий приход."]
    if revenue is not None:
        parts.append(
            f"Приход {revenue.total_sum} {revenue.currency} в кассу «{fix.cash_wallet_label}» (id {revenue.id})."
        )
    return " ".join(parts)


def _refresh_approval_cards(investment: ProjectInvestment) -> None:
    from apps.modules.investments.project_investment_approval_services import (
        refresh_project_investment_approval_messages,
    )

    try:
        refresh_project_investment_approval_messages(project_investment=investment)
    except Exception:
        # Способ уже исправлен; карточки — информирование, сбой Telegram только логируем.
        logger.exception("Failed to refresh approval cards of project investment %s", investment.pk)


def check_revenue_at(revenue_at: datetime | None) -> None:
    """Время прихода: не в будущем (не попадёт в остаток) и в текущем году (иначе уйдёт за входящий остаток)."""
    if revenue_at is None:
        return
    now = timezone.now()
    if revenue_at > now:
        raise FundingMethodFixError("Время прихода в будущем: приход не попадёт в текущий остаток кассы.")
    if timezone.localtime(revenue_at).year != timezone.localtime(now).year:
        raise FundingMethodFixError("Время прихода не в текущем году: он уйдёт за входящий остаток кассы.")


@transaction.atomic
def apply_funding_method_fixes(
    *,
    tenant,
    ids: list[int],
    new_method: str,
    revenue_at: datetime | None = None,
    force: bool = False,
) -> list[tuple[FundingMethodFix, CashRevenue | None]]:
    """Применяет исправления; план пересчитывается под блокировкой строк вложений.

    ``force`` — создать приход, даже если есть признаки, что наличные уже учтены (fix.warnings).
    """
    _check_method(new_method)
    check_revenue_at(revenue_at)
    cfg = get_enabled_funding_config(tenant)
    results: list[tuple[FundingMethodFix, CashRevenue | None]] = []
    investments = _investments(tenant=tenant, ids=ids, lock=True)
    fixes = [_plan_one(inv, new_method=new_method, cfg=cfg) for inv in investments]
    risky = [fix for fix in fixes if fix.create_revenue and fix.warnings]
    if risky and not force:
        numbers = ", ".join(f"№{fix.id}" for fix in risky)
        raise FundingMethodFixError(f"Возможный дубль прихода по {numbers}: проверьте кассу и запустите с force.")
    for investment, fix in zip(investments, fixes):
        if fix.is_noop:
            results.append((fix, None))
            continue
        if fix.method_changes:
            investment.funding_method = new_method
            # update_fields без confirmed: сигналы подтверждения (приход, комментарии) не срабатывают.
            investment.save(update_fields=["funding_method", "last_edit_at"])
        author = _system_user(investment.created_by)
        revenue = None
        if fix.create_revenue:
            revenue = ensure_investor_cash_revenue(
                project_investment=investment, revenue_at=revenue_at, author=author
            )
            if revenue is None:
                raise FundingMethodFixError(f"Вложение №{fix.id}: приход в инвест-кассу не создан.")
        if fix.method_changes and not investment.confirmed:
            # Карточки согласующих показывают способ внесения — обновить после коммита.
            transaction.on_commit(lambda inv=investment: _refresh_approval_cards(inv))
        logger.info(
            "Project investment %s funding method fixed: %s -> %s, cash revenue %s",
            fix.id,
            fix.old_method,
            fix.new_method,
            revenue.id if revenue is not None else None,
        )
        body = _comment_body(fix, revenue)
        RequestComment.objects.bulk_create(
            [RequestComment(request_id=request_id, created_by=author, body=body) for request_id in fix.request_ids]
        )
        results.append((fix, revenue))
    return results
