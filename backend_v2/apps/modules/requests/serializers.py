import logging
from datetime import date
from decimal import Decimal

from rest_framework import serializers
from django.urls import reverse
from django.contrib.auth import get_user_model
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import connection
from urllib.parse import quote

from apps.modules.requests.models import (
    Approval,
    Request,
    RequestAttachment,
    RequestComment,
    UserRequestApproval,
    RequestFormConfig,
    RequestFormPaymentTypeConfig,
    RequestFormPaymentTypeRequester,
    RequestFormPaymentTypeVendor,
    RequestPaymentPurposeConfig,
    RequestApprovalConfig,
    RequestApprovalPaymentTypeConfig,
    RequestApprovalStepConfig,
    RequestApprovalStepApproverConfig,
    RequestApprovalPurposeExceptionConfig,
    RequestCategory,
    AutoRequestTemplate,
)
from apps.modules.requests.payment_type_families import (
    INVEST_PAYMENT_TYPES,
    bank_like_payment_types,
    canonical_payment_type,
)
from apps.modules.requests.payment_type_policies import (
    check_request_mutation,
    get_payment_type_policy,
    is_payment_type_available,
)
from apps.modules.contracts.models import Contract
from apps.modules.contracts.services import tenant_has_contracts_module
from apps.modules.vendors.models import Vendor
from apps.modules.wallets.models import Wallet
from apps.modules.cashier.models import CashExpense
from apps.modules.bank_expenses.models import BankExpense
from apps.modules.corporate_card.models import CardExpense
from apps.modules.payroll.constants import MODULE_KEY as PAYROLL_MODULE_KEY
from apps.modules.payroll.models import PayrollDocument
from apps.modules.requests.expense_refs import (
    expense_ref_target_for,
    maybe_persist_request_expense_ref,
    resolve_request_expense_ref,
)
from apps.modules.requests.amortization import build_amortization_schedule_rows, is_request_amortized
from apps.modules.requests.approval_config_resolver import resolve_effective_payment_step_config_for_request
from apps.modules.requests.request_required import (
    RULE_OPERATOR_CHOICES,
    RULE_OPERATOR_EQ,
    request_not_required_field_options_for_payment_type,
)
from apps.modules.requests.telegram_webapp_links import normalize_tme_url, tenant_bot_mismatch_error
from apps.modules.serializers_guard import reject_client_pk_on_create
from apps.tenants.permissions import has_effective_module_access
from apps.tenants.models import TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()
_username_validator = UnicodeUsernameValidator()


def _display_user_name(user) -> str | None:
    if not user:
        return None
    full = (getattr(user, "full_name", "") or "").strip()
    return full or getattr(user, "username", None)


def payment_type_to_vendor_kind(payment_type: str) -> str:
    if canonical_payment_type(payment_type) == Request.PAYMENT_TYPE_CASH:
        return Vendor.KIND_CASH
    return Vendor.KIND_TRANSFER


def payment_type_to_create_module_key(payment_type: str) -> str | None:
    if canonical_payment_type(payment_type) == Request.PAYMENT_TYPE_CASH:
        return "cash"
    if payment_type in bank_like_payment_types():
        return "bank"
    if payment_type == Request.PAYMENT_TYPE_CARD:
        return "corporate_card"
    if payment_type == Request.PAYMENT_TYPE_PAYROLL:
        return None
    return None


def payment_action_mode_choices_for_payment_type(*, tenant, payment_type: str) -> list[str]:
    options = [
        RequestApprovalStepConfig.PAYMENT_ACTION_MODE_CALLBACK,
        RequestApprovalStepConfig.PAYMENT_ACTION_MODE_WEBAPP,
    ]
    module_key = payment_type_to_create_module_key(payment_type)
    if module_key and TenantModuleConfig.objects.filter(
        tenant=tenant,
        module_key=module_key,
        is_enabled=True,
    ).exists():
        options.append(RequestApprovalStepConfig.PAYMENT_ACTION_MODE_CREATE)
    return options


class PortalRequestSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(read_only=True)
    expense_link = serializers.SerializerMethodField()
    # For non-admins we always derive `requester` from `request.user` in `validate()`.
    # So `requester` must be optional at serializer level.
    requester = serializers.PrimaryKeyRelatedField(queryset=User.objects.all(), allow_null=True, required=False)
    requester_username = serializers.SerializerMethodField()
    created_by_username = serializers.SerializerMethodField()
    contract_label = serializers.SerializerMethodField()
    is_amortized = serializers.SerializerMethodField()
    amortization_schedule = serializers.SerializerMethodField()
    vendor_ref = serializers.PrimaryKeyRelatedField(queryset=Vendor.objects.all(), allow_null=True, required=False)
    contract_ref = serializers.PrimaryKeyRelatedField(queryset=Contract.objects.all(), allow_null=True, required=False)
    wallet_ref = serializers.PrimaryKeyRelatedField(queryset=Wallet.objects.all(), allow_null=True, required=False)
    contract_ref_info = serializers.SerializerMethodField(read_only=True)
    # `accounts/User` sends empty descriptions from UI/tests; model does not set `blank=True`,
    # so we allow blank explicitly at serializer level.
    description = serializers.CharField(allow_blank=True, required=False, default="")
    attachments = serializers.SerializerMethodField()

    class Meta:
        model = Request
        fields = [
            "id",
            "created_at",
            "created_by",
            "created_by_username",
            "expense_id",
            "expense_link",
            "company_payer",
            "category",
            "vendor",
            "vendor_ref",
            "contract_ref",
            "contract_ref_info",
            "wallet_ref",
            "contract_label",
            "title",
            "description",
            "amount",
            "currency",
            "payment_type",
            "urgency",
            "requester",
            "requester_username",
            "payment_purpose",
            "submitted_at",
            "status",
            "payed_at",
            "file_link",
            "attachments",
            "expense_year",
            "expense_month",
            "expense_day",
            "billing_date",
            "amortization_months",
            "amortization_start_date",
            "is_amortized",
            "amortization_schedule",
        ]
        read_only_fields = [
            "expense_link",
            "created_at",
            "created_by",
            "created_by_username",
            "contract_label",
            "status",
            # Written by the server only (file upload, n8n, transfer commands): a client value could
            # point the file endpoints at someone else's file.
            "file_link",
            "attachments",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request_obj = self.context.get("request")
        tenant = getattr(request_obj, "tenant", None)
        if tenant and "vendor_ref" in self.fields:
            self.fields["vendor_ref"].queryset = Vendor.objects.filter(tenant=tenant)
        if tenant and "contract_ref" in self.fields:
            self.fields["contract_ref"].queryset = Contract.objects.filter(tenant=tenant)
        if tenant and "wallet_ref" in self.fields:
            # Тип кошелька проверяется в validate (зависит от типа заявки: касса / банк для инвест-перечисления).
            self.fields["wallet_ref"].queryset = Wallet.objects.filter(tenant=tenant)

    def validate(self, attrs):
        reject_client_pk_on_create(self)
        request_obj = self.context.get("request")
        tenant = getattr(request_obj, "tenant", None)
        actor = getattr(request_obj, "user", None)

        is_tenant_admin = bool(
            tenant
            and actor
            and getattr(actor, "is_authenticated", False)
            and TenantUserRole.objects.filter(
                tenant=tenant,
                user=actor,
                role=TenantUserRole.ROLE_ADMIN,
            ).exists()
        )
        is_tenant_director = bool(
            tenant
            and actor
            and getattr(actor, "is_authenticated", False)
            and TenantUserRole.objects.filter(
                tenant=tenant,
                user=actor,
                role=TenantUserRole.ROLE_DIRECTOR,
            ).exists()
        )

        # Не-админы и не-директора: заявитель = текущий пользователь (поле requester из запроса игнорируется).
        if not is_tenant_admin and not is_tenant_director:
            attrs["requester"] = actor

        payment_type = attrs.get("payment_type")
        if payment_type is None and self.instance is not None:
            payment_type = self.instance.payment_type

        if payment_type:
            type_changed = self.instance is None or (
                "payment_type" in attrs and attrs["payment_type"] != self.instance.payment_type
            )
            # Доступность проверяется и без политики: инвест-типы без политики закрыты по умолчанию.
            if type_changed and not is_payment_type_available(tenant=tenant, payment_type=payment_type):
                raise serializers.ValidationError(
                    {"payment_type": "Тип заявки недоступен: инвестиционный режим выключен."}
                )
        policy = get_payment_type_policy(payment_type) if payment_type else None
        if policy is not None:
            attrs = policy.normalize_attrs(tenant=tenant, attrs=attrs, instance=self.instance)

        requester = attrs.get("requester")
        if requester is None and self.instance is not None:
            requester = self.instance.requester

        if requester is None:
            raise serializers.ValidationError({"requester": "Requester is required."})

        has_membership = TenantMembership.objects.filter(
            tenant=tenant, user=requester, is_active=True
        ).exists()
        if not has_membership:
            raise serializers.ValidationError(
                {"requester": "Requester must be an active member of this tenant."}
            )

        has_requester_role = TenantUserRole.objects.filter(
            tenant=tenant, user=requester, role=TenantUserRole.ROLE_REQUESTER
        ).exists()
        # Admin/director assigning themselves as requester (e.g. copying a request) don't need
        # the 'requester' role — they already have elevated tenant access.
        requester_is_privileged_actor = bool(
            actor and requester.pk == getattr(actor, "pk", None) and (is_tenant_admin or is_tenant_director)
        )
        if not has_requester_role and not requester_is_privileged_actor:
            roles = list(
                TenantUserRole.objects.filter(tenant=tenant, user=requester)
                .values_list("role", flat=True)
                .distinct()
            )
            raise serializers.ValidationError(
                {
                    "requester": (
                        "Requester must have role 'requester' in this tenant. "
                        f"tenant_id={tenant.id}, tenant_subdomain={tenant.subdomain}, "
                        f"requester_id={requester.id}, requester_username={requester.username}, roles={roles}"
                    )
                }
            )

        # Adaptive request-form config validation (tenant-level, optional).
        cfg = RequestFormConfig.objects.filter(tenant=tenant).first()
        if cfg and payment_type:
            pt_cfg = RequestFormPaymentTypeConfig.objects.filter(
                config=cfg,
                payment_type=payment_type,
            ).first()
            if not pt_cfg or not pt_cfg.is_enabled:
                raise serializers.ValidationError(
                    {"payment_type": "This payment type is disabled by request form configuration."}
                )

            company_payer = attrs.get("company_payer")
            if company_payer is None and self.instance is not None:
                company_payer = self.instance.company_payer
            if not str(company_payer or "").strip() and pt_cfg.default_company_payer:
                attrs["company_payer"] = pt_cfg.default_company_payer

            # The configured requester subset only limits who is *offered* in the
            # portal UI's requester picker (see form-options); it is not a hard
            # server-side gate. A non-admin/non-director actor can never submit as
            # anyone but themselves anyway (enforced above), and an admin/director
            # explicitly assigning a requester already went through their own
            # judgement — the picker's option list is the actual guardrail for
            # everyone else.

            expected_kind = payment_type_to_vendor_kind(payment_type)
            vendor_ref = attrs.get("vendor_ref")
            if vendor_ref is None and "vendor_ref" not in attrs and self.instance is not None:
                vendor_ref = self.instance.vendor_ref

            vendor_value = attrs.get("vendor")
            if vendor_value is None and self.instance is not None:
                vendor_value = self.instance.vendor
            vendor_value = str(vendor_value or "").strip()
            allowed_vendor_ids = list(
                RequestFormPaymentTypeVendor.objects.filter(payment_type_config=pt_cfg).values_list(
                    "vendor_id", flat=True
                )
            )
            if allowed_vendor_ids:
                vref = vendor_ref
                if not vref and vendor_value:
                    vref = Vendor.objects.filter(
                        tenant=tenant, name=vendor_value, kind=expected_kind
                    ).first()
                    if vref:
                        attrs["vendor_ref"] = vref
                        vendor_ref = vref
                if vendor_ref or vendor_value:
                    if not vendor_ref:
                        raise serializers.ValidationError(
                            {"vendor_ref": "Select a vendor from the directory or provide a valid vendor."}
                        )
                    if vendor_ref.id not in set(allowed_vendor_ids):
                        raise serializers.ValidationError(
                            {"vendor_ref": "Vendor is not allowed for this payment type."}
                        )

            # Payment purpose restrictions + auto category.
            purpose_value = attrs.get("payment_purpose")
            if purpose_value is None and self.instance is not None:
                purpose_value = self.instance.payment_purpose
            purpose_value = str(purpose_value or "").strip()

            purpose_rows = list(
                RequestPaymentPurposeConfig.objects.filter(payment_type_config=pt_cfg, is_active=True)
            )
            if purpose_rows:
                if not purpose_value:
                    raise serializers.ValidationError({"payment_purpose": "Payment purpose is required."})
                matched = next((p for p in purpose_rows if p.name == purpose_value), None)
                if not matched:
                    raise serializers.ValidationError(
                        {"payment_purpose": "Payment purpose is not allowed for this payment type."}
                    )
                # Category is derived from purpose mapping.
                attrs["category"] = matched.category

        vref = attrs.get("vendor_ref")
        if vref is None and "vendor_ref" not in attrs and self.instance is not None:
            vref = self.instance.vendor_ref
        if "vendor_ref" in attrs and attrs.get("vendor_ref") is None:
            vref = None
        if payment_type and vref:
            if vref.tenant_id != tenant.id:
                raise serializers.ValidationError({"vendor_ref": "Vendor must belong to this tenant."})
            if vref.kind != payment_type_to_vendor_kind(payment_type):
                raise serializers.ValidationError(
                    {"vendor_ref": "Vendor payment type does not match request payment type."}
                )
        if vref:
            attrs["vendor"] = vref.name
        elif "vendor_ref" in attrs and attrs.get("vendor_ref") is None:
            attrs["vendor"] = (attrs.get("vendor") or "") if attrs.get("vendor") is not None else ""

        cref = attrs.get("contract_ref")
        if cref is None and "contract_ref" not in attrs and self.instance is not None:
            cref = self.instance.contract_ref
        contracts_active = tenant_has_contracts_module(tenant=tenant)
        if not contracts_active:
            attrs["contract_ref"] = None
        else:
            if cref:
                if cref.tenant_id != tenant.id:
                    raise serializers.ValidationError({"contract_ref": "Договор принадлежит другому тенанту."})
                if vref and cref.vendor_id != vref.id:
                    raise serializers.ValidationError(
                        {"contract_ref": "Договор не соответствует выбранному поставщику."}
                    )
                if cref.contract_status != Contract.STATUS_ACCEPTED:
                    raise serializers.ValidationError(
                        {"contract_ref": "Договор не принят и не может использоваться."}
                    )

            if cfg and payment_type:
                pt_cr = RequestFormPaymentTypeConfig.objects.filter(
                    config=cfg, payment_type=payment_type
                ).first()
                if pt_cr and pt_cr.contracts_required:
                    if not vref:
                        raise serializers.ValidationError(
                            {"contract_ref": "Сначала выберите поставщика."}
                        )
                    if not cref:
                        raise serializers.ValidationError(
                            {"contract_ref": "Договор обязателен для этого типа оплаты."}
                        )

        wref = attrs.get("wallet_ref")
        if wref is None and "wallet_ref" not in attrs and self.instance is not None:
            wref = self.instance.wallet_ref
        if wref:
            if wref.tenant_id != tenant.id:
                raise serializers.ValidationError({"wallet_ref": "Касса должна принадлежать этому тенанту."})
            if payment_type == Request.PAYMENT_TYPE_INVEST_TRANSFER:
                if wref.wallet_type != Wallet.Type.BANK:
                    raise serializers.ValidationError(
                        {"wallet_ref": "Для инвест. перечисления нужен банковский кошелёк."}
                    )
            else:
                if wref.wallet_type != Wallet.Type.CASH:
                    raise serializers.ValidationError(
                        {"wallet_ref": "Можно выбрать только кассу (наличный кошелёк)."}
                    )
                effective_currency = attrs.get("currency") or (
                    self.instance.currency if self.instance is not None else None
                )
                if effective_currency and wref.currency != effective_currency:
                    raise serializers.ValidationError(
                        {"wallet_ref": "Валюта кассы не совпадает с валютой заявки."}
                    )

        if self.instance is not None:
            check_request_mutation(request_obj=self.instance, attrs=attrs)

        effective_pt = attrs.get("payment_type")
        if effective_pt is None and self.instance is not None:
            effective_pt = self.instance.payment_type
        effective_cat = attrs.get("category")
        if effective_cat is None and self.instance is not None:
            effective_cat = self.instance.category
        expense_id_val = attrs.get("expense_id")
        if expense_id_val is None and self.instance is not None and "expense_id" not in attrs:
            expense_id_val = self.instance.expense_id
        elif "expense_id" in attrs:
            expense_id_val = attrs.get("expense_id")
        eid = str(expense_id_val or "").strip()
        effective_expense_year = attrs.get("expense_year")
        if effective_expense_year is None and self.instance is not None:
            effective_expense_year = self.instance.expense_year
        effective_amount = attrs.get("amount")
        if effective_amount is None and self.instance is not None:
            effective_amount = self.instance.amount
        if not eid:
            attrs["expense_ref_id"] = None
            attrs["expense_ref_target"] = None
        else:
            ref, normalized_expense_id = resolve_request_expense_ref(
                tenant=tenant,
                payment_type=effective_pt,
                category=effective_cat,
                expense_id_raw=eid,
                expense_year=effective_expense_year,
                amount=effective_amount,
            )
            tgt = expense_ref_target_for(payment_type=effective_pt, category=effective_cat) if ref else None
            attrs["expense_ref_id"] = ref
            attrs["expense_ref_target"] = tgt
            if normalized_expense_id and canonical_payment_type(effective_pt) in (
                Request.PAYMENT_TYPE_CASH,
                Request.PAYMENT_TYPE_PAYROLL,
            ):
                attrs["expense_id"] = normalized_expense_id

        if self.context.get("submit_for_approval"):
            amt = attrs.get("amount")
            if amt is None and self.instance is not None:
                amt = self.instance.amount
            try:
                dec = Decimal(str(amt)) if amt is not None else Decimal("0")
            except Exception:
                dec = Decimal("0")
            if dec <= 0:
                raise serializers.ValidationError(
                    {"amount": "Amount must be greater than zero to submit for approval."}
                )

        amortization_months = attrs.get("amortization_months")
        if amortization_months is None and self.instance is not None:
            amortization_months = self.instance.amortization_months
        if amortization_months is None:
            amortization_months = 1
        try:
            months_value = int(amortization_months)
        except (TypeError, ValueError):
            raise serializers.ValidationError({"amortization_months": "Use an integer from 1 to 6."})
        if months_value < 1 or months_value > 6:
            raise serializers.ValidationError({"amortization_months": "Value must be between 1 and 6."})
        attrs["amortization_months"] = months_value

        billing_date = attrs.get("billing_date")
        if billing_date is None and self.instance is not None:
            billing_date = self.instance.billing_date
        if isinstance(billing_date, date):
            attrs["amortization_start_date"] = billing_date.replace(day=1)

        return attrs

    def get_requester_username(self, obj):
        return _display_user_name(obj.requester)

    def get_contract_ref_info(self, obj):
        contract = obj.contract_ref
        if not contract:
            return None
        return {
            "id": contract.id,
            "contract_number": contract.contract_number,
            "date_from": contract.date_from.strftime("%d.%m.%Y") if contract.date_from else None,
            "date_to": contract.date_to.strftime("%d.%m.%Y") if contract.date_to else None,
        }

    def get_created_by_username(self, obj):
        if not obj.created_by_id:
            return None
        return _display_user_name(getattr(obj, "created_by", None))

    def get_contract_label(self, obj):
        cref = getattr(obj, "contract_ref", None)
        if cref is None:
            return None
        number = (getattr(cref, "contract_number", None) or "").strip()
        return number or None

    def get_is_amortized(self, obj):
        return is_request_amortized(obj)

    def get_amortization_schedule(self, obj):
        return build_amortization_schedule_rows(obj)

    def get_expense_link(self, obj):
        request = self.context.get("request")
        tenant = getattr(request, "tenant", None)
        user = getattr(request, "user", None)

        raw = str(getattr(obj, "expense_id", None) or "").strip()
        ref_id = None
        if tenant:
            ref_id = maybe_persist_request_expense_ref(request_obj=obj, tenant=tenant)
        else:
            ref_id = obj.expense_ref_id or None

        pt = obj.payment_type

        if ref_id is not None and pt == Request.PAYMENT_TYPE_PAYROLL and has_effective_module_access(
            user=user, tenant=tenant, module_key=PAYROLL_MODULE_KEY
        ):
            payroll_doc = PayrollDocument.objects.filter(tenant=tenant, id=ref_id).first()
            if payroll_doc:
                rel = reverse("payroll-documents-detail", kwargs={"pk": payroll_doc.pk})
                url = request.build_absolute_uri(rel) if request else rel
                return {
                    "module": "payroll",
                    "expense_type": "payroll",
                    "id": payroll_doc.pk,
                    "doc_id": payroll_doc.doc_id,
                    "url": url,
                }

        if ref_id is not None and canonical_payment_type(pt) == Request.PAYMENT_TYPE_CASH and has_effective_module_access(
            user=user, tenant=tenant, module_key="cash"
        ):
            cash_expense = CashExpense.objects.filter(tenant=tenant, id=ref_id).first()
            if cash_expense:
                rel = reverse("cash-expenses-detail", kwargs={"pk": cash_expense.id})
                url = request.build_absolute_uri(rel) if request else rel
                return {
                    "module": "cash",
                    "expense_type": "cash",
                    "id": cash_expense.id,
                    "url": url,
                }

        if ref_id is not None and pt in bank_like_payment_types() and has_effective_module_access(
            user=user, tenant=tenant, module_key="bank"
        ):
            bank_expense = BankExpense.objects.filter(tenant=tenant, id=ref_id).first()
            if bank_expense:
                rel = reverse("bank-expenses-detail", kwargs={"pk": bank_expense.id})
                url = request.build_absolute_uri(rel) if request else rel
                return {
                    "module": "bank",
                    "expense_type": "bank",
                    "id": bank_expense.id,
                    "url": url,
                }

        if ref_id is not None and pt == Request.PAYMENT_TYPE_CARD and has_effective_module_access(
            user=user, tenant=tenant, module_key="corporate_card"
        ):
            card_expense = CardExpense.objects.filter(tenant=tenant, id=ref_id).first()
            if card_expense:
                rel = reverse("corporate-card-expenses-detail", kwargs={"pk": card_expense.id})
                url = request.build_absolute_uri(rel) if request else rel
                return {
                    "module": "corporate_card",
                    "expense_type": "card",
                    "id": card_expense.id,
                    "url": url,
                }

        if raw:
            return {"module": "external", "expense_type": "unknown", "id": raw, "url": None}
        return None

    def to_representation(self, instance):
        data = super().to_representation(instance)
        file_link = data.get("file_link")
        request = self.context.get("request")
        if file_link and request:
            raw = str(file_link).strip()
            if not raw:
                return data

            # If the DB record already stores our backend endpoints, keep it as-is.
            if "/api/files/gateway/" in raw or "/api/files/download/" in raw:
                data["file_link"] = (
                    raw
                    if raw.startswith("http://") or raw.startswith("https://")
                    else request.build_absolute_uri(raw)
                )
                return data

            # Backward compatibility:
            # - absolute URLs (from N8N) go through the gateway
            # - storage-relative paths (we will store as `requests/<...>`) go through download
            if raw.startswith("http://") or raw.startswith("https://"):
                gateway_rel = f"/api/files/gateway/?path={quote(raw, safe='')}"
                data["file_link"] = request.build_absolute_uri(gateway_rel)
            else:
                download_rel = f"/api/files/download/?path={quote(raw, safe='')}"
                data["file_link"] = request.build_absolute_uri(download_rel)
        return data

    def get_attachments(self, obj):
        request = self.context.get("request")
        rows = list(
            RequestAttachment.objects.filter(request=obj)
            .order_by("created_at", "id")
            .values("id", "file_name", "content_type", "size_bytes", "created_at", "file_path")
        )
        out: list[dict] = []
        for row in rows:
            file_path = str(row.get("file_path") or "").strip()
            if request and file_path:
                download_rel = f"/api/files/download/?path={quote(file_path, safe='')}"
                url = request.build_absolute_uri(download_rel)
            else:
                url = None
            out.append(
                {
                    "id": row["id"],
                    "name": row.get("file_name") or "",
                    "content_type": row.get("content_type") or "",
                    "size_bytes": row.get("size_bytes") or 0,
                    "created_at": row.get("created_at"),
                    "url": url,
                }
            )
        return out


class ApprovalSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(read_only=True)
    approver_username = serializers.SerializerMethodField()
    payment_action_mode = serializers.SerializerMethodField()
    payment_webapp_url = serializers.SerializerMethodField()
    # Derived from the single source of truth (`telegram_message`); kept for API stability.
    gateway_message_id = serializers.ReadOnlyField()
    message_sent = serializers.ReadOnlyField()
    message_sent_at = serializers.ReadOnlyField()
    # Resend tracking fields.
    resend_count = serializers.SerializerMethodField()
    can_resend = serializers.SerializerMethodField()
    resend_available_at = serializers.SerializerMethodField()

    def validate(self, attrs):
        reject_client_pk_on_create(self)
        return attrs

    class Meta:
        model = Approval
        fields = [
            "id",
            "step",
            "step_type",
            "payment_action_mode",
            "payment_webapp_url",
            "decision",
            "comment",
            "decided_at",
            "approver_user",
            "approver_username",
            "approver_recipient_id",
            "approver_external_user_id",
            "gateway_message_id",
            "message_sent",
            "message_sent_at",
            "resend_count",
            "can_resend",
            "resend_available_at",
        ]
        read_only_fields = ["approver_username"]

    def get_approver_username(self, obj):
        return _display_user_name(getattr(obj, "approver_user", None))

    def get_resend_count(self, obj):
        tm = obj.telegram_message if obj.telegram_message_id else None
        return tm.resend_count if tm else 0

    def get_can_resend(self, obj):
        from apps.modules.telegram_approvals.services import RESEND_MAX
        if obj.decision != Approval.DECISION_PENDING:
            return False
        tm = obj.telegram_message if obj.telegram_message_id else None
        if tm is None:
            return False
        return tm.resend_count < RESEND_MAX

    def get_resend_available_at(self, obj):
        from apps.modules.telegram_approvals.services import RESEND_COOLDOWN_SECONDS
        from django.utils import timezone as tz
        import datetime
        tm = obj.telegram_message if obj.telegram_message_id else None
        if tm is None or tm.last_resend_at is None:
            return None
        available = tm.last_resend_at + datetime.timedelta(seconds=RESEND_COOLDOWN_SECONDS)
        if available <= tz.now():
            return None
        return available.isoformat()

    def _get_payment_step_cfg(self, obj):
        if getattr(obj, "step_type", None) != Approval.STEP_TYPE_PAYMENT:
            return None
        req = getattr(obj, "request", None)
        if req is None:
            req = Request.objects.filter(pk=obj.request_id).only("tenant_id", "payment_type").first()
        if req is None:
            return None
        cache = self.context.setdefault("_approval_step_cfg_cache", {})
        key = (req.tenant_id, req.payment_type, obj.step, obj.step_type)
        if key in cache:
            return cache[key]
        cfg = resolve_effective_payment_step_config_for_request(
            request_obj=req,
            step=obj.step,
            step_type=obj.step_type,
        )
        cache[key] = cfg
        return cfg

    def get_payment_action_mode(self, obj):
        cfg = self._get_payment_step_cfg(obj)
        return cfg.payment_action_mode if cfg else None

    def get_payment_webapp_url(self, obj):
        cfg = self._get_payment_step_cfg(obj)
        if not cfg:
            return ""
        url = cfg.payment_webapp_url or ""
        if url.strip():
            return url
        return self._default_payment_webapp_url(obj)

    def _default_payment_webapp_url(self, obj):
        try:
            from apps.modules.telegram_approvals.miniapp_links import default_payment_webapp_url
        except ImportError:
            logging.getLogger(__name__).warning("telegram_approvals unavailable; no default payment webapp url")
            return ""
        req = getattr(obj, "request", None)
        tenant = getattr(req, "tenant", None)
        return default_payment_webapp_url(tenant) if tenant is not None else ""


class RequestCommentSerializer(serializers.ModelSerializer):
    created_by_full_name = serializers.SerializerMethodField()

    class Meta:
        model = RequestComment
        fields = ["id", "body", "created_at", "created_by", "created_by_full_name"]
        read_only_fields = ["id", "created_at", "created_by", "created_by_full_name"]

    def get_created_by_full_name(self, obj):
        full_name = (getattr(obj.created_by, "full_name", "") or "").strip()
        return full_name or getattr(obj.created_by, "username", "")


class PortalRequestDetailSerializer(PortalRequestSerializer):
    approvals = serializers.SerializerMethodField()
    comments = serializers.SerializerMethodField()

    class Meta(PortalRequestSerializer.Meta):
        fields = PortalRequestSerializer.Meta.fields + ["approvals", "comments"]

    def get_approvals(self, obj):
        # Some environments may not have applied approvals-table migration yet.
        if Approval._meta.db_table not in connection.introspection.table_names():
            return []
        queryset = Approval.objects.filter(request=obj).select_related("approver_user", "telegram_message").order_by("step", "id")
        return ApprovalSerializer(queryset, many=True).data

    def get_comments(self, obj):
        if RequestComment._meta.db_table not in connection.introspection.table_names():
            return []
        queryset = RequestComment.objects.filter(request=obj).select_related("created_by").order_by("-created_at")
        return RequestCommentSerializer(queryset, many=True).data


class MyApprovalsRequestSummarySerializer(serializers.ModelSerializer):
    requester_username = serializers.SerializerMethodField()

    class Meta:
        model = Request
        fields = [
            "id",
            "title",
            "description",
            "vendor",
            "category",
            "amount",
            "currency",
            "payment_type",
            "urgency",
            "status",
            "submitted_at",
            "billing_date",
            "requester",
            "requester_username",
        ]
        read_only_fields = fields

    def get_requester_username(self, obj):
        return _display_user_name(getattr(obj, "requester", None)) if obj.requester_id else None


class UserRequestApprovalStepSerializer(serializers.ModelSerializer):
    payment_action_mode = serializers.SerializerMethodField()

    class Meta:
        model = UserRequestApproval
        fields = ["id", "step", "step_type", "payment_action_mode", "decision", "comment", "decided_at"]

    def get_payment_action_mode(self, obj):
        if getattr(obj, "step_type", None) != Approval.STEP_TYPE_PAYMENT:
            return None
        req = getattr(obj, "request", None)
        if req is None:
            return None
        cache = self.context.setdefault("_user_approval_step_cfg_cache", {})
        key = (req.tenant_id, req.payment_type, obj.step, obj.step_type)
        if key in cache:
            cfg = cache[key]
        else:
            cfg = resolve_effective_payment_step_config_for_request(
                request_obj=req,
                step=obj.step,
                step_type=obj.step_type,
            )
            cache[key] = cfg
        return cfg.payment_action_mode if cfg else None


class ApprovalFullContextSerializer(serializers.Serializer):
    request = PortalRequestDetailSerializer()
    trigger_approval = ApprovalSerializer(allow_null=True)
    approvals = ApprovalSerializer(many=True)


class RequestPaymentPurposeConfigItemSerializer(serializers.Serializer):
    id = serializers.IntegerField(required=False)
    name = serializers.CharField()
    category = serializers.CharField()
    is_active = serializers.BooleanField(required=False, default=True)


class RequestFormPaymentTypeConfigSerializer(serializers.Serializer):
    payment_type = serializers.ChoiceField(choices=Request.PAYMENT_TYPE_CHOICES)
    is_enabled = serializers.BooleanField(required=False, default=True)
    requester_ids = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        default=list,
    )
    vendor_ids = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        default=list,
    )
    payment_purposes = serializers.ListField(
        child=RequestPaymentPurposeConfigItemSerializer(),
        required=False,
        default=list,
    )
    default_title = serializers.CharField(required=False, allow_blank=True, max_length=200, default="")
    default_company_payer = serializers.CharField(required=False, allow_blank=True, max_length=100, default="")
    default_description = serializers.CharField(required=False, allow_blank=True, default="")
    default_amount = serializers.DecimalField(
        required=False,
        allow_null=True,
        max_digits=12,
        decimal_places=2,
        default=None,
    )
    default_currency = serializers.ChoiceField(
        choices=Request.CURRENCY_CHOICES, required=False, default=Request.CURRENCY_UZS
    )
    default_urgency = serializers.ChoiceField(
        choices=Request.URGENCY_CHOICES, required=False, default=Request.URGENCY_NORMAL
    )
    default_billing_days_offset = serializers.IntegerField(
        required=False, default=0, min_value=-3650, max_value=3650
    )
    default_payment_purpose = serializers.CharField(
        required=False, allow_blank=True, max_length=200, default=""
    )
    default_vendor_id = serializers.IntegerField(required=False, allow_null=True, default=None)
    contracts_required = serializers.BooleanField(required=False, default=False)


class RequestFormConfigPayloadSerializer(serializers.Serializer):
    payment_types = serializers.ListField(child=RequestFormPaymentTypeConfigSerializer())
    category_candidates = serializers.ListField(
        child=serializers.CharField(allow_blank=True),
        required=False,
    )


class CreateTenantRequesterSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150)
    full_name = serializers.CharField(max_length=255)
    telegram_chat_id = serializers.IntegerField(required=False, allow_null=True, default=None)
    telegram_from_id = serializers.IntegerField(required=False, allow_null=True, default=None)

    def validate_username(self, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise serializers.ValidationError("Username is required.")
        try:
            _username_validator(cleaned)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages[0] if exc.messages else "Enter a valid username.") from exc
        return cleaned

    def validate_full_name(self, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise serializers.ValidationError("Full name is required.")
        return cleaned


class RequesterCandidateSerializer(serializers.ModelSerializer):
    username = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ["id", "username"]

    def get_username(self, obj):
        return _display_user_name(obj)


class VendorCandidateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Vendor
        fields = ["id", "kind", "name", "inn", "account_number"]


def build_request_form_config_response(*, tenant) -> dict:
    """
    Returns config plus candidates needed by admin UI.
    """
    cfg = RequestFormConfig.objects.filter(tenant=tenant).first()

    # Candidates: all active tenant members with requester role.
    requester_user_ids = list(
        TenantUserRole.objects.filter(
            tenant=tenant,
            role=TenantUserRole.ROLE_REQUESTER,
        ).values_list("user_id", flat=True)
    )
    requester_candidates = User.objects.filter(id__in=requester_user_ids).order_by("username")

    vendor_candidates = Vendor.objects.filter(tenant=tenant).order_by("name")

    categories = list(
        RequestCategory.objects.filter(tenant=tenant, is_active=True)
        .order_by("name")
        .values_list("name", flat=True)
    )

    payment_type_rows: list[dict] = []
    if cfg:
        pt_qs = (
            RequestFormPaymentTypeConfig.objects.filter(config=cfg)
            .prefetch_related("allowed_requesters", "allowed_vendors", "payment_purposes")
            .order_by("payment_type")
        )
        for pt in pt_qs:
            amt = pt.default_amount
            payment_type_rows.append(
                {
                    "payment_type": pt.payment_type,
                    "is_enabled": pt.is_enabled,
                    "requester_ids": list(pt.allowed_requesters.values_list("user_id", flat=True)),
                    "vendor_ids": list(pt.allowed_vendors.values_list("vendor_id", flat=True)),
                    "payment_purposes": [
                        {
                            "id": p.id,
                            "name": p.name,
                            "category": p.category,
                            "is_active": p.is_active,
                        }
                        for p in pt.payment_purposes.all().order_by("name", "id")
                    ],
                    "default_title": pt.default_title,
                    "default_company_payer": pt.default_company_payer,
                    "default_description": pt.default_description,
                    "default_amount": str(amt) if amt is not None else None,
                    "default_currency": pt.default_currency,
                    "default_urgency": pt.default_urgency,
                    "default_billing_days_offset": pt.default_billing_days_offset,
                    "default_payment_purpose": pt.default_payment_purpose,
                    "default_vendor_id": pt.default_vendor_id,
                    "contracts_required": bool(pt.contracts_required),
                }
            )

    return {
        "payment_types": payment_type_rows,
        "requester_candidates": RequesterCandidateSerializer(
            requester_candidates, many=True
        ).data,
        "vendor_candidates": VendorCandidateSerializer(vendor_candidates, many=True).data,
        "category_candidates": categories,
    }


class RequestApprovalStepPayloadSerializer(serializers.Serializer):
    step = serializers.IntegerField()
    step_type = serializers.ChoiceField(choices=Approval.STEP_TYPE_CHOICES)
    is_enabled = serializers.BooleanField(required=False, default=True)
    approver_user_ids = serializers.ListField(child=serializers.IntegerField(), required=False, default=list)
    payment_action_mode = serializers.ChoiceField(
        choices=RequestApprovalStepConfig.PAYMENT_ACTION_MODE_CHOICES,
        required=False,
        default=RequestApprovalStepConfig.PAYMENT_ACTION_MODE_CALLBACK,
    )
    payment_webapp_url = serializers.CharField(required=False, allow_blank=True, default="")
    telegram_chat_id = serializers.IntegerField(required=False, allow_null=True, default=None)


class RequestApprovalPurposeExceptionPayloadSerializer(serializers.Serializer):
    id = serializers.IntegerField(required=False)
    name = serializers.CharField(required=False, allow_blank=True, default="")
    is_enabled = serializers.BooleanField(required=False, default=True)
    payment_purpose_ids = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        default=list,
    )
    steps = serializers.ListField(child=RequestApprovalStepPayloadSerializer(), required=False, default=list)


class RequestApprovalPaymentTypePayloadSerializer(serializers.Serializer):
    payment_type = serializers.ChoiceField(choices=Request.PAYMENT_TYPE_CHOICES)
    is_enabled = serializers.BooleanField(required=False, default=True)
    steps = serializers.ListField(child=RequestApprovalStepPayloadSerializer(), required=False, default=list)
    request_not_required_rules = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        default=list,
    )
    purpose_exceptions = serializers.ListField(
        child=RequestApprovalPurposeExceptionPayloadSerializer(),
        required=False,
        default=list,
    )


class RequestApprovalConfigPayloadSerializer(serializers.Serializer):
    comment_webapp_url = serializers.CharField(required=False, allow_blank=True, default="")
    payment_types = serializers.ListField(child=RequestApprovalPaymentTypePayloadSerializer())

    def validate_comment_webapp_url(self, value):
        url = normalize_tme_url(value)
        tenant = getattr(self.context.get("request"), "tenant", None)
        error = tenant_bot_mismatch_error(url=url, tenant=tenant) if tenant else None
        if error:
            raise serializers.ValidationError(error)
        return url

    def validate(self, attrs):
        attrs = super().validate(attrs)
        request_obj = self.context.get("request")
        tenant = getattr(request_obj, "tenant", None)
        if not tenant:
            return attrs
        for pt_item in attrs.get("payment_types", []):
            payment_type = pt_item.get("payment_type")
            allowed_modes = set(
                payment_action_mode_choices_for_payment_type(
                    tenant=tenant,
                    payment_type=payment_type,
                )
            )
            for step_item in list(pt_item.get("steps") or []):
                if step_item.get("step_type") != Approval.STEP_TYPE_PAYMENT:
                    continue
                mode = step_item.get(
                    "payment_action_mode",
                    RequestApprovalStepConfig.PAYMENT_ACTION_MODE_CALLBACK,
                )
                if mode not in allowed_modes:
                    raise serializers.ValidationError(
                        {
                            "payment_types": (
                                f"Payment action mode '{mode}' is not available for "
                                f"payment_type '{payment_type}'."
                            )
                        }
                    )
            seen_purpose_ids: set[int] = set()
            for exc_item in list(pt_item.get("purpose_exceptions") or []):
                for step_item in list(exc_item.get("steps") or []):
                    if step_item.get("step_type") != Approval.STEP_TYPE_PAYMENT:
                        continue
                    mode = step_item.get(
                        "payment_action_mode",
                        RequestApprovalStepConfig.PAYMENT_ACTION_MODE_CALLBACK,
                    )
                    if mode not in allowed_modes:
                        raise serializers.ValidationError(
                            {
                                "payment_types": (
                                    f"Payment action mode '{mode}' is not available for "
                                    f"payment_type '{payment_type}'."
                                )
                            }
                        )
                for purpose_id in [int(x) for x in list(exc_item.get("payment_purpose_ids") or [])]:
                    if purpose_id in seen_purpose_ids:
                        raise serializers.ValidationError(
                            {
                                "payment_types": (
                                    f"Payment purpose id {purpose_id} is used in multiple exceptions "
                                    f"for payment_type '{payment_type}'."
                                )
                            }
                        )
                    seen_purpose_ids.add(purpose_id)
            allowed_fields = set(request_not_required_field_options_for_payment_type(payment_type))
            normalized_rules: list[dict] = []
            for rule in list(pt_item.get("request_not_required_rules") or []):
                if not isinstance(rule, dict):
                    raise serializers.ValidationError({"payment_types": "request_not_required_rules must contain objects."})
                field = str(rule.get("field") or "").strip()
                operator = str(rule.get("operator") or RULE_OPERATOR_EQ).strip().lower() or RULE_OPERATOR_EQ
                value = str(rule.get("value") or "").strip()
                if not field or field not in allowed_fields:
                    raise serializers.ValidationError(
                        {"payment_types": f"Unknown rule field '{field}' for payment_type '{payment_type}'."}
                    )
                if operator not in RULE_OPERATOR_CHOICES:
                    raise serializers.ValidationError(
                        {"payment_types": f"Unsupported operator '{operator}' for request_not_required_rules."}
                    )
                if not value:
                    raise serializers.ValidationError(
                        {"payment_types": "Rule value cannot be empty."}
                    )
                normalized_rules.append({"field": field, "operator": operator, "value": value})
            pt_item["request_not_required_rules"] = normalized_rules
        return attrs


class ApproverCandidateSerializer(serializers.ModelSerializer):
    username = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ["id", "username"]

    def get_username(self, obj):
        return _display_user_name(obj)


def build_request_approval_config_response(*, tenant) -> dict:
    """
    Returns config + candidates for admin UI.
    """
    cfg = RequestApprovalConfig.objects.filter(tenant=tenant).first()

    active_member_ids = TenantMembership.objects.filter(tenant=tenant, is_active=True).values_list("user_id", flat=True)
    approver_candidates_qs = User.objects.filter(id__in=active_member_ids).order_by("username")

    approver_candidates = ApproverCandidateSerializer(approver_candidates_qs, many=True).data

    payment_types_rows: list[dict] = []
    for pt_value, _ in Request.PAYMENT_TYPE_CHOICES:
        row = {
            "payment_type": pt_value,
            "is_enabled": False,
            "steps": [],
            "purpose_exceptions": [],
            "purpose_candidates": [],
        }
        row["payment_action_mode_options"] = payment_action_mode_choices_for_payment_type(
            tenant=tenant,
            payment_type=pt_value,
        )
        row["request_not_required_field_options"] = request_not_required_field_options_for_payment_type(pt_value)
        row["request_not_required_rules"] = []
        if cfg:
            pt_cfg = RequestApprovalPaymentTypeConfig.objects.filter(config=cfg, payment_type=pt_value).first()
            if pt_cfg:
                row["is_enabled"] = bool(pt_cfg.is_enabled)
                row["request_not_required_rules"] = [
                    {
                        "field": str(item.get("field") or "").strip(),
                        "operator": str(item.get("operator") or RULE_OPERATOR_EQ).strip().lower() or RULE_OPERATOR_EQ,
                        "value": str(item.get("value") or "").strip(),
                    }
                    for item in (pt_cfg.request_not_required_rules or [])
                    if isinstance(item, dict)
                ]
                step_qs = pt_cfg.steps.order_by("step", "id").all()
                for step in step_qs:
                    row["steps"].append(
                        {
                            "step": step.step,
                            "step_type": step.step_type,
                            "is_enabled": bool(step.is_enabled),
                            "approver_user_ids": list(step.approvers.values_list("approver_user_id", flat=True)),
                            "payment_action_mode": step.payment_action_mode,
                            "payment_webapp_url": step.payment_webapp_url or "",
                            "telegram_chat_id": step.telegram_chat_id,
                        }
                    )
                row["purpose_candidates"] = [
                    {"id": purpose.id, "name": purpose.name}
                    for purpose in RequestPaymentPurposeConfig.objects.filter(
                        payment_type_config__config__tenant=tenant,
                        payment_type_config__payment_type=pt_value,
                        is_active=True,
                    )
                    .order_by("name", "id")
                    .all()
                ]
                exc_qs = (
                    RequestApprovalPurposeExceptionConfig.objects.filter(payment_type_config=pt_cfg)
                    .prefetch_related("purposes", "steps", "steps__approvers")
                    .order_by("id")
                    .all()
                )
                for exc in exc_qs:
                    row["purpose_exceptions"].append(
                        {
                            "id": exc.id,
                            "name": exc.name or "",
                            "is_enabled": bool(exc.is_enabled),
                            "payment_purpose_ids": list(
                                exc.purposes.order_by("id").values_list("payment_purpose_id", flat=True)
                            ),
                            "steps": [
                                {
                                    "step": step.step,
                                    "step_type": step.step_type,
                                    "is_enabled": bool(step.is_enabled),
                                    "approver_user_ids": list(
                                        step.approvers.values_list("approver_user_id", flat=True)
                                    ),
                                    "payment_action_mode": step.payment_action_mode,
                                    "payment_webapp_url": step.payment_webapp_url or "",
                                    "telegram_chat_id": step.telegram_chat_id,
                                }
                                for step in exc.steps.order_by("step", "id").all()
                            ],
                        }
                    )
        payment_types_rows.append(row)

    return {
        "comment_webapp_url": (cfg.comment_webapp_url if cfg else "") or "",
        "payment_types": payment_types_rows,
        "approver_candidates": approver_candidates,
    }


def validate_auto_template_against_form_config(*, tenant, item: dict) -> None:
    """
    When tenant has request form config, auto-templates must follow the same rules as portal creates:
    enabled payment type, requester subset, vendor from allowed list / kind match, purpose from list when configured.
    """
    payment_type = item["payment_type"]
    if payment_type in INVEST_PAYMENT_TYPES:
        # Инвест-заявки привязаны к инвестиционной кассе/счёту режима — по расписанию не создаются.
        raise serializers.ValidationError(f"Тип оплаты «{payment_type}» нельзя использовать в автозаявках.")
    cfg = RequestFormConfig.objects.filter(tenant=tenant).first()
    if not cfg:
        return
    pt_cfg = RequestFormPaymentTypeConfig.objects.filter(config=cfg, payment_type=payment_type).first()
    if not pt_cfg or not pt_cfg.is_enabled:
        raise serializers.ValidationError(
            f'Тип оплаты «{payment_type}» должен быть включён в настройках формы заявки (settings/request-form-config).'
        )
    requester_id = int(item["requester_id"])
    allowed_requester_ids = list(
        RequestFormPaymentTypeRequester.objects.filter(payment_type_config=pt_cfg).values_list(
            "user_id", flat=True
        )
    )
    if allowed_requester_ids and requester_id not in set(allowed_requester_ids):
        raise serializers.ValidationError("Выбранный заявитель не разрешён для этого типа оплаты в настройках формы.")

    vendor_ref_id = item.get("vendor_ref_id")
    if not vendor_ref_id:
        raise serializers.ValidationError("Выберите поставщика из справочника.")
    vendor = Vendor.objects.filter(tenant=tenant, id=int(vendor_ref_id)).first()
    if not vendor:
        raise serializers.ValidationError("Поставщик не найден.")
    if vendor.kind != payment_type_to_vendor_kind(payment_type):
        raise serializers.ValidationError("Вид поставщика не соответствует типу оплаты.")
    allowed_vendor_ids = list(
        RequestFormPaymentTypeVendor.objects.filter(payment_type_config=pt_cfg).values_list("vendor_id", flat=True)
    )
    if allowed_vendor_ids and vendor.id not in set(allowed_vendor_ids):
        raise serializers.ValidationError("Поставщик не разрешён для этого типа оплаты в настройках формы.")

    purpose_value = str(item.get("payment_purpose") or "").strip()
    purpose_rows = list(
        RequestPaymentPurposeConfig.objects.filter(payment_type_config=pt_cfg, is_active=True)
    )
    if purpose_rows:
        if not purpose_value:
            raise serializers.ValidationError("Выберите назначение платежа.")
        if not any(p.name == purpose_value for p in purpose_rows):
            raise serializers.ValidationError("Назначение платежа не входит в список для этого типа оплаты.")

    if tenant_has_contracts_module(tenant=tenant) and pt_cfg.contracts_required:
        contract_ref_id = item.get("contract_ref_id")
        if not contract_ref_id:
            raise serializers.ValidationError("Укажите договор для этого типа оплаты.")
        c_obj = Contract.objects.filter(tenant=tenant, id=int(contract_ref_id)).first()
        if not c_obj:
            raise serializers.ValidationError("Договор не найден.")
        if c_obj.vendor_id != vendor.id:
            raise serializers.ValidationError("Договор не соответствует выбранному поставщику.")
        if c_obj.contract_status != Contract.STATUS_ACCEPTED:
            raise serializers.ValidationError("Договор не принят и не может использоваться.")


class AutoRequestTemplatePayloadSerializer(serializers.Serializer):
    id = serializers.IntegerField(required=False)
    is_enabled = serializers.BooleanField(required=False, default=False)
    name = serializers.CharField(required=False, allow_blank=True, max_length=150, default="")
    payment_type = serializers.ChoiceField(choices=Request.PAYMENT_TYPE_CHOICES)
    day_of_month = serializers.IntegerField(min_value=1, max_value=31)
    title_template = serializers.CharField(required=False, allow_blank=True, max_length=200, default="")
    description_template = serializers.CharField(required=False, allow_blank=True, default="")
    amount = serializers.DecimalField(
        required=False,
        allow_null=True,
        max_digits=12,
        decimal_places=2,
        default=None,
    )
    currency = serializers.ChoiceField(
        choices=Request.CURRENCY_CHOICES, required=False, default=Request.CURRENCY_UZS
    )
    urgency = serializers.ChoiceField(
        choices=Request.URGENCY_CHOICES, required=False, default=Request.URGENCY_NORMAL
    )
    payment_purpose = serializers.CharField(required=False, allow_blank=True, max_length=200, default="")
    vendor_ref_id = serializers.IntegerField(required=False, allow_null=True, default=None)
    contract_ref_id = serializers.IntegerField(required=False, allow_null=True, default=None)
    requester_id = serializers.IntegerField()
    billing_month_mode = serializers.ChoiceField(
        choices=AutoRequestTemplate.BILLING_MONTH_MODE_CHOICES,
        required=False,
        default=AutoRequestTemplate.BILLING_MONTH_CURRENT,
    )


class AutoRequestConfigPayloadSerializer(serializers.Serializer):
    templates = serializers.ListField(child=AutoRequestTemplatePayloadSerializer(), default=list)


def build_auto_request_config_response(*, tenant) -> dict:
    vendor_candidates = Vendor.objects.filter(tenant=tenant).order_by("name")
    templates = AutoRequestTemplate.objects.filter(tenant=tenant).order_by("id")
    form_cfg = build_request_form_config_response(tenant=tenant)
    return {
        "templates": [
            {
                "id": row.id,
                "is_enabled": bool(row.is_enabled),
                "name": row.name,
                "payment_type": row.payment_type,
                "day_of_month": row.day_of_month,
                "title_template": row.title_template,
                "description_template": row.description_template,
                "amount": str(row.amount) if row.amount is not None else None,
                "currency": row.currency,
                "urgency": row.urgency,
                "payment_purpose": row.payment_purpose,
                "vendor_ref_id": row.vendor_ref_id,
                "contract_ref_id": row.contract_ref_id,
                "requester_id": row.requester_id,
                "billing_month_mode": row.billing_month_mode,
                "last_run_month": row.last_run_month.isoformat() if row.last_run_month else None,
            }
            for row in templates
        ],
        "vendor_candidates": VendorCandidateSerializer(vendor_candidates, many=True).data,
        "form_payment_types": form_cfg["payment_types"],
        "requester_candidates": form_cfg["requester_candidates"],
    }


class ApprovalDecisionPayloadSerializer(serializers.Serializer):
    step = serializers.IntegerField(min_value=1)
    decision = serializers.ChoiceField(
        choices=[Approval.DECISION_APPROVED, Approval.DECISION_REJECTED]
    )
    comment = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class ApprovalConfirmPayloadSerializer(serializers.Serializer):
    approval_id = serializers.IntegerField(min_value=1)
    comment = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class PaymentWebAppConfirmPayloadSerializer(serializers.Serializer):
    approval_id = serializers.IntegerField(min_value=1)
    expense_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class AutoDraftSubmitAmountPayloadSerializer(serializers.Serializer):
    request_id = serializers.IntegerField(min_value=1)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01"))


class ApprovalResendPayloadSerializer(serializers.Serializer):
    idempotency_key = serializers.CharField(required=False, allow_blank=False, max_length=128)


class AutoRequestCreateCopyPayloadSerializer(serializers.Serializer):
    template_id = serializers.IntegerField(min_value=1)

