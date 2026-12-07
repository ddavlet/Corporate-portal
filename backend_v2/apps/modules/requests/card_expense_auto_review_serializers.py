from rest_framework import serializers

from apps.modules.corporate_card.auto_request_config import active_card_payment_purposes, tenant_vendors

COMMENT_MAX_LENGTH = 4000


class CardAutoRequestReviewSerializer(serializers.Serializer):
    """POST payload of the Mini App review screen: at least one change, a comment, or confirm."""

    vendor_ref_id = serializers.IntegerField(required=False, allow_null=True)
    payment_purpose = serializers.CharField(required=False, allow_blank=True, max_length=200)
    comment = serializers.CharField(required=False, allow_blank=True, max_length=COMMENT_MAX_LENGTH)
    confirm = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        tenant = self.context["tenant"]
        request_obj = self.context["request_obj"]

        if "vendor_ref_id" in attrs:
            vendor_id = attrs["vendor_ref_id"]
            if vendor_id is None:
                attrs["vendor"] = None
            else:
                vendor = tenant_vendors(tenant).filter(id=vendor_id).first()
                if vendor is None:
                    raise serializers.ValidationError({"vendor_ref_id": "Контрагент не найден."})
                attrs["vendor"] = vendor

        purpose = (attrs.get("payment_purpose") or "").strip()
        attrs["payment_purpose"] = purpose
        if purpose and purpose != request_obj.payment_purpose:
            allowed = {row["name"] for row in active_card_payment_purposes(tenant)}
            if purpose not in allowed:
                raise serializers.ValidationError(
                    {"payment_purpose": "Назначение не найдено среди активных для «Платежная карта»."}
                )

        attrs["comment"] = (attrs.get("comment") or "").strip()
        vendor_changed = "vendor_ref_id" in attrs and attrs["vendor_ref_id"] != request_obj.vendor_ref_id
        purpose_changed = bool(purpose) and purpose != request_obj.payment_purpose
        if not (vendor_changed or purpose_changed or attrs["comment"] or attrs.get("confirm")):
            raise serializers.ValidationError(
                {"detail": "Измените поставщика или назначение, добавьте комментарий или подтвердите заявку."}
            )
        return attrs
