from rest_framework import status
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.modules.requests.card_expense_auto_review import (
    apply_review,
    get_reviewable_request,
    is_tenant_admin,
    review_payload,
)
from apps.modules.requests.card_expense_auto_review_attachments import add_attachment, delete_attachment
from apps.modules.requests.card_expense_auto_review_serializers import CardAutoRequestReviewSerializer
from apps.tenants.permissions import IsTenantModuleEnabled


class CardAutoRequestReviewView(APIView):
    """Mini App screen for an auto-created card request: notified users and tenant admins only."""

    module_key = "corporate_card"
    permission_classes = [IsAuthenticated, IsTenantModuleEnabled]

    def get(self, request, pk: int):
        request_obj = get_reviewable_request(tenant=request.tenant, user=request.user, request_id=pk)
        return Response(review_payload(request_obj, user=request.user))

    def post(self, request, pk: int):
        request_obj = get_reviewable_request(tenant=request.tenant, user=request.user, request_id=pk)
        ser = CardAutoRequestReviewSerializer(
            data=request.data,
            context={"tenant": request.tenant, "request_obj": request_obj},
        )
        ser.is_valid(raise_exception=True)
        updated = apply_review(request_obj=request_obj, user=request.user, data=ser.validated_data)
        return Response(review_payload(updated, user=request.user))


class CardAutoRequestAttachmentsView(APIView):
    """Multipart upload (`file`) of one attachment to an auto-created card request from the Mini App."""

    module_key = "corporate_card"
    permission_classes = [IsAuthenticated, IsTenantModuleEnabled]
    parser_classes = [MultiPartParser]

    def post(self, request, pk: int):
        request_obj = get_reviewable_request(tenant=request.tenant, user=request.user, request_id=pk)
        add_attachment(request_obj=request_obj, user=request.user, upload=request.FILES.get("file"))
        request_obj.refresh_from_db()
        return Response(review_payload(request_obj, user=request.user), status=status.HTTP_201_CREATED)


class CardAutoRequestAttachmentDetailView(APIView):
    module_key = "corporate_card"
    permission_classes = [IsAuthenticated, IsTenantModuleEnabled]

    def delete(self, request, pk: int, attachment_id: int):
        request_obj = get_reviewable_request(tenant=request.tenant, user=request.user, request_id=pk)
        delete_attachment(
            request_obj=request_obj,
            user=request.user,
            attachment_id=attachment_id,
            is_admin=is_tenant_admin(tenant=request.tenant, user=request.user),
        )
        request_obj.refresh_from_db()
        return Response(review_payload(request_obj, user=request.user))
