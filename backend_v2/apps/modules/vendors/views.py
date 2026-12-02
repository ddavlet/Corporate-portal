import copy
import logging

from django.db.models import Q
from rest_framework import viewsets
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission, IsAuthenticated

from apps.common.pagination import PortalCursorPagination
from apps.common.viewsets import PortalListViewSetMixin
from apps.modules.requests.bank_expense_classifier import vendor_exempts_request
from apps.modules.vendors.models import Vendor
from apps.modules.vendors.serializers import VendorSerializer
from apps.tenants.models import TenantUserRole
from apps.tenants.permissions import HasEffectiveModuleAccess, IsTenantAdminOrDirector

logger = logging.getLogger(__name__)

# Vendor fields the bank expense classifier reads (account prefix, own company name / INN).
_IDENTITY_FIELDS = frozenset({"kind", "name", "inn", "account_number"})


class CanWriteVendorDirectory(BasePermission):
    def has_permission(self, request, view):
        tenant = getattr(request, "tenant", None)
        if not tenant or not request.user or not request.user.is_authenticated:
            return False
        return TenantUserRole.objects.filter(
            tenant=tenant,
            user=request.user,
            role__in=(
                TenantUserRole.ROLE_ADMIN,
                TenantUserRole.ROLE_DIRECTOR,
                TenantUserRole.ROLE_CASHIER,
                TenantUserRole.ROLE_ACCOUNTANT,
            ),
        ).exists()


class VendorCursorPagination(PortalCursorPagination):
    ordering = "name,id"


class VendorViewSet(PortalListViewSetMixin, viewsets.ModelViewSet):
    module_key = "vendors"
    serializer_class = VendorSerializer
    pagination_class = VendorCursorPagination
    ordering_fields = ["name", "id", "inn"]
    ordering = ["name", "id"]

    def get_permissions(self):
        base = [IsAuthenticated(), HasEffectiveModuleAccess()]
        if self.action in ("create", "update", "partial_update", "destroy"):
            return base + [CanWriteVendorDirectory()]
        return base

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        if not tenant:
            return Vendor.objects.none()
        qs = Vendor.objects.filter(tenant=tenant).order_by("name", "id")
        kind = (self.request.query_params.get("kind") or "").strip().lower()
        if kind in (Vendor.KIND_CASH, Vendor.KIND_TRANSFER):
            qs = qs.filter(kind=kind)
        search = (self.request.query_params.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(inn__icontains=search))
        return qs

    def perform_create(self, serializer):
        tenant = self.request.tenant
        candidate = Vendor(tenant=tenant, **serializer.validated_data)
        self._guard_request_exemption(candidate)
        vendor = serializer.save(tenant=tenant, created_by=self.request.user)
        if vendor_exempts_request(tenant=tenant, vendor=vendor):
            self._audit_identity_change(vendor, sorted(_IDENTITY_FIELDS))

    def perform_update(self, serializer):
        if serializer.instance.tenant_id != self.request.tenant.id:
            raise PermissionDenied("Tenant mismatch.")
        instance = serializer.instance
        changed = sorted(
            field
            for field in _IDENTITY_FIELDS
            if field in serializer.validated_data and serializer.validated_data[field] != getattr(instance, field)
        )
        if changed:
            candidate = copy.copy(instance)
            for field in changed:
                setattr(candidate, field, serializer.validated_data[field])
            self._guard_request_exemption(candidate)
        vendor = serializer.save()
        if changed:
            self._audit_identity_change(vendor, changed)

    def _guard_request_exemption(self, candidate: Vendor) -> None:
        """Vendor data that lifts the request requirement from bank rows is admin/director only."""
        if not vendor_exempts_request(tenant=self.request.tenant, vendor=candidate):
            return
        if IsTenantAdminOrDirector().has_permission(self.request, self):
            return
        raise PermissionDenied(
            detail=(
                "Счёт комиссии банка, своего перевода или реквизиты своей компании "
                "может указать только admin или director."
            ),
            code="vendor_request_exemption_forbidden",
        )

    def _audit_identity_change(self, vendor: Vendor, fields: list[str]) -> None:
        logger.info(
            "vendors: identity fields saved vendor_id=%s tenant_id=%s user_id=%s fields=%s",
            vendor.pk,
            vendor.tenant_id,
            getattr(self.request.user, "pk", None),
            ",".join(fields),
        )
