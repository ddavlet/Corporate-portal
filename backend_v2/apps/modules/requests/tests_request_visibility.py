"""Inside one company every path that returns a request follows the visibility rule of the request card."""

from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.mcp_server.tools import contracts as contract_tools
from apps.mcp_server.tools import requests as request_tools
from apps.mcp_server.tools import search as search_tools
from apps.modules.contracts.models import Contract
from apps.modules.requests.models import Approval, Request, RequestAttachment, RequestComment
from apps.modules.requests.request_visibility import visible_requests
from apps.modules.telegram_approvals.models import TelegramMessage
from apps.modules.vendors.models import Vendor
from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()

WORD = "Секретный"


class RequestVisibilityTestBase(APITestCase):
    """`foreign` belongs to `owner`; `approver` decides on it twice; `requester` only has `own`."""

    host = "vis.example.com"

    def setUp(self):
        self.tenant = Tenant.objects.create(name="vis", subdomain="vis", is_active=True, mcp_enabled=True)
        for key in ("requests", "contracts"):
            TenantModuleConfig.objects.create(tenant=self.tenant, module_key=key, is_enabled=True)

        self.admin = self._member("vis_admin", TenantUserRole.ROLE_ADMIN)
        self.director = self._member("vis_director", TenantUserRole.ROLE_DIRECTOR)
        self.approver = self._member("vis_approver", TenantUserRole.ROLE_APPROVER)
        self.owner = self._member("vis_owner", TenantUserRole.ROLE_REQUESTER)
        self.requester = self._member("vis_requester", TenantUserRole.ROLE_REQUESTER)
        self.accountant = self._member("vis_accountant", TenantUserRole.ROLE_ACCOUNTANT)
        self.cashier = self._member("vis_cashier", TenantUserRole.ROLE_CASHIER)

        vendor = Vendor.objects.create(
            tenant=self.tenant, kind=Vendor.KIND_TRANSFER, name="ООО Офис", created_by=self.admin
        )
        self.contract = Contract.objects.create(
            tenant=self.tenant, vendor=vendor, contract_number="A-1", date_from=date(2026, 1, 1),
            contract_amount=Decimal("1000"), currency="UZS",
        )
        self.foreign = self._request(self.owner, "700", description=f"{WORD} договор")
        self.own = self._request(self.requester, "5", description="Бумага")
        self.approvals = [
            Approval.objects.create(
                request=self.foreign, approver_user=self.approver, step=step,
                step_type=Approval.STEP_TYPE_SERIAL, decision=Approval.DECISION_PENDING,
            )
            for step in (1, 2)
        ]

    def _member(self, username, *roles):
        user = User.objects.create_user(username=username, password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=user, is_active=True)
        for role in roles:
            TenantUserRole.objects.create(tenant=self.tenant, user=user, role=role)
        return user

    def _request(self, requester, amount, **extra):
        return Request.objects.create(
            tenant=self.tenant, created_by=requester, requester=requester, amount=Decimal(amount),
            **{
                "currency": "UZS", "payment_type": Request.PAYMENT_TYPE_CASH, "category": "Офис",
                "status": Request.STATUS_PROGRESS_1, "billing_date": date(2026, 1, 15),
                "contract_ref": self.contract, **extra,
            },
        )


class VisibleRequestsTests(RequestVisibilityTestBase):
    def test_each_role_sees_the_same_as_in_the_portal(self):
        both = {self.foreign.id, self.own.id}
        expected = {
            self.admin: both,
            self.director: both,
            self.approver: {self.foreign.id},
            self.owner: {self.foreign.id},
            self.requester: {self.own.id},
            self.accountant: set(),  # both are cash requests
            self.cashier: both,
        }
        for user, ids in expected.items():
            with self.subTest(user=user.username):
                rows = list(visible_requests(tenant=self.tenant, user=user).values_list("id", flat=True))
                self.assertEqual(sorted(rows), sorted(ids))

    def test_combined_and_finance_roles(self):
        transfer = self._request(self.owner, "9", payment_type=Request.PAYMENT_TYPE_TRANSFER)
        R = TenantUserRole
        cases = [
            ((R.ROLE_ACCOUNTANT,), {transfer.id}),
            ((R.ROLE_CASHIER,), {self.foreign.id, self.own.id}),
            ((R.ROLE_ACCOUNTANT, R.ROLE_CASHIER), {self.foreign.id, self.own.id, transfer.id}),
            ((R.ROLE_REQUESTER, R.ROLE_ACCOUNTANT), set()),  # a requester role narrows to own requests
            ((R.ROLE_REQUESTER, R.ROLE_DIRECTOR), {self.foreign.id, self.own.id, transfer.id}),
        ]
        for i, (roles, ids) in enumerate(cases):
            with self.subTest(roles=roles):
                user = self._member(f"vis_combo_{i}", *roles)
                rows = visible_requests(tenant=self.tenant, user=user).values_list("id", flat=True)
                self.assertEqual(set(rows), ids)

        both = self._member("vis_requester_approver", R.ROLE_REQUESTER, R.ROLE_APPROVER)
        mine = self._request(both, "3")
        Approval.objects.create(
            request=transfer, approver_user=both, step=1,
            step_type=Approval.STEP_TYPE_SERIAL, decision=Approval.DECISION_PENDING,
        )
        rows = visible_requests(tenant=self.tenant, user=both).values_list("id", flat=True)
        self.assertEqual(sorted(rows), sorted([mine.id, transfer.id]))

    def test_assigned_approver_sees_the_request_whatever_the_role(self):
        """The dashboard (`my-approvals`) shows it to them, so no other path may hide it."""
        for user in (self.requester, self.accountant):
            Approval.objects.create(
                request=self.foreign, approver_user=user, step=3,
                step_type=Approval.STEP_TYPE_SERIAL, decision=Approval.DECISION_PENDING,
            )
        ids = lambda user: set(visible_requests(tenant=self.tenant, user=user).values_list("id", flat=True))  # noqa: E731
        self.assertEqual(ids(self.requester), {self.own.id, self.foreign.id})
        self.assertEqual(ids(self.accountant), {self.foreign.id})


@override_settings(BASE_DOMAIN="example.com", N8N_INTEGRATION_TOKEN="", ALLOWED_HOSTS=["*"])
class CopyVisibilityTests(RequestVisibilityTestBase):
    def setUp(self):
        super().setUp()
        # Without a contract the copy passes form validation, so only visibility can stop it.
        self.foreign.contract_ref = None
        self.foreign.save(update_fields=["contract_ref"])

    def _copy(self, user, source):
        self.client.force_authenticate(user)
        return self.client.post(f"/api/requests/{source.id}/copy/", {}, format="json", HTTP_HOST=self.host)

    def test_hidden_request_cannot_be_copied(self):
        before = Request.objects.count()
        self.assertEqual(self._copy(self.requester, self.foreign).status_code, 404)
        self.assertEqual(self._copy(self.accountant, self.foreign).status_code, 404)
        self.assertEqual(Request.objects.count(), before)

    def test_owner_and_admin_still_copy(self):
        for user in (self.owner, self.admin):
            with self.subTest(user=user.username):
                res = self._copy(user, self.foreign)
                self.assertEqual(res.status_code, 201, res.content)
                copied = Request.objects.get(pk=res.data["request_id"])
                self.assertEqual((copied.requester_id, copied.amount), (user.id, Decimal("700")))


@override_settings(BASE_DOMAIN="example.com", N8N_INTEGRATION_TOKEN="", ALLOWED_HOSTS=["*"])
class ApprovalByMessageIdVisibilityTests(RequestVisibilityTestBase):
    def setUp(self):
        super().setUp()
        self._attach_message(self.approvals[0], recipient="111")

    def _attach_message(self, approval, *, recipient):
        approval.telegram_message = TelegramMessage.objects.create(
            tenant=self.tenant, recipient_id=recipient, message_id=9001, sent_at=timezone.now()
        )
        approval.save(update_fields=["telegram_message"])

    def _lookup(self, user):
        self.client.force_authenticate(user)
        return self.client.get(
            "/api/requests/approvals/by-message-id/", {"message_id": 9001}, HTTP_HOST=self.host
        )

    def test_hidden_request_is_not_found(self):
        self.assertEqual(self._lookup(self.requester).status_code, 404)

    def test_those_who_may_see_the_request_still_get_it(self):
        for user in (self.admin, self.director, self.approver, self.owner):
            with self.subTest(user=user.username):
                res = self._lookup(user)
                self.assertEqual(res.status_code, 200, res.content)
                self.assertEqual(res.data["request"]["id"], self.foreign.id)

    def test_approver_without_approver_role_still_gets_it(self):
        Approval.objects.filter(pk=self.approvals[0].pk).update(approver_user=self.requester)
        self.assertEqual(self._lookup(self.requester).status_code, 200)

    def test_same_message_id_in_another_chat_does_not_hide_own_request(self):
        """message_id is unique only within a chat: the lookup must skip the hidden namesake."""
        own_approval = Approval.objects.create(
            request=self.own, approver_user=self.approver, step=1,
            step_type=Approval.STEP_TYPE_SERIAL, decision=Approval.DECISION_PENDING,
        )
        self._attach_message(own_approval, recipient="222")
        res = self._lookup(self.requester)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data["request"]["id"], self.own.id)


class McpRequestVisibilityTests(RequestVisibilityTestBase):
    def _call(self, tool, user, *args, **kwargs):
        with patch(f"{tool.__module__}.require_module_access", return_value=(user, self.tenant)):
            return tool(self.tenant.id, *args, **kwargs)

    def _search(self, user, query):
        with patch("apps.mcp_server.tools.search.require_member", return_value=(user, self.tenant)):
            return {g["type"]: g for g in search_tools.search_everywhere(self.tenant.id, query)["groups"]}

    def test_list_requests(self):
        ids = lambda user: {r["id"] for r in self._call(request_tools.list_requests, user)}  # noqa: E731
        self.assertEqual(ids(self.requester), {self.own.id})
        self.assertEqual(ids(self.accountant), set())
        self.assertEqual(ids(self.approver), {self.foreign.id})
        self.assertEqual(ids(self.director), {self.foreign.id, self.own.id})

    def test_get_request(self):
        with self.assertRaisesRegex(ValueError, "not found"):
            self._call(request_tools.get_request, self.requester, self.foreign.id)
        for user in (self.admin, self.director, self.approver, self.owner):
            with self.subTest(user=user.username):
                self.assertEqual(
                    self._call(request_tools.get_request, user, self.foreign.id)["id"], self.foreign.id
                )

    def test_summary_counts_only_visible_requests_and_each_once(self):
        def total(user):
            data = self._call(request_tools.summarize_requests, user)
            self.assertEqual(sum(g["count"] for g in data["groups"]), data["totals_by_currency"][0]["count"])
            return data["totals_by_currency"][0]["count"], Decimal(data["totals_by_currency"][0]["total"])

        self.assertEqual(total(self.requester), (1, Decimal("5")))
        # Two approvals of the same approver must not double the amount.
        self.assertEqual(total(self.approver), (1, Decimal("700")))
        self.assertEqual(total(self.admin), (2, Decimal("705")))

    def test_contract_lists_only_visible_requests(self):
        def linked(user):
            data = self._call(contract_tools.get_contract, user, self.contract.id)
            return {r["id"] for r in data["requests"]}

        self.assertEqual(linked(self.requester), {self.own.id})
        self.assertEqual(linked(self.approver), {self.foreign.id})
        self.assertEqual(linked(self.admin), {self.foreign.id, self.own.id})

    def test_contract_hides_requests_when_the_module_is_disabled(self):
        TenantModuleConfig.objects.filter(tenant=self.tenant, module_key="requests").update(is_enabled=False)
        data = self._call(contract_tools.get_contract, self.admin, self.contract.id)
        self.assertEqual(data["requests"], [])

    def test_search_hides_the_request_and_everything_attached_to_it(self):
        RequestComment.objects.create(request=self.foreign, created_by=self.owner, body=f"{WORD} комментарий")
        Approval.objects.filter(pk=self.approvals[0].pk).update(comment=f"{WORD} отказ")
        RequestAttachment.objects.create(
            tenant=self.tenant, request=self.foreign, created_by=self.owner,
            file_path=f"requests/{self.foreign.id}/a.pdf", file_name=f"{WORD}.pdf",
        )
        kinds = {"request", "request_comment", "request_approval", "request_attachment"}

        self.assertEqual(kinds & set(self._search(self.requester, WORD)), set())
        for user in (self.admin, self.director, self.approver, self.owner):
            with self.subTest(user=user.username):
                groups = self._search(user, WORD)
                self.assertEqual(kinds & set(groups), kinds)
                self.assertEqual({groups[k]["total"] for k in kinds}, {1})
