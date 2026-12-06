"""Отключить доступ уволенного сотрудника. Ничего не удаляет.

С --apply:
- user.is_active = False — портал отклоняет его JWT (SimpleJWT проверяет is_active),
  вход по паролю и OTP перестаёт работать;
- все TenantMembership.is_active = False — вход через Telegram (OIDC, Login Widget,
  WebApp, OTP) ищет только активных участников компании;
- telegram_chat_id / telegram_from_id очищаются — бот перестаёт узнавать человека
  (resolve_user_by_telegram_id не смотрит на is_active). Старые значения печатаются
  в отчёте, чтобы при ошибке их можно было вернуть;
- его публичные ссылки на график выплат инвестиций выключаются (is_active=False).

--apply отказывается что-либо менять, пока на человеке висят ожидающие согласования
(заявки, выплаты инвестиций, вложения в проекты) или он ответственный за уведомления о
выплатах: кнопки уже отправленных карточек проверяют Telegram-ID из строки согласования,
а не is_active, а без Telegram у ответственного кнопку «Создать заявку» может нажать любой.

Роли, шаги согласования, получатели уведомлений и история не трогаются: команда только
перечисляет связанные записи, а лишнее владелец снимает в настройках портала.

Без --apply печатает только отчёт.

Примеры:
    python manage.py deactivate_user --user=s.sultanov
    python manage.py deactivate_user --user=s.sultanov --apply
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from apps.tenants.models import TenantMembership, TenantUserRole

User = get_user_model()


def related_record_counts(user) -> list[tuple[str, int]]:
    """Every model row that points at `user` (FK or M2M), as (label, count), non-zero only."""
    counts: dict[str, int] = {}
    # include_hidden: FKs declared with related_name="+" are skipped by _meta.related_objects.
    for rel in User._meta.get_fields(include_hidden=True):
        if not (rel.is_relation and rel.auto_created and not rel.concrete):
            continue
        model = rel.related_model
        if model._meta.auto_created:  # implicit M2M through tables (groups, user_permissions, ...)
            continue
        label = f"{model._meta.db_table}.{rel.field.name}"
        # _base_manager: default managers may hide rows (e.g. Request excludes deleted ones).
        count = model._base_manager.filter(**{rel.field.name: user}).count()
        if count:
            counts[label] = count  # same table+column via an unmanaged model collapses into one line
    for m2m in ("groups", "user_permissions"):
        count = getattr(user, m2m).count()
        if count:
            counts[f"accounts_user.{m2m}"] = count
    return sorted(counts.items())


def pending_approval_labels(user) -> list[str]:
    from apps.modules.requests.models import Approval, Request

    rows = (
        Approval.objects.filter(approver_user=user, decision=Approval.DECISION_PENDING)
        .exclude(request__status__in=[Request.STATUS_DELETED, Request.STATUS_REJECTED, Request.STATUS_PAYED])
        .select_related("request__tenant")
        .order_by("request_id", "step")
    )
    return [f"заявка #{a.request_id} ({a.request.tenant.subdomain}), шаг {a.step} ({a.step_type})" for a in rows]


def apply_blockers(user) -> list[str]:
    """Things that must be reassigned in the portal before access is cut off.

    Telegram approval callbacks match the presser against ids stored on the approval row and do
    not look at user.is_active, so an already-sent pending card stays clickable after deactivation.
    InvestNotificationConfig lets anyone press "Создать заявку" once the responsible user has no
    telegram_chat_id — clearing it would widen access instead of narrowing it.
    """
    from apps.modules.investments.models import (
        InvestmentReturnApproval,
        InvestNotificationConfig,
        ProjectInvestmentApproval,
    )

    blockers = [f"ожидает решения: {label}" for label in pending_approval_labels(user)]
    for row in InvestmentReturnApproval.objects.filter(
        approver_user=user, decision=InvestmentReturnApproval.DECISION_PENDING
    ).select_related("tenant"):
        blockers.append(f"ожидает решения: согласование выплаты инвестиций id {row.pk} ({row.tenant.subdomain})")
    for row in ProjectInvestmentApproval.objects.filter(
        approver_user=user, decision=ProjectInvestmentApproval.DECISION_PENDING
    ).select_related("tenant"):
        blockers.append(f"ожидает решения: согласование вложения в проект id {row.pk} ({row.tenant.subdomain})")
    for cfg in InvestNotificationConfig.objects.filter(responsible_user=user).select_related("tenant"):
        blockers.append(f"ответственный за уведомления о выплатах инвестиций ({cfg.tenant.subdomain})")
    return blockers


class Command(BaseCommand):
    help = "Deactivate a dismissed employee: is_active, tenant memberships, Telegram binding. Deletes nothing."

    def add_arguments(self, parser):
        parser.add_argument("--user", type=str, required=True, help="Login username (or email).")
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write changes. Without this flag the command only prints a report.",
        )

    def handle(self, *args, **options):
        apply_changes: bool = options["apply"]
        try:
            user = User.objects.get(Q(username=options["user"]) | Q(email__iexact=options["user"]))
        except User.DoesNotExist as exc:
            raise CommandError(f"User '{options['user']}' not found (matched by username or email).") from exc
        except User.MultipleObjectsReturned as exc:
            raise CommandError(f"Multiple users match '{options['user']}' — pass the exact username.") from exc

        if user.is_superuser:
            raise CommandError(f"{user.username} — суперпользователь; отключайте его вручную.")

        memberships = list(
            TenantMembership.objects.filter(user=user).select_related("tenant").order_by("tenant__subdomain")
        )
        roles = list(TenantUserRole.objects.filter(user=user).select_related("tenant").order_by("tenant__subdomain"))

        self.stdout.write(f"Пользователь: {user.username} (id {user.pk}) {user.full_name or ''}".rstrip())
        self.stdout.write(f"  is_active: {user.is_active}")
        self.stdout.write(f"  telegram_chat_id: {user.telegram_chat_id}, telegram_from_id: {user.telegram_from_id}")
        self.stdout.write(f"  членство в компаниях ({len(memberships)}):")
        for m in memberships:
            self.stdout.write(f"    {m.tenant.subdomain}: {'активно' if m.is_active else 'неактивно'}")
        self.stdout.write(f"  роли ({len(roles)}): " + ", ".join(f"{r.tenant.subdomain}:{r.role}" for r in roles))

        from apps.modules.investments.models import InvestPayoutScheduleShareLink

        share_links = InvestPayoutScheduleShareLink.objects.filter(created_by=user, is_active=True)
        self.stdout.write(f"Активных публичных ссылок на график выплат, созданных им: {share_links.count()}")

        blockers = apply_blockers(user)
        if blockers:
            self.stdout.write(
                self.style.WARNING(f"Сначала переназначьте или отмените в портале ({len(blockers)}):")
            )
            for label in blockers:
                self.stdout.write(f"  ! {label}")
        else:
            self.stdout.write("Ожидающих его решения согласований и ответственности за уведомления нет.")

        self.stdout.write("Связанные записи (не меняются):")
        for label, count in related_record_counts(user):
            self.stdout.write(f"  {label}: {count}")

        if not apply_changes:
            self.stdout.write(self.style.WARNING("Dry run complete — re-run with --apply to write."))
            return
        if blockers:
            raise CommandError("Ничего не изменено: сначала уберите пункты, отмеченные «!».")

        old_chat_id, old_from_id = user.telegram_chat_id, user.telegram_from_id
        with transaction.atomic():
            locked = User.objects.select_for_update().get(pk=user.pk)
            old_chat_id, old_from_id = locked.telegram_chat_id, locked.telegram_from_id
            locked.is_active = False
            locked.telegram_chat_id = None
            locked.telegram_from_id = None
            locked.save(update_fields=["is_active", "telegram_chat_id", "telegram_from_id"])
            deactivated = TenantMembership.objects.filter(user=user, is_active=True).update(is_active=False)
            links_off = share_links.update(is_active=False)

        self.stdout.write(
            self.style.SUCCESS(
                f"Отключён: {user.username}. is_active=False, членств отключено: {deactivated}, "
                f"ссылок на график выплат отключено: {links_off}, "
                f"Telegram отвязан (был chat_id={old_chat_id}, from_id={old_from_id})."
            )
        )
