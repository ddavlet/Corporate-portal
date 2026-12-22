import dataclasses
import json
import logging
from decimal import Decimal, InvalidOperation

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Prefetch
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.modules.investments.approval_card_flow import FLOWS_BY_MODEL
from apps.modules.investments.approval_resend_services import (
    resend_invest_return_approval_card,
    resend_project_investment_approval_card,
)
from apps.modules.investments.approval_services import (
    InvestmentApprovalDecisionAlreadyMade,
    confirm_invest_return_approval_by_id,
    create_approvals_for_invest_return,
    deactivate_investment_return_approval_buttons,
    route_invest_return_approvals,
)
from apps.modules.investments.funding import (
    apply_funding_config,
    get_enabled_funding_config,
    has_active_project_approval_chain,
)
from apps.modules.investments.funding_pool import (
    collect_requests_into_investments,
    eligible_requests,
    funding_pool_totals,
    investment_has_cash_revenue,
)
from apps.modules.investments.models import (
    InvestmentFundingConfig,
    InvestmentApprovalConfig,
    InvestmentApprovalConfigStep,
    InvestmentApprovalConfigStepApprover,
    InvestmentFormConfig,
    InvestmentProjectApprovalConfig,
    InvestmentProjectApprovalConfigStep,
    InvestmentProjectApprovalConfigStepApprover,
    InvestmentReturnApproval,
    InvestNotificationConfig,
    InvestPayoutSchedule,
    InvestPayoutScheduleShareLink,
    InvestReturn,
    ProjectInvestment,
    ProjectInvestmentApproval,
    ProjectInvestmentRequestLink,
)
from apps.modules.investments.project_investment_approval_services import (
    InvestmentProjectApprovalDecisionAlreadyMade,
    confirm_project_investment_approval_by_id,
    create_approvals_for_project_investment,
    deactivate_project_investment_approval_buttons,
    route_project_investment_approvals,
)
from apps.modules.investments.telegram_binders import adopt_pressed_resend
from apps.modules.telegram_approvals.models import TelegramMessage
from apps.tenants.actor_access import ensure_active_tenant_actor
from apps.modules.investments.serializers import (
    InvestmentApprovalConfigReadSerializer,
    InvestmentApprovalConfigSerializer,
    InvestmentApprovalConfigStepApproverReadSerializer,
    InvestmentApprovalConfigStepReadSerializer,
    InvestmentApprovalDecisionSerializer,
    InvestmentApprovalWebhookSerializer,
    InvestmentFormConfigReadSerializer,
    InvestmentFormConfigSerializer,
    InvestmentFundingConfigSerializer,
    InvestmentProjectApprovalConfigReadSerializer,
    InvestmentProjectApprovalConfigSerializer,
    InvestmentProjectApprovalConfigStepApproverReadSerializer,
    InvestmentProjectApprovalConfigStepReadSerializer,
    InvestmentReturnApprovalReadSerializer,
    InvestNotificationConfigSerializer,
    InvestPayoutScheduleSerializer,
    InvestPayoutScheduleShareLinkSerializer,
    InvestReturnSerializer,
    PublicInvestPayoutScheduleShareViewSerializer,
    ProjectInvestmentApprovalReadSerializer,
    ProjectInvestmentSerializer,
    ProjectInvestmentWithEquivalentsSerializer,
    FundingCollectPayloadSerializer,
    FundingPoolRequestSerializer,
)
from apps.common.pagination import PortalCursorPagination
from apps.common.query_params import parse_bool_query, parse_date_query
from apps.common.viewsets import NoPortalPaginationMixin, PortalListViewSetMixin
from apps.modules.telegram_approvals.services import ensure_callback_identity
from apps.tenants.models import TenantMembership, TenantUserRole
from apps.tenants.permissions import HasEffectiveModuleAccess, IsTenantAdmin, IsTenantAdminForRecordEdit

from apps.modules.investments.investor_report import (
    InvestorReportError,
    ReportSettings,
    build_investor_report,
    report_metrics,
)
from apps.modules.investments.investor_report_formatter import format_investor_report
from apps.modules.investments.investor_report_jobs import group_recipient_id, send_report
from apps.modules.investments.models import InvestReportConfig, InvestReportDispatch
from apps.modules.investments.serializers import InvestReportConfigWriteSerializer, InvestReportPreviewQuerySerializer
from apps.modules.investments.services import (
    get_report_config_payload,
    list_report_dispatches_payload,
    report_dispatch_payload,
    save_report_config,
    tashkent_today,
)
from apps.tenants.permissions import IsTenantAdminOrDirector, IsTenantModuleEnabled


logger = logging.getLogger(__name__)


class _InvestmentsTenantViewSet(PortalListViewSetMixin, viewsets.ModelViewSet):
    module_key = "investments"
    permission_classes = [IsAuthenticated, HasEffectiveModuleAccess]
    pagination_class = PortalCursorPagination
    ordering_fields = ["id", "created_at"]
    ordering = ["-id"]

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        if not tenant:
            return self.queryset.none()
        return self.queryset.filter(tenant=tenant).order_by("-id")

    def perform_create(self, serializer):
        serializer.save(tenant=self.request.tenant, created_by=self.request.user)


class _EditableInvestmentsTenantViewSet(_InvestmentsTenantViewSet):
    """Investments record viewsets where editing/deleting existing rows is admin-only.

    Reads stay open to module roles (e.g. investor) and create flows are unchanged;
    only update/partial_update/destroy require a tenant admin.
    """

    permission_classes = [IsAuthenticated, HasEffectiveModuleAccess, IsTenantAdminForRecordEdit]


class _ReadOnlyInvestmentsTenantViewSet(NoPortalPaginationMixin, viewsets.ReadOnlyModelViewSet):
    """Список строк таблицы модуля «Инвестиции» для админ-просмотра (без изменений через API)."""

    module_key = "investments"
    permission_classes = [IsAuthenticated, HasEffectiveModuleAccess]

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        if not tenant:
            return self.queryset.none()
        return self.queryset.filter(tenant=tenant)


class InvestmentFormConfigReadViewSet(_ReadOnlyInvestmentsTenantViewSet):
    serializer_class = InvestmentFormConfigReadSerializer
    queryset = InvestmentFormConfig.objects.all()


class InvestmentApprovalConfigReadViewSet(_ReadOnlyInvestmentsTenantViewSet):
    serializer_class = InvestmentApprovalConfigReadSerializer
    queryset = InvestmentApprovalConfig.objects.all()


class InvestmentApprovalConfigStepReadViewSet(_ReadOnlyInvestmentsTenantViewSet):
    serializer_class = InvestmentApprovalConfigStepReadSerializer
    queryset = InvestmentApprovalConfigStep.objects.select_related("config")

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        if not tenant:
            return InvestmentApprovalConfigStep.objects.none()
        return InvestmentApprovalConfigStep.objects.filter(config__tenant=tenant).select_related("config")


class InvestmentApprovalConfigStepApproverReadViewSet(_ReadOnlyInvestmentsTenantViewSet):
    serializer_class = InvestmentApprovalConfigStepApproverReadSerializer
    queryset = InvestmentApprovalConfigStepApprover.objects.select_related("step__config")

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        if not tenant:
            return InvestmentApprovalConfigStepApprover.objects.none()
        return InvestmentApprovalConfigStepApprover.objects.filter(step__config__tenant=tenant).select_related(
            "step", "step__config", "approver_user"
        )


class InvestmentReturnApprovalReadViewSet(_ReadOnlyInvestmentsTenantViewSet):
    serializer_class = InvestmentReturnApprovalReadSerializer
    queryset = InvestmentReturnApproval.objects.select_related(
        "invest_return", "invest_return__tenant", "approver_user", "telegram_message"
    )

    def get_queryset(self):
        qs = super().get_queryset()
        invest_return_id = (self.request.query_params.get("invest_return") or "").strip()
        if invest_return_id.isdigit():
            qs = qs.filter(invest_return_id=int(invest_return_id))
        return qs.order_by("step", "id")


class InvestmentProjectApprovalConfigReadViewSet(_ReadOnlyInvestmentsTenantViewSet):
    serializer_class = InvestmentProjectApprovalConfigReadSerializer
    queryset = InvestmentProjectApprovalConfig.objects.all()


class InvestmentProjectApprovalConfigStepReadViewSet(_ReadOnlyInvestmentsTenantViewSet):
    serializer_class = InvestmentProjectApprovalConfigStepReadSerializer
    queryset = InvestmentProjectApprovalConfigStep.objects.select_related("config")

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        if not tenant:
            return InvestmentProjectApprovalConfigStep.objects.none()
        return InvestmentProjectApprovalConfigStep.objects.filter(config__tenant=tenant).select_related("config")


class InvestmentProjectApprovalConfigStepApproverReadViewSet(_ReadOnlyInvestmentsTenantViewSet):
    serializer_class = InvestmentProjectApprovalConfigStepApproverReadSerializer
    queryset = InvestmentProjectApprovalConfigStepApprover.objects.select_related("step__config")

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        if not tenant:
            return InvestmentProjectApprovalConfigStepApprover.objects.none()
        return InvestmentProjectApprovalConfigStepApprover.objects.filter(step__config__tenant=tenant).select_related(
            "step", "step__config", "approver_user"
        )


class ProjectInvestmentApprovalReadViewSet(_ReadOnlyInvestmentsTenantViewSet):
    serializer_class = ProjectInvestmentApprovalReadSerializer
    queryset = ProjectInvestmentApproval.objects.select_related(
        "project_investment", "project_investment__tenant", "approver_user", "telegram_message"
    )

    def get_queryset(self):
        qs = super().get_queryset()
        project_investment_id = (self.request.query_params.get("project_investment") or "").strip()
        if project_investment_id.isdigit():
            qs = qs.filter(project_investment_id=int(project_investment_id))
        return qs.order_by("step", "id")


class InvestReturnViewSet(_EditableInvestmentsTenantViewSet):
    serializer_class = InvestReturnSerializer
    queryset = InvestReturn.objects.all()

    def get_queryset(self):
        qs = super().get_queryset()
        unlinked = parse_bool_query(self.request, "unlinked")
        if unlinked is True:
            qs = qs.filter(payout_schedule__isnull=True)
        return qs

    def perform_create(self, serializer):
        obj = serializer.save(tenant=self.request.tenant, created_by=self.request.user)
        create_approvals_for_invest_return(invest_return=obj)
        route_invest_return_approvals(invest_return=obj)
        # A delivered notification step may have confirmed the record through another instance.
        obj.refresh_from_db(fields=["confirmed"])


class InvestPayoutScheduleViewSet(_EditableInvestmentsTenantViewSet):
    serializer_class = InvestPayoutScheduleSerializer
    queryset = InvestPayoutSchedule.objects.all()
    ordering_fields = ["payout_date", "amount", "id", "is_paid"]
    ordering = ["-payout_date", "-id"]

    def get_queryset(self):
        qs = super().get_queryset()
        is_paid = parse_bool_query(self.request, "is_paid")
        if is_paid is True:
            qs = qs.filter(is_paid=True)
        elif is_paid is False:
            qs = qs.filter(is_paid=False)
        payout_from = parse_date_query(self.request, "payout_from")
        payout_to = parse_date_query(self.request, "payout_to")
        if payout_from:
            qs = qs.filter(payout_date__gte=payout_from)
        if payout_to:
            qs = qs.filter(payout_date__lte=payout_to)
        return qs.order_by("-payout_date", "-id")


FUNDING_MODE_DISABLED_MESSAGE = "Инвестиционный режим выключен."
MANUAL_INVESTMENT_FORBIDDEN_MESSAGE = (
    "Инвестиционный режим включён: заявки на вложение создаются только через «Собрать по заявкам»."
)
INVESTMENT_WITH_CASH_REVENUE_DELETE_MESSAGE = "По вложению уже создан приход в кассу — удалить нельзя."
CONFIRMED_COLLECTED_INVESTMENT_DELETE_MESSAGE = "Подтверждённое вложение по заявкам удалить нельзя."


def _funding_pool_group(requests_qs) -> dict:
    rows = list(requests_qs)
    return {"requests": FundingPoolRequestSerializer(rows, many=True).data, "totals": funding_pool_totals(rows)}


class ProjectInvestmentViewSet(_EditableInvestmentsTenantViewSet):
    serializer_class = ProjectInvestmentWithEquivalentsSerializer
    queryset = ProjectInvestment.objects.all()

    def get_queryset(self):
        qs = super().get_queryset().prefetch_related(
            Prefetch("request_links", queryset=ProjectInvestmentRequestLink.objects.select_related("request"))
        )
        source_request = (self.request.query_params.get("source_request") or "").strip()
        if source_request.isdigit():
            qs = qs.filter(request_links__request_id=int(source_request)).distinct()
        return qs

    def perform_create(self, serializer):
        # При включённом инвестиционном режиме вложения создаются только сбором по заявкам (from-requests).
        if get_enabled_funding_config(self.request.tenant) is not None:
            raise ValidationError({"detail": MANUAL_INVESTMENT_FORBIDDEN_MESSAGE})
        obj = serializer.save(tenant=self.request.tenant, created_by=self.request.user)
        create_approvals_for_project_investment(project_investment=obj)
        route_project_investment_approvals(project_investment=obj)
        obj.refresh_from_db(fields=["confirmed"])

    def perform_destroy(self, instance):
        # Иначе заявки вернутся в пул, и повторный сбор даст второй приход в кассу.
        if investment_has_cash_revenue(instance):
            raise ValidationError({"detail": INVESTMENT_WITH_CASH_REVENUE_DELETE_MESSAGE})
        # Подтверждённое вложение по заявкам (любой способ внесения) — факт внесения денег:
        # удаление вернуло бы оплаченные заявки в пул.
        if instance.confirmed and instance.request_links.exists():
            raise ValidationError({"detail": CONFIRMED_COLLECTED_INVESTMENT_DELETE_MESSAGE})
        super().perform_destroy(instance)

    def _require_funding_mode(self):
        if get_enabled_funding_config(self.request.tenant) is None:
            raise PermissionDenied(FUNDING_MODE_DISABLED_MESSAGE)

    @action(detail=False, methods=["get"], url_path="funding-pool")
    def funding_pool(self, request):
        self._require_funding_mode()
        tenant = request.tenant
        return Response(
            {
                "cash": _funding_pool_group(
                    eligible_requests(tenant=tenant, funding_method=ProjectInvestment.FundingMethod.CASH)
                ),
                "bank_transfer": _funding_pool_group(
                    eligible_requests(tenant=tenant, funding_method=ProjectInvestment.FundingMethod.BANK_TRANSFER)
                ),
                "approval_chain_ok": has_active_project_approval_chain(tenant),
            }
        )

    @action(detail=False, methods=["post"], url_path="from-requests")
    def from_requests(self, request):
        self._require_funding_mode()
        payload = FundingCollectPayloadSerializer(data=request.data, context=self.get_serializer_context())
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        investments = collect_requests_into_investments(
            tenant=request.tenant,
            user=request.user,
            funding_method=data["funding_method"],
            request_ids=data["request_ids"],
            comment=data.get("comment", ""),
        )
        body = ProjectInvestmentSerializer(investments, many=True, context=self.get_serializer_context()).data
        return Response({"investments": body}, status=status.HTTP_201_CREATED)


class InvestCompanyDeprecatedStubViewSet(viewsets.ViewSet):
    """DEPRECATED: удаляется на этапе 2 вместе с моделью компаний инвестиций.

    Компании внутри тенанта больше не используются. Заглушка отдаёт пустую cursor-страницу,
    чтобы открытые вкладки со старым бандлом (общий Promise.all на странице инвестиций) не падали.
    Запись не поддерживается (405).
    """

    module_key = "investments"
    permission_classes = [IsAuthenticated, HasEffectiveModuleAccess]
    http_method_names = ["get", "head", "options"]

    def list(self, request):
        return Response({"next": None, "previous": None, "results": []})

    def retrieve(self, request, pk=None):
        raise NotFound()


class InvestPayoutScheduleShareLinkViewSet(_InvestmentsTenantViewSet):
    serializer_class = InvestPayoutScheduleShareLinkSerializer
    queryset = InvestPayoutScheduleShareLink.objects.all()
    http_method_names = ["get", "post", "delete", "head", "options"]

    def get_queryset(self):
        qs = super().get_queryset()
        return qs.filter(is_active=True)

    def perform_destroy(self, instance):
        instance.is_active = False
        instance.save(update_fields=["is_active"])


class PublicInvestPayoutScheduleByTokenView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, token: str):
        link = (
            InvestPayoutScheduleShareLink.objects.filter(token=token, is_active=True)
            .select_related("tenant")
            .first()
        )
        # DEPRECATED company scope: a legacy link limited to one company must not widen
        # to the whole tenant schedule, so it is treated as missing (fail-closed).
        if not link or link.company_id is not None:
            return Response({"detail": "Link not found."}, status=status.HTTP_404_NOT_FOUND)

        qs = InvestPayoutSchedule.objects.filter(tenant=link.tenant)
        if link.paid_filter == InvestPayoutScheduleShareLink.PaidFilter.PAID:
            qs = qs.filter(is_paid=True)
        elif link.paid_filter == InvestPayoutScheduleShareLink.PaidFilter.UNPAID:
            qs = qs.filter(is_paid=False)

        rows = [
            {
                "id": row.id,
                "payout_date": row.payout_date,
                "amount": row.amount,
                "is_paid": row.is_paid,
                "payment_amount": row.payment_amount,
                "comment": row.comment,
                "currency": row.currency,
            }
            for row in qs.order_by("payout_date", "id")
        ]
        return Response(
            {
                "filters": {
                    "tenant_name": link.tenant.name,
                    "paid_filter": link.paid_filter,
                },
                "rows": PublicInvestPayoutScheduleShareViewSerializer(rows, many=True).data,
            }
        )


class InvestmentFormConfigView(APIView):
    permission_classes = [IsAuthenticated, HasEffectiveModuleAccess]
    module_key = "investments"

    @staticmethod
    def _all_return_type_values() -> list[str]:
        return [c[0] for c in InvestReturn.ReturnType.choices]

    def _payload(self, tenant):
        cfg = InvestmentFormConfig.objects.filter(tenant=tenant).first()
        choices_payload = [{"value": c[0], "label": str(c[1])} for c in InvestReturn.ReturnType.choices]
        all_values = self._all_return_type_values()
        if not cfg:
            return {
                "allowed_return_types": all_values,
                "return_type_choices": choices_payload,
            }
        allowed = list(cfg.allowed_return_types or [])
        if not allowed:
            allowed = all_values
        return {
            "allowed_return_types": allowed,
            "return_type_choices": choices_payload,
        }

    def get(self, request):
        self.check_permissions(request)
        return Response(self._payload(request.tenant))

    def put(self, request):
        self.check_permissions(request)
        serializer = InvestmentFormConfigSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        InvestmentFormConfig.objects.update_or_create(
            tenant=request.tenant,
            defaults={
                "allowed_return_types": list(payload["allowed_return_types"]),
            },
        )
        return Response(self._payload(request.tenant))


class InvestmentFundingConfigView(APIView):
    permission_classes = [IsAuthenticated, HasEffectiveModuleAccess]
    module_key = "investments"

    def get_permissions(self):
        permissions = super().get_permissions()
        # Читают все с доступом к модулю; менять режим — только администратор тенанта.
        if self.request is not None and self.request.method == "PUT":
            permissions.append(IsTenantAdmin())
        return permissions

    def _payload(self, tenant):
        cfg = InvestmentFundingConfig.objects.filter(tenant=tenant).select_related("cash_wallet").first()
        return {
            "is_enabled": bool(cfg and cfg.is_enabled),
            "cash_wallet_id": cfg.cash_wallet_id if cfg else None,
            "bank_wallet_id": cfg.bank_wallet_id if cfg else None,
            "enabled_at": cfg.enabled_at if cfg else None,
            "has_project_approval_chain": has_active_project_approval_chain(tenant),
            "cash_wallet_currency": cfg.cash_wallet.currency if cfg and cfg.cash_wallet else None,
            "extra_cash_wallet_ids": (
                list(cfg.extra_cash_wallet_links.order_by("id").values_list("wallet_id", flat=True)) if cfg else []
            ),
        }

    def get(self, request):
        self.check_permissions(request)
        return Response(self._payload(request.tenant))

    def put(self, request):
        self.check_permissions(request)
        tenant = request.tenant
        serializer = InvestmentFundingConfigSerializer(data=request.data, context={"tenant": tenant})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        # Цепочка согласования обязательна только для включения режима (выкл→вкл); сохранение уже
        # включённого режима и выключение не блокируются, даже если цепочку отключили позже.
        stored_enabled = InvestmentFundingConfig.objects.filter(tenant=tenant, is_enabled=True).exists()
        if data["is_enabled"] and not stored_enabled and not has_active_project_approval_chain(tenant):
            raise ValidationError({"detail": "Сначала настройте согласование заявок на вложение."})
        apply_funding_config(
            tenant=tenant,
            user=request.user,
            is_enabled=data["is_enabled"],
            cash_wallet=data["cash_wallet"],
            bank_wallet=data["bank_wallet"],
            extra_cash_wallets=data["extra_cash_wallets"],
        )
        return Response(self._payload(tenant))


class InvestNotificationConfigView(APIView):
    module_key = "investments"

    def get_permissions(self):
        # Any module user may read the config; only tenant admins/directors may change who
        # receives payout reminders and where.
        if self.request.method == "PUT":
            return [IsAuthenticated(), HasEffectiveModuleAccess(), IsTenantAdminOrDirector()]
        return [IsAuthenticated(), HasEffectiveModuleAccess()]

    def _payload(self, tenant):
        cfg = InvestNotificationConfig.objects.filter(tenant=tenant).select_related("responsible_user", "telegram_chat").first()
        User = get_user_model()
        member_ids = TenantMembership.objects.filter(tenant=tenant, is_active=True).values_list("user_id", flat=True)
        candidates = list(
            User.objects.filter(id__in=member_ids, is_active=True)
            .order_by("username")
            .values("id", "username", "full_name")
        )
        approver_candidates = [
            {"id": u["id"], "label": (u["full_name"] or u["username"]).strip(), "username": u["username"]}
            for u in candidates
        ]
        meta = InvestNotificationConfig._meta
        if not cfg:
            return {
                "is_active": False,
                "days_before": meta.get_field("days_before").default,
                "overdue_notify_every_days": meta.get_field("overdue_notify_every_days").default,
                "notify_hour": meta.get_field("notify_hour").default,
                "responsible_user_id": None,
                "responsible_user_name": "",
                "telegram_chat_id": None,
                "approver_candidates": approver_candidates,
            }
        user = cfg.responsible_user
        return {
            "is_active": cfg.is_active,
            "days_before": cfg.days_before,
            "overdue_notify_every_days": cfg.overdue_notify_every_days,
            "notify_hour": cfg.notify_hour,
            "responsible_user_id": user.pk,
            "responsible_user_name": (getattr(user, "full_name", "") or user.username or "").strip(),
            "telegram_chat_id": cfg.telegram_chat_id,
            "approver_candidates": approver_candidates,
        }

    def get(self, request):
        self.check_permissions(request)
        return Response(self._payload(request.tenant))

    def put(self, request):
        self.check_permissions(request)
        serializer = InvestNotificationConfigSerializer(data=request.data, context={"tenant": request.tenant})
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        User = get_user_model()
        # Scope to active members of THIS tenant: the responsible user receives Telegram
        # notifications containing payout amounts, so a foreign user must never be assignable.
        is_member = TenantMembership.objects.filter(
            tenant=request.tenant,
            user_id=payload["responsible_user_id"],
            is_active=True,
        ).exists()
        if not is_member:
            raise ValidationError({"responsible_user_id": "User is not an active member of this tenant."})
        try:
            user = User.objects.get(pk=payload["responsible_user_id"])
        except User.DoesNotExist:
            raise ValidationError({"responsible_user_id": "User not found."})
        InvestNotificationConfig.objects.update_or_create(
            tenant=request.tenant,
            defaults={
                "responsible_user": user,
                "days_before": payload["days_before"],
                "overdue_notify_every_days": payload["overdue_notify_every_days"],
                "notify_hour": payload["notify_hour"],
                "is_active": payload["is_active"],
                "telegram_chat_id": payload.get("telegram_chat_id") or None,
            },
        )
        return Response(self._payload(request.tenant))


class InvestPayoutScheduleCreateReturnView(APIView):
    """Web action: create a (possibly partial) InvestReturn for a payout schedule.

    Uses the same atomic helper as the Telegram callback, locking the schedule so concurrent
    presses (web tab or Telegram tap) converge on the outstanding remainder — no over-creation.
    An optional ``amount`` records a partial payout; omitting it bills the full remainder.
    """

    permission_classes = [IsAuthenticated, HasEffectiveModuleAccess]
    module_key = "investments"

    def post(self, request, schedule_id: int):
        self.check_permissions(request)
        from apps.modules.investments.notification_services import create_return_for_schedule

        schedule = (
            InvestPayoutSchedule.objects
            .select_related("tenant")
            .filter(pk=schedule_id, tenant=request.tenant)
            .first()
        )
        if schedule is None:
            return Response({"detail": "Schedule not found."}, status=status.HTTP_404_NOT_FOUND)
        # Optional partial amount; defaults to the full outstanding remainder when omitted.
        raw_amount = request.data.get("amount", None)
        amount = None
        if raw_amount not in (None, ""):
            try:
                amount = Decimal(str(raw_amount))
            except (InvalidOperation, ValueError, TypeError):
                raise ValidationError({"amount": "Некорректная сумма."})
        with transaction.atomic():
            invest_return, was_created, note = create_return_for_schedule(
                schedule=schedule, created_by=request.user, amount=amount,
            )
        return Response(
            {"detail": note, "return_id": invest_return.pk if invest_return else None},
            status=status.HTTP_201_CREATED if was_created else status.HTTP_200_OK,
        )


class InvestPayoutScheduleMarkPaidView(APIView):
    """Manually close a payout schedule, regardless of how much has actually been paid.

    This is a deliberate soft close: it works even when the schedule is under-paid (e.g. the
    company paid less than planned) and, via ``closed_manually``, is not reopened when linked
    payouts later change. ``payment_amount`` is left untouched so it keeps reflecting the real
    confirmed payouts rather than assuming the full planned amount.
    """

    permission_classes = [IsAuthenticated, HasEffectiveModuleAccess]
    module_key = "investments"

    def post(self, request, schedule_id: int):
        self.check_permissions(request)
        with transaction.atomic():
            schedule = (
                InvestPayoutSchedule.objects
                .select_for_update(of=("self",))
                .filter(pk=schedule_id, tenant=request.tenant)
                .first()
            )
            if schedule is None:
                return Response({"detail": "Schedule not found."}, status=status.HTTP_404_NOT_FOUND)
            if schedule.is_paid:
                return Response({"detail": "Already paid.", "is_paid": True}, status=status.HTTP_200_OK)
            schedule.is_paid = True
            schedule.closed_manually = True
            schedule.save(update_fields=["is_paid", "closed_manually", "last_edit_at"])
        return Response({"detail": "Marked as paid.", "is_paid": True}, status=status.HTTP_200_OK)


class InvestPayoutScheduleLinkReturnsView(APIView):
    """Web action: link one or more existing, unlinked InvestReturn rows to a payout schedule.

    Used by the "Привязать выплаты" button on the schedule row: the returns were created
    out-of-band (no schedule set at creation time) and are matched up to a plan afterwards.
    """

    permission_classes = [IsAuthenticated, HasEffectiveModuleAccess]
    module_key = "investments"

    def post(self, request, schedule_id: int):
        self.check_permissions(request)
        from apps.modules.investments.notification_services import link_returns_to_schedule

        schedule = (
            InvestPayoutSchedule.objects
            .select_related("tenant")
            .filter(pk=schedule_id, tenant=request.tenant)
            .first()
        )
        if schedule is None:
            return Response({"detail": "Schedule not found."}, status=status.HTTP_404_NOT_FOUND)
        return_ids = request.data.get("return_ids")
        if not isinstance(return_ids, list) or not return_ids or not all(
            isinstance(x, int) for x in return_ids
        ):
            raise ValidationError({"return_ids": "Укажите список ID выплат."})
        with transaction.atomic():
            linked = link_returns_to_schedule(schedule=schedule, return_ids=return_ids)
        return Response(
            {"detail": f"Привязано выплат: {len(linked)}", "linked_ids": [r.pk for r in linked]},
            status=status.HTTP_200_OK,
        )


class InvestmentApprovalConfigView(APIView):
    permission_classes = [IsAuthenticated, HasEffectiveModuleAccess]
    module_key = "investments"

    @staticmethod
    def _parse_return_type_param(raw) -> str | None:
        if raw in (None, "", "null"):
            return None
        valid = {c[0] for c in InvestReturn.ReturnType.choices}
        if raw not in valid:
            raise ValidationError({"return_type": "Недопустимый тип выплаты."})
        return raw

    @staticmethod
    def _parse_recipient_param(raw) -> str | None:
        if raw in (None, "", "null"):
            return None
        valid = {c[0] for c in InvestReturn.Recipient.choices}
        if raw not in valid:
            raise ValidationError({"recipient": "Недопустимый получатель."})
        return raw

    def _get_or_create(self, tenant, return_type: str | None, recipient: str | None):
        config, _ = InvestmentApprovalConfig.objects.get_or_create(
            tenant=tenant,
            return_type=return_type,
            recipient=recipient,
            defaults={"is_enabled": False},
        )
        return config

    def _response_payload(self, tenant, return_type: str | None, recipient: str | None):
        config = self._get_or_create(tenant, return_type, recipient)
        steps = list(config.steps.order_by("step", "id").prefetch_related("approver_users"))
        User = get_user_model()
        member_ids = TenantMembership.objects.filter(tenant=tenant, is_active=True).values_list(
            "user_id", flat=True
        )
        approver_candidates = list(
            User.objects.filter(id__in=member_ids, is_active=True)
            .distinct()
            .order_by("username")
            .values("id", "username")
        )
        return {
            "return_type": config.return_type,
            "recipient": config.recipient,
            "return_type_choices": [{"value": c[0], "label": c[1]} for c in InvestReturn.ReturnType.choices],
            "recipient_choices": [{"value": c[0], "label": c[1]} for c in InvestReturn.Recipient.choices],
            "is_enabled": config.is_enabled,
            "steps": [
                {
                    "step": row.step,
                    "step_type": row.step_type,
                    "is_enabled": row.is_enabled,
                    "telegram_chat_id": row.telegram_chat_id,
                    "approver_user_ids": list(row.approver_users.values_list("id", flat=True)),
                }
                for row in steps
            ],
            "approver_candidates": approver_candidates,
        }

    def get(self, request):
        self.check_permissions(request)
        rt = self._parse_return_type_param(request.query_params.get("return_type"))
        rec = self._parse_recipient_param(request.query_params.get("recipient"))
        return Response(self._response_payload(request.tenant, rt, rec))

    def put(self, request):
        self.check_permissions(request)
        serializer = InvestmentApprovalConfigSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        cfg_return_type = payload.get("return_type")
        cfg_recipient = payload.get("recipient")

        with transaction.atomic():
            config = self._get_or_create(request.tenant, cfg_return_type, cfg_recipient)
            config.is_enabled = payload["is_enabled"]
            config.save(update_fields=["is_enabled", "updated_at"])
            config.steps.all().delete()
            for row in payload["steps"]:
                step = InvestmentApprovalConfigStep.objects.create(
                    config=config,
                    step=row["step"],
                    step_type=row.get("step_type", InvestmentApprovalConfigStep.STEP_TYPE_SERIAL),
                    is_enabled=row["is_enabled"],
                    telegram_chat_id=row.get("telegram_chat_id"),
                )
                step.approver_users.set(row.get("approver_user_ids") or [])
        return Response(
            self._response_payload(request.tenant, config.return_type, config.recipient),
        )


class InvestmentProjectApprovalConfigView(APIView):
    permission_classes = [IsAuthenticated, HasEffectiveModuleAccess]
    module_key = "investments"

    def _get_or_create(self, tenant):
        config, _ = InvestmentProjectApprovalConfig.objects.get_or_create(
            tenant=tenant,
            defaults={"is_enabled": False},
        )
        return config

    def _response_payload(self, tenant):
        config = self._get_or_create(tenant)
        steps = list(config.steps.order_by("step", "id").prefetch_related("approver_users"))
        User = get_user_model()
        member_ids = TenantMembership.objects.filter(tenant=tenant, is_active=True).values_list(
            "user_id", flat=True
        )
        approver_candidates = list(
            User.objects.filter(id__in=member_ids, is_active=True)
            .distinct()
            .order_by("username")
            .values("id", "username")
        )
        return {
            "is_enabled": config.is_enabled,
            "steps": [
                {
                    "step": row.step,
                    "step_type": row.step_type,
                    "is_enabled": row.is_enabled,
                    "telegram_chat_id": row.telegram_chat_id,
                    "approver_user_ids": list(row.approver_users.values_list("id", flat=True)),
                }
                for row in steps
            ],
            "approver_candidates": approver_candidates,
        }

    def get(self, request):
        self.check_permissions(request)
        return Response(self._response_payload(request.tenant))

    def put(self, request):
        self.check_permissions(request)
        serializer = InvestmentProjectApprovalConfigSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data

        with transaction.atomic():
            config = self._get_or_create(request.tenant)
            config.is_enabled = payload["is_enabled"]
            config.save(update_fields=["is_enabled", "updated_at"])
            config.steps.all().delete()
            for row in payload["steps"]:
                step = InvestmentProjectApprovalConfigStep.objects.create(
                    config=config,
                    step=row["step"],
                    step_type=row.get("step_type", InvestmentProjectApprovalConfigStep.STEP_TYPE_SERIAL),
                    is_enabled=row["is_enabled"],
                    telegram_chat_id=row.get("telegram_chat_id"),
                )
                step.approver_users.set(row.get("approver_user_ids") or [])
        return Response(self._response_payload(request.tenant))


class InvestmentApprovalDecisionView(APIView):
    permission_classes = [IsAuthenticated, HasEffectiveModuleAccess]
    module_key = "investments"

    def post(self, request, approval_id: int):
        self.check_permissions(request)
        serializer = InvestmentApprovalDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        try:
            result = confirm_invest_return_approval_by_id(
                tenant=request.tenant,
                approval_id=approval_id,
                approver_recipient_id=payload.get("approver_recipient_id"),
                approver_external_user_id=payload.get("approver_external_user_id"),
                decision=payload["decision"],
                comment=payload.get("comment", ""),
            )
        except InvestmentApprovalDecisionAlreadyMade:
            return Response({"detail": "Decision already made."}, status=status.HTTP_409_CONFLICT)
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        return Response(
            {
                "approval_id": result.approval.id,
                "decision": result.approval.decision,
                "invest_return": {"id": result.invest_return.id, "confirmed": result.invest_return.confirmed},
            }
        )


class InvestmentProjectApprovalDecisionView(APIView):
    permission_classes = [IsAuthenticated, HasEffectiveModuleAccess]
    module_key = "investments"

    def post(self, request, approval_id: int):
        self.check_permissions(request)
        serializer = InvestmentApprovalDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        try:
            result = confirm_project_investment_approval_by_id(
                tenant=request.tenant,
                approval_id=approval_id,
                approver_recipient_id=payload.get("approver_recipient_id"),
                approver_external_user_id=payload.get("approver_external_user_id"),
                decision=payload["decision"],
                comment=payload.get("comment", ""),
            )
        except InvestmentProjectApprovalDecisionAlreadyMade:
            return Response({"detail": "Decision already made."}, status=status.HTTP_409_CONFLICT)
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        return Response(
            {
                "approval_id": result.approval.id,
                "decision": result.approval.decision,
                "project_investment": {
                    "id": result.project_investment.id,
                    "confirmed": result.project_investment.confirmed,
                },
            }
        )


class _InvestmentApprovalResendView(APIView):
    """Переотправить одну Telegram-карточку согласования (лимит 3, пауза 10 с)."""

    permission_classes = [IsAuthenticated, HasEffectiveModuleAccess]
    module_key = "investments"
    resend_service = None

    def post(self, request, approval_id: int):
        self.check_permissions(request)
        allowed = TenantUserRole.objects.filter(
            tenant=request.tenant,
            user=request.user,
            role__in=[TenantUserRole.ROLE_ADMIN, TenantUserRole.ROLE_DIRECTOR, TenantUserRole.ROLE_APPROVER],
        ).exists()
        if not allowed:
            raise PermissionDenied("Only admins, directors, or approvers can resend approval cards.")
        # The service returns None on gateway failure after committing the failed-attempt
        # history; raise here, outside its transaction, so the history persists.
        result = type(self).resend_service(
            tenant=request.tenant,
            approval_pk=int(approval_id),
            actor_user=request.user,
        )
        if result is None:
            raise ValidationError({"detail": "Не удалось отправить сообщение через messaging gateway."})
        return Response({"detail": "Approval card resent."}, status=status.HTTP_200_OK)


class InvestmentProjectApprovalResendView(_InvestmentApprovalResendView):
    resend_service = staticmethod(resend_project_investment_approval_card)


class InvestmentReturnApprovalResendView(_InvestmentApprovalResendView):
    resend_service = staticmethod(resend_invest_return_approval_card)


class InvestmentApprovalWebhookView(APIView):
    """
    Handle investment approval button callbacks (inv_ / invp_).

    Not exposed as a public URL. Invoked only from the internal
    messaging-gateway webhook (tg-gateway → Docker network).
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def _parse_callback_data(self, callback_data: str | None) -> tuple[str, int | None, str]:
        """
        Returns (kind, approval_id, decision) where kind is 'return' or 'project'.
        """
        if not callback_data:
            raise ValidationError({"detail": "payload (callback data) is required."})
        raw = callback_data.strip()
        if raw.startswith('"') and raw.endswith('"'):
            try:
                decoded_raw = json.loads(raw)
                if isinstance(decoded_raw, str):
                    raw = decoded_raw.strip()
            except json.JSONDecodeError:
                pass
        if raw.startswith("invp_") and ":" in raw and raw.count(":") == 1:
            left, right = raw[5:].split(":", 1)
            try:
                approval_id = int(left)
            except (TypeError, ValueError):
                approval_id = None
            code = right.strip().lower()
            if code == "a":
                return "project", approval_id, ProjectInvestmentApproval.DECISION_APPROVED
            if code == "r":
                return "project", approval_id, ProjectInvestmentApproval.DECISION_REJECTED
        if raw.startswith("inv_") and ":" in raw and raw.count(":") == 1:
            left, right = raw[4:].split(":", 1)
            try:
                approval_id = int(left)
            except (TypeError, ValueError):
                approval_id = None
            code = right.strip().lower()
            if code == "a":
                return "return", approval_id, InvestmentReturnApproval.DECISION_APPROVED
            if code == "r":
                return "return", approval_id, InvestmentReturnApproval.DECISION_REJECTED
        raise ValidationError({"detail": "Unsupported decision value in callback payload."})

    @staticmethod
    def _ensure_card_actor(*, approval, from_id: int) -> None:
        """Who pressed the card must be the stored approver, and that approver must still be active.

        Runs before any write. `ensure_callback_identity` skips an empty stored user ID, so an
        unbound row is refused here explicitly; the stored IDs themselves are never cleared.
        """
        if approval.approver_external_user_id is None or int(approval.approver_external_user_id) != from_id:
            logger.warning(
                "investment_approval_webhook user mismatch approval_id=%s callback_user_id=%s",
                approval.id,
                from_id,
            )
            raise ValidationError({"user_id": "User is not allowed for this approval."})
        ensure_active_tenant_actor(user=approval.approver_user, tenant=approval.tenant)

    def _ensure_card_callback(self, *, approval, message_id: int | None, chat_id: str | None, from_id: int) -> None:
        """Message, chat and user checks of a button press; no writes until the presser is verified."""
        identity = {
            "callback_recipient_id": chat_id,
            "stored_recipient_id": approval.approver_recipient_id,
            "callback_external_user_id": from_id,
            "stored_external_user_id": approval.approver_external_user_id,
        }
        stored_message_id = approval.gateway_message_id
        if message_id is not None and stored_message_id is not None and message_id != stored_message_id:
            # Perhaps the card of a queued resend that the reconcile job has not bound yet.
            ensure_callback_identity(callback_message_id=None, stored_message_id=None, **identity)
            self._ensure_card_actor(approval=approval, from_id=from_id)
            flow = FLOWS_BY_MODEL[type(approval)]
            if adopt_pressed_resend(flow, approval, recipient_id=chat_id, message_id=message_id):
                approval.refresh_from_db()
        ensure_callback_identity(
            callback_message_id=message_id, stored_message_id=approval.gateway_message_id, **identity
        )
        self._ensure_card_actor(approval=approval, from_id=from_id)

    def post(self, request):
        serializer = InvestmentApprovalWebhookSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        event_data = serializer.validated_data
        if event_data.get("event") != "interaction":
            return Response({"detail": "Only interaction events are supported."}, status=status.HTTP_202_ACCEPTED)

        kind, parsed_approval_id, decision = self._parse_callback_data(event_data.get("payload"))
        if parsed_approval_id is None:
            raise ValidationError({"approval_id": "approval_id is required and must be integer."})

        try:
            from_id = int(event_data["user_id"])
        except (TypeError, ValueError) as exc:
            raise ValidationError({"detail": "Invalid callback identifiers."}) from exc
        chat_id = str(event_data["recipient_id"]).strip() if event_data.get("recipient_id") is not None else None
        message_id = event_data.get("message_id")

        if kind == "project":
            approval = ProjectInvestmentApproval.objects.select_related("tenant", "approver_user").filter(id=parsed_approval_id).first()
            if not approval:
                raise ValidationError({"approval_id": "Approval not found."})
            if approval.step_type == InvestmentProjectApprovalConfigStep.STEP_TYPE_NOTIFICATION:
                raise ValidationError({"detail": "Этап notification не принимает ответы по кнопкам."})
            self._ensure_card_callback(approval=approval, message_id=message_id, chat_id=chat_id, from_id=from_id)

            if message_id is not None and approval.telegram_message_id is None:
                tg_message = TelegramMessage.objects.create(
                    tenant=approval.tenant,
                    recipient_id=str(approval.approver_recipient_id or chat_id or ""),
                    external_user_id=approval.approver_external_user_id,
                    message_id=message_id,
                    sent_at=timezone.now(),
                )
                approval.telegram_message = tg_message
                approval.save(update_fields=["telegram_message"])

            try:
                confirm_project_investment_approval_by_id(
                    tenant=approval.tenant,
                    approval_id=approval.id,
                    approver_recipient_id=chat_id,
                    approver_external_user_id=from_id,
                    decision=decision,
                )
            except InvestmentProjectApprovalDecisionAlreadyMade:
                approval.refresh_from_db()
                deactivate_project_investment_approval_buttons(approval=approval)
                return Response({"detail": "Decision already made."}, status=status.HTTP_409_CONFLICT)
            except ValueError as exc:
                raise ValidationError({"detail": str(exc)}) from exc
            return Response({"detail": "Callback processed."}, status=status.HTTP_200_OK)

        approval = InvestmentReturnApproval.objects.select_related("tenant", "approver_user").filter(id=parsed_approval_id).first()
        if not approval:
            raise ValidationError({"approval_id": "Approval not found."})
        if approval.step_type == InvestmentApprovalConfigStep.STEP_TYPE_NOTIFICATION:
            raise ValidationError({"detail": "Этап notification не принимает ответы по кнопкам."})
        self._ensure_card_callback(approval=approval, message_id=message_id, chat_id=chat_id, from_id=from_id)

        if message_id is not None and approval.telegram_message_id is None:
            tg_message = TelegramMessage.objects.create(
                tenant=approval.tenant,
                recipient_id=str(approval.approver_recipient_id or chat_id or ""),
                external_user_id=approval.approver_external_user_id,
                message_id=message_id,
                sent_at=timezone.now(),
            )
            approval.telegram_message = tg_message
            approval.save(update_fields=["telegram_message"])

        try:
            confirm_invest_return_approval_by_id(
                tenant=approval.tenant,
                approval_id=approval.id,
                approver_recipient_id=chat_id,
                approver_external_user_id=from_id,
                decision=decision,
            )
        except InvestmentApprovalDecisionAlreadyMade:
            approval.refresh_from_db()
            deactivate_investment_return_approval_buttons(approval=approval)
            return Response({"detail": "Decision already made."}, status=status.HTTP_409_CONFLICT)
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        return Response({"detail": "Callback processed."}, status=status.HTTP_200_OK)


# --- Weekly investor report (investor_report*.py) -------------------------------------------

_REPORT_SETTING_FIELDS = ("target_annual_rate", "start_month", "last_payouts_count", "late_payment_day")
_REPORT_DISPATCH_LIMIT_MAX = 100


class _InvestReportView(APIView):
    """Module users, plus tenant admins/directors (they configure the report) when the module is on."""

    module_key = "investments"
    permission_classes = [IsAuthenticated, HasEffectiveModuleAccess | (IsTenantModuleEnabled & IsTenantAdminOrDirector)]


class _InvestReportAdminView(APIView):
    module_key = "investments"
    permission_classes = [IsAuthenticated, IsTenantModuleEnabled, IsTenantAdminOrDirector]


def _saved_report_config(tenant):
    return InvestReportConfig.objects.filter(tenant=tenant).select_related("telegram_chat").first()


def _report_params(tenant, data) -> tuple:
    """(report date, ReportSettings): saved config overridden by the given values; "" clears a setting."""
    raw = {}
    if data.get("date"):
        raw["date"] = data.get("date")
    for key in _REPORT_SETTING_FIELDS:
        if key in data:
            value = data.get(key)
            raw[key] = None if value == "" else value
    ser = InvestReportPreviewQuerySerializer(data=raw)
    ser.is_valid(raise_exception=True)
    values = dict(ser.validated_data)
    report_date = values.pop("date", None) or tashkent_today()
    settings_obj = dataclasses.replace(ReportSettings.from_config(_saved_report_config(tenant)), **values)
    return report_date, settings_obj


class InvestReportConfigView(_InvestReportAdminView):
    def get(self, request):
        return Response(get_report_config_payload(request.tenant))

    def put(self, request):
        ser = InvestReportConfigWriteSerializer(data=request.data, context={"tenant": request.tenant})
        ser.is_valid(raise_exception=True)
        save_report_config(tenant=request.tenant, data=ser.validated_data, actor=request.user)
        return Response(get_report_config_payload(request.tenant))


class InvestReportPreviewView(_InvestReportView):
    def get(self, request):
        report_date, settings_obj = _report_params(request.tenant, request.query_params)
        try:
            report = build_investor_report(tenant=request.tenant, today=report_date, config=settings_obj)
        except InvestorReportError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        return Response(
            {
                "text": format_investor_report(report, tenant_name=request.tenant.name),
                "metrics": report_metrics(report),
            }
        )


class InvestReportSendTestView(_InvestReportView):
    """Trial report to the current user's own Telegram (unsaved settings may be passed like in preview)."""

    def post(self, request):
        chat_id = getattr(request.user, "telegram_chat_id", None)
        if not chat_id:
            return Response({"detail": "Привяжите Telegram в профиле"}, status=status.HTTP_400_BAD_REQUEST)
        report_date, settings_obj = _report_params(request.tenant, request.data)
        dispatch = send_report(
            tenant=request.tenant,
            config=settings_obj,
            today=report_date,
            kind=InvestReportDispatch.Kind.TEST,
            recipient_id=str(chat_id),
            user=request.user,
        )
        return Response(report_dispatch_payload(dispatch))


class InvestReportSendNowView(_InvestReportAdminView):
    """Unscheduled send of today's report to the tenant group (does not block the scheduled one)."""

    def post(self, request):
        config = _saved_report_config(request.tenant)
        recipient_id = group_recipient_id(config)
        if recipient_id is None:
            return Response(
                {"detail": "Выберите активную Telegram-группу и сохраните настройки."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        dispatch = send_report(
            tenant=request.tenant,
            config=config,
            today=tashkent_today(),
            kind=InvestReportDispatch.Kind.MANUAL,
            recipient_id=recipient_id,
            user=request.user,
        )
        return Response(report_dispatch_payload(dispatch, chat_names={recipient_id: config.telegram_chat.name}))


class InvestReportDispatchListView(_InvestReportAdminView):
    def get(self, request):
        try:
            limit = int(request.query_params.get("limit") or 20)
        except (TypeError, ValueError):
            raise ValidationError({"limit": "Ожидается число."})
        limit = max(1, min(limit, _REPORT_DISPATCH_LIMIT_MAX))
        return Response(list_report_dispatches_payload(request.tenant, limit=limit))
