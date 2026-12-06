"""Investment approval cards after the approver is switched off or removed from the company.

Approval rows keep the Telegram IDs they were sent to (never cleared), so the webhook and the
`confirm_*_by_id` services check the approver themself and treat an empty stored user ID as
"nobody", not "anybody".
"""

from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APITestCase

from apps.modules.investments.approval_services import confirm_invest_return_approval_by_id
from apps.modules.investments.models import (
    InvestmentApprovalConfigStep,
    InvestmentProjectApprovalConfigStep,
    InvestmentReturnApproval,
    InvestReturn,
    ProjectInvestment,
    ProjectInvestmentApproval,
)
from apps.modules.investments.project_investment_approval_services import (
    confirm_project_investment_approval_by_id,
)
from apps.tenants.actor_access import INACTIVE_TENANT_ACTOR_DETAIL
from apps.tenants.models import Tenant, TenantMembership

User = get_user_model()

WEBHOOK_URL = "/api/messaging-gateway/webhook/"
APPROVER_CHAT_ID = "555001"
APPROVER_FROM_ID = 777001


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class InvestmentApprovalInactiveApproverTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="InvestGate", subdomain="investgate", is_active=True)
        self.host = "investgate.example.com"
        self.author = User.objects.create_user(username="inv_author", password="x")
        self.approver = User.objects.create_user(
            username="inv_approver",
            password="x",
            telegram_chat_id=int(APPROVER_CHAT_ID),
            telegram_from_id=APPROVER_FROM_ID,
        )
        TenantMembership.objects.create(tenant=self.tenant, user=self.author, is_active=True)
        self.membership = TenantMembership.objects.create(tenant=self.tenant, user=self.approver, is_active=True)

        self.invest_return = InvestReturn.objects.create(
            tenant=self.tenant,
            date=date(2026, 4, 29),
            billing_date=date(2026, 4, 1),
            sum=Decimal("900.00"),
            currency="USD",
            type=InvestReturn.ReturnType.DIVIDEND,
            recipient=InvestReturn.Recipient.INVESTOR,
            created_by=self.author,
        )
        self.return_approval = InvestmentReturnApproval.objects.create(
            tenant=self.tenant,
            invest_return=self.invest_return,
            step=1,
            step_type=InvestmentApprovalConfigStep.STEP_TYPE_SERIAL,
            approver_user=self.approver,
            approver_recipient_id=APPROVER_CHAT_ID,
            approver_external_user_id=APPROVER_FROM_ID,
        )
        self.project_investment = ProjectInvestment.objects.create(
            tenant=self.tenant,
            date=date(2026, 4, 29),
            amount=Decimal("5000.00"),
            currency="USD",
            created_by=self.author,
        )
        self.project_approval = ProjectInvestmentApproval.objects.create(
            tenant=self.tenant,
            project_investment=self.project_investment,
            step=1,
            step_type=InvestmentProjectApprovalConfigStep.STEP_TYPE_SERIAL,
            approver_user=self.approver,
            approver_recipient_id=APPROVER_CHAT_ID,
            approver_external_user_id=APPROVER_FROM_ID,
        )

    def _press(self, payload: str, *, user_id: int = APPROVER_FROM_ID):
        return self.client.post(
            WEBHOOK_URL,
            {
                "event": "interaction",
                "payload": payload,
                "user_id": str(user_id),
                "recipient_id": APPROVER_CHAT_ID,
                "platform": "telegram",
            },
            format="json",
            HTTP_HOST=self.host,
        )

    def _deactivate_user(self):
        self.approver.is_active = False
        self.approver.save(update_fields=["is_active"])

    def _remove_from_company(self):
        self.membership.is_active = False
        self.membership.save(update_fields=["is_active"])

    def _assert_still_pending(self, approval):
        approval.refresh_from_db()
        self.assertEqual(approval.decision, approval.DECISION_PENDING)
        self.assertIsNone(approval.telegram_message_id)
        # Stored Telegram IDs are kept.
        self.assertEqual(approval.approver_recipient_id, APPROVER_CHAT_ID)
        self.assertEqual(approval.approver_external_user_id, APPROVER_FROM_ID)

    # --- webhook: inv_<id> (payout) -------------------------------------------------------

    def test_deactivated_approver_cannot_decide_payout_from_old_card(self):
        self._deactivate_user()
        res = self._press(f"inv_{self.return_approval.id}:a")
        self.assertEqual(res.status_code, 403, res.content)
        self.assertEqual(res.data["detail"], INACTIVE_TENANT_ACTOR_DETAIL)
        self._assert_still_pending(self.return_approval)
        self.invest_return.refresh_from_db()
        self.assertFalse(self.invest_return.confirmed)

    def test_approver_removed_from_company_cannot_reject_payout(self):
        self._remove_from_company()
        res = self._press(f"inv_{self.return_approval.id}:r")
        self.assertEqual(res.status_code, 403, res.content)
        self._assert_still_pending(self.return_approval)

    def test_payout_row_without_stored_user_id_refuses_any_presser(self):
        """Regression: `not in (None, x)` let anyone decide when the stored user ID was empty."""
        InvestmentReturnApproval.objects.filter(pk=self.return_approval.pk).update(approver_external_user_id=None)
        res = self._press(f"inv_{self.return_approval.id}:a", user_id=999999)
        self.assertEqual(res.status_code, 400, res.content)
        self.return_approval.refresh_from_db()
        self.assertEqual(self.return_approval.decision, InvestmentReturnApproval.DECISION_PENDING)
        self.assertIsNone(self.return_approval.telegram_message_id)

    # --- webhook: invp_<id> (project investment) ------------------------------------------

    def test_deactivated_approver_cannot_decide_project_investment_from_old_card(self):
        self._deactivate_user()
        res = self._press(f"invp_{self.project_approval.id}:a")
        self.assertEqual(res.status_code, 403, res.content)
        self.assertEqual(res.data["detail"], INACTIVE_TENANT_ACTOR_DETAIL)
        self._assert_still_pending(self.project_approval)
        self.project_investment.refresh_from_db()
        self.assertFalse(self.project_investment.confirmed)

    def test_approver_removed_from_company_cannot_decide_project_investment(self):
        self._remove_from_company()
        res = self._press(f"invp_{self.project_approval.id}:a")
        self.assertEqual(res.status_code, 403, res.content)
        self._assert_still_pending(self.project_approval)

    def test_project_row_without_stored_user_id_refuses_any_presser(self):
        ProjectInvestmentApproval.objects.filter(pk=self.project_approval.pk).update(approver_external_user_id=None)
        res = self._press(f"invp_{self.project_approval.id}:a", user_id=999999)
        self.assertEqual(res.status_code, 400, res.content)
        self.project_approval.refresh_from_db()
        self.assertEqual(self.project_approval.decision, ProjectInvestmentApproval.DECISION_PENDING)

    # --- services (also used by the portal decision endpoints) -----------------------------

    def test_return_service_refuses_deactivated_approver(self):
        self._deactivate_user()
        with self.assertRaises(PermissionDenied):
            confirm_invest_return_approval_by_id(
                tenant=self.tenant,
                approval_id=self.return_approval.id,
                approver_recipient_id=APPROVER_CHAT_ID,
                approver_external_user_id=APPROVER_FROM_ID,
                decision=InvestmentReturnApproval.DECISION_APPROVED,
            )
        self._assert_still_pending(self.return_approval)

    def test_return_service_refuses_when_stored_user_id_is_empty(self):
        InvestmentReturnApproval.objects.filter(pk=self.return_approval.pk).update(approver_external_user_id=None)
        with self.assertRaisesMessage(ValueError, "User is not allowed for this approval."):
            confirm_invest_return_approval_by_id(
                tenant=self.tenant,
                approval_id=self.return_approval.id,
                approver_external_user_id=999999,
                decision=InvestmentReturnApproval.DECISION_APPROVED,
            )

    def test_project_service_refuses_approver_removed_from_company(self):
        self._remove_from_company()
        with self.assertRaises(PermissionDenied):
            confirm_project_investment_approval_by_id(
                tenant=self.tenant,
                approval_id=self.project_approval.id,
                approver_recipient_id=APPROVER_CHAT_ID,
                approver_external_user_id=APPROVER_FROM_ID,
                decision=ProjectInvestmentApproval.DECISION_APPROVED,
            )
        self._assert_still_pending(self.project_approval)

    def test_project_service_refuses_when_stored_user_id_is_empty(self):
        ProjectInvestmentApproval.objects.filter(pk=self.project_approval.pk).update(approver_external_user_id=None)
        with self.assertRaisesMessage(ValueError, "User is not allowed for this approval."):
            confirm_project_investment_approval_by_id(
                tenant=self.tenant,
                approval_id=self.project_approval.id,
                approver_external_user_id=999999,
                decision=ProjectInvestmentApproval.DECISION_APPROVED,
            )
