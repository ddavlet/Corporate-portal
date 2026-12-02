from datetime import date

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from apps.modules.bank_expenses.models import BankRevenue
from apps.modules.bank_expenses.models import BankExpense
from apps.modules.wallets.models import BankAccount, Wallet
from apps.modules.wallets.resolution import get_or_create_bank_wallet, get_or_create_bank_wallet_for_account
from apps.modules.vendors.models import Vendor
from apps.modules.requests.models import Request, RequestApprovalConfig, RequestApprovalPaymentTypeConfig
from apps.tenants.models import Tenant, TenantMembership, TenantModuleConfig, TenantUserRole

User = get_user_model()


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class BankRevenueApiTenantIsolationTests(APITestCase):
    def setUp(self):
        su, _ = User.objects.update_or_create(
            pk=1,
            defaults={"username": "n8n_system"},
        )
        if not su.has_usable_password():
            su.set_unusable_password()
            su.save(update_fields=["password"])

        self.tenant_a = Tenant.objects.create(name="Acme", subdomain="acme", is_active=True)
        self.tenant_b = Tenant.objects.create(name="Beta", subdomain="beta", is_active=True)
        self.admin_a = User.objects.create_user(username="admin_a", password="x")
        self.admin_b = User.objects.create_user(username="admin_b", password="x")
        for t, u in (
            (self.tenant_a, self.admin_a),
            (self.tenant_b, self.admin_b),
        ):
            TenantMembership.objects.create(tenant=t, user=u, is_active=True)
            TenantUserRole.objects.create(tenant=t, user=u, role=TenantUserRole.ROLE_ADMIN)
            TenantModuleConfig.objects.create(tenant=t, module_key="bank", is_enabled=True)

        d = date(2026, 4, 1)
        wa = get_or_create_bank_wallet(tenant=self.tenant_a)
        wb = get_or_create_bank_wallet(tenant=self.tenant_b)
        BankRevenue.objects.create(
            tenant=self.tenant_a,
            created_by=su,
            wallet=wa,
            row_no=1,
            doc_date=d,
            process_date=d,
            doc_no="R-A",
            account_name="A",
            inn="100000000",
            account_no="20208000111111111111",
            mfo="01001",
            kredit_turnover="10.00",
            payment_purpose="p-a",
        )
        BankRevenue.objects.create(
            tenant=self.tenant_b,
            created_by=su,
            wallet=wb,
            row_no=1,
            doc_date=d,
            process_date=d,
            doc_no="R-B",
            account_name="B",
            inn="200000000",
            account_no="20208000222222222222",
            mfo="01001",
            kredit_turnover="20.00",
            payment_purpose="p-b",
        )

    def _headers(self, user, host):
        token = str(RefreshToken.for_user(user).access_token)
        return {
            "HTTP_HOST": host,
            "HTTP_AUTHORIZATION": f"Bearer {token}",
        }

    def test_list_revenues_scoped_to_tenant(self):
        res_a = self.client.get("/api/bank/revenues/", **self._headers(self.admin_a, "acme.example.com"))
        self.assertEqual(res_a.status_code, 200)
        data_a = res_a.json()
        results_a = data_a if isinstance(data_a, list) else data_a.get("results", data_a)
        doc_nos_a = {r["doc_no"] for r in results_a}
        self.assertEqual(doc_nos_a, {"R-A"})

        res_b = self.client.get("/api/bank/revenues/", **self._headers(self.admin_b, "beta.example.com"))
        self.assertEqual(res_b.status_code, 200)
        data_b = res_b.json()
        results_b = data_b if isinstance(data_b, list) else data_b.get("results", data_b)
        doc_nos_b = {r["doc_no"] for r in results_b}
        self.assertEqual(doc_nos_b, {"R-B"})

    def test_list_revenues_ordered_by_doc_and_process_dates_desc(self):
        wallet = get_or_create_bank_wallet(tenant=self.tenant_a)
        rows = [
            ("R-NEWER", date(2026, 4, 2), date(2026, 4, 1), "20.00"),
            ("R-SAME-DOC-LATER-PROCESS", date(2026, 4, 2), date(2026, 4, 4), "30.00"),
        ]
        for doc_no, doc_date, process_date, amount in rows:
            BankRevenue.objects.create(
                tenant=self.tenant_a,
                created_by=self.admin_a,
                wallet=wallet,
                row_no=2,
                doc_date=doc_date,
                process_date=process_date,
                doc_no=doc_no,
                account_name=doc_no,
                inn="100000000",
                account_no="20208000111111111111",
                mfo="01001",
                kredit_turnover=amount,
                payment_purpose=f"Purpose {doc_no}",
            )

        res = self.client.get("/api/bank/revenues/", **self._headers(self.admin_a, "acme.example.com"))
        self.assertEqual(res.status_code, 200, res.content)
        payload = res.json()
        rows = payload if isinstance(payload, list) else payload.get("results", [])

        self.assertEqual(
            [row["doc_no"] for row in rows],
            ["R-SAME-DOC-LATER-PROCESS", "R-NEWER", "R-A"],
        )


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class BankExpenseRequestRequiredApiTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="AcmeBank", subdomain="acmebank", is_active=True)
        self.admin = User.objects.create_user(username="bank_admin", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=self.admin, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.admin, role=TenantUserRole.ROLE_ADMIN)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="bank", is_enabled=True)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="requests", is_enabled=True)
        self.wallet = get_or_create_bank_wallet(tenant=self.tenant)
        self.vendor = Vendor.objects.create(
            tenant=self.tenant,
            kind=Vendor.KIND_TRANSFER,
            name="Bank Vendor",
            inn="123456789",
            account_number="20208000999999999999",
            created_by=self.admin,
        )
        self.appr_cfg = RequestApprovalConfig.objects.create(tenant=self.tenant, updated_by=self.admin)
        self.pt_cfg = RequestApprovalPaymentTypeConfig.objects.create(
            config=self.appr_cfg,
            payment_type=Request.PAYMENT_TYPE_TRANSFER,
            is_enabled=True,
        )

    def _headers(self):
        token = str(RefreshToken.for_user(self.admin).access_token)
        return {
            "HTTP_HOST": "acmebank.example.com",
            "HTTP_AUTHORIZATION": f"Bearer {token}",
        }

    def test_request_highlight_contract_scenarios(self):
        d = date(2026, 4, 1)
        required_missing = BankExpense.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            wallet=self.wallet,
            row_no=1,
            doc_date=d,
            process_date=d,
            expense_year=2026,
            expense_month=4,
            expense_day=1,
            doc_no="DOC-REQ-MISS",
            debit_turnover="10.00",
            payment_purpose="P1",
            vendor=self.vendor,
        )
        required_paid = BankExpense.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            wallet=self.wallet,
            row_no=2,
            doc_date=d,
            process_date=d,
            expense_year=2026,
            expense_month=4,
            expense_day=1,
            doc_no="DOC-REQ-PAID",
            debit_turnover="20.00",
            payment_purpose="P2",
            vendor=self.vendor,
        )
        # Tenant rules apply only to bank rows the counterparty-account classifier cannot classify
        # (requests.bank_expense_classifier), so this vendor has no account number.
        vendor_without_account = Vendor.objects.create(
            tenant=self.tenant,
            kind=Vendor.KIND_TRANSFER,
            name="Bank Vendor Without Account",
            inn="123456780",
            created_by=self.admin,
        )
        optional_missing = BankExpense.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            wallet=self.wallet,
            row_no=3,
            doc_date=d,
            process_date=d,
            expense_year=2026,
            expense_month=4,
            expense_day=1,
            doc_no="DOC-OPT-MISS",
            debit_turnover="30.00",
            payment_purpose="P3",
            vendor=vendor_without_account,
        )
        self.pt_cfg.request_not_required_rules = [{"field": "payment_purpose", "operator": "eq", "value": "P3"}]
        self.pt_cfg.save(update_fields=["request_not_required_rules"])
        Request.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            requester=self.admin,
            title="Paid",
            amount="20.00",
            currency="UZS",
            payment_type=Request.PAYMENT_TYPE_TRANSFER,
            urgency=Request.URGENCY_NORMAL,
            billing_date=d,
            status=Request.STATUS_PAYED,
            expense_ref_id=required_paid.id,
            expense_ref_target=Request.EXPENSE_REF_TARGET_BANK,
            expense_id=required_paid.doc_no,
            expense_year=required_paid.expense_year,
        )

        res = self.client.get("/api/bank/expenses/", **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        payload = res.json()
        rows = payload if isinstance(payload, list) else payload.get("results", [])
        by_id = {row["id"]: row for row in rows}
        self.assertTrue(by_id[required_missing.id]["request_required"])
        self.assertFalse(by_id[required_missing.id]["has_paid_request"])
        self.assertTrue(by_id[required_paid.id]["request_required"])
        self.assertTrue(by_id[required_paid.id]["has_paid_request"])
        self.assertFalse(by_id[optional_missing.id]["request_required"])
        self.assertFalse(by_id[optional_missing.id]["has_paid_request"])

    def test_request_match_uses_amount_when_doc_no_is_duplicated(self):
        d = date(2026, 4, 1)
        wrong_amount = BankExpense.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            wallet=self.wallet,
            row_no=1,
            doc_date=d,
            process_date=d,
            expense_year=2026,
            expense_month=4,
            expense_day=1,
            doc_no="DUP-AMOUNT",
            debit_turnover="20.00",
            payment_purpose="Wrong amount",
            vendor=self.vendor,
        )
        matching_amount = BankExpense.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            wallet=self.wallet,
            row_no=2,
            doc_date=d,
            process_date=d,
            expense_year=2026,
            expense_month=4,
            expense_day=1,
            doc_no="DUP-AMOUNT",
            debit_turnover="10.00",
            payment_purpose="Matching amount",
            vendor=self.vendor,
        )
        Request.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            requester=self.admin,
            title="Paid",
            amount="10.00",
            currency="UZS",
            payment_type=Request.PAYMENT_TYPE_TRANSFER,
            urgency=Request.URGENCY_NORMAL,
            billing_date=d,
            status=Request.STATUS_PAYED,
            expense_id="DUP-AMOUNT",
            expense_year=2026,
        )

        res = self.client.get("/api/bank/expenses/", **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        payload = res.json()
        rows = payload if isinstance(payload, list) else payload.get("results", [])
        by_id = {row["id"]: row for row in rows}

        self.assertFalse(by_id[wrong_amount.id]["has_request"])
        self.assertFalse(by_id[wrong_amount.id]["has_paid_request"])
        self.assertTrue(by_id[matching_amount.id]["has_request"])
        self.assertTrue(by_id[matching_amount.id]["has_paid_request"])

    def test_create_requires_vendor(self):
        payload = {
            "row_no": 10,
            "doc_date": "2026-04-01",
            "process_date": "2026-04-01",
            "doc_no": "REQ-NO-VENDOR",
            "debit_turnover": "15.00",
            "payment_purpose": "Purpose",
        }
        res = self.client.post("/api/bank/expenses/", payload, format="json", **self._headers())
        self.assertEqual(res.status_code, 400, res.content)
        self.assertIn("vendor", res.json())

    def test_list_expenses_ordered_by_doc_and_process_dates_desc(self):
        rows = [
            ("DOC-OLDER", date(2026, 4, 1), date(2026, 4, 3), 1),
            ("DOC-NEWER", date(2026, 4, 2), date(2026, 4, 1), 2),
            ("DOC-SAME-DOC-LATER-PROCESS", date(2026, 4, 2), date(2026, 4, 4), 3),
        ]
        for doc_no, doc_date, process_date, row_no in rows:
            BankExpense.objects.create(
                tenant=self.tenant,
                created_by=self.admin,
                wallet=self.wallet,
                row_no=row_no,
                doc_date=doc_date,
                process_date=process_date,
                expense_year=doc_date.year,
                expense_month=doc_date.month,
                expense_day=doc_date.day,
                doc_no=doc_no,
                debit_turnover="10.00",
                payment_purpose=f"Purpose {doc_no}",
                vendor=self.vendor,
            )

        res = self.client.get("/api/bank/expenses/", **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        payload = res.json()
        rows = payload if isinstance(payload, list) else payload.get("results", [])

        self.assertEqual(
            [row["doc_no"] for row in rows],
            ["DOC-SAME-DOC-LATER-PROCESS", "DOC-NEWER", "DOC-OLDER"],
        )


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class BankExpenseUniquePerTenantTests(APITestCase):
    def test_two_tenants_can_have_same_composite_bank_expense_key(self):
        su, _ = User.objects.update_or_create(pk=1, defaults={"username": "n8n_system"})
        if not su.has_usable_password():
            su.set_unusable_password()
            su.save(update_fields=["password"])

        tenant_a = Tenant.objects.create(name="Acme", subdomain="acme", is_active=True)
        tenant_b = Tenant.objects.create(name="Beta", subdomain="beta", is_active=True)

        wa = get_or_create_bank_wallet(tenant=tenant_a)
        wb = get_or_create_bank_wallet(tenant=tenant_b)
        d = date(2026, 4, 1)

        key = {
            "doc_date": d,
            "doc_no": "DOC-1",
            "debit_turnover": "10.00",
            "payment_purpose": "same-purpose",
        }

        BankExpense.objects.create(
            tenant=tenant_a,
            created_by=su,
            wallet=wa,
            row_no=1,
            process_date=d,
            expense_year=2026,
            expense_month=4,
            expense_day=1,
            **key,
        )
        BankExpense.objects.create(
            tenant=tenant_b,
            created_by=su,
            wallet=wb,
            row_no=1,
            process_date=d,
            expense_year=2026,
            expense_month=4,
            expense_day=1,
            **key,
        )

        self.assertEqual(BankExpense.objects.filter(doc_no="DOC-1").count(), 2)


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class BankMovementWalletAccountApiTests(APITestCase):
    """List/detail expose our bank account (label/account_no/mfo) and filter by ?wallet=."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="MultiAcc", subdomain="multiacc", is_active=True)
        self.admin = User.objects.create_user(username="multiacc_admin", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=self.admin, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.admin, role=TenantUserRole.ROLE_ADMIN)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="bank", is_enabled=True)
        self.wallet_main = get_or_create_bank_wallet(tenant=self.tenant)
        self.wallet_second = get_or_create_bank_wallet_for_account(
            tenant=self.tenant, account_no="20208000555555555555", mfo="00444"
        )
        self.vendor = Vendor.objects.create(
            tenant=self.tenant,
            kind=Vendor.KIND_TRANSFER,
            name="Vendor",
            inn="123456789",
            account_number="20208000999999999999",
            created_by=self.admin,
        )
        d = date(2026, 9, 1)
        self.expense_main = BankExpense.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            wallet=self.wallet_main,
            row_no=1,
            doc_date=d,
            process_date=d,
            expense_year=2026,
            expense_month=9,
            expense_day=1,
            doc_no="E-MAIN",
            debit_turnover="10.00",
            payment_purpose="p1",
            vendor=self.vendor,
        )
        self.expense_second = BankExpense.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            wallet=self.wallet_second,
            row_no=2,
            doc_date=d,
            process_date=d,
            expense_year=2026,
            expense_month=9,
            expense_day=1,
            doc_no="E-SECOND",
            debit_turnover="20.00",
            payment_purpose="p2",
            vendor=self.vendor,
        )
        self.revenue_second = BankRevenue.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            wallet=self.wallet_second,
            row_no=1,
            doc_date=d,
            process_date=d,
            doc_no="R-SECOND",
            account_name="Payer",
            inn="100000000",
            account_no="20208000111111111111",
            mfo="01001",
            kredit_turnover="30.00",
            payment_purpose="r",
        )
        BankRevenue.objects.create(
            tenant=self.tenant,
            created_by=self.admin,
            wallet=self.wallet_main,
            row_no=2,
            doc_date=d,
            process_date=d,
            doc_no="R-MAIN",
            account_name="Payer",
            inn="100000000",
            account_no="20208000111111111111",
            mfo="01001",
            kredit_turnover="40.00",
            payment_purpose="r2",
        )

    def _headers(self):
        token = str(RefreshToken.for_user(self.admin).access_token)
        return {"HTTP_HOST": "multiacc.example.com", "HTTP_AUTHORIZATION": f"Bearer {token}"}

    @staticmethod
    def _rows(res):
        payload = res.json()
        return payload if isinstance(payload, list) else payload.get("results", [])

    def test_expense_list_and_detail_expose_our_account(self):
        res = self.client.get("/api/bank/expenses/", **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        by_doc = {r["doc_no"]: r for r in self._rows(res)}
        second = by_doc["E-SECOND"]
        self.assertEqual(second["wallet_id"], self.wallet_second.id)
        self.assertEqual(second["wallet_account_no"], "20208000555555555555")
        self.assertEqual(second["wallet_mfo"], "00444")
        self.assertEqual(second["wallet_label"], self.wallet_second.bank_account.label)
        self.assertEqual(by_doc["E-MAIN"]["wallet_label"], "Основной")

        detail = self.client.get(f"/api/bank/expenses/{self.expense_second.id}/", **self._headers())
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(detail.json()["wallet_account_no"], "20208000555555555555")

    def test_revenue_list_exposes_our_account(self):
        res = self.client.get("/api/bank/revenues/", **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        by_doc = {r["doc_no"]: r for r in self._rows(res)}
        self.assertEqual(by_doc["R-SECOND"]["wallet_account_no"], "20208000555555555555")
        # counterparty account stays in account_no, not replaced by ours
        self.assertEqual(by_doc["R-SECOND"]["account_no"], "20208000111111111111")

    def test_filter_by_wallet(self):
        res = self.client.get(f"/api/bank/expenses/?wallet={self.wallet_second.id}", **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual({r["doc_no"] for r in self._rows(res)}, {"E-SECOND"})

        res = self.client.get(f"/api/bank/revenues/?wallet={self.wallet_main.id}", **self._headers())
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual({r["doc_no"] for r in self._rows(res)}, {"R-MAIN"})


class BankAccountsOverviewApiTests(APITestCase):
    URL = "/api/bank/accounts/"

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Overview", subdomain="overview", is_active=True)
        self.admin = User.objects.create_user(username="overview_admin", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=self.admin, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.admin, role=TenantUserRole.ROLE_ADMIN)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="bank", is_enabled=True)

    def _get(self):
        token = str(RefreshToken.for_user(self.admin).access_token)
        return self.client.get(self.URL, HTTP_HOST="overview.example.com", HTTP_AUTHORIZATION=f"Bearer {token}")

    def _wallet(self, tenant, account_no, account_type, label, is_default=False):
        wallet = get_or_create_bank_wallet_for_account(
            tenant=tenant, account_no=account_no, mfo="00444", account_type=account_type
        )
        BankAccount.objects.filter(pk=wallet.bank_account_id).update(label=label, is_default=is_default)
        return wallet

    @override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
    def test_accounts_overview_order_and_fields(self):
        T = BankAccount.AccountType
        service = self._wallet(self.tenant, "20208000000000000001", T.SERVICE, "A service")
        info = self._wallet(self.tenant, "20208000000000000002", T.INFORMATIONAL, "B info")
        ctl_b = self._wallet(self.tenant, "20208000000000000003", T.CONTROLLED, "B controlled")
        ctl_default = self._wallet(self.tenant, "20208000000000000004", T.CONTROLLED, "Z default", is_default=True)
        ctl_a = self._wallet(self.tenant, "20208000000000000005", T.CONTROLLED, "A controlled")
        Wallet.objects.filter(pk=ctl_a.pk).update(opening_balance="125.50", currency="USD")

        res = self._get()
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(
            [row["wallet_id"] for row in data],
            [ctl_default.id, ctl_a.id, ctl_b.id, info.id, service.id],
        )
        row = data[1]
        self.assertEqual(
            set(row),
            {
                "wallet_id", "bank_account_id", "label", "account_no", "mfo", "is_default",
                "account_type", "currency", "current_balance",
            },
        )
        self.assertEqual(row["bank_account_id"], ctl_a.bank_account_id)
        self.assertEqual(row["label"], "A controlled")
        self.assertEqual(row["account_no"], "20208000000000000005")
        self.assertEqual(row["mfo"], "00444")
        self.assertFalse(row["is_default"])
        self.assertEqual(row["account_type"], "controlled")
        self.assertEqual(row["currency"], "USD")
        self.assertEqual(row["current_balance"], "125.50")
        self.assertTrue(data[0]["is_default"])
        self.assertEqual(data[4]["account_type"], "service")

    @override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
    def test_accounts_overview_other_tenant_hidden(self):
        other = Tenant.objects.create(name="Other", subdomain="other-ov", is_active=True)
        mine = self._wallet(self.tenant, "20208000000000000001", BankAccount.AccountType.CONTROLLED, "Mine")
        self._wallet(other, "20208000000000000009", BankAccount.AccountType.CONTROLLED, "Theirs")

        data = self._get().json()
        self.assertEqual([row["wallet_id"] for row in data], [mine.id])
