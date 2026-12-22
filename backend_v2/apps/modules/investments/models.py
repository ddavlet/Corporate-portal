from decimal import Decimal
import secrets

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

from apps.tenants.models import Tenant


class InvestReturn(models.Model):
    class ReturnType(models.TextChoices):
        DIVIDEND = "дивиденды", "Дивиденды"
        INTEREST = "проценты", "Проценты"
        PROFIT_SHARE = "доля_прибыли", "Доля прибыли"
        PRINCIPAL = "тело_инвестиций", "Тело инвестиций"

    class Recipient(models.TextChoices):
        INVESTOR = "инвестор", "Инвестор"
        PARTNER = "партнер", "Партнер"

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="invest_returns", db_index=False)
    # DEPRECATED: удаляется на этапе 2 (компании внутри тенанта больше не используются).
    company = models.ForeignKey(
        "InvestCompany",
        on_delete=models.SET_NULL,
        related_name="returns",
        null=True,
        blank=True,
    )
    payout_schedule = models.ForeignKey(
        "InvestPayoutSchedule",
        on_delete=models.SET_NULL,
        related_name="returns",
        null=True,
        blank=True,
        help_text=(
            "Расписание выплат, к которому относится эта (возможно частичная) выплата. "
            "Подтверждённые выплаты суммируются в payment_amount расписания; когда сумма "
            "достигает amount — расписание закрывается как оплаченное."
        ),
    )
    date = models.DateField()
    billing_date = models.DateField(
        help_text="Первый день месяца начисления (PnL и отчёты по месяцу назначения, как у заявок).",
    )
    sum = models.DecimalField(max_digits=18, decimal_places=2)
    comment = models.TextField(blank=True, default="")
    confirmed = models.BooleanField(default=False)
    currency = models.CharField(max_length=3, default="USD")
    type = models.CharField(max_length=25, choices=ReturnType.choices)
    recipient = models.CharField(max_length=20, choices=Recipient.choices)
    created_at = models.DateTimeField(auto_now_add=True)
    last_edit_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_invest_returns",
    )

    class Meta:
        db_table = "invest_returns"
        ordering = ["-date", "-created_at", "-id"]
        indexes = [
            models.Index(fields=["tenant", "date"], name="invret_tenant_date_idx"),
            models.Index(fields=["tenant", "billing_date"], name="invret_tenant_billing_idx"),
            models.Index(fields=["tenant", "confirmed"], name="invret_tenant_conf_idx"),
        ]


class InvestPayoutSchedule(models.Model):
    """Planned investment payouts: due date, amounts, and payment status."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="invest_payout_schedules", db_index=False)
    # DEPRECATED: удаляется на этапе 2 (компании внутри тенанта больше не используются).
    company = models.ForeignKey(
        "InvestCompany",
        on_delete=models.SET_NULL,
        related_name="payout_schedules",
        null=True,
        blank=True,
    )
    payout_date = models.DateField()
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    currency = models.CharField(max_length=3, default="USD")
    is_paid = models.BooleanField(default=False)
    closed_manually = models.BooleanField(
        default=False,
        help_text=(
            "Расписание закрыто вручную (кнопкой «Оплачено»). Пока флаг стоит, статус is_paid "
            "не пересчитывается автоматически по сумме выплат — можно закрыть при недоплате и не "
            "переоткрывать при изменении выплат. Автозакрытие по совпадению суммы работает, только "
            "когда флаг снят."
        ),
    )
    payment_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    comment = models.TextField(blank=True, default="")
    return_type = models.CharField(
        max_length=25,
        choices=InvestReturn.ReturnType.choices,
        null=True,
        blank=True,
    )
    recipient = models.CharField(
        max_length=20,
        choices=InvestReturn.Recipient.choices,
        null=True,
        blank=True,
    )
    created_return = models.OneToOneField(
        "InvestReturn",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        # Reverse accessor disabled ("+"): the canonical schedule↔payout link is now the
        # InvestReturn.payout_schedule FK (many partial payouts per schedule). This OneToOne
        # is kept only for back-compat display of the first payout created from the schedule.
        related_name="+",
        help_text="First InvestReturn created from this payout (one-click). Back-compat only.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    last_edit_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_invest_payout_schedules",
    )

    class Meta:
        db_table = "invest_payout_schedules"
        ordering = ["-payout_date", "-id"]
        indexes = [
            models.Index(fields=["tenant", "payout_date"], name="invsched_tenant_date_idx"),
            models.Index(fields=["tenant", "is_paid"], name="invsched_tenant_paid_idx"),
        ]


class ProjectInvestment(models.Model):
    """Registered capital investment amounts into a project (per tenant)."""

    class FundingMethod(models.TextChoices):
        CASH = "cash", "Наличными"
        BANK_TRANSFER = "bank_transfer", "Переводом на счёт"

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="project_investments", db_index=False)
    # DEPRECATED: удаляется на этапе 2 (компании внутри тенанта больше не используются).
    company = models.ForeignKey(
        "InvestCompany",
        on_delete=models.SET_NULL,
        related_name="project_investments",
        null=True,
        blank=True,
    )
    date = models.DateField()
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    currency = models.CharField(max_length=3, default="USD")
    funding_method = models.CharField(max_length=16, choices=FundingMethod.choices, null=True, blank=True)
    comment = models.TextField(blank=True, default="")
    confirmed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    last_edit_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_project_investments",
    )

    class Meta:
        db_table = "project_investments"
        ordering = ["-date", "-id"]
        indexes = [
            models.Index(fields=["tenant", "date"], name="invproj_tenant_date_idx"),
            models.Index(fields=["tenant", "confirmed"], name="invproj_tenant_conf_idx"),
        ]


class ProjectInvestmentRequestLink(models.Model):
    """Заявка на расход — основание заявки на вложение (инвестиционный режим).

    Связи не удаляются при отказе по вложению (история); «действующей» считается связь,
    у вложения которой нет отказа в согласовании (см. funding_pool.active_link_request_ids).
    """

    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="project_investment_request_links", db_index=False
    )
    project_investment = models.ForeignKey(
        ProjectInvestment,
        on_delete=models.CASCADE,
        related_name="request_links",
    )
    request = models.ForeignKey(
        "requests.Request",
        on_delete=models.PROTECT,
        related_name="investment_links",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "project_investment_request_links"
        ordering = ["id"]
        indexes = [
            models.Index(fields=["tenant", "request"], name="invpireq_tenant_req_idx"),
        ]


# DEPRECATED: удаляется на этапе 2 вместе с таблицей invest_companies.
class InvestCompany(models.Model):
    """Company/legal entity dimension for investments inside one tenant."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="invest_companies", db_index=False)
    name = models.CharField(max_length=255)
    comment = models.TextField(blank=True, default="")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_edit_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_invest_companies",
    )

    class Meta:
        db_table = "invest_companies"
        ordering = ["name", "id"]
        unique_together = [("tenant", "name")]
        indexes = [models.Index(fields=["tenant", "is_active"], name="invco_tenant_active_idx")]


class InvestPayoutScheduleShareLink(models.Model):
    """DEPRECATED: public schedule links are removed; the table only keeps the old rows."""

    class PaidFilter(models.TextChoices):
        ALL = "all", "All"
        PAID = "paid", "Paid"
        UNPAID = "unpaid", "Unpaid"

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="invest_schedule_share_links", db_index=False)
    token = models.CharField(max_length=64, unique=True, db_index=True)
    # DEPRECATED: удаляется на этапе 2 (компании внутри тенанта больше не используются).
    company = models.ForeignKey(
        "InvestCompany",
        on_delete=models.SET_NULL,
        related_name="schedule_share_links",
        null=True,
        blank=True,
    )
    paid_filter = models.CharField(max_length=10, choices=PaidFilter.choices, default=PaidFilter.ALL)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_invest_schedule_share_links",
    )

    class Meta:
        db_table = "invest_payout_schedule_share_links"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["tenant", "is_active"], name="invslink_tenant_active_idx"),
            # DEPRECATED: удаляется на этапе 2.
            models.Index(fields=["tenant", "company"], name="invslink_tenant_comp_idx"),
        ]

    def save(self, *args, **kwargs):
        if not self.token:
            self.token = secrets.token_urlsafe(24)
        super().save(*args, **kwargs)


class InvestmentFormConfig(models.Model):
    """Per-tenant UI/create rules for investments (payout types whitelist, companies on/off)."""

    tenant = models.OneToOneField(Tenant, on_delete=models.CASCADE, related_name="investment_form_config")
    # DEPRECATED: удаляется на этапе 2; код флаг не читает.
    uses_companies = models.BooleanField(default=True)
    allowed_return_types = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "investment_form_config"


class InvestmentFundingConfig(models.Model):
    """Per-tenant «инвестиционный режим»: кошельки, через которые вносятся вложения."""

    tenant = models.OneToOneField(
        Tenant,
        on_delete=models.CASCADE,
        related_name="investment_funding_config",
    )
    is_enabled = models.BooleanField(default=False)
    cash_wallet = models.ForeignKey(
        "wallets.Wallet",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    bank_wallet = models.ForeignKey(
        "wallets.Wallet",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    enabled_at = models.DateTimeField(null=True, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "investment_funding_config"

    def funding_cash_wallets(self) -> list:
        """Все инвест-кассы режима: основная (cash_wallet) первой, затем дополнительные (по валютам)."""
        wallets = [self.cash_wallet] if self.cash_wallet_id else []
        wallets.extend(
            link.wallet
            for link in self.extra_cash_wallet_links.select_related("wallet__cash_register").order_by("id")
        )
        return wallets

    def cash_wallet_for_currency(self, currency: str | None):
        """Инвест-касса в валюте ``currency`` или None, если такой кассы в режиме нет."""
        if not currency:
            return None
        for wallet in self.funding_cash_wallets():
            if wallet.currency == currency:
                return wallet
        return None


class InvestmentFundingExtraCashWallet(models.Model):
    """Дополнительная инвест-касса режима в другой валюте (одна касса на валюту)."""

    config = models.ForeignKey(
        InvestmentFundingConfig,
        on_delete=models.CASCADE,
        related_name="extra_cash_wallet_links",
        # Индекс покрыт уникальностью (config, wallet).
        db_index=False,
    )
    wallet = models.ForeignKey(
        "wallets.Wallet",
        on_delete=models.PROTECT,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "investment_funding_extra_cash_wallets"
        constraints = [
            models.UniqueConstraint(
                fields=["config", "wallet"],
                name="uniq_invest_funding_extra_cash_wallet",
            )
        ]


class InvestmentApprovalConfig(models.Model):
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="investment_approval_configs",
    )
    return_type = models.CharField(
        max_length=25,
        choices=InvestReturn.ReturnType.choices,
        null=True,
        blank=True,
        help_text="Если пусто — конфиг по умолчанию для всех типов выплат без отдельной настройки.",
    )
    recipient = models.CharField(
        max_length=20,
        choices=InvestReturn.Recipient.choices,
        null=True,
        blank=True,
        help_text="Если пусто — цепочка для всех получателей в рамках выбранного типа выплаты (или глобально).",
    )
    is_enabled = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "investment_approval_config"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant"],
                condition=Q(return_type__isnull=True, recipient__isnull=True),
                name="invapprcfg_tenant_default_uniq",
            ),
            models.UniqueConstraint(
                fields=["tenant", "return_type"],
                condition=Q(return_type__isnull=False, recipient__isnull=True),
                name="invapprcfg_tenant_type_uniq",
            ),
            models.UniqueConstraint(
                fields=["tenant", "return_type", "recipient"],
                condition=Q(return_type__isnull=False, recipient__isnull=False),
                name="invapprcfg_tenant_type_recip_uniq",
            ),
            models.UniqueConstraint(
                fields=["tenant", "recipient"],
                condition=Q(return_type__isnull=True, recipient__isnull=False),
                name="invapprcfg_tenant_recip_global_uniq",
            ),
        ]


class InvestmentApprovalConfigStep(models.Model):
    STEP_TYPE_SERIAL = "serial"
    STEP_TYPE_CONFIRMATION = "confirmation"
    STEP_TYPE_NOTIFICATION = "notification"
    STEP_TYPE_CHOICES = [
        (STEP_TYPE_SERIAL, STEP_TYPE_SERIAL),
        (STEP_TYPE_CONFIRMATION, STEP_TYPE_CONFIRMATION),
        (STEP_TYPE_NOTIFICATION, STEP_TYPE_NOTIFICATION),
    ]

    config = models.ForeignKey(
        InvestmentApprovalConfig, on_delete=models.CASCADE, related_name="steps", db_index=False
    )
    step = models.PositiveIntegerField()
    step_type = models.CharField(max_length=16, choices=STEP_TYPE_CHOICES, default=STEP_TYPE_SERIAL)
    is_enabled = models.BooleanField(default=True)
    telegram_chat = models.ForeignKey(
        "telegram_approvals.TenantTelegramChat",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invest_approval_steps",
    )
    approver_users = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        through="InvestmentApprovalConfigStepApprover",
        related_name="investment_approval_steps",
    )

    class Meta:
        db_table = "investment_approval_config_steps"
        ordering = ["step", "id"]
        unique_together = [("config", "step")]


class InvestmentApprovalConfigStepApprover(models.Model):
    step = models.ForeignKey(
        InvestmentApprovalConfigStep, on_delete=models.CASCADE, related_name="step_approvers", db_index=False
    )
    approver_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="investment_step_assignments",
    )

    class Meta:
        db_table = "investment_approval_config_step_approvers"
        unique_together = [("step", "approver_user")]


class InvestmentReturnApproval(models.Model):
    DECISION_PENDING = "pending"
    DECISION_APPROVED = "approved"
    DECISION_REJECTED = "rejected"
    DECISION_CHOICES = [
        (DECISION_PENDING, "Pending"),
        (DECISION_APPROVED, "Approved"),
        (DECISION_REJECTED, "Rejected"),
    ]

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="investment_return_approvals", db_index=False)
    invest_return = models.ForeignKey(InvestReturn, on_delete=models.CASCADE, related_name="approvals", db_index=False)
    step = models.PositiveIntegerField()
    step_type = models.CharField(
        max_length=16,
        choices=InvestmentApprovalConfigStep.STEP_TYPE_CHOICES,
        default=InvestmentApprovalConfigStep.STEP_TYPE_SERIAL,
    )
    approver_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="investment_return_approvals",
    )
    approver_recipient_id = models.CharField(max_length=50, null=True, blank=True)
    approver_external_user_id = models.BigIntegerField(null=True, blank=True)
    telegram_message = models.OneToOneField(
        "telegram_approvals.TelegramMessage",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="investment_return_approval",
    )
    decision = models.CharField(max_length=20, choices=DECISION_CHOICES, default=DECISION_PENDING)
    decision_comment = models.TextField(blank=True, default="")
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "investment_return_approvals"
        ordering = ["step", "id"]
        unique_together = [("invest_return", "step", "approver_user")]
        indexes = [
            models.Index(fields=["tenant", "invest_return"], name="invrapp_tenant_ret_idx"),
            models.Index(fields=["tenant", "decision"], name="invrapp_tenant_dec_idx"),
            models.Index(fields=["approver_recipient_id"], name="invrapp_recipient_idx"),
        ]

    # --- Derived read-only accessors (same pattern as requests.Approval) --------
    @property
    def gateway_message_id(self):
        tm = self.telegram_message
        return tm.message_id if tm else None

    @property
    def message_sent(self) -> bool:
        return self.telegram_message_id is not None

    @property
    def message_sent_at(self):
        tm = self.telegram_message
        return tm.sent_at if tm else None


class InvestNotificationConfig(models.Model):
    """Per-tenant config: who gets notified about upcoming investment payouts and how many days in advance."""

    tenant = models.OneToOneField(
        Tenant,
        on_delete=models.CASCADE,
        related_name="invest_notification_config",
    )
    responsible_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="invest_notification_configs",
    )
    days_before = models.PositiveIntegerField(default=3)
    overdue_notify_every_days = models.PositiveIntegerField(
        default=3,
        help_text="Notify every N days for overdue unpaid payouts (0 = disabled).",
    )
    notify_hour = models.PositiveSmallIntegerField(
        default=9,
        validators=[MinValueValidator(0), MaxValueValidator(23)],
        help_text="Hour of day (0–23, Asia/Tashkent) when notifications are dispatched.",
    )
    telegram_chat = models.ForeignKey(
        "telegram_approvals.TenantTelegramChat",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invest_notification_configs",
        help_text="Telegram group chat for notifications. Overrides responsible_user's personal chat if set.",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invest_notification_config"


class InvestPayoutNotificationLog(models.Model):
    """Tracks sent payout notifications to prevent duplicate dispatches on the same day."""

    schedule = models.ForeignKey(
        InvestPayoutSchedule,
        on_delete=models.CASCADE,
        related_name="notification_logs",
        db_index=False,
    )
    recipient_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="invest_payout_notification_logs",
    )
    sent_at = models.DateTimeField(auto_now_add=True)
    sent_date = models.DateField()

    class Meta:
        db_table = "invest_payout_notification_logs"
        constraints = [
            models.UniqueConstraint(
                fields=["schedule", "recipient_user", "sent_date"],
                name="invnotlog_sched_user_date_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["schedule", "sent_date"], name="invnotlog_sched_date_idx"),
        ]


class InvestmentProjectApprovalConfig(models.Model):
    """Per-tenant approval chain for project investment requests (заявки на вложение)."""

    tenant = models.OneToOneField(
        Tenant,
        on_delete=models.CASCADE,
        related_name="investment_project_approval_config",
    )
    is_enabled = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "investment_project_approval_config"


class InvestmentProjectApprovalConfigStep(models.Model):
    STEP_TYPE_SERIAL = InvestmentApprovalConfigStep.STEP_TYPE_SERIAL
    STEP_TYPE_CONFIRMATION = InvestmentApprovalConfigStep.STEP_TYPE_CONFIRMATION
    STEP_TYPE_NOTIFICATION = InvestmentApprovalConfigStep.STEP_TYPE_NOTIFICATION
    STEP_TYPE_CHOICES = InvestmentApprovalConfigStep.STEP_TYPE_CHOICES

    config = models.ForeignKey(
        InvestmentProjectApprovalConfig,
        on_delete=models.CASCADE,
        related_name="steps",
        db_index=False,
    )
    step = models.PositiveIntegerField()
    step_type = models.CharField(max_length=16, choices=STEP_TYPE_CHOICES, default=STEP_TYPE_SERIAL)
    is_enabled = models.BooleanField(default=True)
    telegram_chat = models.ForeignKey(
        "telegram_approvals.TenantTelegramChat",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invest_project_approval_steps",
    )
    approver_users = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        through="InvestmentProjectApprovalConfigStepApprover",
        related_name="investment_project_approval_steps",
    )

    class Meta:
        db_table = "investment_project_approval_config_steps"
        ordering = ["step", "id"]
        unique_together = [("config", "step")]


class InvestmentProjectApprovalConfigStepApprover(models.Model):
    step = models.ForeignKey(
        InvestmentProjectApprovalConfigStep,
        on_delete=models.CASCADE,
        related_name="step_approvers",
        db_index=False,
    )
    approver_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="investment_project_step_assignments",
    )

    class Meta:
        db_table = "investment_project_approval_config_step_approvers"
        unique_together = [("step", "approver_user")]


class ProjectInvestmentApproval(models.Model):
    DECISION_PENDING = "pending"
    DECISION_APPROVED = "approved"
    DECISION_REJECTED = "rejected"
    DECISION_CHOICES = [
        (DECISION_PENDING, "Pending"),
        (DECISION_APPROVED, "Approved"),
        (DECISION_REJECTED, "Rejected"),
    ]

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="project_investment_approvals", db_index=False)
    project_investment = models.ForeignKey(
        ProjectInvestment,
        on_delete=models.CASCADE,
        related_name="approvals",
        db_index=False,
    )
    step = models.PositiveIntegerField()
    step_type = models.CharField(
        max_length=16,
        choices=InvestmentProjectApprovalConfigStep.STEP_TYPE_CHOICES,
        default=InvestmentProjectApprovalConfigStep.STEP_TYPE_SERIAL,
    )
    approver_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="project_investment_approvals_made",
    )
    approver_recipient_id = models.CharField(max_length=50, null=True, blank=True)
    approver_external_user_id = models.BigIntegerField(null=True, blank=True)
    telegram_message = models.OneToOneField(
        "telegram_approvals.TelegramMessage",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="project_investment_approval",
    )
    decision = models.CharField(max_length=20, choices=DECISION_CHOICES, default=DECISION_PENDING)
    decision_comment = models.TextField(blank=True, default="")
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "project_investment_approvals"
        ordering = ["step", "id"]
        unique_together = [("project_investment", "step", "approver_user")]
        indexes = [
            models.Index(fields=["tenant", "project_investment"], name="invpiapp_tenant_pi_idx"),
            models.Index(fields=["tenant", "decision"], name="invpiapp_tenant_dec_idx"),
            models.Index(fields=["approver_recipient_id"], name="invpiapp_recipient_idx"),
        ]

    # --- Derived read-only accessors (same pattern as requests.Approval) --------
    @property
    def gateway_message_id(self):
        tm = self.telegram_message
        return tm.message_id if tm else None

    @property
    def message_sent(self) -> bool:
        return self.telegram_message_id is not None

    @property
    def message_sent_at(self):
        tm = self.telegram_message
        return tm.sent_at if tm else None


class CbuExchangeRate(models.Model):
    """
    Архив официального курса ЦБ РУз (UZS за 1 USD) по дате.

    Не привязан к tenant — курс ЦБ один на всю систему. Заполняется ежедневно
    (management-команда sync_cbu_exchange_rate, см. backend_v2/cron/crontab):
    вчерашняя дата финализируется, сегодняшняя обновляется как текущая.
    """

    date = models.DateField(unique=True)
    usd_uzs_rate = models.DecimalField(max_digits=20, decimal_places=6)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "cbu_exchange_rates"
        ordering = ["-date"]

    def __str__(self):
        return f"{self.date}: {self.usd_uzs_rate}"


class InvestReportConfig(models.Model):
    """Per-tenant weekly investor report in Telegram (see investor_report_jobs)."""

    tenant = models.OneToOneField(Tenant, on_delete=models.CASCADE, related_name="invest_report_config")
    is_active = models.BooleanField(default=False)
    telegram_chat = models.ForeignKey(
        "telegram_approvals.TenantTelegramChat",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invest_report_configs",
    )
    weekday = models.PositiveSmallIntegerField(
        default=0,
        validators=[MaxValueValidator(6)],
        help_text="0 = Monday … 6 = Sunday (Asia/Tashkent).",
    )
    send_hour = models.PositiveSmallIntegerField(
        default=10,
        validators=[MaxValueValidator(23)],
        help_text="Hour of day (0–23, Asia/Tashkent).",
    )
    target_annual_rate = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Target yield, % per year. Empty — no target/plan blocks in the report.",
    )
    start_month = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(12)],
        help_text="First month of the yield period. Empty — month after the first investment of the year, else January.",
    )
    last_payouts_count = models.PositiveSmallIntegerField(default=3, validators=[MaxValueValidator(10)])
    late_payment_day = models.PositiveSmallIntegerField(
        default=25,
        validators=[MinValueValidator(1), MaxValueValidator(31)],
        help_text="Until this day an unpaid previous month is also shown excluded from the yield.",
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_invest_report_configs",
    )

    class Meta:
        db_table = "invest_report_config"


class InvestReportDispatch(models.Model):
    """Journal of investor report sends; also the dedup key for scheduled sends."""

    class Kind(models.TextChoices):
        SCHEDULED = "scheduled", "По расписанию"
        MANUAL = "manual", "Вручную в группу"
        TEST = "test", "Пробный в личку"

    class Status(models.TextChoices):
        SENT = "sent", "Отправлен"
        FAILED = "failed", "Ошибка"

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="invest_report_dispatches", db_index=False)
    report_date = models.DateField()
    kind = models.CharField(max_length=16, choices=Kind.choices)
    status = models.CharField(max_length=16, choices=Status.choices)
    chat_id = models.CharField(max_length=50, blank=True, default="")
    text = models.TextField(blank=True, default="")
    telegram_message = models.ForeignKey(
        "telegram_approvals.TelegramMessage",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invest_report_dispatches",
    )
    error = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invest_report_dispatches",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "invest_report_dispatches"
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["tenant", "report_date"], name="invrepdisp_tenant_date_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "report_date"],
                condition=Q(kind="scheduled", status="sent"),
                name="invrepdisp_sched_sent_uniq",
            ),
        ]
