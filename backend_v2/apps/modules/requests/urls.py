from django.urls import path, include
from rest_framework.routers import DefaultRouter

from apps.modules.requests.card_expense_auto_review_views import (
    CardAutoRequestAttachmentDetailView,
    CardAutoRequestAttachmentsView,
    CardAutoRequestReviewView,
)
from apps.modules.requests.views import (
    PortalRequestViewSet,
    RequestFormConfigView,
    RequestFormConfigRequestersView,
    RequestFormOptionsView,
    RequestApprovalConfigView,
    AutoRequestConfigView,
    RequestCategoriesView,
    RequestVendorsView,
)


router = DefaultRouter()
router.register(r"", PortalRequestViewSet, basename="requests")

urlpatterns = [
    path("form-config/", RequestFormConfigView.as_view(), name="requests_form_config"),
    path(
        "form-config/requesters/",
        RequestFormConfigRequestersView.as_view(),
        name="requests_form_config_requesters",
    ),
    path("approval-config/", RequestApprovalConfigView.as_view(), name="requests_approval_config"),
    path("auto-config/", AutoRequestConfigView.as_view(), name="requests_auto_config"),
    path("form-options/", RequestFormOptionsView.as_view(), name="requests_form_options"),
    path("categories/", RequestCategoriesView.as_view(), name="requests_categories"),
    path("vendors/", RequestVendorsView.as_view(), name="requests_vendors"),
    path("<int:pk>/card-auto-review/", CardAutoRequestReviewView.as_view(), name="requests_card_auto_review"),
    path(
        "<int:pk>/card-auto-review/attachments/",
        CardAutoRequestAttachmentsView.as_view(),
        name="requests_card_auto_review_attachments",
    ),
    path(
        "<int:pk>/card-auto-review/attachments/<int:attachment_id>/",
        CardAutoRequestAttachmentDetailView.as_view(),
        name="requests_card_auto_review_attachment_detail",
    ),
    path("", include(router.urls)),
]

