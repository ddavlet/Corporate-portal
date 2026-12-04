"""
Исправить способ внесения у заявок на вложение (наличные ↔ перечисление).

Для случаев, когда вложение оформили «переводом на счёт», а инвестор передал наличные
(или наоборот). Работает и для уже подтверждённых вложений:

- --to=cash: способ → «наличные»; у подтверждённого вложения создаётся приход «Вложение
  инвестора» в инвест-кассу его валюты (как при обычном подтверждении). Неподтверждённое
  получит приход само при подтверждении.
- --to=bank_transfer: способ → «перечисление»; только если прихода по вложению в кассе нет.

В заявки-основания пишется комментарий от «Системы», приход тоже от «Системы». Время прихода —
сейчас или --revenue-at (ГГГГ-ММ-ДД или ГГГГ-ММ-ДДTЧЧ:ММ, время Ташкента; дата без времени —
12:00; не в будущем и в текущем году). Если наличные могли быть уже учтены (вложение без
согласования — импорт n8n, или в кассе есть приход на ту же сумму рядом с датой вложения),
приход создаётся только с --force после проверки кассы.
Без --apply только показывает, что изменится. Повторный запуск ничего не меняет.

Examples:
    python manage.py fix_invest_funding_method --tenant=lemonhavo --ids=204,205 --to=cash
    python manage.py fix_invest_funding_method --tenant=lemonhavo --ids=204,205 --to=cash --apply
    python manage.py fix_invest_funding_method --tenant=7 --ids=204 --to=cash --revenue-at=2026-12-04 --apply
"""

from __future__ import annotations

from datetime import date, datetime, time

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.modules.investments.funding_method_fixes import (
    FundingMethodFixError,
    apply_funding_method_fixes,
    check_revenue_at,
    method_label,
    plan_funding_method_fixes,
)
from apps.modules.investments.models import ProjectInvestment
from apps.tenants.models import Tenant

_DATE_ONLY_TIME = time(12, 0)


def _resolve_tenant(ref: str) -> Tenant:
    ref = str(ref).strip()
    tenant = Tenant.objects.filter(**({"id": int(ref)} if ref.isdigit() else {"subdomain": ref})).first()
    if tenant is None:
        raise CommandError(f"Tenant {ref!r} not found.")
    return tenant


def _parse_ids(value: str) -> list[int]:
    ids: list[int] = []
    for part in str(value or "").split(","):
        part = part.strip().lstrip("#№")
        if not part:
            continue
        if not part.isdigit():
            raise CommandError(f"Неверный --ids {value!r}: ожидается «204,205».")
        ids.append(int(part))
    if not ids:
        raise CommandError("Укажите --ids: номера заявок на вложение через запятую.")
    return list(dict.fromkeys(ids))


def _parse_revenue_at(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip()
    try:
        if len(raw) == 10:
            parsed = datetime.combine(date.fromisoformat(raw), _DATE_ONLY_TIME)
        else:
            parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise CommandError(f"Неверный --revenue-at {value!r}: ожидается ГГГГ-ММ-ДД или ГГГГ-ММ-ДДTЧЧ:ММ.") from exc
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed


class Command(BaseCommand):
    help = "Исправить способ внесения у заявок на вложение (наличные ↔ перечисление). Dry-run по умолчанию."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True, help="Tenant id or subdomain.")
        parser.add_argument("--ids", required=True, help="Номера заявок на вложение через запятую: «204,205».")
        parser.add_argument(
            "--to", required=True, choices=ProjectInvestment.FundingMethod.values, help="cash или bank_transfer."
        )
        parser.add_argument(
            "--revenue-at",
            help="Время прихода в инвест-кассу: ГГГГ-ММ-ДД (12:00) или ГГГГ-ММ-ДДTЧЧ:ММ; по умолчанию — сейчас.",
        )
        parser.add_argument(
            "--force", action="store_true", help="Создать приход, несмотря на признаки возможного дубля."
        )
        parser.add_argument("--apply", action="store_true", help="Записать изменения.")

    def handle(self, *args, **options):
        tenant = _resolve_tenant(options["tenant"])
        ids = _parse_ids(options["ids"])
        new_method = options["to"]
        revenue_at = _parse_revenue_at(options.get("revenue_at"))
        apply_changes: bool = options["apply"]

        try:
            check_revenue_at(revenue_at)
            fixes = plan_funding_method_fixes(tenant=tenant, ids=ids, new_method=new_method)
        except FundingMethodFixError as exc:
            raise CommandError(str(exc)) from exc

        when = timezone.localtime(revenue_at).strftime("%Y-%m-%d %H:%M") if revenue_at else "сейчас"
        self.stdout.write(self.style.SUCCESS(
            f"[{tenant.subdomain}] {'Исправляю' if apply_changes else 'Будет исправлено'}: "
            f"способ внесения → {method_label(new_method)}"
        ))
        for fix in fixes:
            head = (
                f"- №{fix.id}: {fix.amount} {fix.currency}, "
                f"{'подтверждено' if fix.confirmed else 'не подтверждено'}, "
                f"{method_label(fix.old_method)} → {method_label(fix.new_method)}"
            )
            if fix.is_noop:
                self.stdout.write(f"{head}: уже так, нечего менять")
                continue
            self.stdout.write(head)
            if fix.create_revenue:
                self.stdout.write(self.style.WARNING(
                    f"  Приход {fix.amount} {fix.currency} в инвест-кассу «{fix.cash_wallet_label}», время {when}."
                ))
                for warning in fix.warnings:
                    self.stdout.write(self.style.ERROR(f"  Возможный дубль: {warning}."))
            elif fix.new_method == ProjectInvestment.FundingMethod.CASH and not fix.confirmed:
                self.stdout.write("  Приход в инвест-кассу появится при подтверждении вложения.")
            if fix.request_ids:
                numbers = ", ".join(f"№{i}" for i in fix.request_ids)
                self.stdout.write(f"  Комментарий в заявки: {numbers}")

        if all(fix.is_noop for fix in fixes):
            self.stdout.write("Нечего менять.")
            return
        risky = [fix for fix in fixes if fix.create_revenue and fix.warnings]
        if risky and not options["force"]:
            self.stdout.write(self.style.ERROR(
                "Есть признаки, что наличные уже учтены в кассе: проверьте и, если дубля нет, добавьте --force."
            ))
        if not apply_changes:
            self.stdout.write("Dry-run: ничего не записано. Добавьте --apply.")
            return

        try:
            results = apply_funding_method_fixes(
                tenant=tenant, ids=ids, new_method=new_method, revenue_at=revenue_at, force=options["force"]
            )
        except FundingMethodFixError as exc:
            raise CommandError(str(exc)) from exc
        for fix, revenue in results:
            if fix.is_noop:
                continue
            line = f"№{fix.id}: способ — {method_label(fix.new_method)}"
            if revenue is not None:
                line += f"; приход id {revenue.id} в «{fix.cash_wallet_label}»"
            self.stdout.write(self.style.SUCCESS(line))
