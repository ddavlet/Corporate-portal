"""Команда fix_invest_funding_method: смена способа внесения у заявок на вложение."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone

from apps.modules.cashier.models import CashRevenue
from apps.modules.investments import tests_funding
from apps.modules.investments.funding import INVESTOR_DEPOSIT_OPERATION
from apps.modules.investments.models import (
    InvestmentProjectApprovalConfigStep,
    ProjectInvestment,
    ProjectInvestmentApproval,
    ProjectInvestmentRequestLink,
)
from apps.modules.investments.tests_funding import INV_TRANSFER, _FundingModeTestBase
from apps.modules.investments.funding_method_fixes import FundingMethodFixError, apply_funding_method_fixes
from apps.modules.requests.models import Request, RequestComment
from apps.tenants.models import Tenant

CASH = ProjectInvestment.FundingMethod.CASH
BANK = ProjectInvestment.FundingMethod.BANK_TRANSFER


@override_settings(BASE_DOMAIN="example.com", N8N_INTEGRATION_TOKEN="", ALLOWED_HOSTS=["*"])
class FixInvestFundingMethodCommandTests(_FundingModeTestBase):
    # Не импортируем сам класс в модуль: иначе раннер прогонит его тесты второй раз.
    _make_request = tests_funding.InvestmentFundingCollectTests._make_request

    def setUp(self):
        super().setUp()
        self._enable_mode()

    def _investment(
        self, *, method=BANK, confirmed=True, amount="11530000", currency="UZS", decision=None, with_approval=True
    ):
        req = self._make_request(INV_TRANSFER, amount=amount, currency=currency, status=Request.STATUS_PAYED)
        inv = ProjectInvestment.objects.create(
            tenant=self.tenant,
            date=date(2026, 11, 24),
            amount=Decimal(amount),
            currency=currency,
            funding_method=method,
            comment=f"На основании заявки №{req.id}.",
            confirmed=confirmed,
            created_by=self.admin,
        )
        ProjectInvestmentRequestLink.objects.create(tenant=self.tenant, project_investment=inv, request=req)
        if not with_approval:
            return inv, req
        ProjectInvestmentApproval.objects.create(
            tenant=self.tenant,
            project_investment=inv,
            step=1,
            step_type=InvestmentProjectApprovalConfigStep.STEP_TYPE_SERIAL,
            approver_user=self.approver,
            decision=decision
            or (ProjectInvestmentApproval.DECISION_APPROVED if confirmed else ProjectInvestmentApproval.DECISION_PENDING),
            decided_at=timezone.now() if confirmed or decision else None,
        )
        return inv, req

    def _run(self, *args):
        out = StringIO()
        call_command(
            "fix_invest_funding_method", f"--tenant={self.tenant.subdomain}", *args, stdout=out, stderr=StringIO()
        )
        return out.getvalue()

    def _revenues(self, inv):
        return CashRevenue.objects.filter(tenant=self.tenant, payload__project_investment_id=inv.id)

    def test_dry_run_changes_nothing(self):
        inv, _ = self._investment()
        out = self._run(f"--ids={inv.id}", "--to=cash")
        self.assertIn("Dry-run", out)
        self.assertIn("Приход 11530000.00 UZS в инвест-кассу «Инвест касса»", out)
        inv.refresh_from_db()
        self.assertEqual(inv.funding_method, BANK)
        self.assertFalse(self._revenues(inv).exists())

    def test_confirmed_transfer_to_cash_creates_revenue_and_comment_once(self):
        inv, req = self._investment()
        self._run(f"--ids={inv.id}", "--to=cash", "--apply")

        inv.refresh_from_db()
        self.assertEqual(inv.funding_method, CASH)
        self.assertTrue(inv.confirmed)
        revenue = self._revenues(inv).get()
        self.assertEqual(revenue.wallet_id, self.cash_wallet.id)
        self.assertEqual(revenue.total_sum, Decimal("11530000.00"))
        self.assertEqual(revenue.currency, "UZS")
        self.assertEqual(revenue.operation, INVESTOR_DEPOSIT_OPERATION)
        self.assertEqual(revenue.external_id, f"inv-{inv.id}")
        # Приход от «Системы» (pk=1), а в тестовой БД без неё — от автора вложения.
        system = get_user_model().objects.filter(pk=1).first() or self.admin
        self.assertEqual(revenue.created_by_id, system.id)
        comment = RequestComment.objects.get(request=req)
        self.assertIn(f"№{inv.id} исправлен: Переводом на счёт → Наличными", comment.body)
        self.assertIn(f"(id {revenue.id})", comment.body)

        # Повторный запуск — ничего не меняет.
        out = self._run(f"--ids={inv.id}", "--to=cash", "--apply")
        self.assertIn("Нечего менять", out)
        self.assertEqual(self._revenues(inv).count(), 1)
        self.assertEqual(RequestComment.objects.filter(request=req).count(), 1)

    def test_confirmed_cash_without_revenue_gets_missing_revenue(self):
        inv, req = self._investment(method=CASH)
        self._run(f"--ids={inv.id}", "--to=cash", "--apply")
        self.assertEqual(self._revenues(inv).count(), 1)
        self.assertIn("добавлен недостающий приход", RequestComment.objects.get(request=req).body)

    def test_revenue_at_option(self):
        inv, _ = self._investment()
        today = timezone.localdate()
        self._run(f"--ids={inv.id}", "--to=cash", f"--revenue-at={today.isoformat()}T00:01", "--apply")
        revenue = self._revenues(inv).get()
        self.assertEqual(
            timezone.localtime(revenue.revenue_at).replace(tzinfo=None),
            datetime(today.year, today.month, today.day, 0, 1),
        )
        self.assertEqual(revenue.source_year, today.year)

    def test_several_investments_in_one_run(self):
        first, _ = self._investment(amount="11530000")
        second, _ = self._investment(amount="10500000")
        self._run(f"--ids={first.id},{second.id}", "--to=cash", "--apply")
        self.assertEqual(
            sorted(CashRevenue.objects.filter(tenant=self.tenant).values_list("total_sum", flat=True)),
            [Decimal("10500000.00"), Decimal("11530000.00")],
        )

    def test_unconfirmed_to_cash_gets_revenue_on_confirmation(self):
        inv, _ = self._investment(confirmed=False)
        with patch(
            "apps.modules.investments.project_investment_approval_services.refresh_project_investment_approval_messages"
        ) as refresh, self.captureOnCommitCallbacks(execute=True):
            self._run(f"--ids={inv.id}", "--to=cash", "--apply")
        # Карточки согласующих показывают способ внесения — обновляются после коммита.
        refresh.assert_called_once()
        inv.refresh_from_db()
        self.assertEqual(inv.funding_method, CASH)
        self.assertFalse(self._revenues(inv).exists())

        ProjectInvestmentApproval.objects.filter(project_investment=inv).update(
            decision=ProjectInvestmentApproval.DECISION_APPROVED, decided_at=timezone.now()
        )
        inv.confirmed = True
        inv.save()
        self.assertEqual(self._revenues(inv).count(), 1)

    def test_rejected_investment_is_refused(self):
        inv, _ = self._investment(confirmed=False, decision=ProjectInvestmentApproval.DECISION_REJECTED)
        with self.assertRaises(CommandError):
            self._run(f"--ids={inv.id}", "--to=cash", "--apply")
        inv.refresh_from_db()
        self.assertEqual(inv.funding_method, BANK)

    def test_no_invest_cash_in_currency_is_refused_and_nothing_applied(self):
        uzs, _ = self._investment()
        usd, _ = self._investment(amount="100", currency="USD")
        with self.assertRaises(CommandError):
            self._run(f"--ids={uzs.id},{usd.id}", "--to=cash", "--apply")
        uzs.refresh_from_db()
        self.assertEqual(uzs.funding_method, BANK)
        self.assertFalse(CashRevenue.objects.filter(tenant=self.tenant).exists())

    def test_cash_to_transfer_refused_when_revenue_exists(self):
        inv, _ = self._investment()
        self._run(f"--ids={inv.id}", "--to=cash", "--apply")
        with self.assertRaises(CommandError):
            self._run(f"--ids={inv.id}", "--to=bank_transfer", "--apply")
        inv.refresh_from_db()
        self.assertEqual(inv.funding_method, CASH)
        self.assertEqual(self._revenues(inv).count(), 1)

    def test_cash_to_transfer_without_revenue(self):
        inv, req = self._investment(method=CASH, confirmed=False)
        self._run(f"--ids={inv.id}", "--to=bank_transfer", "--apply")
        inv.refresh_from_db()
        self.assertEqual(inv.funding_method, BANK)
        self.assertIn("Наличными → Переводом на счёт", RequestComment.objects.get(request=req).body)

    def test_unknown_or_foreign_ids_are_refused(self):
        with self.assertRaises(CommandError):
            self._run("--ids=999999", "--to=cash")

    def test_foreign_tenant_investment_is_refused(self):
        other = Tenant.objects.create(name="Other", subdomain="otherco", is_active=True)
        foreign = ProjectInvestment.objects.create(
            tenant=other,
            date=date(2026, 11, 24),
            amount=Decimal("100"),
            currency="UZS",
            funding_method=BANK,
            confirmed=True,
            created_by=self.admin,
        )
        with self.assertRaises(CommandError):
            self._run(f"--ids={foreign.id}", "--to=cash", "--apply")
        foreign.refresh_from_db()
        self.assertEqual(foreign.funding_method, BANK)

    def test_similar_manual_revenue_requires_force(self):
        inv, _ = self._investment()
        manual = CashRevenue.objects.create(
            tenant=self.tenant,
            wallet=self.cash_wallet,
            total_sum=Decimal("11530000"),
            currency="UZS",
            revenue_at=timezone.make_aware(datetime(2026, 11, 25, 10, 0)),
            source_year=2026,
            operation="Приход",
            created_by=self.admin,
        )
        out = self._run(f"--ids={inv.id}", "--to=cash")
        self.assertIn(f"id {manual.id}", out)
        with self.assertRaises(CommandError):
            self._run(f"--ids={inv.id}", "--to=cash", "--apply")
        inv.refresh_from_db()
        self.assertEqual(inv.funding_method, BANK)
        self.assertFalse(self._revenues(inv).exists())

        self._run(f"--ids={inv.id}", "--to=cash", "--force", "--apply")
        self.assertEqual(self._revenues(inv).count(), 1)

    def test_investment_without_approval_requires_force(self):
        inv, _ = self._investment(with_approval=False)
        with self.assertRaises(CommandError):
            self._run(f"--ids={inv.id}", "--to=cash", "--apply")
        self.assertFalse(self._revenues(inv).exists())

    def test_future_revenue_at_is_refused(self):
        inv, _ = self._investment()
        future = (timezone.localdate() + timedelta(days=2)).isoformat()
        with self.assertRaises(CommandError):
            self._run(f"--ids={inv.id}", "--to=cash", f"--revenue-at={future}", "--apply")
        with self.assertRaises(FundingMethodFixError):
            apply_funding_method_fixes(
                tenant=self.tenant, ids=[inv.id], new_method=CASH, revenue_at=timezone.now() + timedelta(days=1)
            )
        self.assertFalse(self._revenues(inv).exists())


@override_settings(BASE_DOMAIN="example.com", N8N_INTEGRATION_TOKEN="", ALLOWED_HOSTS=["*"])
class InvestorCashRevenueReadsMethodFromDbTests(_FundingModeTestBase):
    """Подтверждение по снимку вложения: способ для прихода берётся из БД (гонка с исправлением способа)."""

    _investment = FixInvestFundingMethodCommandTests._investment
    _make_request = tests_funding.InvestmentFundingCollectTests._make_request

    def setUp(self):
        super().setUp()
        self._enable_mode()

    def _confirm_snapshot(self, *, snapshot_method, db_method):
        inv, _ = self._investment(method=snapshot_method, confirmed=False)
        ProjectInvestmentApproval.objects.filter(project_investment=inv).update(
            decision=ProjectInvestmentApproval.DECISION_APPROVED, decided_at=timezone.now()
        )
        snapshot = ProjectInvestment.objects.get(pk=inv.pk)
        ProjectInvestment.objects.filter(pk=inv.pk).update(funding_method=db_method)
        snapshot.confirmed = True
        snapshot.save(update_fields=["confirmed"])
        return CashRevenue.objects.filter(tenant=self.tenant, payload__project_investment_id=inv.pk)

    def test_method_switched_to_cash_after_snapshot_gets_revenue(self):
        self.assertEqual(self._confirm_snapshot(snapshot_method=BANK, db_method=CASH).count(), 1)

    def test_method_switched_to_transfer_after_snapshot_gets_no_revenue(self):
        self.assertFalse(self._confirm_snapshot(snapshot_method=CASH, db_method=BANK).exists())
