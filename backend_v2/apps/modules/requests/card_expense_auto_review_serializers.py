from rest_framework import serializers

from apps.modules.corporate_card.auto_request_config import active_card_payment_purposes

COMMENT_MAX_LENGTH = 4000


class CardAutoRequestReviewSerializer(serializers.Serializer):
    """POST payload of the Mini App review screen: at least one change, a comment, or confirm."""

    payment_purpose = serializers.CharField(required=False, allow_blank=True, max_length=200)
    comment = serializers.CharField(required=False, allow_blank=True, max_length=COMMENT_MAX_LENGTH)
    confirm = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        tenant = self.context["tenant"]
        request_obj = self.context["request_obj"]

        purpose = (attrs.get("payment_purpose") or "").strip()
        attrs["payment_purpose"] = purpose
        if purpose and purpose != request_obj.payment_purpose:
            allowed = {row["name"] for row in active_card_payment_purposes(tenant)}
            if purpose not in allowed:
                raise serializers.ValidationError(
                    {"payment_purpose": "Назначение не найдено среди активных для «Платежная карта»."}
                )

        attrs["comment"] = (attrs.get("comment") or "").strip()
        purpose_changed = bool(purpose) and purpose != request_obj.payment_purpose
        if not (purpose_changed or attrs["comment"] or attrs.get("confirm")):
            raise serializers.ValidationError(
                {"detail": "Измените назначение, добавьте комментарий или подтвердите заявку."}
            )
        return attrs
