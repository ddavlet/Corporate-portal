import logging

from django.contrib.auth import get_user_model
from rest_framework import serializers

from apps.modules.bank_expenses.models import BankExpense
from apps.modules.payroll.models import Employee, PayrollDocument, PayrollLine
from apps.modules.bank_expenses.serializers import BankExpenseSerializer, BankRevenueSerializer
from apps.modules.cashier.models import CashExpense, CashRevenue
from apps.modules.cashier.serializers import CashExpenseSerializer, CashRevenueSerializer
from apps.modules.wallets.models import CashRegister
from apps.modules.wallets.resolution import get_or_create_bank_wallet_for_account
from apps.modules.corporate_card.models import CardExpense, CardRevenue
from apps.modules.corporate_card.serializers import CardExpenseSerializer, CardRevenueSerializer
from apps.modules.notes.models import Note
from apps.modules.investments.serializers import (
    InvestPayoutScheduleSerializer,
    InvestReturnSerializer,
    ProjectInvestmentSerializer,
)
from apps.modules.requests.expense_refs import (
    expense_ref_target_for,
    resolve_request_expense_ref,
)
from apps.modules.requests.expense_compliance import request_is_payed_missing_portal_expense
from apps.modules.requests.models import Approval, Request
from apps.modules.requests.payment_type_families import canonical_payment_type
from apps.modules.vendors.models import Vendor
from apps.modules.vendors.serializers import VendorSerializer
from apps.modules.clients_debt.serializers import ClientDebtSnapshotSerializer
from apps.tenants.permissions import has_effective_module_access
from apps.tenants.models import TenantMembership, TenantUserRole

User = get_user_model()
logger = logging.getLogger(__name__)


def _bind_cash_wallet_by_register_name(*, attrs: dict, tenant, instance) -> dict:
    """
    Optional n8n helper:
    allow `cash_register_name` in payload and map it to `wallet`.
    """
    raw_name = attrs.pop("cash_register_name", None)
    if raw_name is None:
        return attrs

    name = str(raw_name or "").strip()
    logger.info(
        "n8n cash register lookup started tenant_id=%s raw_name=%r normalized_name=%r",
        getattr(tenant, "id", None),
        raw_name,
        name,
    )
    if not name:
        raise serializers.ValidationError({"cash_register_name": "Название кассы не может быть пустым."})

    matches = list(
        CashRegister.objects.filter(tenant=tenant, name=name)
        .select_related("wallet")
        .order_by("id")[:2]
    )
    if not matches:
        available = list(
            CashRegister.objects.filter(tenant=tenant)
            .order_by("id")
            .values_list("id", "name")
        )
        logger.warning(
            "n8n cash register lookup failed tenant_id=%s normalized_name=%r available=%r",
            getattr(tenant, "id", None),
            name,
            available,
        )
        available_names = [row_name for _, row_name in available if str(row_name or "").strip()]
        details = (
            f"Касса с названием '{name}' не найдена."
            + (f" Доступные кассы: {', '.join(available_names)}." if available_names else "")
        )
        raise serializers.ValidationError({"cash_register_name": details})
    if len(matches) > 1:
        raise serializers.ValidationError(
            {"cash_register_name": "Найдено несколько касс с таким названием. Укажите wallet_id."}
        )

    reg = matches[0]
    wallet = getattr(reg, "wallet", None)
    if wallet is None:
        raise serializers.ValidationError({"cash_register_name": "Для выбранной кассы не найден wallet."})

    # Keep currency consistency when payload explicitly provides currency.
    payload_currency = attrs.get("currency")
    effective_currency = payload_currency
    if effective_currency is None and instance is not None:
        effective_currency = getattr(instance, "currency", None)
    if effective_currency and str(effective_currency).strip() != str(reg.currency).strip():
        raise serializers.ValidationError(
            {"cash_register_name": "Валюта кассы не совпадает с валютой операции."}
        )

    attrs["wallet"] = wallet
    return attrs


class N8nVendorImportSerializer(VendorSerializer):
    id = serializers.IntegerField(required=False)

    def to_internal_value(self, data):
        from collections.abc import Mapping
        if isinstance(data, Mapping):
            data = dict(data)
            if "account_number" not in data and "account_no" in data:
                data["account_number"] = data.get("account_no")
        return serializers.ModelSerializer.to_internal_value(self, data)

    class Meta(VendorSerializer.Meta):
        read_only_fields = ["tenant", "created_at", "created_by"]


class N8nCashExpenseImportSerializer(CashExpenseSerializer):
    id = serializers.IntegerField(required=False)
    cash_register_name = serializers.CharField(required=False, allow_blank=True)

    def to_internal_value(self, data):
        from collections.abc import Mapping
        if isinstance(data, Mapping):
            data = dict(data)
        return serializers.ModelSerializer.to_internal_value(self, data)

    class Meta(CashExpenseSerializer.Meta):
        fields = CashExpenseSerializer.Meta.fields + ["cash_register_name"]
        read_only_fields = [
            "expense_year",
            "expense_month",
            "expense_day",
            "created_at",
            "created_by",
            "has_request",
            "has_paid_request",
            "matched_request_id",
        ]

    def validate(self, attrs):
        attrs = _bind_cash_wallet_by_register_name(
            attrs=attrs,
            tenant=getattr(self.context.get("request"), "tenant", None),
            instance=self.instance,
        )
        return super().validate(attrs)


class N8nCashRevenueImportSerializer(CashRevenueSerializer):
    id = serializers.IntegerField(required=False)
    cash_register_name = serializers.CharField(required=False, allow_blank=True)

    class Meta(CashRevenueSerializer.Meta):
        fields = CashRevenueSerializer.Meta.fields + ["cash_register_name"]
        read_only_fields = ["created_at", "created_by"]

    def validate(self, attrs):
        attrs = _bind_cash_wallet_by_register_name(
            attrs=attrs,
            tenant=getattr(self.context.get("request"), "tenant", None),
            instance=self.instance,
        )
        return super().validate(attrs)


class N8nPayrollLineImportSerializer(serializers.ModelSerializer):
    """Upsert payroll line by id; doc_id ties to PayrollDocument (auto-created)."""

    id = serializers.IntegerField(required=False)
    doc_id = serializers.CharField(write_only=True)

    class Meta:
        model = PayrollLine
        fields = [
            "id",
            "doc_id",
            "line_no",
            "employee",
            "item",
            "description",
            "sum",
            "days_plan",
            "days_fact",
            "period_start",
            "period_end",
            "approval",
        ]

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret["doc_id"] = instance.document.doc_id
        return ret

    @staticmethod
    def _resolve_employee(tenant, raw_name):
        name = str(raw_name or "").strip()
        if not name:
            return None
        # Employee.full_name is max_length=200; a longer name (real-world garbage or a
        # concatenated field from the n8n source) would otherwise raise a DataError
        # (500) on an import that works fine today. Skip the employee_fk link instead —
        # the raw name is still stored on PayrollLine.employee (a TextField, unbounded)
        # so legacy/manual matching is unaffected.
        if len(name) > 200:
            logger.warning(
                "n8n payroll: employee name exceeds 200 chars, skipping employee_fk link tenant_id=%s name=%r",
                getattr(tenant, "id", None),
                name,
            )
            return None
        employee, _ = Employee.objects.get_or_create(tenant=tenant, full_name=name)
        return employee

    def create(self, validated_data):
        line_id = validated_data.pop("id", None)
        doc_id = validated_data.pop("doc_id")
        tenant = self.context["request"].tenant
        # New docs follow the tenant's current payout mode (switchable: n8n docs on a
        # portal-mode tenant get portal payouts too); only applies on create, so a doc
        # already imported keeps whatever mode it was created with even if the tenant's
        # setting changes later.
        doc, _ = PayrollDocument.objects.get_or_create(
            tenant=tenant, doc_id=doc_id, defaults={"payout_mode": tenant.payroll_payout_mode}
        )
        validated_data["employee_fk"] = self._resolve_employee(tenant, validated_data.get("employee"))
        if line_id is None:
            return PayrollLine.objects.create(document=doc, **validated_data)
        return PayrollLine.objects.create(id=line_id, document=doc, **validated_data)

    def update(self, instance, validated_data):
        tenant = self.context["request"].tenant
        doc_id = validated_data.pop("doc_id", None)
        if doc_id is not None:
            doc, _ = PayrollDocument.objects.get_or_create(
                tenant=tenant, doc_id=doc_id, defaults={"payout_mode": tenant.payroll_payout_mode}
            )
            validated_data["document"] = doc
        if "employee" in validated_data:
            validated_data["employee_fk"] = self._resolve_employee(tenant, validated_data["employee"])
        validated_data.pop("id", None)
        return super().update(instance, validated_data)


def _inject_statement_wallet_from_query(serializer, attrs: dict) -> None:
    """
    A bank-statement import (single or batch) may pin the target wallet to a specific
    tenant bank account via `?our_account_no=...&our_mfo=...` on the request URL. Resolved
    once per HTTP call but applied per item, because _N8nBatchBaseView forwards the batch
    request's GET to every item's synthetic per-item request. An explicit `wallet_id`
    already present on the item (attrs["wallet"] set) always wins and is left untouched.
    """
    if attrs.get("wallet") is not None:
        return
    request_obj = serializer.context.get("request")
    query = getattr(request_obj, "GET", None) or {}
    account_no = str(query.get("our_account_no") or "").strip()
    if not account_no:
        return
    tenant = getattr(request_obj, "tenant", None)
    if tenant is None:
        return
    mfo = str(query.get("our_mfo") or "").strip()
    if len(account_no) > 34 or len(mfo) > 10:
        raise serializers.ValidationError(
            {"our_account_no": "our_account_no (max 34 chars) / our_mfo (max 10 chars) exceed the allowed length."}
        )
    attrs["wallet"] = get_or_create_bank_wallet_for_account(tenant=tenant, account_no=account_no, mfo=mfo)


class N8nBankExpenseImportSerializer(BankExpenseSerializer):
    id = serializers.IntegerField(required=False, allow_null=True)
    vendor_name = serializers.CharField(required=False, allow_blank=True, write_only=True)
    account_name = serializers.CharField(required=False, allow_blank=True, write_only=True)
    counterparty = serializers.CharField(required=False, allow_blank=True, write_only=True)

    def validate(self, attrs):
        tenant = getattr(self.context.get("request"), "tenant", None)
        self.context["allow_missing_vendor"] = True
        raw_account_no = attrs.get("account_no")
        account_no = str(raw_account_no or "").strip()
        vendor_name = str(attrs.pop("vendor_name", "") or "").strip()
        account_name = str(attrs.pop("account_name", "") or "").strip()
        counterparty = str(attrs.pop("counterparty", "") or "").strip()
        lookup_name = vendor_name or account_name or counterparty

        # When account_no is provided, let base BankExpenseSerializer resolve vendor by account.
        if attrs.get("vendor") is None and tenant and lookup_name and not account_no:
            matches = list(
                Vendor.objects.filter(
                    tenant=tenant,
                    kind=Vendor.KIND_TRANSFER,
                    name=lookup_name,
                )
                .order_by("id")[:2]
            )
            if not matches:
                raise serializers.ValidationError(
                    {"vendor_name": f"Transfer vendor with name '{lookup_name}' not found in current tenant."}
                )
            if len(matches) > 1:
                raise serializers.ValidationError(
                    {"vendor_name": f"Multiple transfer vendors found with name '{lookup_name}'."}
                )
            attrs["vendor"] = matches[0]
        _inject_statement_wallet_from_query(self, attrs)
        return super().validate(attrs)

    class Meta(BankExpenseSerializer.Meta):
        fields = BankExpenseSerializer.Meta.fields + ["vendor_name", "account_name", "counterparty"]
        read_only_fields = [
            "created_at",
            "created_by",
            "has_request",
            "has_paid_request",
            "matched_request_id",
        ]


class N8nBankRevenueImportSerializer(BankRevenueSerializer):
    id = serializers.IntegerField(required=False, allow_null=True)

    def validate(self, attrs):
        _inject_statement_wallet_from_query(self, attrs)
        return super().validate(attrs)

    class Meta(BankRevenueSerializer.Meta):
        read_only_fields = ["created_at", "created_by"]


class N8nCardExpenseImportSerializer(CardExpenseSerializer):
    id = serializers.IntegerField(required=False)

    class Meta(CardExpenseSerializer.Meta):
        read_only_fields = ["created_at", "created_by"]


class N8nCardRevenueImportSerializer(CardRevenueSerializer):
    id = serializers.IntegerField(required=False)

    class Meta(CardRevenueSerializer.Meta):
        read_only_fields = ["created_at", "created_by", "bank_expense_exists"]


class N8nClientDebtImportSerializer(ClientDebtSnapshotSerializer):
    id = serializers.IntegerField(required=False)

    class Meta(ClientDebtSnapshotSerializer.Meta):
        read_only_fields = ["created_at", "created_by"]


class N8nInvestReturnImportSerializer(InvestReturnSerializer):
    id = serializers.IntegerField(required=False)

    class Meta(InvestReturnSerializer.Meta):
        read_only_fields = ["tenant", "created_at", "last_edit_at", "created_by"]


class N8nInvestPayoutScheduleImportSerializer(InvestPayoutScheduleSerializer):
    id = serializers.IntegerField(required=False)

    class Meta(InvestPayoutScheduleSerializer.Meta):
        read_only_fields = ["tenant", "created_at", "last_edit_at", "created_by"]


class N8nProjectInvestmentImportSerializer(ProjectInvestmentSerializer):
    id = serializers.IntegerField(required=False)
    funding_method_required_on_create = False

    class Meta(ProjectInvestmentSerializer.Meta):
        read_only_fields = ["tenant", "created_at", "last_edit_at", "created_by"]


class N8nRequestImportSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(required=False)
    requester = serializers.PrimaryKeyRelatedField(queryset=User.objects.all(), required=False, allow_null=True)
    vendor_ref = serializers.PrimaryKeyRelatedField(queryset=Vendor.objects.all(), required=False, allow_null=True)
    billing_date = serializers.DateField(required=False)
    description = serializers.CharField(allow_blank=True, required=False, default="")
    # Read-only: lets a caller that just upserted a copy (or re-synced an existing one)
    # tell in the same response whether it's still PAYED-but-missing-its-expense here,
    # without a second request. Same rule as the portal's `payed_missing_expense` filter.
    is_missing_expense = serializers.SerializerMethodField()

    # Still open once the request is paid: its expense may arrive later than the payment.
    EXPENSE_FIELDS = ("expense_id", "expense_year", "expense_month", "expense_day")
    # What `resolve_request_expense_ref` looks at.
    EXPENSE_REF_INPUTS = ("expense_id", "expense_year", "amount", "payment_type", "category")

    class Meta:
        model = Request
        fields = [
            "id",
            "company_payer",
            "category",
            "vendor",
            "vendor_ref",
            "title",
            "description",
            "amount",
            "currency",
            "payment_type",
            "urgency",
            "requester",
            "payment_purpose",
            "submitted_at",
            "status",
            "payed_at",
            "expense_id",
            "file_link",
            "expense_year",
            "expense_month",
            "expense_day",
            "billing_date",
            "is_missing_expense",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tenant = getattr(self.context.get("request"), "tenant", None)
        if tenant:
            self.fields["vendor_ref"].queryset = Vendor.objects.filter(tenant=tenant)

    def get_is_missing_expense(self, obj):
        tenant = getattr(self.context.get("request"), "tenant", None)
        if tenant is None:
            return False
        return request_is_payed_missing_portal_expense(obj, tenant=tenant)

    def validate_requester(self, value):
        tenant = getattr(self.context.get("request"), "tenant", None)
        if value is None or tenant is None:
            return value
        is_member = TenantMembership.objects.filter(tenant=tenant, user=value, is_active=True).exists()
        roles = list(
            TenantUserRole.objects.filter(tenant=tenant, user=value).values_list("role", flat=True).distinct()
        )
        if not is_member:
            raise serializers.ValidationError(
                (
                    f"Requester must be an active tenant member. "
                    f"tenant_id={tenant.id}, tenant_subdomain={tenant.subdomain}, "
                    f"requester_id={value.id}, requester_username={value.username}, roles={roles}"
                )
            )
        if not TenantUserRole.objects.filter(
            tenant=tenant, user=value, role=TenantUserRole.ROLE_REQUESTER
        ).exists():
            raise serializers.ValidationError(
                (
                    f"Requester must have role 'requester' in this tenant. "
                    f"tenant_id={tenant.id}, tenant_subdomain={tenant.subdomain}, "
                    f"requester_id={value.id}, requester_username={value.username}, roles={roles}"
                )
            )
        return value

    def validate_vendor_ref(self, value):
        tenant = getattr(self.context.get("request"), "tenant", None)
        if value is None or tenant is None:
            return value
        if value.tenant_id != tenant.id:
            raise serializers.ValidationError("Vendor must belong to this tenant.")
        return value

    def _is_closed(self):
        """Approvers have seen the request, or it stands for a payroll accrual: its content is fixed."""
        req = self.instance
        if req is None:
            return False
        return (
            req.status != Request.STATUS_DRAFT
            or req.expense_ref_target == Request.EXPENSE_REF_TARGET_PAYROLL
            or req.approvals.exists()
        )

    def _awaits_expense(self):
        """Paid, but the expense is not linked or has been deleted: the rule of `requests/missing-expense/`.

        An approved request is not included: with a link its payment would skip the write-off.
        """
        return request_is_payed_missing_portal_expense(self.instance, tenant=self.instance.tenant)

    def _differs(self, name, value):
        stored = getattr(self.instance, name)
        if isinstance(stored, str):
            stored = stored.strip()  # incoming strings are trimmed by the field
        return (None if value == "" else value) != (None if stored == "" else stored)

    def _refuse_approval_bypass(self, attrs, *, closed):
        """The status is moved only by the approval workflow (portal, Telegram, bank reconciliation).

        A status written here would skip the approvals and everything that follows a payment. Any
        change is refused, not only APPROVED / PAYED: a progress status without approval rows is
        routed on to APPROVED, and a step back to DRAFT would unlock the content. A closed request
        accepts only its missing expense. Repeating the stored values is allowed.
        """
        current_status = self.instance.status if self.instance else Request.STATUS_DRAFT
        current_payed_at = self.instance.payed_at if self.instance else None
        errors = {}
        if attrs.get("status", current_status) != current_status:
            errors["status"] = (
                "Статус заявки меняется только через согласование, через интеграцию его изменить нельзя. "
                "Новая заявка создаётся черновиком."
            )
        if attrs.get("payed_at", current_payed_at) != current_payed_at:
            errors["payed_at"] = "Дату оплаты нельзя изменить через интеграцию."
        if closed:
            # The title is always rewritten by the model.
            skipped = {"status", "payed_at", "title"}
            if self._awaits_expense():
                skipped.update(self.EXPENSE_FIELDS)
            for name, value in attrs.items():
                if name not in skipped and self._differs(name, value):
                    errors[name] = (
                        "Заявка уже на согласовании, согласована или создана по начислению ЗП: "
                        "изменить это поле через интеграцию нельзя."
                    )
        if errors:
            raise serializers.ValidationError(errors)

    def _should_resolve_expense_ref(self, attrs, *, closed):
        """An existing link is kept unless an open draft changes what it was resolved from.

        Payroll accruals and reconciliations set the link without `expense_id`, so resolving it
        again on every edit would drop it.
        """
        if self.instance is None:
            return True
        if closed:
            return self._awaits_expense()
        return self.instance.expense_ref_id is None or any(
            name in attrs and self._differs(name, attrs[name]) for name in self.EXPENSE_REF_INPUTS
        )

    def validate(self, attrs):
        closed = self._is_closed()
        self._refuse_approval_bypass(attrs, closed=closed)
        tenant = getattr(self.context.get("request"), "tenant", None)
        vendor_ref = attrs.get("vendor_ref")
        payment_type = attrs.get("payment_type")
        if self.instance is not None:
            if vendor_ref is None and "vendor_ref" not in attrs:
                vendor_ref = self.instance.vendor_ref
            if payment_type is None:
                payment_type = self.instance.payment_type
        # A vendor renamed later must not rewrite a closed request.
        if vendor_ref and payment_type and not closed:
            expected_kind = Vendor.KIND_CASH if canonical_payment_type(payment_type) == Request.PAYMENT_TYPE_CASH else Vendor.KIND_TRANSFER
            if vendor_ref.kind != expected_kind:
                raise serializers.ValidationError(
                    {"vendor_ref": "Vendor payment type does not match request payment type."}
                )
            attrs["vendor"] = vendor_ref.name
        if self.instance is None and "billing_date" not in attrs:
            raise serializers.ValidationError({"billing_date": "This field is required."})
        if self.instance is None and "requester" not in attrs:
            raise serializers.ValidationError({"requester": "This field is required."})
        if not self._should_resolve_expense_ref(attrs, closed=closed):
            return attrs
        effective_payment_type = attrs.get("payment_type")
        if effective_payment_type is None and self.instance is not None:
            effective_payment_type = self.instance.payment_type
        effective_category = attrs.get("category")
        if effective_category is None and self.instance is not None:
            effective_category = self.instance.category
        expense_id_val = attrs.get("expense_id")
        if expense_id_val is None and self.instance is not None and "expense_id" not in attrs:
            expense_id_val = self.instance.expense_id
        effective_expense_year = attrs.get("expense_year")
        if effective_expense_year is None and self.instance is not None:
            effective_expense_year = self.instance.expense_year
        effective_amount = attrs.get("amount")
        if effective_amount is None and self.instance is not None:
            effective_amount = self.instance.amount
        eid = str(expense_id_val or "").strip()
        if not eid:
            if not closed:
                attrs["expense_ref_id"] = None
                attrs["expense_ref_target"] = None
        else:
            ref, normalized_expense_id = resolve_request_expense_ref(
                tenant=tenant,
                payment_type=effective_payment_type,
                category=effective_category,
                expense_id_raw=expense_id_val,
                expense_year=effective_expense_year,
                amount=effective_amount,
            )
            if ref is None and closed:
                return attrs
            tgt = expense_ref_target_for(payment_type=effective_payment_type, category=effective_category) if ref else None
            attrs["expense_ref_id"] = ref
            attrs["expense_ref_target"] = tgt
            if normalized_expense_id and canonical_payment_type(effective_payment_type) in (
                Request.PAYMENT_TYPE_CASH,
                Request.PAYMENT_TYPE_PAYROLL,
            ):
                attrs["expense_id"] = normalized_expense_id

        return attrs


class N8nApprovalImportSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(required=False)
    approver_user = serializers.PrimaryKeyRelatedField(queryset=User.objects.all(), required=False, allow_null=True)
    request = serializers.PrimaryKeyRelatedField(queryset=Request.objects.all())
    # Derived from telegram_message (single source of truth); kept for API stability.
    gateway_message_id = serializers.ReadOnlyField()
    message_sent = serializers.ReadOnlyField()
    message_sent_at = serializers.ReadOnlyField()

    class Meta:
        model = Approval
        fields = [
            "id",
            "request",
            "approver_user",
            "approver_recipient_id",
            "approver_external_user_id",
            "gateway_message_id",
            "message_sent",
            "message_sent_at",
            "step",
            "step_type",
            "decision",
            "comment",
            "decided_at",
            "resend_batch_id",
            "resend_key",
            "replaced_approval",
        ]
        extra_kwargs = {
            "step": {"required": False},
            "step_type": {"required": False},
            "decision": {"required": False},
        }

    def validate_request(self, value):
        tenant = getattr(self.context.get("request"), "tenant", None)
        if tenant and value.tenant_id != tenant.id:
            raise serializers.ValidationError("Request must belong to this tenant.")
        return value

    def validate_approver_user(self, value):
        tenant = getattr(self.context.get("request"), "tenant", None)
        if value is None or tenant is None:
            return value
        is_member = TenantMembership.objects.filter(tenant=tenant, user=value, is_active=True).exists()
        roles = list(
            TenantUserRole.objects.filter(tenant=tenant, user=value).values_list("role", flat=True).distinct()
        )
        if not is_member:
            raise serializers.ValidationError(
                (
                    f"Approver user must be an active tenant member. "
                    f"tenant_id={tenant.id}, tenant_subdomain={tenant.subdomain}, "
                    f"approver_user_id={value.id}, approver_username={value.username}, roles={roles}"
                )
            )
        return value

    def validate(self, attrs):
        if self.instance is None and "approver_user" not in attrs:
            raise serializers.ValidationError({"approver_user": "This field is required."})
        self._refuse_decision(attrs)
        return attrs

    def _refuse_decision(self, attrs):
        """A decision is made only by the approver (portal, Telegram) through confirm_approval_by_id.

        The integration token names no approver, and a decision written here would skip the step
        check, the payment guards and the request status. A decided row is a record of who decided
        and at which step, so nothing in it changes. Repeating the stored values is allowed.
        """
        current_decision = self.instance.decision if self.instance else Approval.DECISION_PENDING
        current_decided_at = self.instance.decided_at if self.instance else None
        errors = {}
        if attrs.get("decision", current_decision) != current_decision:
            errors["decision"] = "Решение принимает согласующий в портале или Telegram, через интеграцию его изменить нельзя."
        if attrs.get("decided_at", current_decided_at) != current_decided_at:
            errors["decided_at"] = "Дату решения нельзя изменить через интеграцию."
        if self.instance is not None and attrs.get("request", self.instance.request) != self.instance.request:
            errors["request"] = "Согласование нельзя перенести в другую заявку."
        if current_decision != Approval.DECISION_PENDING:
            for name, value in attrs.items():
                if name not in errors and value != getattr(self.instance, name):
                    errors[name] = "Решение уже принято, согласование нельзя изменить."
        if errors:
            raise serializers.ValidationError(errors)


TARGET_TO_MODULE = {
    Note.TARGET_REQUEST: "requests",
    Note.TARGET_CASH: "cash",
    Note.TARGET_BANK: "bank",
}


class N8nNoteImportSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(required=False)

    class Meta:
        model = Note
        fields = [
            "id",
            "recipient_user",
            "target_type",
            "target_id",
            "message",
            "delivery_status",
            "delivery_error",
            "sent_at",
            "created_at",
            "created_by",
        ]
        read_only_fields = ["created_at", "created_by"]

    def validate_recipient_user(self, value):
        request = self.context["request"]
        tenant = request.tenant
        is_member = value.tenantmembership_set.filter(tenant=tenant, is_active=True).exists()
        if not is_member:
            raise serializers.ValidationError("Recipient must be an active tenant member.")
        if not value.telegram_chat_id:
            raise serializers.ValidationError("Recipient has no telegram_chat_id.")
        return value

    def validate(self, attrs):
        request = self.context["request"]
        tenant = request.tenant
        user = request.user
        target_type = attrs.get("target_type")
        target_id = attrs.get("target_id")
        if self.instance is not None:
            target_type = target_type if target_type is not None else self.instance.target_type
            target_id = target_id if target_id is not None else self.instance.target_id
        module_key = TARGET_TO_MODULE.get(target_type)
        if not module_key:
            raise serializers.ValidationError({"target_type": "Unsupported target type."})
        if not has_effective_module_access(user=user, tenant=tenant, module_key=module_key):
            raise serializers.ValidationError({"target_type": "No access to target module."})
        if target_type == Note.TARGET_REQUEST:
            exists = Request.objects.filter(tenant=tenant, id=target_id).exists()
        elif target_type == Note.TARGET_CASH:
            exists = CashExpense.objects.filter(tenant=tenant, id=target_id).exists()
        else:
            exists = BankExpense.objects.filter(tenant=tenant, id=target_id).exists()
        if not exists:
            raise serializers.ValidationError({"target_id": "Target entry not found in this tenant."})
        return attrs


class N8nIntercompanyCashReceiptSerializer(serializers.Serializer):
    """Payload of POST cash-withdrawals/intercompany-receipts/: PAYED request of another tenant → cash wallet here."""

    request_id = serializers.IntegerField(min_value=1)
    wallet_id = serializers.IntegerField(min_value=1)
