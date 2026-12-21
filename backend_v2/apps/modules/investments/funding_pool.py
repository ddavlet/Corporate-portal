"""Инвестиционный режим: пул заявок на расход для сбора вложения и сам сбор.

Заявка «собрана», если у неё есть связь с действующим вложением (без отказа в согласовании).
Отклонённое вложение освобождает заявки, связи остаются для истории; удалённое — уходит каскадом.
"""
from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal
from typing import Sequence

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Exists, OuterRef, QuerySet
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.modules.cashier.models import CashRevenue
from apps.modules.investments.funding import get_enabled_funding_config
from apps.modules.investments.models import (
    ProjectInvestment,
    ProjectInvestmentApproval,
    ProjectInvestmentRequestLink,
)
from apps.modules.investments.project_investment_approval_services import (
    create_approvals_for_project_investment,
    route_project_investment_approvals,
)
from apps.modules.requests.models import Request, RequestComment

REQUEST_KIND_EXPENSE = "expense"
REQUEST_KIND_TRANSFER = "transfer"

CASH_REGISTER_TRANSFER_PURPOSE = "Перевод между кассами"
_DESCRIPTION_LIMIT = 80
# Только согласованные и ещё не выплаченные: по выплаченной заявке вложение не собирается.
_POOL_STATUSES = (Request.STATUS_APPROVED,)
_CASH_POOL_PAYMENT_TYPES = (Request.PAYMENT_TYPE_INVEST_CASH, Request.PAYMENT_TYPE_CASH)
_SYSTEM_USER_PK = 1

logger = logging.getLogger(__name__)


def request_kind(request_obj: Request) -> str:
    if (
        request_obj.payment_type == Request.PAYMENT_TYPE_CASH
        and request_obj.payment_purpose == CASH_REGISTER_TRANSFER_PURPOSE
    ):
        return REQUEST_KIND_TRANSFER
    return REQUEST_KIND_EXPENSE


def _active_links(qs: QuerySet) -> QuerySet:
    rejected = ProjectInvestmentApproval.objects.filter(
        project_investment_id=OuterRef("project_investment_id"),
        decision=ProjectInvestmentApproval.DECISION_REJECTED,
    )
    return qs.filter(~Exists(rejected))


def active_link_request_ids(tenant) -> QuerySet:
    return _active_links(ProjectInvestmentRequestLink.objects.filter(tenant=tenant)).values_list(
        "request_id", flat=True
    )


def is_request_collected(request_obj: Request) -> int | None:
    """Id действующего вложения, в которое собрана заявка, или None."""
    if request_obj.pk is None:
        return None
    return (
        _active_links(ProjectInvestmentRequestLink.objects.filter(request_id=request_obj.pk))
        .order_by("-project_investment_id")
        .values_list("project_investment_id", flat=True)
        .first()
    )


def eligible_requests(*, tenant, funding_method: str) -> QuerySet:
    cfg = get_enabled_funding_config(tenant)
    if cfg is None or cfg.enabled_at is None:
        return Request.objects.none()
    qs = Request.objects.filter(
        tenant=tenant,
        status__in=_POOL_STATUSES,
        submitted_at__gte=cfg.enabled_at,
    ).exclude(id__in=active_link_request_ids(tenant))
    if funding_method == ProjectInvestment.FundingMethod.CASH:
        cash_wallet_ids = [w.id for w in cfg.funding_cash_wallets()]
        if not cash_wallet_ids:
            return Request.objects.none()
        qs = qs.filter(wallet_ref_id__in=cash_wallet_ids, payment_type__in=_CASH_POOL_PAYMENT_TYPES)
    elif funding_method == ProjectInvestment.FundingMethod.BANK_TRANSFER:
        qs = qs.filter(payment_type=Request.PAYMENT_TYPE_INVEST_TRANSFER)
    else:
        return Request.objects.none()
    return qs.order_by("submitted_at", "id")


def funding_pool_totals(requests: Sequence[Request]) -> list[dict]:
    """Итоги пула по валютам: [{"currency", "amount" (строка с 2 знаками), "count"}] в порядке появления."""
    totals: "OrderedDict[str, dict]" = OrderedDict()
    for request_obj in requests:
        bucket = totals.setdefault(
            request_obj.currency, {"currency": request_obj.currency, "amount": Decimal("0"), "count": 0}
        )
        bucket["amount"] += request_obj.amount
        bucket["count"] += 1
    return [{**bucket, "amount": str(bucket["amount"].quantize(Decimal("0.01")))} for bucket in totals.values()]


def _request_note(request_obj: Request) -> str:
    if request_kind(request_obj) == REQUEST_KIND_TRANSFER:
        return "перевод между кассами"
    text = (request_obj.description or "").strip() or (request_obj.payment_purpose or "").strip()
    return " ".join(text.split())[:_DESCRIPTION_LIMIT]


def build_default_comment(requests: Sequence[Request]) -> str:
    if not requests:
        return ""
    numbers = ", ".join(f"№{r.id}" for r in requests)
    head = f"На основании заявки {numbers}." if len(requests) == 1 else f"На основании заявок {numbers}."
    notes = []
    for r in requests:
        note = _request_note(r)
        if note:
            notes.append(f"№{r.id} — {note}")
    if not notes:
        return head
    return f"{head} {'; '.join(notes)}"


def _system_user(fallback):
    return get_user_model().objects.filter(pk=_SYSTEM_USER_PK).first() or fallback


def collect_requests_into_investments(
    *,
    tenant,
    user,
    funding_method: str,
    request_ids: list[int],
    comment: str,
) -> list[ProjectInvestment]:
    """Создаёт по вложению на каждую валюту выбранных заявок и запускает их согласование."""
    return _collect_into_investments(
        tenant=tenant,
        user=user,
        funding_method=funding_method,
        request_ids=request_ids,
        comment=comment,
        eligible_qs=lambda: eligible_requests(tenant=tenant, funding_method=funding_method),
        investment_date=lambda group: timezone.localdate(),
    )


def _payed_date(request_obj: Request):
    """Дата оплаты заявки (`payed_at` — YYYYMMDD) или None."""
    raw = request_obj.payed_at
    if not raw:
        return None
    try:
        return datetime.strptime(str(raw), "%Y%m%d").date()
    except ValueError:
        return None


MANUAL_COLLECT_IN_APPROVAL_STATUSES = (
    Request.STATUS_PROGRESS_1,
    Request.STATUS_PROGRESS_2,
    Request.STATUS_PROGRESS_3,
    Request.STATUS_PROGRESS_4,
    Request.STATUS_PROGRESS_5,
)
# Ручной сбор: заявка в любом рабочем статусе (на согласовании, согласована, оплачена).
# Собранную заявку на согласовании отклонить уже нельзя (collected_request_mutation_guard).
MANUAL_COLLECT_EXCLUDED_STATUSES = (Request.STATUS_DRAFT, Request.STATUS_REJECTED, Request.STATUS_DELETED)
_CASH_PAYMENT_TYPES = (Request.PAYMENT_TYPE_CASH, Request.PAYMENT_TYPE_INVEST_CASH)


def eligible_manual_requests(*, tenant) -> QuerySet:
    """Заявки на расход тенанта, которые можно вручную собрать во вложение (management-команда).

    В отличие от портального пула (`eligible_requests`): любой тип оплаты, любой рабочий статус
    (в т.ч. оплаченные) и без отсечки по дате включения режима. Уже собранные — исключены.
    """
    if get_enabled_funding_config(tenant) is None:
        return Request.objects.none()
    return (
        Request.objects.filter(tenant=tenant)
        .exclude(status__in=MANUAL_COLLECT_EXCLUDED_STATUSES)
        .exclude(id__in=active_link_request_ids(tenant))
        .order_by("submitted_at", "id")
    )


def default_funding_method(requests: Sequence[Request], *, cash_wallet_ids) -> str | None:
    """Способ внесения по умолчанию для ручного сбора; None — указать явно.

    Наличные заявки из инвест-кассы → «наличные» (при подтверждении приход в ту же кассу);
    безналичные → «перечисление». Наличные из обычной кассы и смесь способов — только явно:
    иначе приход в инвест-кассу не покроет расход другой кассы.
    """
    methods = set()
    for r in requests:
        if r.payment_type in _CASH_PAYMENT_TYPES:
            if r.wallet_ref_id not in cash_wallet_ids:
                return None
            methods.add(ProjectInvestment.FundingMethod.CASH)
        else:
            methods.add(ProjectInvestment.FundingMethod.BANK_TRANSFER)
    return methods.pop() if len(methods) == 1 else None


def default_investment_date(requests: Sequence[Request]) -> date:
    """Самая поздняя дата оплаты заявок; сегодня, если ни одна не оплачена."""
    dates = [d for d in (_payed_date(r) for r in requests) if d is not None]
    return max(dates) if dates else timezone.localdate()


def collect_requests_into_investments_manually(
    *,
    tenant,
    user,
    funding_method: str,
    request_ids: list[int],
    comment: str = "",
    investment_date: date | None = None,
) -> list[ProjectInvestment]:
    """Вложение (с согласованием) по любым заявкам на расход — ручной путь для пропущенных заявок.

    Создаётся так же, как сбор в портале: по вложению на валюту, связи, комментарии в заявках,
    цепочка согласования. Дата — `investment_date` или `default_investment_date` группы.
    Для способа «наличные» в режиме должна быть инвест-касса в валюте заявок: при подтверждении
    вложения в неё создаётся приход.
    """
    if funding_method not in ProjectInvestment.FundingMethod.values:
        raise ValidationError({"funding_method": f"Неизвестный способ внесения: {funding_method}."})
    if funding_method == ProjectInvestment.FundingMethod.CASH:
        cfg = get_enabled_funding_config(tenant)
        currencies = set(
            Request.objects.filter(tenant=tenant, id__in=request_ids).values_list("currency", flat=True)
        )
        missing = sorted(c for c in currencies if cfg is None or cfg.cash_wallet_for_currency(c) is None)
        if missing:
            raise ValidationError(
                {"currency": f"Нет инвест-кассы в валюте {', '.join(missing)}: вложение наличными невозможно."}
            )

    return _collect_into_investments(
        tenant=tenant,
        user=user,
        funding_method=funding_method,
        request_ids=request_ids,
        comment=comment,
        eligible_qs=lambda: eligible_manual_requests(tenant=tenant),
        investment_date=(lambda group: investment_date) if investment_date else default_investment_date,
    )


def _collect_into_investments(
    *,
    tenant,
    user,
    funding_method: str,
    request_ids: list[int],
    comment: str,
    eligible_qs: Callable[[], QuerySet],
    investment_date: Callable[[list[Request]], date],
) -> list[ProjectInvestment]:
    unique_ids = list(dict.fromkeys(int(i) for i in request_ids))
    if not unique_ids:
        raise ValidationError({"request_ids": "Выберите заявки."})

    with transaction.atomic():
        locked = list(
            Request.objects.select_for_update()
            .filter(tenant=tenant, id__in=unique_ids)
            .order_by("submitted_at", "id")
        )
        eligible_ids = set(
            eligible_qs()
            .filter(id__in=unique_ids)
            .values_list("id", flat=True)
        )
        unavailable = [i for i in unique_ids if i not in eligible_ids]
        if unavailable:
            numbers = ", ".join(f"№{i}" for i in unavailable)
            raise ValidationError({"request_ids": f"Заявки {numbers} недоступны для сбора."})

        groups: "OrderedDict[str, list[Request]]" = OrderedDict()
        for request_obj in locked:
            groups.setdefault(request_obj.currency, []).append(request_obj)

        comment_text = (comment or "").strip()
        author = _system_user(user)
        investments: list[ProjectInvestment] = []
        for currency, group in groups.items():
            investment = ProjectInvestment.objects.create(
                tenant=tenant,
                date=investment_date(group),
                amount=sum((r.amount for r in group), Decimal("0")),
                currency=currency,
                funding_method=funding_method,
                comment=comment_text or build_default_comment(group),
                confirmed=False,
                created_by=user,
            )
            ProjectInvestmentRequestLink.objects.bulk_create(
                [
                    ProjectInvestmentRequestLink(tenant=tenant, project_investment=investment, request=r)
                    for r in group
                ]
            )
            RequestComment.objects.bulk_create(
                [
                    RequestComment(
                        request=r,
                        created_by=author,
                        body=f"Заявка включена в заявку на вложение №{investment.id}.",
                    )
                    for r in group
                ]
            )
            create_approvals_for_project_investment(project_investment=investment)
            investments.append(investment)

    # Рассылка карточек согласования — после фиксации, чтобы не слать сообщения по откатившимся данным.
    for investment in investments:
        try:
            route_project_investment_approvals(project_investment=investment)
        except Exception:
            # Вложение уже создано; сбой рассылки по одному не должен оставить без карточек остальные.
            logger.exception(
                "Failed to route approvals for project investment %s collected from requests", investment.pk
            )
        # A delivered notification step may have confirmed the investment through another instance.
        investment.refresh_from_db(fields=["confirmed"])
    return investments


def paid_investment_comment(investment_id: int) -> str:
    return f"Заявка на вложение №{investment_id} выплачена: деньги на эту заявку выделены."


def comment_source_requests_on_investment_paid(*, project_investment: ProjectInvestment) -> int:
    """Пишет в заявки-основания комментарий о выплате вложения (один раз на заявку).

    Вызывается из post_save на переходе confirmed False→True (см. signals.py).
    """
    body = paid_investment_comment(project_investment.pk)
    request_ids = list(
        ProjectInvestmentRequestLink.objects.filter(project_investment_id=project_investment.pk)
        .exclude(request__comments__body=body)
        .values_list("request_id", flat=True)
    )
    if not request_ids:
        return 0
    author = _system_user(project_investment.created_by)
    RequestComment.objects.bulk_create(
        [RequestComment(request_id=request_id, created_by=author, body=body) for request_id in request_ids]
    )
    return len(request_ids)


def investment_has_cash_revenue(investment: ProjectInvestment) -> bool:
    return CashRevenue.objects.filter(
        tenant_id=investment.tenant_id, payload__project_investment_id=investment.pk
    ).exists()


# ---- защита собранной заявки (mutation guard для requests) ------------------------------------

_LOCKED_REQUEST_FIELDS = ("amount", "currency", "payment_type")
_LOCKING_STATUSES = (Request.STATUS_DELETED, Request.STATUS_REJECTED)


def _related_pk(value):
    return getattr(value, "pk", value)


def _changes_locked_fields(request_obj: Request, attrs: dict) -> bool:
    for field in _LOCKED_REQUEST_FIELDS:
        if field in attrs and attrs[field] != getattr(request_obj, field):
            return True
    if "wallet_ref" in attrs and _related_pk(attrs["wallet_ref"]) != request_obj.wallet_ref_id:
        return True
    return attrs.get("status") in _LOCKING_STATUSES


def collected_request_mutation_guard(request_obj: Request, attrs: dict) -> str | None:
    if not _changes_locked_fields(request_obj, attrs):
        return None
    investment_id = is_request_collected(request_obj)
    if investment_id is not None:
        return (
            f"Заявка входит в заявку на вложение №{investment_id}. "
            "Сначала отклоните или удалите вложение."
        )
    if attrs.get("status") == Request.STATUS_DELETED:
        # Связи с отклонёнными вложениями хранятся для истории (FK PROTECT) — удалить заявку нельзя.
        history_id = (
            ProjectInvestmentRequestLink.objects.filter(request_id=request_obj.pk)
            .order_by("-project_investment_id")
            .values_list("project_investment_id", flat=True)
            .first()
        )
        if history_id is not None:
            return (
                f"Заявка была основанием заявки на вложение №{history_id}. "
                "Сначала удалите вложение."
            )
    return None
