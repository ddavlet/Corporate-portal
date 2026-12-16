"""reject_request_as_admin: a tenant admin rejects any request in work through the regular workflow."""

from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.test import APITestCase

from apps.modules.requests import payment_step_guards
from apps.modules.requests import payment_type_policies as policies
from apps.modules.requests.admin_rejection import admin_rejection_plan, reject_request_as_admin
from apps.modules.requests.models import Approval, Request
from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()

REFRESH = "apps.modules.telegram_approvals.services.refresh_request_messages"
REJECTED_HOOKS = "apps.modules.requests.approval_workflow.dispatch_request_rejected_event_handlers"
SEND = "apps.modules.telegram_approvals.services.TelegramDispatcher.send"


@override_settings(BASE_DOMAIN="example.com", N8N_INTEGRATION_TOKEN="", ALLOWED_HOSTS=["*"])
class AdminRejectionTests(APITestCase):
    def setUp(self):
        self.tenant = self._tenant("adrej")
        self.admin = self._member("adrej_admin", TenantUserRole.ROLE_ADMIN, telegram_chat_id=71001)
        self.approver = self._member("adrej_appr", TenantUserRole.ROLE_APPROVER, telegram_chat_id=71002)
        self.approver2 = self._member("adrej_appr2", TenantUserRole.ROLE_APPROVER, telegram_chat_id=71003)
        self.host = "adrej.example.com"
        send = patch(SEND, return_value=None)
        send.start()
        self.addCleanup(send.stop)

    def _tenant(self, subdomain):
        tenant = Tenant.objects.create(name=subdomain, subdomain=subdomain, is_active=True)
        TenantModuleConfig.objects.create(tenant=tenant, module_key="requests", is_enabled=True)
        return tenant

    def _member(self, username, role, tenant=None, **extra):
        tenant = tenant or self.tenant
        user = User.objects.create_user(username=username, password="x", **extra)
        TenantMembership.objects.create(tenant=tenant, user=user, is_active=True)
        TenantUserRole.objects.create(tenant=tenant, user=user, role=role)
        return user

    def _request(self, status=Request.STATUS_PROGRESS_1, tenant=None):
        return Request.objects.create(
            tenant=tenant or self.tenant,
            created_by=self.approver,
            requester=self.approver,
            category="Office",
            amount=Decimal("100"),
            currency="UZS",
            status=status,
            billing_date=date(2026, 1, 15),
        )

    def _two_step_request(self, status=Request.STATUS_PROGRESS_1, step1_type=Approval.STEP_TYPE_SERIAL):
        req = self._request(status)
        Approval.objects.create(request=req, approver_user=self.approver, step=1, step_type=step1_type)
        Approval.objects.create(request=req, approver_user=self.approver2, step=2)
        return req

    def _reject(self, req, user=None, tenant=None):
        return reject_request_as_admin(
            tenant=tenant or self.tenant, request_id=req.id, admin_user=user or self.admin, comment="Ассистент: дубль"
        )

    @patch(REFRESH)
    def test_admin_without_own_row_rejects_through_new_approval(self, mocked_refresh):
        req = self._two_step_request()

        locked, approval_id, plan = self._reject(req)

        self.assertEqual(locked.status, Request.STATUS_REJECTED)
        self.assertTrue(plan.will_create_admin_approval)
        admin_row = Approval.objects.get(pk=approval_id)
        self.assertEqual(admin_row.approver_user_id, self.admin.id)
        self.assertEqual((admin_row.step, admin_row.step_type), (1, Approval.STEP_TYPE_SERIAL))
        self.assertEqual(admin_row.decision, Approval.DECISION_REJECTED)
        self.assertEqual(admin_row.comment, "Ассистент: дубль")
        self.assertIsNotNone(admin_row.decided_at)
        others = Approval.objects.filter(request=req).exclude(pk=approval_id)
        self.assertEqual(set(others.values_list("decision", flat=True)), {Approval.DECISION_CANCELED})
        mocked_refresh.assert_called()

    @patch(REFRESH)
    def test_admin_own_pending_row_is_used(self, _refresh):
        req = self._two_step_request()
        own = Approval.objects.create(request=req, approver_user=self.admin, step=1)
        before = Approval.objects.filter(request=req).count()

        _, approval_id, plan = self._reject(req)

        self.assertEqual(approval_id, own.id)
        self.assertFalse(plan.will_create_admin_approval)
        self.assertEqual(Approval.objects.filter(request=req).count(), before)
        own.refresh_from_db()
        self.assertEqual(own.decision, Approval.DECISION_REJECTED)

    @patch(REFRESH)
    def test_admin_row_on_payment_step_takes_payment_type(self, _refresh):
        req = self._request(Request.STATUS_APPROVED)
        Approval.objects.create(request=req, approver_user=self.approver, step=1, decision=Approval.DECISION_APPROVED)
        Approval.objects.create(request=req, approver_user=self.approver2, step=2, step_type=Approval.STEP_TYPE_PAYMENT)

        locked, approval_id, _ = self._reject(req)

        self.assertEqual(locked.status, Request.STATUS_REJECTED)
        self.assertEqual(Approval.objects.get(pk=approval_id).step_type, Approval.STEP_TYPE_PAYMENT)
        self.assertEqual(Approval.objects.get(pk=approval_id).step, 2)

    def test_same_outcome_as_portal_decision(self):
        portal_req = self._two_step_request()
        admin_req = self._two_step_request()

        with patch(REFRESH) as refresh, patch(REJECTED_HOOKS) as hooks:
            self.client.force_authenticate(self.approver)
            res = self.client.post(
                f"/api/requests/{portal_req.id}/approvals/decision/",
                {"step": 1, "decision": Approval.DECISION_REJECTED, "comment": "дубль"},
                format="json",
                HTTP_HOST=self.host,
            )
            self.assertEqual(res.status_code, 200, res.content)
            _, admin_approval_id, _ = self._reject(admin_req)

        portal_req.refresh_from_db()
        admin_req.refresh_from_db()
        self.assertEqual(portal_req.status, admin_req.status)
        self.assertEqual(admin_req.status, Request.STATUS_REJECTED)

        def decisions(req, deciding):
            rows = Approval.objects.filter(request=req)
            return (
                list(rows.filter(**deciding).values_list("step", "decision")),
                sorted(rows.exclude(**deciding).values_list("step", "decision")),
            )

        portal = decisions(portal_req, {"approver_user": self.approver})
        admin = decisions(admin_req, {"pk": admin_approval_id})
        self.assertEqual(portal[0], admin[0])
        self.assertEqual(
            set(d for _, d in portal[1]), set(d for _, d in admin[1])
        )  # every other row cancelled in both paths
        self.assertEqual(
            sorted(call.kwargs["request_obj"].id for call in hooks.call_args_list),
            sorted([portal_req.id, admin_req.id]),
        )
        refreshed = {call.kwargs["request_obj"].id for call in refresh.call_args_list}
        self.assertTrue({portal_req.id, admin_req.id} <= refreshed)

    def test_refused_statuses(self):
        for status in (Request.STATUS_DRAFT, Request.STATUS_PAYED, Request.STATUS_REJECTED):
            with self.subTest(status=status):
                req = self._request(status)
                Approval.objects.create(request=req, approver_user=self.approver, step=1)
                with self.assertRaises(ValidationError):
                    self._reject(req)
                req.refresh_from_db()
                self.assertEqual(req.status, status)
                self.assertFalse(Approval.objects.filter(request=req, approver_user=self.admin).exists())

    def test_deleted_request_is_not_found(self):
        req = self._two_step_request(status=Request.STATUS_DELETED)
        with self.assertRaises(NotFound):
            self._reject(req)

    def test_request_without_pending_step_is_refused(self):
        req = self._request()
        with self.assertRaises(ValidationError):
            self._reject(req)

    def test_notification_step_is_refused(self):
        req = self._two_step_request(step1_type=Approval.STEP_TYPE_NOTIFICATION)
        with self.assertRaises(ValidationError):
            self._reject(req)
        self.assertFalse(Approval.objects.filter(request=req, approver_user=self.admin).exists())

    def test_suppressed_payment_step_is_refused(self):
        saved = payment_step_guards.PAYMENT_STEP_SUPPRESSORS
        self.addCleanup(setattr, payment_step_guards, "PAYMENT_STEP_SUPPRESSORS", saved)
        payment_step_guards.PAYMENT_STEP_SUPPRESSORS = ()
        payment_step_guards.register_payment_step_suppressor(lambda request_obj: "Оплату закрывает модуль ЗП")
        req = self._request(Request.STATUS_APPROVED)
        Approval.objects.create(request=req, approver_user=self.approver, step=1, step_type=Approval.STEP_TYPE_PAYMENT)

        with self.assertRaises(ValidationError) as ctx:
            self._reject(req)

        self.assertIn("модуль ЗП", str(ctx.exception.detail))
        self.assertFalse(Approval.objects.filter(request=req, approver_user=self.admin).exists())

    def test_mutation_guard_refuses_in_plan(self):
        snapshot = policies._snapshot_registry_for_tests()
        self.addCleanup(policies._restore_registry_for_tests, snapshot)
        req = self._two_step_request()
        policies.register_request_mutation_guard(
            lambda request_obj, attrs: "Заявка входит во вложение №5" if request_obj.pk == req.pk else None
        )

        with self.assertRaises(ValidationError):
            admin_rejection_plan(tenant=self.tenant, request_obj=req, admin_user=self.admin)
        with self.assertRaises(ValidationError):
            self._reject(req)
        self.assertFalse(Approval.objects.filter(request=req, approver_user=self.admin).exists())

    def test_refusal_inside_workflow_rolls_back_admin_row(self):
        req = self._two_step_request()
        with patch(
            "apps.modules.requests.approval_workflow.check_request_mutation",
            side_effect=ValidationError({"detail": "Заявка входит во вложение №5"}),
        ):
            with self.assertRaises(ValidationError):
                self._reject(req)

        req.refresh_from_db()
        self.assertEqual(req.status, Request.STATUS_PROGRESS_1)
        self.assertFalse(Approval.objects.filter(request=req, approver_user=self.admin).exists())
        self.assertEqual(
            set(Approval.objects.filter(request=req).values_list("decision", flat=True)), {Approval.DECISION_PENDING}
        )

    def test_non_admin_is_refused(self):
        req = self._two_step_request()
        with self.assertRaises(PermissionDenied):
            self._reject(req, user=self.approver2)
        req.refresh_from_db()
        self.assertEqual(req.status, Request.STATUS_PROGRESS_1)

    def test_inactive_admin_membership_is_refused(self):
        req = self._two_step_request()
        TenantMembership.objects.filter(user=self.admin, tenant=self.tenant).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            self._reject(req)

    def test_request_of_another_tenant_is_not_found(self):
        other = self._tenant("adrej-other")
        TenantMembership.objects.create(tenant=other, user=self.admin, is_active=True)
        TenantUserRole.objects.create(tenant=other, user=self.admin, role=TenantUserRole.ROLE_ADMIN)
        req = self._two_step_request()

        with self.assertRaises(NotFound):
            self._reject(req, tenant=other)
        req.refresh_from_db()
        self.assertEqual(req.status, Request.STATUS_PROGRESS_1)
