"""Команда collect_invest_requests: ручной сбор вложения по любым заявкам на расход."""

from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone

from apps.modules.cashier.models import CashRevenue
from apps.modules.investments import tests_funding
from apps.modules.investments.models import (
    CbuExchangeRate,
    InvestmentFundingConfig,
    ProjectInvestment,
    ProjectInvestmentApproval,
)
from apps.modules.investments.services import CbuRateFetchError
from apps.modules.investments.tests_funding import INV_CASH, INV_TRANSFER, POOL_URL, _FundingModeTestBase
from apps.modules.requests.models import Request, RequestComment
from apps.modules.telegram_approvals.fixtures import fake_deliver


@override_settings(BASE_DOMAIN="example.com", N8N_INTEGRATION_TOKEN="", ALLOWED_HOSTS=["*"])
class CollectInvestRequestsCommandTests(_FundingModeTestBase):
    # Не импортируем сам класс в модуль: иначе раннер прогонит его тесты второй раз.
    _make_request = tests_funding.InvestmentFundingCollectTests._make_request

    def setUp(self):
        super().setUp()
        send_patcher = patch(
            "apps.modules.telegram_approvals.services.TelegramDispatcher.deliver",
            side_effect=fake_deliver(self.tenant),
        )
        send_patcher.start()
        self.addCleanup(send_patcher.stop)
        CbuExchangeRate.objects.get_or_create(date=date(2026, 1, 1), defaults={"usd_uzs_rate": Decimal("12600")})
        rate_patcher = patch(
            "apps.modules.investments.services.fetch_cbu_usd_uzs_rate", side_effect=CbuRateFetchError("offline")
        )
        rate_patcher.start()
        self.addCleanup(rate_patcher.stop)
        self._enable_mode()

    def _payed(self, payment_type=INV_TRANSFER, amount="10500000", payed_at=20261201, **extra):
        req = self._make_request(payment_type, amount=amount, status=Request.STATUS_PAYED, **extra)
        Request.objects.filter(pk=req.pk).update(payed_at=payed_at, vendor="ИП Тест")
        req.refresh_from_db()
        return req

    def _run(self, *args, stderr=None):
        out = StringIO()
        call_command(
            "collect_invest_requests",
            f"--tenant={self.tenant.subdomain}",
            *args,
            stdout=out,
            stderr=stderr if stderr is not None else StringIO(),
        )
        return out.getvalue()

    def _run_rejected(self, *args) -> str:
        err = StringIO()
        with self.assertRaises(CommandError):
            self._run(*args, stderr=err)
        return err.getvalue()

    def test_dry_run_creates_nothing(self):
        req = self._payed()
        out = self._run(f"--requests={req.id}")
        self.assertIn("Dry-run", out)
        self.assertIn(f"№{req.id}", out)
        self.assertFalse(ProjectInvestment.objects.exists())

    def test_list_without_requests_shows_uncollected_payed_invest_requests(self):
        payed = self._payed()
        approved = self._make_request(INV_TRANSFER)
        out = self._run()
        self.assertIn(f"№{payed.id} ", out)
        self.assertNotIn(f"№{approved.id} ", out)
        self.assertFalse(ProjectInvestment.objects.exists())

    def test_apply_payed_transfer_creates_investment_with_approvals_on_payment_date(self):
        req = self._payed(description="Мойка перед открытием")
        self._run(f"--requests={req.id}", "--apply")

        inv = ProjectInvestment.objects.get()
        self.assertEqual(inv.amount, Decimal("10500000.00"))
        self.assertEqual(inv.currency, "UZS")
        self.assertEqual(inv.funding_method, ProjectInvestment.FundingMethod.BANK_TRANSFER)
        self.assertEqual(inv.date, date(2026, 12, 1))
        self.assertFalse(inv.confirmed)
        self.assertEqual(inv.comment, f"На основании заявки №{req.id}. №{req.id} — Мойка перед открытием")
        self.assertEqual(list(inv.request_links.values_list("request_id", flat=True)), [req.id])
        self.assertTrue(ProjectInvestmentApproval.objects.filter(project_investment=inv).exists())
        self.assertTrue(
            RequestComment.objects.filter(
                request=req, body=f"Заявка включена в заявку на вложение №{inv.id}."
            ).exists()
        )
        # Повторно та же заявка уже не собирается.
        err = self._run_rejected(f"--requests={req.id}", "--apply")
        self.assertIn(f"уже собрана во вложение №{inv.id}", err)
        self.assertEqual(ProjectInvestment.objects.count(), 1)

    def test_any_working_status_and_payment_type_and_before_mode(self):
        enabled_at = InvestmentFundingConfig.objects.get(tenant=self.tenant).enabled_at
        in_progress = self._make_request("Перечисление", status=Request.STATUS_PROGRESS_1, wallet=self.bank_wallet)
        approved_card = self._make_request("Платежная карта", wallet=self.bank_wallet)
        before_mode = self._payed(submitted_at=enabled_at - timedelta(days=1))
        self._run(f"--requests={in_progress.id},{approved_card.id},{before_mode.id}", "--apply")

        inv = ProjectInvestment.objects.get()
        self.assertEqual(inv.funding_method, ProjectInvestment.FundingMethod.BANK_TRANSFER)
        self.assertEqual(
            set(inv.request_links.values_list("request_id", flat=True)),
            {in_progress.id, approved_card.id, before_mode.id},
        )

    def test_rejects_draft_rejected_deleted(self):
        good = self._payed()
        for status in (Request.STATUS_DRAFT, Request.STATUS_REJECTED, Request.STATUS_DELETED):
            bad = self._make_request(INV_TRANSFER, status=status)
            err = self._run_rejected(f"--requests={good.id},{bad.id}", "--apply")
            self.assertIn(f"№{bad.id}: статус {status}", err)
        self.assertFalse(ProjectInvestment.objects.exists())

    def test_mixed_cash_and_transfer_requires_funding_method(self):
        cash = self._payed(INV_CASH, amount="1000")
        transfer = self._payed(amount="2000")
        with self.assertRaises(CommandError):
            self._run(f"--requests={cash.id},{transfer.id}", "--apply")
        self.assertFalse(ProjectInvestment.objects.exists())

        self._run(f"--requests={cash.id},{transfer.id}", "--funding-method=bank_transfer", "--apply")
        self.assertEqual(ProjectInvestment.objects.get().amount, Decimal("3000.00"))

    def test_cash_requests_default_to_cash_method_without_revenue_until_confirmed(self):
        cash = self._payed(INV_CASH, amount="1000")
        self._run(f"--requests={cash.id}", "--apply")
        inv = ProjectInvestment.objects.get()
        self.assertEqual(inv.funding_method, ProjectInvestment.FundingMethod.CASH)
        self.assertFalse(CashRevenue.objects.filter(tenant=self.tenant).exists())

    def test_cash_request_from_regular_cash_requires_explicit_method(self):
        office = self._payed("Наличные", amount="5000", wallet=self.other_cash_wallet)
        with self.assertRaises(CommandError):
            self._run(f"--requests={office.id}", "--apply")
        self.assertFalse(ProjectInvestment.objects.exists())

        self._run(f"--requests={office.id}", "--funding-method=bank_transfer", "--apply")
        self.assertEqual(
            ProjectInvestment.objects.get().funding_method, ProjectInvestment.FundingMethod.BANK_TRANSFER
        )

    def test_request_in_approval_is_collected_with_warning(self):
        req = self._make_request("Перечисление", status=Request.STATUS_PROGRESS_2, wallet=self.bank_wallet)
        out = self._run(f"--requests={req.id}", "--apply")
        self.assertIn(f"№{req.id} ещё на согласовании", out)
        self.assertTrue(ProjectInvestment.objects.filter(request_links__request=req).exists())

    def test_cash_method_without_invest_cash_in_currency_is_rejected(self):
        usd_cash = self._payed(INV_CASH, amount="100", currency="USD")
        with self.assertRaises(CommandError):
            self._run(f"--requests={usd_cash.id}", "--apply")
        self.assertFalse(ProjectInvestment.objects.exists())

    def test_date_is_latest_payment_per_currency_group_or_today_or_explicit(self):
        early = self._payed(amount="1000", payed_at=20261128)
        late = self._payed(amount="2000", payed_at=20261201)
        usd = self._payed(amount="100", payed_at=None, currency="USD")
        self._run(f"--requests={early.id},{late.id},{usd.id}", "--apply")

        by_currency = {inv.currency: inv for inv in ProjectInvestment.objects.all()}
        self.assertEqual(set(by_currency), {"UZS", "USD"})
        self.assertEqual(by_currency["UZS"].amount, Decimal("3000.00"))
        self.assertEqual(by_currency["UZS"].date, date(2026, 12, 1))
        self.assertEqual(by_currency["USD"].date, timezone.localdate())

        other = self._payed(amount="500")
        self._run(f"--requests={other.id}", "--date=2026-11-15", "--apply")
        self.assertEqual(other.investment_links.get().project_investment.date, date(2026, 11, 15))

    def test_portal_pool_still_excludes_payed_requests(self):
        self._payed()
        res = self.client.get(POOL_URL, HTTP_HOST=self.host)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["bank_transfer"]["requests"], [])
