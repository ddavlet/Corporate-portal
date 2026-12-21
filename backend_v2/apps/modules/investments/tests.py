from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.management import call_command

from apps.modules.investments.approval_services import build_investment_return_approval_telegram_message
from apps.modules.investments.project_investment_approval_services import (
    build_project_investment_approval_telegram_message,
)

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.test import override_settings
from django.utils import timezone
from rest_framework import serializers
from rest_framework.test import APIClient, APIRequestFactory
from rest_framework.test import APITestCase

from apps.modules.investments.approval_services import INVESTMENT_APPROVAL_CASCADE_REJECTION_COMMENT
from apps.modules.investments.models import (
    CbuExchangeRate,
    InvestCompany,
    InvestmentApprovalConfigStep,
    InvestmentFormConfig,
    InvestmentReturnApproval,
    InvestNotificationConfig,
    InvestPayoutNotificationLog,
    InvestPayoutSchedule,
    InvestPayoutScheduleShareLink,
    InvestReturn,
    ProjectInvestment,
    ProjectInvestmentApproval,
)
from apps.tenants.models import TenantMembership, TenantModuleConfig, TenantUserRole
from apps.modules.reports.models import TenantReportSettings
from apps.modules.reports.pnl_builder import build_pnl_payload_from_db
from apps.modules.reports.tests import full_backend_pnl_config
from apps.modules.investments.serializers import (
    InvestPayoutScheduleSerializer,
    InvestPayoutScheduleShareLinkSerializer,
    InvestReturnSerializer,
    ProjectInvestmentSerializer,
    ProjectInvestmentWithEquivalentsSerializer,
)
from apps.modules.investments.services import (
    CBU_ARCHIVE_EMPTY_MESSAGE,
    CbuRateFetchError,
    fetch_cbu_usd_uzs_rate,
    invest_return_cbu_usd_rate_and_sum_uzs_from_bulletin,
    tashkent_today,
    usd_uzs_equivalents,
    usd_uzs_equivalents_or_none,
    usd_uzs_rate_and_date_on_or_before,
)
from apps.modules.investments.views import PublicInvestPayoutScheduleByTokenView
from apps.tenants.models import Tenant
from apps.modules.telegram_approvals.fixtures import (
    CONNECTION_LOST,
    QUEUED,
    REFUSED,
    OnCommitAPIClient,
    answers,
    fake_deliver,
    patch_gateway,
    sent_keys,
)
from apps.modules.telegram_approvals.models import TenantTelegramChat


User = get_user_model()
factory = APIRequestFactory()


class InvestmentTextsWithoutCompanyTests(SimpleTestCase):
    """Invest companies are removed: cards show the tenant name, reminders have no company line."""

    def _approval(self):
        approval = MagicMock()
        approval.step = 1
        approval.step_type = InvestmentApprovalConfigStep.STEP_TYPE_SERIAL
        approval.decision = InvestmentReturnApproval.DECISION_PENDING
        approval.approver_user = None
        return approval

    @patch("apps.modules.investments.approval_services.CbuExchangeRate")
    def test_return_card_shows_tenant_name_not_stale_company(self, mock_cbu_model):
        mock_cbu_model.objects.filter.return_value.values_list.return_value.first.return_value = None
        ir = MagicMock()
        ir.id = 5
        ir.company.name = "Stale Co"
        ir.tenant.name = "Lemon Fit"
        ir.sum = Decimal("50.00")
        ir.currency = "USD"
        ir.date = date(2026, 5, 1)
        ir.billing_date = date(2026, 5, 1)
        ir.comment = ""
        ir.get_type_display = lambda: "Дивиденды"
        ir.get_recipient_display = lambda: "Инвестор"

        out = build_investment_return_approval_telegram_message(
            invest_return=ir, approval=self._approval(), blocked_by_rejection=False, current_pending_step=1
        )
        self.assertIn("Компания: <b>Lemon Fit</b>", out)
        self.assertNotIn("Stale Co", out)

    def test_project_investment_card_shows_tenant_name_not_stale_company(self):
        pi = MagicMock()
        pi.id = 6
        pi.company.name = "Stale Co"
        pi.tenant.name = "Lemon Fit"
        pi.amount = Decimal("1000.00")
        pi.currency = "USD"
        pi.date = date(2026, 5, 1)
        pi.comment = ""

        out = build_project_investment_approval_telegram_message(
            project_investment=pi, approval=self._approval(), blocked_by_rejection=False, current_pending_step=1
        )
        self.assertIn("Компания: <b>Lemon Fit</b>", out)
        self.assertNotIn("Stale Co", out)

    def _schedule(self):
        schedule = MagicMock()
        schedule.company.name = "Stale Co"
        schedule.payout_date = date(2026, 6, 1)
        schedule.amount = Decimal("1500.00")
        schedule.currency = "USD"
        schedule.payment_amount = Decimal("0.00")
        schedule.comment = ""
        return schedule

    def test_payout_reminder_has_no_company_line(self):
        from apps.modules.investments.notification_services import _build_payout_notification_text

        text = _build_payout_notification_text(self._schedule())
        self.assertNotIn("Компания", text)
        self.assertNotIn("Stale Co", text)
        self.assertIn("Сумма: 1,500.00 USD", text)

    def test_overdue_reminder_has_no_company_line(self):
        from apps.modules.investments.notification_services import _build_overdue_notification_text

        text = _build_overdue_notification_text(self._schedule(), 3)
        self.assertNotIn("Компания", text)
        self.assertNotIn("Stale Co", text)
        self.assertIn("Просрочка: 3 дн.", text)


class InvestReturnApprovalTelegramMessageTests(SimpleTestCase):
    @patch("apps.modules.investments.approval_services.CbuExchangeRate")
    def test_message_omits_fx_block_without_both_uzs_and_cbu(self, mock_cbu_model):
        mock_cbu_model.objects.filter.return_value.values_list.return_value.first.return_value = None
        ir = MagicMock()
        ir.id = 99
        ir.tenant = MagicMock()
        ir.tenant.name = "Solo"
        ir.sum = Decimal("50.00")
        ir.currency = "USD"
        ir.date = date(2026, 5, 1)
        ir.billing_date = date(2026, 5, 1)
        ir.type = "дивиденды"
        ir.recipient = "инвестор"
        ir.comment = ""
        ir.get_type_display = lambda: "Дивиденды"
        ir.get_recipient_display = lambda: "Инвестор"

        approval = MagicMock()
        approval.step = 1
        approval.step_type = InvestmentApprovalConfigStep.STEP_TYPE_SERIAL
        approval.decision = InvestmentReturnApproval.DECISION_PENDING
        u = MagicMock()
        u.full_name = "Иван Петров"
        u.username = "ivan"
        approval.approver_user = u

        out = build_investment_return_approval_telegram_message(
            invest_return=ir,
            approval=approval,
            blocked_by_rejection=False,
            current_pending_step=1,
        )
        self.assertIn("💵", out)
        self.assertNotIn("Курс CBU", out)
        self.assertNotIn("🇺🇿", out)
        self.assertNotIn("Комментарий", out)
        self.assertIn("Ожидается подтверждение от", out)
        self.assertIn("Иван Петров", out)

    @patch("apps.modules.investments.approval_services.CbuExchangeRate")
    def test_cbu_rate_rounded_to_two_decimals_in_message(self, mock_cbu_model):
        mock_cbu_model.objects.filter.return_value.values_list.return_value.first.return_value = Decimal(
            "12600.126"
        )
        ir = MagicMock()
        ir.id = 1
        ir.tenant = MagicMock()
        ir.tenant.name = "T"
        ir.sum = Decimal("1.00")
        ir.currency = "USD"
        ir.date = date(2026, 5, 1)
        ir.billing_date = date(2026, 5, 1)
        ir.type = "дивиденды"
        ir.recipient = "инвестор"
        ir.comment = ""
        ir.get_type_display = lambda: "Дивиденды"
        ir.get_recipient_display = lambda: "Инвестор"

        approval = MagicMock()
        approval.step = 1
        approval.step_type = InvestmentApprovalConfigStep.STEP_TYPE_SERIAL
        approval.decision = InvestmentReturnApproval.DECISION_PENDING
        u = MagicMock()
        u.full_name = "Иван Петров"
        u.username = "ivan"
        approval.approver_user = u

        out = build_investment_return_approval_telegram_message(
            invest_return=ir,
            approval=approval,
            blocked_by_rejection=False,
            current_pending_step=1,
        )
        self.assertIn("📊 Курс CBU: 12 600.13 UZS/$", out)
        self.assertIn("Ожидается подтверждение от", out)

    @patch("apps.modules.investments.approval_services.CbuExchangeRate")
    def test_message_hides_approver_line_when_step_not_active_yet(self, mock_cbu_model):
        mock_cbu_model.objects.filter.return_value.values_list.return_value.first.return_value = None
        ir = MagicMock()
        ir.id = 2
        ir.tenant = MagicMock()
        ir.tenant.name = "T"
        ir.sum = Decimal("10.00")
        ir.currency = "USD"
        ir.date = date(2026, 5, 1)
        ir.billing_date = date(2026, 5, 1)
        ir.type = "дивиденды"
        ir.recipient = "инвестор"
        ir.comment = ""
        ir.get_type_display = lambda: "Дивиденды"
        ir.get_recipient_display = lambda: "Инвестор"

        approval = MagicMock()
        approval.step = 2
        approval.step_type = InvestmentApprovalConfigStep.STEP_TYPE_SERIAL
        approval.decision = InvestmentReturnApproval.DECISION_PENDING
        u = MagicMock()
        u.full_name = "Позже Согласует"
        u.username = "later"
        approval.approver_user = u

        out = build_investment_return_approval_telegram_message(
            invest_return=ir,
            approval=approval,
            blocked_by_rejection=False,
            current_pending_step=1,
        )
        self.assertNotIn("Ожидается подтверждение от", out)

    @patch("apps.modules.investments.approval_services.CbuExchangeRate")
    def test_completed_flow_shows_final_header_for_approved_steps(self, mock_cbu_model):
        mock_cbu_model.objects.filter.return_value.values_list.return_value.first.return_value = None
        ir = MagicMock()
        ir.id = 3
        ir.tenant = MagicMock()
        ir.tenant.name = "T"
        ir.sum = Decimal("10.00")
        ir.currency = "USD"
        ir.date = date(2026, 5, 1)
        ir.billing_date = date(2026, 5, 1)
        ir.type = "дивиденды"
        ir.recipient = "инвестор"
        ir.comment = ""
        ir.get_type_display = lambda: "Дивиденды"
        ir.get_recipient_display = lambda: "Инвестор"

        approval = MagicMock()
        approval.step = 1
        approval.step_type = InvestmentApprovalConfigStep.STEP_TYPE_SERIAL
        approval.decision = InvestmentReturnApproval.DECISION_APPROVED

        out = build_investment_return_approval_telegram_message(
            invest_return=ir,
            approval=approval,
            blocked_by_rejection=False,
            current_pending_step=None,
        )
        self.assertIn("Выплата полностью подтверждена", out)
        self.assertNotIn("Шаг 1 согласован", out)

    def test_project_investment_completed_flow_shows_final_header(self):
        pi = MagicMock()
        pi.id = 7
        pi.tenant = MagicMock()
        pi.tenant.name = "T"
        pi.amount = Decimal("1000.00")
        pi.currency = "USD"
        pi.date = date(2026, 5, 1)
        pi.comment = ""

        approval = MagicMock()
        approval.step = 2
        approval.step_type = InvestmentApprovalConfigStep.STEP_TYPE_CONFIRMATION
        approval.decision = ProjectInvestmentApproval.DECISION_APPROVED

        out = build_project_investment_approval_telegram_message(
            project_investment=pi,
            approval=approval,
            blocked_by_rejection=False,
            current_pending_step=None,
        )
        self.assertIn("Заявка на вложение подтверждена", out)
        self.assertNotIn("Шаг 2 согласован", out)

    def test_project_investment_card_shows_funding_method_under_amount(self):
        pi = MagicMock()
        pi.id = 188
        pi.tenant = MagicMock()
        pi.tenant.name = "T"
        pi.amount = Decimal("16000000.00")
        pi.currency = "UZS"
        pi.date = date(2026, 10, 28)
        pi.comment = "Предоплата"

        approval = MagicMock()
        approval.step = 2
        approval.step_type = InvestmentApprovalConfigStep.STEP_TYPE_CONFIRMATION
        approval.decision = ProjectInvestmentApproval.DECISION_PENDING
        approval.approver_user = None

        def render(funding_method):
            pi.funding_method = funding_method
            return build_project_investment_approval_telegram_message(
                project_investment=pi,
                approval=approval,
                blocked_by_rejection=False,
                current_pending_step=2,
            )

        cash = render(ProjectInvestment.FundingMethod.CASH)
        self.assertIn("💸 Способ вложения: <b>Наличными</b>", cash)
        self.assertLess(cash.index("16 000 000.00"), cash.index("Способ вложения"))
        self.assertLess(cash.index("Способ вложения"), cash.index("Комментарий"))

        bank = render(ProjectInvestment.FundingMethod.BANK_TRANSFER)
        self.assertIn("🏦 Способ вложения: <b>Переводом на счёт</b>", bank)

        self.assertNotIn("Способ вложения", render(None))


class CbuRatesSourceTests(SimpleTestCase):
    """Адрес ЦБ берётся из настроек: в проде — ретранслятор на kolberg-tash с Bearer-токеном."""

    def _fetch(self):
        from apps.modules.investments.services import fetch_cbu_rows_for_date

        resp = MagicMock()
        resp.json.return_value = [{"Ccy": "USD", "Nominal": "1", "Rate": "12000.00"}]
        with patch("apps.modules.investments.services.requests.get", return_value=resp) as get, patch(
            "apps.modules.investments.services.tashkent_today", return_value=date(2026, 11, 5)
        ):
            rows = fetch_cbu_rows_for_date(rate_date=date(2026, 11, 4))
        self.assertEqual(rows[0]["Ccy"], "USD")
        return get.call_args

    @override_settings(CBU_RATES_BASE_URL="", CBU_RATES_TOKEN="")
    def test_defaults_to_cbu_uz_without_auth(self):
        args, kwargs = self._fetch()
        self.assertEqual(args[0], "https://cbu.uz/ru/arkhiv-kursov-valyut/json/all/2026-11-04/")
        self.assertEqual(kwargs["headers"], {})

    @override_settings(CBU_RATES_BASE_URL="https://cbu-relay.kolberg.uz/json", CBU_RATES_TOKEN="secret")
    def test_uses_relay_with_bearer_token(self):
        args, kwargs = self._fetch()
        self.assertEqual(args[0], "https://cbu-relay.kolberg.uz/json/all/2026-11-04/")
        self.assertEqual(kwargs["headers"], {"Authorization": "Bearer secret"})


class InvestReturnSerializerTests(TestCase):
    """Курс — только из архива CbuExchangeRate: запросы не ходят на cbu.uz (фетч патчится и не вызывается)."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme", subdomain="acme", is_active=True)
        self.user = User.objects.create_user(username="invest-admin", password="x")
        CbuExchangeRate.objects.create(date=date(2026, 4, 17), usd_uzs_rate=Decimal("12600"))

    @patch("apps.modules.investments.services.fetch_cbu_usd_uzs_rate")
    def test_usd_normalizes_currency_and_computes_sum_uzs(self, mock_fetch):
        serializer = InvestReturnSerializer(
            data={
                "date": date(2026, 4, 17),
                "billing_date": date(2026, 4, 1),
                "sum": "100.00",
                "comment": "Dividend payout",
                "confirmed": True,
                "currency": "usd",
                "type": "дивиденды",
                "recipient": "инвестор",
            }
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

        obj = serializer.save(tenant=self.tenant, created_by=self.user)
        self.assertEqual(obj.currency, "USD")
        self.assertEqual(obj.sum, Decimal("100.00"))
        data = InvestReturnSerializer(obj).data
        self.assertEqual(Decimal(str(data["sum_usd"])), Decimal("100.00"))
        self.assertEqual(Decimal(str(data["sum_uzs"])), Decimal("1260000.00"))
        self.assertEqual(data["rate_date"], "2026-04-17")
        self.assertEqual(obj.billing_date, date(2026, 4, 1))
        mock_fetch.assert_not_called()

    @patch("apps.modules.investments.services.fetch_cbu_usd_uzs_rate")
    def test_create_uses_payout_date_not_creation_date_for_rate(self, mock_fetch):
        # Курс на дату создания (сегодня) другой — суммы считаются по курсу на дату выплаты.
        CbuExchangeRate.objects.update_or_create(date=tashkent_today(), defaults={"usd_uzs_rate": Decimal("99999")})
        serializer = InvestReturnSerializer(
            data={
                "date": date(2026, 4, 17),
                "billing_date": date(2026, 4, 1),
                "sum": "100.00",
                "currency": "USD",
                "type": "дивиденды",
                "recipient": "инвестор",
            }
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        obj = serializer.save(tenant=self.tenant, created_by=self.user)
        data = InvestReturnSerializer(obj).data
        self.assertEqual(Decimal(str(data["sum_uzs"])), Decimal("1260000.00"))
        mock_fetch.assert_not_called()

    def test_uzs_sets_sum_equal_sum_uzs(self):
        serializer = InvestReturnSerializer(
            data={
                "date": date(2026, 4, 17),
                "billing_date": date(2026, 4, 1),
                "sum": "5000000",
                "comment": "Payout in soums",
                "confirmed": False,
                "currency": "UZS",
                "type": "проценты",
                "recipient": "партнер",
            }
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

        obj = serializer.save(tenant=self.tenant, created_by=self.user)
        self.assertEqual(obj.sum, Decimal("5000000.00"))
        data = InvestReturnSerializer(obj).data
        self.assertEqual(Decimal(str(data["sum_uzs"])), Decimal("5000000.00"))
        expected_usd = (Decimal("5000000.00") / Decimal("12600")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        self.assertEqual(Decimal(str(data["sum_usd"])), expected_usd)
        self.assertEqual(obj.billing_date, date(2026, 4, 1))

    def test_rejects_eur(self):
        serializer = InvestReturnSerializer(
            data={
                "date": date(2026, 4, 17),
                "billing_date": date(2026, 4, 1),
                "sum": "100.00",
                "currency": "EUR",
                "type": "проценты",
                "recipient": "партнер",
            }
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("currency", serializer.errors)

    def test_client_sum_uzs_is_ignored(self):
        serializer = InvestReturnSerializer(
            data={
                "date": date(2026, 4, 17),
                "billing_date": date(2026, 4, 1),
                "sum": "10.00",
                "sum_uzs": "1.00",
                "currency": "USD",
                "type": "дивиденды",
                "recipient": "инвестор",
            }
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        obj = serializer.save(tenant=self.tenant, created_by=self.user)
        data = InvestReturnSerializer(obj).data
        self.assertEqual(Decimal(str(data["sum_uzs"])), Decimal("126000.00"))

    @patch("apps.modules.investments.services.fetch_cbu_usd_uzs_rate")
    def test_create_fails_when_cbu_archive_empty(self, mock_fetch):
        CbuExchangeRate.objects.all().delete()
        serializer = InvestReturnSerializer(
            data={
                "date": date(2026, 4, 17),
                "billing_date": date(2026, 4, 1),
                "sum": "10.00",
                "currency": "USD",
                "type": "дивиденды",
                "recipient": "инвестор",
            }
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        with self.assertRaises(serializers.ValidationError) as ctx:
            serializer.save(tenant=self.tenant, created_by=self.user)
        self.assertEqual(str(ctx.exception.detail["detail"]), CBU_ARCHIVE_EMPTY_MESSAGE)
        self.assertEqual(CBU_ARCHIVE_EMPTY_MESSAGE, "Курсы ЦБ ещё не загружены, попробуйте позже.")
        self.assertFalse(InvestReturn.objects.exists())
        mock_fetch.assert_not_called()

    @patch("apps.modules.investments.services.fetch_cbu_usd_uzs_rate", side_effect=CbuRateFetchError("offline"))
    def test_create_succeeds_when_cbu_unavailable_but_archive_has_rates(self, mock_fetch):
        # Курса на 20.04 в архиве нет, ЦБ недоступен — выплата создаётся по курсу на 17.04.
        serializer = InvestReturnSerializer(
            data={
                "date": date(2026, 4, 20),
                "billing_date": date(2026, 4, 1),
                "sum": "10.00",
                "currency": "USD",
                "type": "дивиденды",
                "recipient": "инвестор",
            }
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        obj = serializer.save(tenant=self.tenant, created_by=self.user)
        data = InvestReturnSerializer(obj).data
        self.assertEqual(Decimal(str(data["sum_uzs"])), Decimal("126000.00"))
        self.assertEqual(data["rate_date"], "2026-04-17")
        mock_fetch.assert_not_called()

    @patch("apps.modules.investments.services.fetch_cbu_usd_uzs_rate")
    def test_update_recomputes_sum_uzs_using_rate_for_original_payout_date(self, mock_fetch):
        CbuExchangeRate.objects.create(date=date(2026, 4, 1), usd_uzs_rate=Decimal("10000"))
        obj = InvestReturn.objects.create(
            tenant=self.tenant,
            date=date(2026, 4, 1),
            billing_date=date(2026, 4, 1),
            sum=Decimal("100.00"),
            currency="USD",
            type="дивиденды",
            recipient="инвестор",
            created_by=self.user,
        )
        serializer = InvestReturnSerializer(
            instance=obj,
            data={"sum": "200.00"},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        updated = serializer.save()
        mock_fetch.assert_not_called()
        self.assertEqual(updated.sum, Decimal("200.00"))
        data = InvestReturnSerializer(updated).data
        self.assertEqual(Decimal(str(data["sum_uzs"])), Decimal("2000000.00"))
        self.assertEqual(data["rate_date"], "2026-04-01")

    def test_investreturn_last_edit_at_updates_on_change(self):
        ret = InvestReturn.objects.create(
            tenant=self.tenant,
            date=date(2026, 1, 1),
            billing_date=date(2026, 1, 1),
            sum=Decimal("1.00"),
            type="дивиденды",
            recipient="инвестор",
            created_by=self.user,
        )
        t1 = ret.last_edit_at
        self.assertIsNotNone(t1)
        ret.comment = "updated"
        ret.save()
        ret.refresh_from_db()
        self.assertIsNotNone(ret.last_edit_at)
        self.assertGreaterEqual(ret.last_edit_at, t1)

    def test_rejects_disallowed_return_type(self):
        InvestmentFormConfig.objects.create(
            tenant=self.tenant,
            allowed_return_types=["проценты"],
        )
        request = factory.post("/api/investments/returns/")
        request.tenant = self.tenant
        serializer = InvestReturnSerializer(
            data={
                "date": date(2026, 4, 17),
                "billing_date": date(2026, 4, 1),
                "sum": "100.00",
                "currency": "USD",
                "type": "дивиденды",
                "recipient": "инвестор",
            },
            context={"request": request},
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("type", serializer.errors)

    def test_create_ignores_company_field(self):
        # Invest companies are removed: a stale "company" key from old clients is dropped silently.
        request = factory.post("/api/investments/returns/")
        request.tenant = self.tenant
        serializer = InvestReturnSerializer(
            data={
                "date": date(2026, 4, 17),
                "billing_date": date(2026, 4, 1),
                "sum": "100.00",
                "currency": "USD",
                "type": "дивиденды",
                "recipient": "инвестор",
                "company": 999999,
            },
            context={"request": request},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        obj = serializer.save(tenant=self.tenant, created_by=self.user)
        self.assertIsNone(obj.company_id)
        self.assertNotIn("company", InvestReturnSerializer(obj).data)


class InvestReturnCbuServicesTests(TestCase):
    @patch("apps.modules.investments.services.requests.get")
    def test_fetch_cbu_uses_all_by_date_url(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = [{"Ccy": "USD", "Nominal": "1", "Rate": "12000.5"}]
        mock_get.return_value = mock_resp

        out = fetch_cbu_usd_uzs_rate(rate_date=date(2020, 1, 15))
        self.assertEqual(out, Decimal("12000.5"))
        url = mock_get.call_args[0][0]
        self.assertIn("/all/2020-01-15/", url)

    @patch("apps.modules.investments.services.requests.get")
    def test_fetch_cbu_accepts_single_object_json(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {"Ccy": "USD", "Nominal": "1", "Rate": "11500"}
        mock_get.return_value = mock_resp

        out = fetch_cbu_usd_uzs_rate(rate_date=date(2019, 6, 1))
        self.assertEqual(out, Decimal("11500"))

    def test_invest_return_cbu_fields_from_bulletin_usd(self):
        rows = [{"Ccy": "USD", "Nominal": "1", "Rate": "10000"}]
        usd, su = invest_return_cbu_usd_rate_and_sum_uzs_from_bulletin(
            sum_val=Decimal("2"), currency="USD", rows=rows
        )
        self.assertEqual(usd, Decimal("10000"))
        self.assertEqual(su, Decimal("20000"))

    def test_invest_return_cbu_fields_from_bulletin_uzs(self):
        rows = [{"Ccy": "USD", "Nominal": "1", "Rate": "12000"}]
        usd, su = invest_return_cbu_usd_rate_and_sum_uzs_from_bulletin(
            sum_val=Decimal("5000"), currency="UZS", rows=rows
        )
        self.assertEqual(usd, Decimal("12000"))
        self.assertEqual(su, Decimal("5000"))

    def test_invest_return_cbu_fields_from_bulletin_eur(self):
        rows = [
            {"Ccy": "USD", "Nominal": "1", "Rate": "12000"},
            {"Ccy": "EUR", "Nominal": "1", "Rate": "13000"},
        ]
        usd, su = invest_return_cbu_usd_rate_and_sum_uzs_from_bulletin(
            sum_val=Decimal("10"), currency="EUR", rows=rows
        )
        self.assertEqual(usd, Decimal("12000"))
        self.assertEqual(su, Decimal("130000"))


class UsdUzsRateAndDateOnOrBeforeTests(TestCase):
    """usd_uzs_rate_and_date_on_or_before — курс и его дата из архива, без сети."""

    def setUp(self):
        CbuExchangeRate.objects.create(date=date(2026, 5, 8), usd_uzs_rate=Decimal("12500.000000"))
        CbuExchangeRate.objects.create(date=date(2026, 5, 11), usd_uzs_rate=Decimal("12600.000000"))

    def _both(self, day):
        return usd_uzs_rate_and_date_on_or_before(day), usd_uzs_rate_and_date_on_or_before(day, cache={})

    @patch("apps.modules.investments.services.fetch_cbu_usd_uzs_rate")
    def test_exact_date(self, mock_fetch):
        self.assertEqual(self._both(date(2026, 5, 11)), ((Decimal("12600.000000"), date(2026, 5, 11)),) * 2)
        mock_fetch.assert_not_called()

    def test_missing_date_takes_previous_with_its_date(self):
        self.assertEqual(self._both(date(2026, 5, 10)), ((Decimal("12500.000000"), date(2026, 5, 8)),) * 2)

    def test_before_archive_takes_earliest(self):
        self.assertEqual(self._both(date(2020, 1, 1)), ((Decimal("12500.000000"), date(2026, 5, 8)),) * 2)

    def test_empty_archive(self):
        CbuExchangeRate.objects.all().delete()
        self.assertEqual(self._both(date(2026, 5, 10)), (None, None))


class UsdUzsEquivalentsTests(TestCase):
    """usd_uzs_equivalents(_or_none) — sum_usd/sum_uzs по курсу из архива (на дату или ближайшему предыдущему)."""

    def setUp(self):
        CbuExchangeRate.objects.create(date=date(2026, 5, 9), usd_uzs_rate=Decimal("12600"))
        patcher = patch(
            "apps.modules.investments.services.fetch_cbu_usd_uzs_rate",
            side_effect=AssertionError("usd_uzs_equivalents must not fetch CBU rates"),
        )
        self.mock_fetch = patcher.start()
        self.addCleanup(patcher.stop)

    def test_usd_currency_uzs_is_sum_times_rate(self):
        sum_usd, sum_uzs = usd_uzs_equivalents(sum_val=Decimal("100.00"), currency="USD", rate_date=date(2026, 5, 9))
        self.assertEqual(sum_usd, Decimal("100.00"))
        self.assertEqual(sum_uzs, Decimal("1260000.00"))

    def test_uzs_currency_usd_is_sum_divided_by_rate(self):
        sum_usd, sum_uzs = usd_uzs_equivalents(
            sum_val=Decimal("1260000.00"), currency="UZS", rate_date=date(2026, 5, 9)
        )
        self.assertEqual(sum_uzs, Decimal("1260000.00"))
        self.assertEqual(sum_usd, Decimal("100.00"))

    def test_missing_date_uses_previous_archived_rate(self):
        sum_usd, sum_uzs = usd_uzs_equivalents(sum_val=Decimal("100.00"), currency="USD", rate_date=date(2026, 5, 12))
        self.assertEqual(sum_uzs, Decimal("1260000.00"))
        self.mock_fetch.assert_not_called()

    def test_or_none_variant_returns_none_for_empty_archive(self):
        CbuExchangeRate.objects.all().delete()
        sum_usd, sum_uzs = usd_uzs_equivalents_or_none(
            sum_val=Decimal("100.00"), currency="USD", rate_date=date(2026, 5, 9)
        )
        self.assertIsNone(sum_usd)
        self.assertIsNone(sum_uzs)

    def test_strict_variant_raises_for_empty_archive(self):
        CbuExchangeRate.objects.all().delete()
        with self.assertRaises(CbuRateFetchError):
            usd_uzs_equivalents(sum_val=Decimal("100.00"), currency="USD", rate_date=date(2026, 5, 9))
        self.mock_fetch.assert_not_called()


class SyncCbuExchangeRateCommandTests(TestCase):
    """python manage.py sync_cbu_exchange_rate — archives yesterday (final) + today (current)."""

    CMD_MODULE = "apps.modules.investments.management.commands.sync_cbu_exchange_rate"

    def _run(self):
        out = StringIO()
        err = StringIO()
        call_command("sync_cbu_exchange_rate", stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    @patch(f"{CMD_MODULE}.tashkent_today", return_value=date(2026, 5, 10))
    @patch(f"{CMD_MODULE}.fetch_cbu_usd_uzs_rate")
    def test_creates_rows_for_yesterday_and_today(self, mock_fetch, _mock_today):
        mock_fetch.side_effect = lambda *, rate_date: {
            date(2026, 5, 9): Decimal("12500.000000"),
            date(2026, 5, 10): Decimal("12510.000000"),
        }[rate_date]

        self._run()

        self.assertEqual(
            CbuExchangeRate.objects.get(date=date(2026, 5, 9)).usd_uzs_rate,
            Decimal("12500.000000"),
        )
        self.assertEqual(
            CbuExchangeRate.objects.get(date=date(2026, 5, 10)).usd_uzs_rate,
            Decimal("12510.000000"),
        )
        self.assertEqual(CbuExchangeRate.objects.count(), 2)

    @patch(f"{CMD_MODULE}.tashkent_today", return_value=date(2026, 5, 10))
    @patch(f"{CMD_MODULE}.fetch_cbu_usd_uzs_rate")
    def test_refreshes_existing_row(self, mock_fetch, _mock_today):
        CbuExchangeRate.objects.create(date=date(2026, 5, 9), usd_uzs_rate=Decimal("12000.000000"))
        mock_fetch.side_effect = lambda *, rate_date: {
            date(2026, 5, 9): Decimal("12500.000000"),
            date(2026, 5, 10): Decimal("12510.000000"),
        }[rate_date]

        self._run()

        self.assertEqual(
            CbuExchangeRate.objects.get(date=date(2026, 5, 9)).usd_uzs_rate,
            Decimal("12500.000000"),
        )
        self.assertEqual(CbuExchangeRate.objects.count(), 2)

    @patch(f"{CMD_MODULE}.tashkent_today", return_value=date(2026, 5, 10))
    @patch(f"{CMD_MODULE}.fetch_cbu_usd_uzs_rate")
    def test_one_date_failure_does_not_block_the_other(self, mock_fetch, _mock_today):
        def side_effect(*, rate_date):
            if rate_date == date(2026, 5, 9):
                raise CbuRateFetchError("Не удалось получить курсы с сайта ЦБ РУз.")
            return Decimal("12510.000000")

        mock_fetch.side_effect = side_effect

        _out, err = self._run()

        self.assertFalse(CbuExchangeRate.objects.filter(date=date(2026, 5, 9)).exists())
        self.assertEqual(
            CbuExchangeRate.objects.get(date=date(2026, 5, 10)).usd_uzs_rate,
            Decimal("12510.000000"),
        )
        self.assertIn("Failed to fetch CBU rate", err)


class BackfillCbuExchangeRateCommandTests(TestCase):
    """python manage.py backfill_cbu_exchange_rate — fills archive gaps for a date range."""

    CMD_MODULE = "apps.modules.investments.management.commands.backfill_cbu_exchange_rate"

    def _run(self, *args):
        out = StringIO()
        err = StringIO()
        call_command("backfill_cbu_exchange_rate", *args, "--sleep=0", stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    @patch(f"{CMD_MODULE}.fetch_cbu_usd_uzs_rate")
    def test_dry_run_reports_missing_dates_without_writing(self, mock_fetch):
        CbuExchangeRate.objects.create(date=date(2026, 1, 1), usd_uzs_rate=Decimal("12000.000000"))

        out, _err = self._run("--date-from=2026-01-01", "--date-to=2026-01-03")

        mock_fetch.assert_not_called()
        self.assertIn("2 missing", out)
        self.assertIn("2026-01-02", out)
        self.assertIn("2026-01-03", out)
        self.assertEqual(CbuExchangeRate.objects.count(), 1)

    @patch(f"{CMD_MODULE}.fetch_cbu_usd_uzs_rate")
    def test_apply_fetches_only_missing_dates(self, mock_fetch):
        CbuExchangeRate.objects.create(date=date(2026, 1, 1), usd_uzs_rate=Decimal("12000.000000"))
        mock_fetch.side_effect = lambda *, rate_date: {
            date(2026, 1, 2): Decimal("12345.600000"),
            date(2026, 1, 3): Decimal("12350.100000"),
        }[rate_date]

        self._run("--date-from=2026-01-01", "--date-to=2026-01-03", "--apply")

        mock_fetch.assert_any_call(rate_date=date(2026, 1, 2))
        mock_fetch.assert_any_call(rate_date=date(2026, 1, 3))
        self.assertEqual(mock_fetch.call_count, 2)
        self.assertEqual(
            CbuExchangeRate.objects.get(date=date(2026, 1, 1)).usd_uzs_rate, Decimal("12000.000000")
        )
        self.assertEqual(
            CbuExchangeRate.objects.get(date=date(2026, 1, 2)).usd_uzs_rate, Decimal("12345.600000")
        )
        self.assertEqual(
            CbuExchangeRate.objects.get(date=date(2026, 1, 3)).usd_uzs_rate, Decimal("12350.100000")
        )

    @patch(f"{CMD_MODULE}.fetch_cbu_usd_uzs_rate")
    def test_apply_skips_dates_with_no_bulletin(self, mock_fetch):
        def side_effect(*, rate_date):
            if rate_date == date(2026, 1, 3):
                raise CbuRateFetchError("В ответе ЦБ РУз не найден курс USD.")
            return Decimal("12345.600000")

        mock_fetch.side_effect = side_effect

        _out, err = self._run("--date-from=2026-01-02", "--date-to=2026-01-03", "--apply")

        self.assertFalse(CbuExchangeRate.objects.filter(date=date(2026, 1, 3)).exists())
        self.assertTrue(CbuExchangeRate.objects.filter(date=date(2026, 1, 2)).exists())
        self.assertIn("Skipping 2026-01-03", err)

    def test_date_from_after_date_to_raises(self):
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            call_command("backfill_cbu_exchange_rate", "--date-from=2026-01-05", "--date-to=2026-01-01")

    @patch(f"{CMD_MODULE}.fetch_cbu_usd_uzs_rate")
    def test_overwrite_refetches_archived_dates(self, mock_fetch):
        CbuExchangeRate.objects.create(date=date(2026, 1, 1), usd_uzs_rate=Decimal("12000.000000"))
        mock_fetch.return_value = Decimal("12111.000000")

        self._run("--date-from=2026-01-01", "--date-to=2026-01-02", "--overwrite", "--apply")

        self.assertEqual(mock_fetch.call_count, 2)
        self.assertEqual(
            CbuExchangeRate.objects.get(date=date(2026, 1, 1)).usd_uzs_rate, Decimal("12111.000000")
        )


class InvestPayoutScheduleSerializerTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="SchedCo", subdomain="schedco", is_active=True)
        self.user = User.objects.create_user(username="sched-user", password="x")

    def test_creates_payout_schedule(self):
        serializer = InvestPayoutScheduleSerializer(
            data={
                "payout_date": date(2026, 6, 1),
                "amount": "5000.00",
                "currency": "eur",
                "is_paid": True,
                "payment_amount": "5000.00",
                "comment": "Q2",
            }
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        obj = serializer.save(tenant=self.tenant, created_by=self.user)
        self.assertEqual(obj.currency, "EUR")
        self.assertIsNotNone(obj.created_at)
        self.assertIsNotNone(obj.last_edit_at)
        self.assertNotIn("company", InvestPayoutScheduleSerializer(obj).data)

    def test_ignores_company_field(self):
        request = factory.post("/api/investments/payout-schedule/")
        request.tenant = self.tenant
        serializer = InvestPayoutScheduleSerializer(
            data={
                "payout_date": date(2026, 6, 1),
                "amount": "5000.00",
                "currency": "USD",
                "is_paid": False,
                "payment_amount": "0",
                "comment": "Q2",
                "company": 999999,
            },
            context={"request": request},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        obj = serializer.save(tenant=self.tenant, created_by=self.user)
        self.assertIsNone(obj.company_id)


class ProjectInvestmentSerializerTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="ProjCo", subdomain="projco", is_active=True)
        self.user = User.objects.create_user(username="proj-user", password="x")

    def test_creates_project_investment(self):
        serializer = ProjectInvestmentSerializer(
            data={
                "date": date(2026, 3, 15),
                "amount": "100000.00",
                "currency": "usd",
                "funding_method": "cash",
                "comment": "Round A",
            }
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        obj = serializer.save(tenant=self.tenant, created_by=self.user)
        self.assertEqual(obj.currency, "USD")
        self.assertFalse(obj.confirmed)
        self.assertIsNotNone(obj.last_edit_at)
        self.assertNotIn("company", ProjectInvestmentSerializer(obj).data)


class ProjectInvestmentWithEquivalentsSerializerTests(TestCase):
    """sum_usd/sum_uzs у заявок на вложение — для общего итога в USD без деления по валютам."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="ProjEqCo", subdomain="projeqco", is_active=True)
        self.user = User.objects.create_user(username="proj-eq-user", password="x")
        CbuExchangeRate.objects.create(date=date(2026, 4, 17), usd_uzs_rate=Decimal("12600"))

    def _make(self, amount, currency, on=date(2026, 4, 17)):
        return ProjectInvestment.objects.create(
            tenant=self.tenant,
            date=on,
            amount=Decimal(amount),
            currency=currency,
            created_by=self.user,
        )

    def test_usd_amount_equivalents(self):
        data = ProjectInvestmentWithEquivalentsSerializer(self._make("100.00", "USD")).data
        self.assertEqual(Decimal(str(data["sum_usd"])), Decimal("100.00"))
        self.assertEqual(Decimal(str(data["sum_uzs"])), Decimal("1260000.00"))
        self.assertEqual(data["rate_date"], "2026-04-17")

    @patch("apps.modules.investments.services.fetch_cbu_usd_uzs_rate")
    def test_rate_date_is_previous_archived_date_when_rate_missing(self, mock_fetch):
        data = ProjectInvestmentWithEquivalentsSerializer(self._make("100.00", "USD", on=date(2026, 4, 20))).data
        self.assertEqual(Decimal(str(data["sum_uzs"])), Decimal("1260000.00"))
        self.assertEqual(data["rate_date"], "2026-04-17")
        mock_fetch.assert_not_called()

    def test_rate_date_is_none_when_archive_empty(self):
        CbuExchangeRate.objects.all().delete()
        data = ProjectInvestmentWithEquivalentsSerializer(self._make("100.00", "USD")).data
        self.assertIsNone(data["sum_usd"])
        self.assertIsNone(data["rate_date"])

    @patch("apps.modules.investments.services.fetch_cbu_usd_uzs_rate")
    def test_uzs_amount_converted_to_usd_by_rate_on_date(self, mock_fetch):
        data = ProjectInvestmentWithEquivalentsSerializer(self._make("5000000", "UZS")).data
        self.assertEqual(Decimal(str(data["sum_uzs"])), Decimal("5000000.00"))
        expected_usd = (Decimal("5000000.00") / Decimal("12600")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        self.assertEqual(Decimal(str(data["sum_usd"])), expected_usd)
        # Чтение берёт курс из архива и в сеть не ходит.
        mock_fetch.assert_not_called()

    @patch("apps.modules.investments.services.fetch_cbu_usd_uzs_rate")
    def test_eur_has_no_equivalents_instead_of_treating_as_usd(self, mock_fetch):
        data = ProjectInvestmentWithEquivalentsSerializer(self._make("100.00", "EUR")).data
        self.assertIsNone(data["sum_usd"])
        self.assertIsNone(data["sum_uzs"])
        self.assertIsNone(data["rate_date"])
        mock_fetch.assert_not_called()


class ProjectInvestmentCompanyFieldIgnoredTests(TestCase):
    """Invest companies are removed: any "company" value (even unknown or foreign) is ignored."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="ScopeCo", subdomain="scopeco", is_active=True)
        self.user = User.objects.create_user(username="scope-user", password="x")

    def test_project_investment_ignores_company_field(self):
        request = factory.post("/api/investments/project-investments/")
        request.tenant = self.tenant
        serializer = ProjectInvestmentSerializer(
            data={
                "date": date(2026, 3, 15),
                "amount": "100000.00",
                "currency": "usd",
                "funding_method": "cash",
                "company": 999999,
            },
            context={"request": request},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        obj = serializer.save(tenant=self.tenant, created_by=self.user)
        self.assertIsNone(obj.company_id)


class InvestPayoutScheduleShareLinkTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="ShareTenant", subdomain="sharetenant", is_active=True)
        self.user = User.objects.create_user(username="share-user", password="x")
        self.paid_row = InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=date(2026, 6, 6),
            amount=Decimal("1500.00"),
            currency="USD",
            is_paid=True,
            payment_amount=Decimal("1500.00"),
            comment="Monthly 3%",
            created_by=self.user,
        )
        InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=date(2026, 7, 6),
            amount=Decimal("1500.00"),
            currency="USD",
            is_paid=False,
            payment_amount=Decimal("0.00"),
            comment="Monthly 3%",
            created_by=self.user,
        )
        InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=date(2026, 8, 6),
            amount=Decimal("1800.00"),
            currency="USD",
            is_paid=False,
            payment_amount=Decimal("0.00"),
            comment="Monthly 3%",
            created_by=self.user,
        )

    def test_serializer_creates_token(self):
        request = factory.post("/api/investments/payout-schedule-share-links/")
        request.tenant = self.tenant
        serializer = InvestPayoutScheduleShareLinkSerializer(
            data={"company": 999999, "paid_filter": "paid"},
            context={"request": request},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        obj = serializer.save(tenant=self.tenant, created_by=self.user)
        self.assertTrue(obj.token)
        self.assertGreaterEqual(len(obj.token), 16)
        self.assertIsNone(obj.company_id)
        self.assertNotIn("company", InvestPayoutScheduleShareLinkSerializer(obj).data)

    def test_public_token_view_applies_saved_filters(self):
        link = InvestPayoutScheduleShareLink.objects.create(
            tenant=self.tenant,
            paid_filter=InvestPayoutScheduleShareLink.PaidFilter.PAID,
            created_by=self.user,
        )
        view = PublicInvestPayoutScheduleByTokenView.as_view()
        request = factory.get(f"/api/investments/public/payout-schedule/{link.token}/")
        response = view(request, token=link.token)
        self.assertEqual(response.status_code, 200)
        rows = response.data["rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], self.paid_row.id)

    def test_public_token_view_rejects_legacy_company_link(self):
        # Legacy fixture (removed with the table at stage 2): a link limited to one company
        # must not widen to the whole tenant schedule, so it answers 404 (fail-closed).
        legacy_company = InvestCompany.objects.create(tenant=self.tenant, name="Syrop", created_by=self.user)
        InvestPayoutSchedule.objects.filter(pk=self.paid_row.pk).update(company=legacy_company)
        link = InvestPayoutScheduleShareLink.objects.create(
            tenant=self.tenant,
            company=legacy_company,
            paid_filter=InvestPayoutScheduleShareLink.PaidFilter.ALL,
            created_by=self.user,
        )
        view = PublicInvestPayoutScheduleByTokenView.as_view()
        request = factory.get(f"/api/investments/public/payout-schedule/{link.token}/")
        response = view(request, token=link.token)
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("rows", response.data)

    def test_public_token_view_rejects_inactive_link(self):
        link = InvestPayoutScheduleShareLink.objects.create(
            tenant=self.tenant,
            paid_filter=InvestPayoutScheduleShareLink.PaidFilter.ALL,
            is_active=False,
            created_by=self.user,
        )
        view = PublicInvestPayoutScheduleByTokenView.as_view()
        request = factory.get(f"/api/investments/public/payout-schedule/{link.token}/")
        response = view(request, token=link.token)
        self.assertEqual(response.status_code, 404)


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class InvestmentFormConfigApiTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="FormCfg", subdomain="formcfg", is_active=True)
        self.host = "formcfg.example.com"
        self.user = User.objects.create_user(username="form_admin", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.user, role=TenantUserRole.ROLE_ADMIN)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="investments", is_enabled=True)
        self.client.force_authenticate(self.user)
        InvestmentFormConfig.objects.create(
            tenant=self.tenant,
            allowed_return_types=["дивиденды", "проценты"],
        )

    def test_get_form_config_returns_saved_values(self):
        res = self.client.get("/api/investments/form-config/", HTTP_HOST=self.host)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(set(res.data.keys()), {"allowed_return_types", "return_type_choices"})
        self.assertEqual(set(res.data["allowed_return_types"]), {"дивиденды", "проценты"})

    def test_get_form_config_without_saved_config(self):
        InvestmentFormConfig.objects.filter(tenant=self.tenant).delete()
        res = self.client.get("/api/investments/form-config/", HTTP_HOST=self.host)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(set(res.data.keys()), {"allowed_return_types", "return_type_choices"})

    def test_form_config_records_readonly_list(self):
        res = self.client.get("/api/investments/form-config-records/", HTTP_HOST=self.host)
        self.assertEqual(res.status_code, 200)
        self.assertIsInstance(res.data, list)
        self.assertEqual(len(res.data), 1)
        self.assertEqual(res.data[0]["id"], InvestmentFormConfig.objects.get(tenant=self.tenant).id)
        self.assertNotIn("uses_companies", res.data[0])
        self.assertEqual(self.client.post("/api/investments/form-config-records/", {}, format="json", HTTP_HOST=self.host).status_code, 405)

    def test_put_updates_form_config(self):
        all_types = [c[0] for c in InvestReturn.ReturnType.choices]
        res = self.client.put(
            "/api/investments/form-config/",
            {"allowed_return_types": all_types},
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertNotIn("uses_companies", res.data)
        cfg = InvestmentFormConfig.objects.get(tenant=self.tenant)
        self.assertEqual(set(cfg.allowed_return_types), set(all_types))

    def test_put_ignores_legacy_uses_companies_key(self):
        res = self.client.put(
            "/api/investments/form-config/",
            {"uses_companies": False, "allowed_return_types": ["проценты"]},
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertNotIn("uses_companies", res.data)
        self.assertEqual(res.data["allowed_return_types"], ["проценты"])
        cfg = InvestmentFormConfig.objects.get(tenant=self.tenant)
        self.assertEqual(cfg.allowed_return_types, ["проценты"])


@override_settings(BASE_DOMAIN="example.com", N8N_INTEGRATION_TOKEN="", ALLOWED_HOSTS=["*"])
class InvestCompanyRemovalApiTests(APITestCase):
    """Invest companies are removed: legacy params are ignored, /companies/ is an empty stub."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="NoCompanies", subdomain="nocompanies", is_active=True)
        self.host = "nocompanies.example.com"
        self.user = User.objects.create_user(username="nocompanies_admin", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.user, role=TenantUserRole.ROLE_ADMIN)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="investments", is_enabled=True)
        self.client.force_authenticate(self.user)
        CbuExchangeRate.objects.create(date=date(2026, 6, 1), usd_uzs_rate=Decimal("12500"))
        self.schedule = InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=date(2026, 6, 1),
            amount=Decimal("100.00"),
            currency="USD",
            created_by=self.user,
        )
        self.linked = self._make_return(payout_schedule=self.schedule)
        self.unlinked = self._make_return()

    def _make_return(self, *, payout_schedule=None):
        return InvestReturn.objects.create(
            tenant=self.tenant,
            payout_schedule=payout_schedule,
            date=date(2026, 6, 1),
            billing_date=date(2026, 6, 1),
            sum=Decimal("40.00"),
            currency="USD",
            type=InvestReturn.ReturnType.DIVIDEND,
            recipient=InvestReturn.Recipient.INVESTOR,
            confirmed=True,
            created_by=self.user,
        )

    def _ids(self, url):
        res = self.client.get(url, HTTP_HOST=self.host)
        self.assertEqual(res.status_code, 200, res.data)
        return [row["id"] for row in res.data["results"]], res

    def test_returns_company_param_is_ignored(self):
        baseline, _ = self._ids("/api/investments/returns/")
        self.assertEqual(sorted(baseline), sorted([self.linked.pk, self.unlinked.pk]))
        for value in ("5", "null", "abc"):
            ids, res = self._ids(f"/api/investments/returns/?company={value}")
            self.assertEqual(ids, baseline, value)
            for row in res.data["results"]:
                self.assertNotIn("company", row)
                self.assertNotIn("company_name", row)

    def test_unlinked_returns_with_company_null(self):
        ids, _ = self._ids("/api/investments/returns/?unlinked=true&company=null")
        self.assertEqual(ids, [self.unlinked.pk])

    def test_payout_schedule_company_param_is_ignored(self):
        baseline, _ = self._ids("/api/investments/payout-schedule/")
        ids, res = self._ids("/api/investments/payout-schedule/?company=5")
        self.assertEqual(baseline, [self.schedule.pk])
        self.assertEqual(ids, baseline)
        self.assertNotIn("company", res.data["results"][0])

    def test_create_return_ignores_company(self):
        res = self.client.post(
            "/api/investments/returns/",
            {
                "date": "2026-06-01",
                "billing_date": "2026-06-01",
                "sum": "10.00",
                "currency": "USD",
                "type": InvestReturn.ReturnType.DIVIDEND,
                "recipient": InvestReturn.Recipient.INVESTOR,
                "company": 5,
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertNotIn("company", res.data)
        self.assertNotIn("company_name", res.data)
        self.assertIsNone(InvestReturn.objects.get(pk=res.data["id"]).company_id)

    def test_patch_schedule_ignores_company(self):
        res = self.client.patch(
            f"/api/investments/payout-schedule/{self.schedule.pk}/",
            {"comment": "edited", "company": 5},
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertNotIn("company", res.data)
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.comment, "edited")
        self.assertIsNone(self.schedule.company_id)

    def test_create_project_investment_ignores_company(self):
        res = self.client.post(
            "/api/investments/project-investments/",
            {"date": "2026-06-01", "amount": "1000.00", "currency": "USD", "funding_method": "cash", "company": 5},
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertNotIn("company", res.data)
        self.assertIsNone(ProjectInvestment.objects.get(pk=res.data["id"]).company_id)

    def test_create_share_link_ignores_company(self):
        res = self.client.post(
            "/api/investments/payout-schedule-share-links/",
            {"paid_filter": "all", "company": 5},
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertNotIn("company", res.data)
        self.assertIsNone(InvestPayoutScheduleShareLink.objects.get(pk=res.data["id"]).company_id)

    def test_companies_stub_returns_empty_cursor_page(self):
        res = self.client.get("/api/investments/companies/", HTTP_HOST=self.host)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"next": None, "previous": None, "results": []})

    def test_companies_stub_detail_is_not_found(self):
        res = self.client.get("/api/investments/companies/1/", HTTP_HOST=self.host)
        self.assertEqual(res.status_code, 404)

    def test_companies_stub_rejects_writes(self):
        self.assertEqual(
            self.client.post("/api/investments/companies/", {"name": "X"}, format="json", HTTP_HOST=self.host).status_code,
            405,
        )
        for method in (self.client.put, self.client.patch, self.client.delete):
            res = method("/api/investments/companies/1/", {"name": "X"}, format="json", HTTP_HOST=self.host)
            self.assertEqual(res.status_code, 405, method.__name__)

    def test_companies_stub_requires_module_access(self):
        TenantModuleConfig.objects.filter(tenant=self.tenant, module_key="investments").update(is_enabled=False)
        res = self.client.get("/api/investments/companies/", HTTP_HOST=self.host)
        self.assertEqual(res.status_code, 403)


@override_settings(BASE_DOMAIN="example.com", N8N_INTEGRATION_TOKEN="", ALLOWED_HOSTS=["*"])
class InvestmentApprovalFlowTests(APITestCase):
    client_class = OnCommitAPIClient

    def setUp(self):
        self.tenant = Tenant.objects.create(name="InvestFlow", subdomain="investflow", is_active=True)
        self.host = "investflow.example.com"
        self.admin = User.objects.create_user(username="inv_admin", password="x")
        self.approver1 = User.objects.create_user(
            username="inv_appr_1",
            password="x",
            full_name="Первый Согласующий",
            telegram_chat_id=555001,
            telegram_from_id=777001,
        )
        self.approver2 = User.objects.create_user(
            username="inv_appr_2",
            password="x",
            full_name="Второй Подтверждающий",
            telegram_chat_id=555002,
            telegram_from_id=777002,
        )
        self.intruder = User.objects.create_user(
            username="intruder",
            password="x",
            telegram_chat_id=999001,
            telegram_from_id=999002,
        )
        for user in (self.admin, self.approver1, self.approver2, self.intruder):
            TenantMembership.objects.create(tenant=self.tenant, user=user, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.admin, role=TenantUserRole.ROLE_ADMIN)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.approver1, role=TenantUserRole.ROLE_DIRECTOR)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.approver2, role=TenantUserRole.ROLE_DIRECTOR)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.intruder, role=TenantUserRole.ROLE_DIRECTOR)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="investments", is_enabled=True)

        self.tg_chat_666 = TenantTelegramChat.objects.create(tenant=self.tenant, name="Chat 666000", chat_id="666000")

        self.client.force_authenticate(self.admin)
        cfg_payload = {
            "return_type": None,
            "recipient": None,
            "is_enabled": True,
            "steps": [
                {
                    "step": 1,
                    "step_type": InvestmentApprovalConfigStep.STEP_TYPE_SERIAL,
                    "is_enabled": True,
                    "approver_user_ids": [self.approver1.id],
                },
                {
                    "step": 2,
                    "step_type": InvestmentApprovalConfigStep.STEP_TYPE_CONFIRMATION,
                    "is_enabled": True,
                    "telegram_chat_id": self.tg_chat_666.pk,
                    "approver_user_ids": [self.approver2.id],
                },
            ],
        }
        response = self.client.put("/api/investments/approval-config/", cfg_payload, format="json", HTTP_HOST=self.host)
        self.assertEqual(response.status_code, 200)

        # Курсы только из архива (его пополняет backend_cron): кладём курс на даты выплат, чтобы
        # Telegram-сообщение показало блок «Курс CBU». Сеть запросы не трогают — фетч падает.
        for day in (
            date(2026, 4, 15), date(2026, 4, 20), date(2026, 4, 21), date(2026, 4, 29),
            date(2026, 5, 1), date(2026, 6, 1),
        ):
            CbuExchangeRate.objects.create(date=day, usd_uzs_rate=Decimal("10000"))
        cbu_patcher = patch(
            "apps.modules.investments.services.fetch_cbu_usd_uzs_rate",
            side_effect=AssertionError("portal requests must not fetch CBU rates"),
        )
        cbu_patcher.start()
        self.addCleanup(cbu_patcher.stop)

    def test_legacy_public_investments_approval_webhook_is_removed(self):
        """Security: old public URL must 404; callbacks go via messaging-gateway only."""
        res = self.client.post(
            "/api/investments/approvals/webhook/",
            {
                "event": "interaction",
                "payload": "inv_1:a",
                "user_id": "1",
                "recipient_id": "1",
                "platform": "telegram",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(res.status_code, 404)

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.deliver")
    def test_create_return_creates_approvals_and_dispatches_first_step(self, bridge_mock):
        bridge_mock.side_effect = fake_deliver(self.tenant)
        response = self.client.post(
            "/api/investments/returns/",
            {
                "date": "2026-04-29",
                "billing_date": "2026-04-01",
                "sum": "1200.00",
                "currency": "USD",
                "type": "дивиденды",
                "recipient": "инвестор",
                "comment": "Auto approval",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 201)
        created = InvestReturn.objects.get(id=response.data["id"])
        self.assertFalse(created.confirmed)
        self.assertEqual(Decimal(str(response.data["sum_uzs"])), Decimal("12000000.00"))
        self.assertEqual(created.approvals.count(), 2)
        self.assertEqual(bridge_mock.call_count, 1)
        call_kw = bridge_mock.call_args.kwargs
        text = call_kw["text"]
        self.assertIn("📅 Месяц:", text)
        self.assertIn("InvestFlow", text)
        self.assertIn("1 200.00", text)
        self.assertIn("Выплата №", text)
        self.assertIn("🔍 Проверка выплаты", text)
        self.assertIn("Курс CBU", text)
        self.assertIn("Auto approval", text)
        self.assertIn("Ожидается подтверждение от", text)
        self.assertIn("Первый Согласующий", text)
        self.assertTrue(text.strip().startswith("<b>"))
        self.assertEqual(call_kw["buttons"][0][0]["label"], "✅ Проверено")

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.deliver")
    def test_callback_enforces_authorization_and_final_confirmation(self, bridge_mock):
        bridge_mock.side_effect = fake_deliver(self.tenant)
        response = self.client.post(
            "/api/investments/returns/",
            {
                "date": "2026-04-29",
                "billing_date": "2026-04-01",
                "sum": "900.00",
                "currency": "USD",
                "type": "проценты",
                "recipient": "партнер",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 201)
        inv_return = InvestReturn.objects.get(id=response.data["id"])
        first_step = inv_return.approvals.get(step=1)
        second_step = inv_return.approvals.get(step=2)

        bad_res = self.client.post(
            "/api/messaging-gateway/webhook/",
            {
                "event": "interaction",
                "payload": f"inv_{first_step.id}:a",
                "user_id": str(self.intruder.telegram_from_id),
                "recipient_id": str(self.intruder.telegram_chat_id),
                "message_id": first_step.gateway_message_id or 202,
                "platform": "telegram",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(bad_res.status_code, 400)

        with patch("apps.modules.telegram_approvals.services.TelegramDispatcher.edit") as edit_mock:
            edit_mock.return_value = MagicMock()
            ok_first = self.client.post(
                "/api/messaging-gateway/webhook/",
                {
                    "event": "interaction",
                    "payload": f"inv_{first_step.id}:a",
                    "user_id": str(self.approver1.telegram_from_id),
                    "recipient_id": str(self.approver1.telegram_chat_id),
                    "message_id": first_step.gateway_message_id or 202,
                    "platform": "telegram",
                },
                format="json",
                HTTP_HOST=self.host,
            )
        self.assertEqual(ok_first.status_code, 200)
        first_step.refresh_from_db()
        self.assertEqual(first_step.decision, "approved")
        # Deactivation of approved step goes through dispatcher.edit (not send).
        self.assertGreaterEqual(edit_mock.call_count, 1)
        self.assertEqual(edit_mock.call_args.kwargs.get("buttons"), [])

        not_active = self.client.post(
            f"/api/investments/approvals/{first_step.id}/decision/",
            {"decision": "approved"},
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertIn(not_active.status_code, (400, 409))

        second_step.refresh_from_db()
        self.assertEqual(second_step.approver_recipient_id, "666000")
        ok_second = self.client.post(
            "/api/messaging-gateway/webhook/",
            {
                "event": "interaction",
                "payload": f"inv_{second_step.id}:a",
                "user_id": str(self.approver2.telegram_from_id),
                "recipient_id": "666000",
                "message_id": second_step.gateway_message_id or 303,
                "platform": "telegram",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(ok_second.status_code, 200)
        inv_return.refresh_from_db()
        self.assertTrue(inv_return.confirmed)

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.edit")
    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.deliver")
    def test_serial_step_with_several_approvers_sends_card_once_each(self, bridge_mock, edit_mock):
        """Решение одного согласующего на шаге не должно заново слать карточку остальным."""
        cfg_payload = {
            "return_type": None,
            "recipient": None,
            "is_enabled": True,
            "steps": [
                {
                    "step": 1,
                    "step_type": InvestmentApprovalConfigStep.STEP_TYPE_SERIAL,
                    "is_enabled": True,
                    "approver_user_ids": [self.approver1.id, self.approver2.id],
                },
                {
                    "step": 2,
                    "step_type": InvestmentApprovalConfigStep.STEP_TYPE_CONFIRMATION,
                    "is_enabled": True,
                    "telegram_chat_id": self.tg_chat_666.pk,
                    "approver_user_ids": [self.approver2.id],
                },
            ],
        }
        response = self.client.put("/api/investments/approval-config/", cfg_payload, format="json", HTTP_HOST=self.host)
        self.assertEqual(response.status_code, 200)
        bridge_mock.side_effect = fake_deliver(self.tenant)
        edit_mock.return_value = MagicMock()

        response = self.client.post(
            "/api/investments/returns/",
            {
                "date": "2026-04-29",
                "billing_date": "2026-04-01",
                "sum": "700.00",
                "currency": "USD",
                "type": "дивиденды",
                "recipient": "инвестор",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 201)
        inv_return = InvestReturn.objects.get(id=response.data["id"])
        self.assertEqual(bridge_mock.call_count, 2)

        for approver in (self.approver1, self.approver2):
            approval = inv_return.approvals.get(step=1, approver_user=approver)
            res = self.client.post(
                "/api/messaging-gateway/webhook/",
                {
                    "event": "interaction",
                    "payload": f"inv_{approval.id}:a",
                    "user_id": str(approver.telegram_from_id),
                    "recipient_id": str(approver.telegram_chat_id),
                    "message_id": approval.gateway_message_id,
                    "platform": "telegram",
                },
                format="json",
                HTTP_HOST=self.host,
            )
            self.assertEqual(res.status_code, 200)

        # 2 карточки шага 1 + 1 карточка шага 2 в чат; без повторов шага 1.
        self.assertEqual(bridge_mock.call_count, 3)
        sent_approval_ids = [c.kwargs["approval_id"] for c in bridge_mock.call_args_list]
        self.assertEqual(len(sent_approval_ids), len(set(sent_approval_ids)))
        self.assertEqual(bridge_mock.call_args_list[-1].kwargs["recipient_id"], "666000")

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.deliver")
    def test_reject_keeps_return_unconfirmed(self, bridge_mock):
        bridge_mock.side_effect = fake_deliver(self.tenant)
        response = self.client.post(
            "/api/investments/returns/",
            {
                "date": "2026-04-29",
                "billing_date": "2026-04-01",
                "sum": "500.00",
                "currency": "USD",
                "type": "дивиденды",
                "recipient": "инвестор",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 201)
        inv_return = InvestReturn.objects.get(id=response.data["id"])
        first_step = inv_return.approvals.get(step=1)
        reject_res = self.client.post(
            "/api/messaging-gateway/webhook/",
            {
                "event": "interaction",
                "payload": f"inv_{first_step.id}:r",
                "user_id": str(self.approver1.telegram_from_id),
                "recipient_id": str(self.approver1.telegram_chat_id),
                "message_id": first_step.gateway_message_id or 404,
                "platform": "telegram",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(reject_res.status_code, 200)
        inv_return.refresh_from_db()
        self.assertFalse(inv_return.confirmed)
        second_step = inv_return.approvals.get(step=2)
        second_step.refresh_from_db()
        self.assertEqual(second_step.decision, InvestmentReturnApproval.DECISION_REJECTED)
        self.assertEqual(second_step.decision_comment, INVESTMENT_APPROVAL_CASCADE_REJECTION_COMMENT)

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.deliver")
    def test_payment_step_uses_payment_buttons_and_chat_id(self, bridge_mock):
        bridge_mock.side_effect = fake_deliver(self.tenant)
        create_res = self.client.post(
            "/api/investments/returns/",
            {
                "date": "2026-04-29",
                "billing_date": "2026-04-01",
                "sum": "750.00",
                "currency": "USD",
                "type": "дивиденды",
                "recipient": "инвестор",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(create_res.status_code, 201)
        inv_return = InvestReturn.objects.get(id=create_res.data["id"])
        first_step = inv_return.approvals.get(step=1)
        first_ok = self.client.post(
            "/api/messaging-gateway/webhook/",
            {
                "event": "interaction",
                "payload": f"inv_{first_step.id}:a",
                "user_id": str(self.approver1.telegram_from_id),
                "recipient_id": str(self.approver1.telegram_chat_id),
                "message_id": first_step.gateway_message_id or 505,
                "platform": "telegram",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(first_ok.status_code, 200)
        call_kw = bridge_mock.call_args.kwargs
        self.assertEqual(call_kw["recipient_id"], "666000")
        self.assertEqual(call_kw["buttons"][0][0]["label"], "✅ Подтвердить")
        self.assertIn("750.00", call_kw["text"])
        self.assertIn("💰 Подтверждение получения", call_kw["text"])
        self.assertIn("Ожидается подтверждение от", call_kw["text"])
        self.assertIn("Второй Подтверждающий", call_kw["text"])

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.deliver")
    def test_duplicate_webhook_callback_strips_inline_buttons(self, bridge_mock):
        bridge_mock.side_effect = fake_deliver(self.tenant)
        response = self.client.post(
            "/api/investments/returns/",
            {
                "date": "2026-04-29",
                "billing_date": "2026-04-01",
                "sum": "100.00",
                "currency": "USD",
                "type": "дивиденды",
                "recipient": "инвестор",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 201)
        inv_return = InvestReturn.objects.get(id=response.data["id"])
        first_step = inv_return.approvals.get(step=1)
        body = {
            "event": "interaction",
            "payload": f"inv_{first_step.id}:a",
            "user_id": str(self.approver1.telegram_from_id),
            "recipient_id": str(self.approver1.telegram_chat_id),
            "message_id": first_step.gateway_message_id or 909,
            "platform": "telegram",
        }
        self.assertEqual(
            self.client.post("/api/messaging-gateway/webhook/", body, format="json", HTTP_HOST=self.host).status_code,
            200,
        )
        # Duplicate callback → 409; deactivation goes through dispatcher.edit (not send).
        with patch("apps.modules.telegram_approvals.services.TelegramDispatcher.edit") as edit_mock:
            edit_mock.return_value = MagicMock()
            dup = self.client.post("/api/messaging-gateway/webhook/", body, format="json", HTTP_HOST=self.host)
            self.assertEqual(dup.status_code, 409)
            edit_mock.assert_called_once()
            self.assertEqual(edit_mock.call_args.kwargs.get("buttons"), [])

    def test_get_approval_config_rejects_invalid_return_type_query(self):
        res = self.client.get("/api/investments/approval-config/?return_type=invalid_type", HTTP_HOST=self.host)
        self.assertEqual(res.status_code, 400)

    def test_get_approval_config_rejects_invalid_recipient_query(self):
        res = self.client.get("/api/investments/approval-config/?recipient=invalid", HTTP_HOST=self.host)
        self.assertEqual(res.status_code, 400)

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.deliver")
    def test_uses_return_type_specific_config_when_present(self, bridge_mock):
        bridge_mock.side_effect = fake_deliver(self.tenant)
        self.client.put(
            "/api/investments/approval-config/",
            {
                "return_type": None,
                "recipient": None,
                "is_enabled": True,
                "steps": [
                    {
                        "step": 1,
                        "step_type": InvestmentApprovalConfigStep.STEP_TYPE_SERIAL,
                        "is_enabled": True,
                        "approver_user_ids": [self.approver1.id],
                    },
                ],
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.client.put(
            "/api/investments/approval-config/",
            {
                "return_type": "проценты",
                "recipient": None,
                "is_enabled": True,
                "steps": [
                    {
                        "step": 1,
                        "step_type": InvestmentApprovalConfigStep.STEP_TYPE_SERIAL,
                        "is_enabled": True,
                        "approver_user_ids": [self.approver2.id],
                    },
                ],
            },
            format="json",
            HTTP_HOST=self.host,
        )
        div_res = self.client.post(
            "/api/investments/returns/",
            {
                "date": "2026-04-29",
                "billing_date": "2026-04-01",
                "sum": "10.00",
                "currency": "USD",
                "type": "дивиденды",
                "recipient": "инвестор",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(div_res.status_code, 201, div_res.data)
        div_call_kw = bridge_mock.call_args.kwargs
        self.assertEqual(div_call_kw["recipient_id"], str(self.approver1.telegram_chat_id))
        bridge_mock.reset_mock()
        bridge_mock.side_effect = fake_deliver(self.tenant)
        pct_res = self.client.post(
            "/api/investments/returns/",
            {
                "date": "2026-04-29",
                "billing_date": "2026-04-01",
                "sum": "11.00",
                "currency": "USD",
                "type": "проценты",
                "recipient": "партнер",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(pct_res.status_code, 201, pct_res.data)
        pct_call_kw = bridge_mock.call_args.kwargs
        self.assertEqual(pct_call_kw["recipient_id"], str(self.approver2.telegram_chat_id))

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.deliver")
    def test_notification_step_dispatches_without_buttons_and_auto_approves(self, bridge_mock):
        bridge_mock.side_effect = fake_deliver(self.tenant)
        tg_chat_888 = TenantTelegramChat.objects.create(tenant=self.tenant, name="Chat 888001", chat_id="888001")
        put_res = self.client.put(
            "/api/investments/approval-config/",
            {
                "return_type": None,
                "recipient": None,
                "is_enabled": True,
                "steps": [
                    {
                        "step": 1,
                        "step_type": InvestmentApprovalConfigStep.STEP_TYPE_NOTIFICATION,
                        "is_enabled": True,
                        "telegram_chat_id": tg_chat_888.pk,
                        "approver_user_ids": [],
                    },
                    {
                        "step": 2,
                        "step_type": InvestmentApprovalConfigStep.STEP_TYPE_SERIAL,
                        "is_enabled": True,
                        "approver_user_ids": [self.approver1.id],
                    },
                ],
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(put_res.status_code, 200, put_res.data)
        response = self.client.post(
            "/api/investments/returns/",
            {
                "date": "2026-04-29",
                "billing_date": "2026-04-01",
                "sum": "42.00",
                "currency": "USD",
                "type": "дивиденды",
                "recipient": "инвестор",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 201)
        inv_return = InvestReturn.objects.get(id=response.data["id"])
        notif = inv_return.approvals.get(step=1)
        serial = inv_return.approvals.get(step=2)
        self.assertEqual(notif.decision, InvestmentReturnApproval.DECISION_APPROVED)
        self.assertEqual(serial.decision, InvestmentReturnApproval.DECISION_PENDING)
        calls = [c.kwargs for c in bridge_mock.call_args_list]
        notify_sends = [c for c in calls if c.get("recipient_id") == "888001" and c.get("buttons") == []]
        serial_sends = [
            c
            for c in calls
            if c.get("recipient_id") == str(self.approver1.telegram_chat_id) and c.get("buttons")
        ]
        self.assertTrue(notify_sends, "ожидался send в chat notification без кнопок")
        self.assertIn("Уведомление", notify_sends[0]["text"])
        self.assertTrue(serial_sends, "ожидался send serial с кнопками")
        notify_idx = next(i for i, c in enumerate(bridge_mock.call_args_list) if c.kwargs.get("recipient_id") == "888001" and c.kwargs.get("buttons") == [])
        serial_idx = next(i for i, c in enumerate(bridge_mock.call_args_list) if c.kwargs.get("recipient_id") == str(self.approver1.telegram_chat_id) and c.kwargs.get("buttons"))
        self.assertLess(notify_idx, serial_idx)

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.deliver")
    def test_zz_recipient_specific_confirmation_chat_overrides_type_default(self, bridge_mock):
        bridge_mock.side_effect = fake_deliver(self.tenant)

        tg_chat_111 = TenantTelegramChat.objects.create(tenant=self.tenant, name="Chat 111111", chat_id="111111")
        tg_chat_222 = TenantTelegramChat.objects.create(tenant=self.tenant, name="Chat 222222", chat_id="222222")

        def steps_for_confirmation(tg_chat_pk: int):
            return [
                {
                    "step": 1,
                    "step_type": InvestmentApprovalConfigStep.STEP_TYPE_SERIAL,
                    "is_enabled": True,
                    "approver_user_ids": [self.approver1.id],
                },
                {
                    "step": 2,
                    "step_type": InvestmentApprovalConfigStep.STEP_TYPE_CONFIRMATION,
                    "is_enabled": True,
                    "telegram_chat_id": tg_chat_pk,
                    "approver_user_ids": [self.approver2.id],
                },
            ]

        r_default = self.client.put(
            "/api/investments/approval-config/",
            {
                "return_type": "дивиденды",
                "recipient": None,
                "is_enabled": True,
                "steps": steps_for_confirmation(tg_chat_111.pk),
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(r_default.status_code, 200, r_default.data)
        r_partner = self.client.put(
            "/api/investments/approval-config/",
            {
                "return_type": "дивиденды",
                "recipient": "партнер",
                "is_enabled": True,
                "steps": steps_for_confirmation(tg_chat_222.pk),
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(r_partner.status_code, 200, r_partner.data)

        create_p = self.client.post(
            "/api/investments/returns/",
            {
                "date": "2026-04-29",
                "billing_date": "2026-04-01",
                "sum": "50.00",
                "currency": "USD",
                "type": "дивиденды",
                "recipient": "партнер",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(create_p.status_code, 201, create_p.data)
        ir_p = InvestReturn.objects.get(id=create_p.data["id"])
        first_p = ir_p.approvals.get(step=1)
        self.assertEqual(
            self.client.post(
                "/api/messaging-gateway/webhook/",
                {
                    "event": "interaction",
                    "payload": f"inv_{first_p.id}:a",
                    "user_id": str(self.approver1.telegram_from_id),
                    "recipient_id": str(self.approver1.telegram_chat_id),
                    "message_id": first_p.gateway_message_id or 701,
                    "platform": "telegram",
                },
                format="json",
                HTTP_HOST=self.host,
            ).status_code,
            200,
        )
        call_kw_partner = bridge_mock.call_args.kwargs
        self.assertEqual(call_kw_partner["recipient_id"], "222222")

        bridge_mock.reset_mock()
        bridge_mock.side_effect = fake_deliver(self.tenant)
        create_i = self.client.post(
            "/api/investments/returns/",
            {
                "date": "2026-04-29",
                "billing_date": "2026-04-01",
                "sum": "51.00",
                "currency": "USD",
                "type": "дивиденды",
                "recipient": "инвестор",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(create_i.status_code, 201, create_i.data)
        ir_i = InvestReturn.objects.get(id=create_i.data["id"])
        first_i = ir_i.approvals.get(step=1)
        self.assertEqual(
            self.client.post(
                "/api/messaging-gateway/webhook/",
                {
                    "event": "interaction",
                    "payload": f"inv_{first_i.id}:a",
                    "user_id": str(self.approver1.telegram_from_id),
                    "recipient_id": str(self.approver1.telegram_chat_id),
                    "message_id": first_i.gateway_message_id or 702,
                    "platform": "telegram",
                },
                format="json",
                HTTP_HOST=self.host,
            ).status_code,
            200,
        )
        call_kw_investor = bridge_mock.call_args.kwargs
        self.assertEqual(call_kw_investor["recipient_id"], "111111")


@override_settings(BASE_DOMAIN="example.com", N8N_INTEGRATION_TOKEN="", ALLOWED_HOSTS=["*"])
class InvestmentProjectApprovalFlowTests(APITestCase):
    client_class = OnCommitAPIClient

    def setUp(self):
        self.tenant = Tenant.objects.create(name="ProjInvFlow", subdomain="projinvflow", is_active=True)
        self.host = "projinvflow.example.com"
        self.admin = User.objects.create_user(username="pi_admin", password="x")
        self.approver1 = User.objects.create_user(
            username="pi_appr_1",
            password="x",
            telegram_chat_id=155001,
            telegram_from_id=177001,
        )
        self.approver2 = User.objects.create_user(
            username="pi_appr_2",
            password="x",
            telegram_chat_id=155002,
            telegram_from_id=177002,
        )
        for user in (self.admin, self.approver1, self.approver2):
            TenantMembership.objects.create(tenant=self.tenant, user=user, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.admin, role=TenantUserRole.ROLE_ADMIN)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.approver1, role=TenantUserRole.ROLE_DIRECTOR)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.approver2, role=TenantUserRole.ROLE_DIRECTOR)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="investments", is_enabled=True)

        self.tg_chat_166 = TenantTelegramChat.objects.create(tenant=self.tenant, name="Chat 166000", chat_id="166000")

        self.client.force_authenticate(self.admin)
        cfg_payload = {
            "is_enabled": True,
            "steps": [
                {
                    "step": 1,
                    "step_type": InvestmentApprovalConfigStep.STEP_TYPE_SERIAL,
                    "is_enabled": True,
                    "approver_user_ids": [self.approver1.id],
                },
                {
                    "step": 2,
                    "step_type": InvestmentApprovalConfigStep.STEP_TYPE_CONFIRMATION,
                    "is_enabled": True,
                    "telegram_chat_id": self.tg_chat_166.pk,
                    "approver_user_ids": [self.approver2.id],
                },
            ],
        }
        response = self.client.put(
            "/api/investments/project-approval-config/", cfg_payload, format="json", HTTP_HOST=self.host
        )
        self.assertEqual(response.status_code, 200)

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.deliver")
    def test_create_placement_creates_approvals_and_telegram_card(self, bridge_mock):
        bridge_mock.side_effect = fake_deliver(self.tenant)
        response = self.client.post(
            "/api/investments/project-investments/",
            {
                "date": "2026-04-15",
                "amount": "250000.00",
                "currency": "USD",
                "funding_method": "cash",
                "comment": "Seed round",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 201)
        created = ProjectInvestment.objects.get(id=response.data["id"])
        self.assertFalse(created.confirmed)
        self.assertEqual(created.approvals.count(), 2)
        self.assertEqual(bridge_mock.call_count, 1)
        call_kw = bridge_mock.call_args.kwargs
        self.assertIn("Заявка на вложение №", call_kw["text"])
        self.assertIn("ProjInvFlow", call_kw["text"])
        self.assertIn("250 000.00", call_kw["text"])
        self.assertIn("Проверка заявки на вложение", call_kw["text"])
        self.assertIn("Seed round", call_kw["text"])
        self.assertTrue(call_kw["text"].strip().startswith("<b>"))
        self.assertEqual(call_kw["buttons"][0][0]["label"], "✅ Проверено")

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.deliver")
    def test_project_investment_approvals_list_filtered_by_record(self, bridge_mock):
        bridge_mock.side_effect = fake_deliver(self.tenant)
        create_response = self.client.post(
            "/api/investments/project-investments/",
            {
                "date": "2026-04-20",
                "amount": "1000.00",
                "currency": "USD",
                "funding_method": "cash",
                "comment": "Filter test",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(create_response.status_code, 201)
        project_investment_id = create_response.data["id"]

        other_response = self.client.post(
            "/api/investments/project-investments/",
            {
                "date": "2026-04-21",
                "amount": "2000.00",
                "currency": "USD",
                "funding_method": "cash",
                "comment": "Other",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(other_response.status_code, 201)

        list_response = self.client.get(
            f"/api/investments/project-investment-approvals/?project_investment={project_investment_id}",
            HTTP_HOST=self.host,
        )
        self.assertEqual(list_response.status_code, 200)
        rows = list_response.data
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["project_investment"] == project_investment_id for row in rows))
        self.assertEqual(rows[0]["approver_username"], self.approver1.username)

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.deliver")
    def test_project_investment_confirmation_step_uses_investment_wording(self, bridge_mock):
        """Текст шага confirmation — про вложение; кнопка подтверждения остаётся «Выплачено»."""
        bridge_mock.side_effect = fake_deliver(self.tenant)
        response = self.client.post(
            "/api/investments/project-investments/",
            {
                "date": "2026-06-01",
                "amount": "5000.00",
                "currency": "USD",
                "funding_method": "cash",
                "comment": "",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 201)
        pi = ProjectInvestment.objects.get(id=response.data["id"])
        first_step = pi.approvals.get(step=1)
        bridge_mock.side_effect = fake_deliver(self.tenant)
        self.assertEqual(
            self.client.post(
                "/api/messaging-gateway/webhook/",
                {
                    "event": "interaction",
                    "payload": f"invp_{first_step.id}:a",
                    "user_id": str(self.approver1.telegram_from_id),
                    "recipient_id": str(self.approver1.telegram_chat_id),
                    "message_id": first_step.gateway_message_id or 600,
                    "platform": "telegram",
                },
                format="json",
                HTTP_HOST=self.host,
            ).status_code,
            200,
        )
        texts = [c.kwargs["text"] for c in bridge_mock.call_args_list if "text" in c.kwargs]
        self.assertTrue(any("Подтверждение вложения" in t for t in texts))
        self.assertTrue(any("Подтвердите вложение средств по заявке" in t for t in texts))
        labels: list[str] = []
        for c in bridge_mock.call_args_list:
            for row in c.kwargs.get("buttons") or []:
                for b in row:
                    labels.append(b.get("label", ""))
        self.assertIn("✅ Выплачено", labels)
        self.assertNotIn("✅ Вложено", labels)

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.edit")
    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.deliver")
    def test_webhook_invp_prefix_sets_confirmed(self, bridge_mock, edit_mock):
        bridge_mock.side_effect = fake_deliver(self.tenant)
        edit_mock.return_value = MagicMock()
        response = self.client.post(
            "/api/investments/project-investments/",
            {
                "date": "2026-05-01",
                "amount": "10000.00",
                "currency": "USD",
                "funding_method": "cash",
                "comment": "",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 201)
        pi = ProjectInvestment.objects.get(id=response.data["id"])
        first_step = pi.approvals.get(step=1)
        second_step = pi.approvals.get(step=2)
        ok_first = self.client.post(
            "/api/messaging-gateway/webhook/",
            {
                "event": "interaction",
                "payload": f"invp_{first_step.id}:a",
                "user_id": str(self.approver1.telegram_from_id),
                "recipient_id": str(self.approver1.telegram_chat_id),
                "message_id": first_step.gateway_message_id or 502,
                "platform": "telegram",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(ok_first.status_code, 200)
        second_step.refresh_from_db()
        ok_second = self.client.post(
            "/api/messaging-gateway/webhook/",
            {
                "event": "interaction",
                "payload": f"invp_{second_step.id}:a",
                "user_id": str(self.approver2.telegram_from_id),
                "recipient_id": "166000",
                "message_id": second_step.gateway_message_id or 601,
                "platform": "telegram",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(ok_second.status_code, 200)
        pi.refresh_from_db()
        self.assertTrue(pi.confirmed)
        self.assertEqual(
            ProjectInvestmentApproval.objects.filter(project_investment=pi, decision="approved").count(), 2
        )
        texts = [
            c.kwargs["text"]
            for mock in (bridge_mock, edit_mock)
            for c in mock.call_args_list
            if "text" in c.kwargs
        ]
        self.assertTrue(any("Заявка на вложение подтверждена" in t for t in texts))

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.deliver")
    def test_reject_on_first_step_cascades_all_pending(self, bridge_mock):
        bridge_mock.side_effect = fake_deliver(self.tenant)
        response = self.client.post(
            "/api/investments/project-investments/",
            {
                "date": "2026-05-01",
                "amount": "10000.00",
                "currency": "USD",
                "funding_method": "cash",
                "comment": "",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 201)
        pi = ProjectInvestment.objects.get(id=response.data["id"])
        first_step = pi.approvals.get(step=1)
        second_step = pi.approvals.get(step=2)
        self.assertEqual(second_step.decision, ProjectInvestmentApproval.DECISION_PENDING)
        reject = self.client.post(
            "/api/messaging-gateway/webhook/",
            {
                "event": "interaction",
                "payload": f"invp_{first_step.id}:r",
                "user_id": str(self.approver1.telegram_from_id),
                "recipient_id": str(self.approver1.telegram_chat_id),
                "message_id": first_step.gateway_message_id or 503,
                "platform": "telegram",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(reject.status_code, 200)
        second_step.refresh_from_db()
        self.assertEqual(second_step.decision, ProjectInvestmentApproval.DECISION_REJECTED)
        self.assertEqual(second_step.decision_comment, INVESTMENT_APPROVAL_CASCADE_REJECTION_COMMENT)
        pi.refresh_from_db()
        self.assertFalse(pi.confirmed)
        self.assertFalse(
            ProjectInvestmentApproval.objects.filter(
                project_investment=pi, decision=ProjectInvestmentApproval.DECISION_PENDING
            ).exists()
        )

    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.edit")
    @patch("apps.modules.telegram_approvals.services.TelegramDispatcher.deliver")
    def test_serial_step_with_several_approvers_sends_card_once_each(self, bridge_mock, edit_mock):
        """Решение одного согласующего на шаге не должно заново слать карточку остальным."""
        approver3 = User.objects.create_user(
            username="pi_appr_3",
            password="x",
            telegram_chat_id=155003,
            telegram_from_id=177003,
        )
        TenantMembership.objects.create(tenant=self.tenant, user=approver3, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=approver3, role=TenantUserRole.ROLE_DIRECTOR)
        serial_approvers = (self.approver1, self.approver2, approver3)
        cfg_payload = {
            "is_enabled": True,
            "steps": [
                {
                    "step": 1,
                    "step_type": InvestmentApprovalConfigStep.STEP_TYPE_SERIAL,
                    "is_enabled": True,
                    "approver_user_ids": [u.id for u in serial_approvers],
                },
                {
                    "step": 2,
                    "step_type": InvestmentApprovalConfigStep.STEP_TYPE_CONFIRMATION,
                    "is_enabled": True,
                    "telegram_chat_id": self.tg_chat_166.pk,
                    "approver_user_ids": [self.approver2.id],
                },
            ],
        }
        response = self.client.put(
            "/api/investments/project-approval-config/", cfg_payload, format="json", HTTP_HOST=self.host
        )
        self.assertEqual(response.status_code, 200)
        bridge_mock.side_effect = fake_deliver(self.tenant)
        edit_mock.return_value = MagicMock()

        response = self.client.post(
            "/api/investments/project-investments/",
            {
                "date": "2026-05-01",
                "amount": "10000.00",
                "currency": "USD",
                "funding_method": "cash",
                "comment": "",
            },
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 201)
        pi = ProjectInvestment.objects.get(id=response.data["id"])
        self.assertEqual(bridge_mock.call_count, 3)

        for approver in serial_approvers:
            approval = pi.approvals.get(step=1, approver_user=approver)
            res = self.client.post(
                "/api/messaging-gateway/webhook/",
                {
                    "event": "interaction",
                    "payload": f"invp_{approval.id}:a",
                    "user_id": str(approver.telegram_from_id),
                    "recipient_id": str(approver.telegram_chat_id),
                    "message_id": approval.gateway_message_id,
                    "platform": "telegram",
                },
                format="json",
                HTTP_HOST=self.host,
            )
            self.assertEqual(res.status_code, 200)

        # 3 карточки шага 1 + 1 карточка шага 2 в чат; без повторов шага 1.
        self.assertEqual(bridge_mock.call_count, 4)
        sent_approval_ids = [c.kwargs["approval_id"] for c in bridge_mock.call_args_list]
        self.assertEqual(len(sent_approval_ids), len(set(sent_approval_ids)))
        self.assertEqual(bridge_mock.call_args_list[-1].kwargs["recipient_id"], "166000")


class BillingMonthRulesTests(SimpleTestCase):
    @patch("apps.modules.investments.billing_month_rules.tashkent_today", return_value=date(2026, 5, 10))
    def test_three_calendar_months_allowed_before_day_21(self, _mock):
        from apps.modules.investments.billing_month_rules import allowed_accrual_month_starts

        self.assertEqual(len(allowed_accrual_month_starts()), 3)

    @patch("apps.modules.investments.billing_month_rules.tashkent_today", return_value=date(2026, 5, 21))
    def test_two_calendar_months_allowed_from_day_21(self, _mock):
        from apps.modules.investments.billing_month_rules import allowed_accrual_month_starts

        self.assertEqual(len(allowed_accrual_month_starts()), 2)


class InvestReturnPnLBillingMonthTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="PnLBilling", subdomain="pnlbilling", is_active=True)
        TenantReportSettings.objects.create(
            tenant=self.tenant,
            pnl_source=TenantReportSettings.PNL_SOURCE_BACKEND,
            pnl_config=full_backend_pnl_config(start_month="2026-02"),
        )
        self.user = User.objects.create_user(username="pnl_ir_u", password="x")
        # P&L берёт курс только из архива (на дату выплаты или ближайший предыдущий).
        CbuExchangeRate.objects.create(date=date(2026, 5, 10), usd_uzs_rate=Decimal("10000"))

    def test_operational_line_uses_billing_month_as_report_date(self):
        ir = InvestReturn.objects.create(
            tenant=self.tenant,
            created_by=self.user,
            date=date(2026, 5, 10),
            billing_date=date(2026, 3, 1),
            sum=Decimal("100"),
            currency="USD",
            type="дивиденды",
            recipient="инвестор",
            confirmed=True,
            comment="",
        )
        payload = build_pnl_payload_from_db(tenant=self.tenant, query_params={})
        rows = payload["operational_expenses"]
        match = next((r for r in rows if r["id"] == str(ir.id)), None)
        self.assertIsNotNone(match)
        self.assertEqual(match["date"], "2026-03-01")

    def test_excluded_when_billing_month_before_config_start(self):
        ir = InvestReturn.objects.create(
            tenant=self.tenant,
            created_by=self.user,
            date=date(2026, 6, 1),
            billing_date=date(2026, 1, 1),
            sum=Decimal("50"),
            currency="USD",
            type="дивиденды",
            recipient="инвестор",
            confirmed=True,
            comment="",
        )
        payload = build_pnl_payload_from_db(tenant=self.tenant, query_params={})
        ids = {r["id"] for r in payload["operational_expenses"]}
        self.assertNotIn(str(ir.id), ids)


# ---------------------------------------------------------------------------
# Payout notifications: dupe guard, overdue modulo, signal, payload contract
# ---------------------------------------------------------------------------


class InvestNotificationDupeGuardTests(TestCase):
    """The outstanding-remainder + select_for_update gate must not over-create: once linked
    payouts cover the full amount, a repeat call creates nothing."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="DupeCo", subdomain="dupeco", is_active=True)
        self.user = User.objects.create_user(username="dupe-user", password="x")
        self.schedule = InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=date(2026, 6, 1),
            amount=Decimal("100.00"),
            currency="USD",
            is_paid=False,
            return_type=InvestReturn.ReturnType.DIVIDEND,
            recipient=InvestReturn.Recipient.INVESTOR,
            created_by=self.user,
        )

    def test_second_call_after_full_amount_creates_nothing(self):
        from django.db import transaction
        from apps.modules.investments.notification_services import create_return_for_schedule
        from apps.modules.investments.models import InvestReturn

        with transaction.atomic():
            ret1, was_created1, note1 = create_return_for_schedule(
                schedule=self.schedule, created_by=self.user,
            )
        self.assertTrue(was_created1)
        self.assertIsNotNone(ret1)
        self.assertIn("создана", note1)
        # Defaults to the full outstanding remainder and links to the schedule.
        self.assertEqual(ret1.sum, Decimal("100.00"))
        self.assertEqual(ret1.payout_schedule_id, self.schedule.pk)

        # Back-compat FK is set on the schedule.
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.created_return_id, ret1.pk)

        # Second call: outstanding is now zero, nothing more is created.
        with transaction.atomic():
            ret2, was_created2, note2 = create_return_for_schedule(
                schedule=self.schedule, created_by=self.user,
            )
        self.assertFalse(was_created2)
        self.assertIsNone(ret2)
        self.assertIn("покрыт", note2)

        # Exactly one InvestReturn linked to this schedule.
        self.assertEqual(
            InvestReturn.objects.filter(payout_schedule__pk=self.schedule.pk).count(), 1,
        )

    def test_already_paid_skipped(self):
        from django.db import transaction
        from apps.modules.investments.notification_services import create_return_for_schedule
        from apps.modules.investments.models import InvestReturn

        self.schedule.is_paid = True
        self.schedule.save(update_fields=["is_paid"])

        with transaction.atomic():
            ret, was_created, note = create_return_for_schedule(
                schedule=self.schedule, created_by=self.user,
            )
        self.assertFalse(was_created)
        self.assertIsNone(ret)
        self.assertIn("Уже оплачено", note)
        self.assertEqual(InvestReturn.objects.count(), 0)


class InvestNotificationOverdueModuloTests(TestCase):
    """Overdue pass must send only on days where days_overdue % overdue_notify_every_days == 0
    and respect the disable-when-zero setting."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="OverCo", subdomain="overco", is_active=True)
        self.user = User.objects.create_user(
            username="over-user", password="x", telegram_chat_id=12345,
        )
        self.cfg = InvestNotificationConfig.objects.create(
            tenant=self.tenant,
            responsible_user=self.user,
            days_before=3,
            overdue_notify_every_days=3,
            is_active=True,
        )

    def _make_schedule(self, payout_date):
        return InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=payout_date,
            amount=Decimal("100"),
            currency="USD",
            created_by=self.user,
        )

    def _now(self, today):
        import datetime as dt
        return timezone.make_aware(dt.datetime.combine(today, dt.time(9, 0)))

    def test_sends_only_on_modulo_matching_days(self):
        from datetime import timedelta
        from apps.modules.investments.notification_services import (
            process_due_invest_payout_notifications,
        )

        today = date(2026, 5, 22)
        s1 = self._make_schedule(today - timedelta(days=1))  # 1 % 3 = 1 → skip
        s2 = self._make_schedule(today - timedelta(days=2))  # 2 % 3 = 2 → skip
        s3 = self._make_schedule(today - timedelta(days=3))  # 3 % 3 = 0 → send
        s6 = self._make_schedule(today - timedelta(days=6))  # 6 % 3 = 0 → send

        with patch(
            "apps.modules.investments.notification_services._dispatch_payout_notification",
            return_value=True,
        ) as mock_send:
            sent = process_due_invest_payout_notifications(now_dt=self._now(today))

        self.assertEqual(sent, 2)
        self.assertEqual(mock_send.call_count, 2)
        sent_schedule_ids = {call.kwargs["schedule"].pk for call in mock_send.call_args_list}
        self.assertEqual(sent_schedule_ids, {s3.pk, s6.pk})
        # Logs created for the two sent schedules.
        self.assertEqual(
            InvestPayoutNotificationLog.objects.filter(sent_date=today).count(), 2,
        )

    def test_overdue_zero_disables_overdue_pass(self):
        from datetime import timedelta
        from apps.modules.investments.notification_services import (
            process_due_invest_payout_notifications,
        )

        self.cfg.overdue_notify_every_days = 0
        self.cfg.save(update_fields=["overdue_notify_every_days"])

        today = date(2026, 5, 22)
        self._make_schedule(today - timedelta(days=3))

        with patch(
            "apps.modules.investments.notification_services._dispatch_payout_notification",
            return_value=True,
        ) as mock_send:
            sent = process_due_invest_payout_notifications(now_dt=self._now(today))

        self.assertEqual(sent, 0)
        self.assertEqual(mock_send.call_count, 0)

    def _link_return(self, schedule, *, sum_amount):
        from apps.modules.investments.models import InvestReturn

        return InvestReturn.objects.create(
            tenant=self.tenant,
            payout_schedule=schedule,
            date=schedule.payout_date,
            billing_date=schedule.payout_date.replace(day=1),
            sum=sum_amount,
            currency="USD",
            type=InvestReturn.ReturnType.DIVIDEND,
            recipient=InvestReturn.Recipient.INVESTOR,
            created_by=self.user,
        )

    def test_fully_committed_schedule_excluded_from_both_passes(self):
        from datetime import timedelta
        from apps.modules.investments.notification_services import (
            process_due_invest_payout_notifications,
        )

        today = date(2026, 5, 22)
        sched_upcoming = self._make_schedule(today + timedelta(days=1))
        sched_overdue = self._make_schedule(today - timedelta(days=3))

        # Linked payouts covering the full amount → both passes skip them.
        self._link_return(sched_upcoming, sum_amount=Decimal("100"))
        self._link_return(sched_overdue, sum_amount=Decimal("100"))

        with patch(
            "apps.modules.investments.notification_services._dispatch_payout_notification",
            return_value=True,
        ) as mock_send:
            sent = process_due_invest_payout_notifications(now_dt=self._now(today))

        self.assertEqual(sent, 0)
        self.assertEqual(mock_send.call_count, 0)

    def test_partially_committed_schedule_still_notified(self):
        from datetime import timedelta
        from apps.modules.investments.notification_services import (
            process_due_invest_payout_notifications,
        )

        today = date(2026, 5, 22)
        sched = self._make_schedule(today - timedelta(days=3))
        # Only half committed → outstanding remains, so the reminder still fires.
        self._link_return(sched, sum_amount=Decimal("40"))

        with patch(
            "apps.modules.investments.notification_services._dispatch_payout_notification",
            return_value=True,
        ) as mock_send:
            sent = process_due_invest_payout_notifications(now_dt=self._now(today))

        self.assertEqual(sent, 1)
        self.assertEqual(mock_send.call_count, 1)


class InvestNotificationPayloadContractTests(TestCase):
    """Verify the payload sent to the messaging gateway matches the contract the gateway
    expects (action, recipient_id as string, bot_token, button {label, value} shape)."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="PaylCo", subdomain="paylco", is_active=True)
        self.user = User.objects.create_user(
            username="payl-user", password="x", telegram_chat_id=987654,
        )
        self.cfg = InvestNotificationConfig.objects.create(
            tenant=self.tenant,
            responsible_user=self.user,
            days_before=3,
            overdue_notify_every_days=3,
            is_active=True,
        )
        self.schedule = InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=date(2026, 6, 1),
            amount=Decimal("100"),
            currency="USD",
            created_by=self.user,
        )

    def test_dispatch_payload_matches_gateway_contract(self):
        from apps.modules.investments.notification_services import _dispatch_payout_notification

        captured: dict = {}

        def fake_post(*, tenant, payload):
            captured.update(payload)
            return {"message_id": 999}

        with patch(
            "apps.modules.telegram_approvals.services.get_tenant_bot_token", return_value="BOT_TOKEN_X",
        ), patch_gateway(side_effect=fake_post):
            ok = _dispatch_payout_notification(
                schedule=self.schedule, config=self.cfg, text="<b>hello</b>", log=SimpleNamespace(pk=1),
            )

        self.assertTrue(ok)
        self.assertEqual(captured["action"], "send_interactive")
        self.assertEqual(captured["recipient_id"], "987654")  # string, not int
        self.assertEqual(captured["bot_token"], "BOT_TOKEN_X")
        self.assertEqual(captured["tenant_id"], str(self.tenant.pk))
        self.assertEqual(captured["text"], "<b>hello</b>")
        buttons = captured["buttons"]
        # First row is always the create-request callback button.
        btn = buttons[0][0]
        self.assertEqual(btn["label"], "💳 Создать заявку")
        self.assertEqual(btn["value"], f"invest_pay:{self.schedule.pk}")

    def test_skips_when_responsible_has_no_telegram_chat_id(self):
        from apps.modules.investments.notification_services import _dispatch_payout_notification

        self.user.telegram_chat_id = None
        self.user.save(update_fields=["telegram_chat_id"])
        self.cfg.refresh_from_db()

        with patch_gateway() as mock_post:
            ok = _dispatch_payout_notification(
                schedule=self.schedule, config=self.cfg, text="x", log=SimpleNamespace(pk=1),
            )

        self.assertFalse(ok)
        mock_post.assert_not_called()


class InvestNotificationRejectionTests(TestCase):
    """When an InvestReturn linked to a schedule is rejected, route_invest_return_approvals
    must clear the created_return FK and unlink the payout from the schedule so its
    outstanding remainder reopens and the next poller pass resumes notifications."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="RejCo", subdomain="rejco", is_active=True)
        self.user = User.objects.create_user(username="rej-user", password="x")
        self.schedule = InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=date(2026, 6, 1),
            amount=Decimal("100"),
            currency="USD",
            return_type=InvestReturn.ReturnType.DIVIDEND,
            recipient=InvestReturn.Recipient.INVESTOR,
            created_by=self.user,
        )
        self.invest_return = InvestReturn.objects.create(
            tenant=self.tenant,
            payout_schedule=self.schedule,
            date=date(2026, 6, 1),
            billing_date=date(2026, 6, 1),
            sum=Decimal("100"),
            currency="USD",
            type=InvestReturn.ReturnType.DIVIDEND,
            recipient=InvestReturn.Recipient.INVESTOR,
            confirmed=False,
            created_by=self.user,
        )
        self.schedule.created_return = self.invest_return
        self.schedule.save(update_fields=["created_return"])

    def test_rejection_clears_fk_and_unlinks_payout(self):
        from apps.modules.investments.models import InvestmentReturnApproval
        from apps.modules.investments.approval_services import route_invest_return_approvals

        InvestmentReturnApproval.objects.create(
            tenant=self.tenant,
            invest_return=self.invest_return,
            step=1,
            approver_user=self.user,
            decision=InvestmentReturnApproval.DECISION_REJECTED,
        )
        route_invest_return_approvals(invest_return=self.invest_return)
        self.schedule.refresh_from_db()
        self.invest_return.refresh_from_db()
        self.assertIsNone(self.schedule.created_return_id)
        self.assertIsNone(self.invest_return.payout_schedule_id)
        self.assertFalse(self.schedule.is_paid)

    def test_pending_keeps_fk(self):
        from apps.modules.investments.models import InvestmentReturnApproval
        from apps.modules.investments.approval_services import route_invest_return_approvals

        InvestmentReturnApproval.objects.create(
            tenant=self.tenant,
            invest_return=self.invest_return,
            step=1,
            approver_user=self.user,
            decision=InvestmentReturnApproval.DECISION_PENDING,
        )
        route_invest_return_approvals(invest_return=self.invest_return)
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.created_return_id, self.invest_return.pk)


class InvestPayoutPartialPaymentTests(TestCase):
    """Confirmed payouts accumulate into payment_amount; is_paid flips only when the
    cumulative confirmed total reaches the scheduled amount (partial payments supported)."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="PartCo", subdomain="partco", is_active=True)
        self.user = User.objects.create_user(username="part-user", password="x")
        self.schedule = InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=date(2026, 6, 1),
            amount=Decimal("100.00"),
            currency="USD",
            is_paid=False,
            return_type=InvestReturn.ReturnType.DIVIDEND,
            recipient=InvestReturn.Recipient.INVESTOR,
            created_by=self.user,
        )

    def _make_return(self, *, sum_amount, confirmed):
        return InvestReturn.objects.create(
            tenant=self.tenant,
            payout_schedule=self.schedule,
            date=date(2026, 6, 1),
            billing_date=date(2026, 6, 1),
            sum=sum_amount,
            currency="USD",
            type=InvestReturn.ReturnType.DIVIDEND,
            recipient=InvestReturn.Recipient.INVESTOR,
            confirmed=confirmed,
            created_by=self.user,
        )

    def test_unconfirmed_payout_does_not_mark_paid(self):
        self._make_return(sum_amount=Decimal("100.00"), confirmed=False)
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.payment_amount, Decimal("0.00"))
        self.assertFalse(self.schedule.is_paid)

    def test_partial_confirmed_payments_accumulate_then_close(self):
        # First half confirmed → tracked but not yet paid.
        r1 = self._make_return(sum_amount=Decimal("50.00"), confirmed=True)
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.payment_amount, Decimal("50.00"))
        self.assertFalse(self.schedule.is_paid)

        # Second half confirmed → cumulative matches the amount → closed as paid.
        self._make_return(sum_amount=Decimal("50.00"), confirmed=True)
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.payment_amount, Decimal("100.00"))
        self.assertTrue(self.schedule.is_paid)

        # Reverting a confirmation reopens the schedule (signal-driven recompute).
        r1.confirmed = False
        r1.save(update_fields=["confirmed"])
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.payment_amount, Decimal("50.00"))
        self.assertFalse(self.schedule.is_paid)

    def test_create_return_allows_partial_and_overpayment(self):
        from django.db import transaction
        from apps.modules.investments.notification_services import create_return_for_schedule

        with transaction.atomic():
            ret, was_created, note = create_return_for_schedule(
                schedule=self.schedule, created_by=self.user, amount=Decimal("30.00"),
            )
        self.assertTrue(was_created)
        self.assertEqual(ret.sum, Decimal("30.00"))
        self.assertEqual(ret.payout_schedule_id, self.schedule.pk)

        # Over-payment is allowed: an amount exceeding the remainder is NOT rejected.
        with transaction.atomic():
            ret2, was_created2, _ = create_return_for_schedule(
                schedule=self.schedule, created_by=self.user, amount=Decimal("80.00"),
            )
        self.assertTrue(was_created2)
        self.assertEqual(ret2.sum, Decimal("80.00"))

        # Committed (30 + 80 = 110) now exceeds the plan; the one-tap default has nothing to bill.
        with transaction.atomic():
            ret3, was_created3, note3 = create_return_for_schedule(
                schedule=self.schedule, created_by=self.user,
            )
        self.assertFalse(was_created3)
        self.assertIsNone(ret3)
        self.assertIn("покрыт", note3)

        # A non-positive explicit amount is still rejected (the only guard left).
        from rest_framework.exceptions import ValidationError as DRFValidationError

        with self.assertRaises(DRFValidationError):
            with transaction.atomic():
                create_return_for_schedule(
                    schedule=self.schedule, created_by=self.user, amount=Decimal("0"),
                )

    def test_deleting_confirmed_payout_recomputes(self):
        r1 = self._make_return(sum_amount=Decimal("100.00"), confirmed=True)
        self.schedule.refresh_from_db()
        self.assertTrue(self.schedule.is_paid)

        r1.delete()
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.payment_amount, Decimal("0.00"))
        self.assertFalse(self.schedule.is_paid)

    def test_manual_close_underpaid_sticks_through_recompute(self):
        # Under-paid: 40 confirmed out of a planned 100 → auto status stays unpaid.
        self._make_return(sum_amount=Decimal("40.00"), confirmed=True)
        self.schedule.refresh_from_db()
        self.assertFalse(self.schedule.is_paid)

        # Manager closes it manually despite the shortfall.
        self.schedule.is_paid = True
        self.schedule.closed_manually = True
        self.schedule.save(update_fields=["is_paid", "closed_manually", "last_edit_at"])

        # A later confirmed payout must NOT reopen it, and payment_amount tracks the real total.
        self._make_return(sum_amount=Decimal("10.00"), confirmed=True)
        self.schedule.refresh_from_db()
        self.assertTrue(self.schedule.is_paid)
        self.assertTrue(self.schedule.closed_manually)
        self.assertEqual(self.schedule.payment_amount, Decimal("50.00"))


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class InvestReturnCreateAPITest(APITestCase):
    """Smoke-test: POST /api/investments/returns/ creates an InvestReturn."""

    def setUp(self):
        self.user = User.objects.create_user(username="ret_creator", password="x")
        self.tenant = Tenant.objects.create(name="RetTenant", subdomain="rettenant", is_active=True)
        self.host = "rettenant.example.com"
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.user, role=TenantUserRole.ROLE_ADMIN)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="investments", is_enabled=True)
        self.client.force_authenticate(self.user)

    @patch("apps.modules.investments.services.fetch_cbu_usd_uzs_rate")
    def test_creates_invest_return(self, mock_fetch):
        from datetime import date
        today = date.today()
        CbuExchangeRate.objects.create(date=date(2026, 1, 1), usd_uzs_rate=Decimal("10000"))
        payload = {
            "date": today.strftime("%Y-%m-%d"),
            "billing_date": today.replace(day=1).strftime("%Y-%m-%d"),
            "sum": "1000.00",
            "currency": "USD",
            "type": "дивиденды",
            "recipient": "инвестор",
            "comment": "",
        }
        response = self.client.post(
            "/api/investments/returns/", data=payload, format="json", HTTP_HOST=self.host
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["type"], "дивиденды")
        self.assertEqual(response.data["recipient"], "инвестор")
        self.assertFalse(response.data["confirmed"])
        self.assertIsNotNone(response.data["rate_date"])
        mock_fetch.assert_not_called()


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class InvestPayoutScheduleSoftCloseAPITest(APITestCase):
    """Manual close works even when under-paid and sticks; over-payment is accepted."""

    def setUp(self):
        self.user = User.objects.create_user(username="soft_user", password="x")
        self.tenant = Tenant.objects.create(name="SoftTenant", subdomain="softtenant", is_active=True)
        self.host = "softtenant.example.com"
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.user, role=TenantUserRole.ROLE_ADMIN)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="investments", is_enabled=True)
        self.client.force_authenticate(self.user)
        self.schedule = InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=date(2026, 6, 1),
            amount=Decimal("100.00"),
            currency="USD",
            return_type=InvestReturn.ReturnType.DIVIDEND,
            recipient=InvestReturn.Recipient.INVESTOR,
            created_by=self.user,
        )

    def test_mark_paid_closes_underpaid_schedule_and_sticks(self):
        response = self.client.post(
            f"/api/investments/payout-schedule/{self.schedule.pk}/mark-paid/",
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.schedule.refresh_from_db()
        self.assertTrue(self.schedule.is_paid)
        self.assertTrue(self.schedule.closed_manually)

        # A confirmed payout for less than the plan must not reopen the manual close.
        InvestReturn.objects.create(
            tenant=self.tenant,
            payout_schedule=self.schedule,
            date=date(2026, 6, 1),
            billing_date=date(2026, 6, 1),
            sum=Decimal("40.00"),
            currency="USD",
            type=InvestReturn.ReturnType.DIVIDEND,
            recipient=InvestReturn.Recipient.INVESTOR,
            confirmed=True,
            created_by=self.user,
        )
        self.schedule.refresh_from_db()
        self.assertTrue(self.schedule.is_paid)
        self.assertEqual(self.schedule.payment_amount, Decimal("40.00"))

    def test_create_return_endpoint_allows_overpayment(self):
        CbuExchangeRate.objects.create(date=date(2026, 6, 1), usd_uzs_rate=Decimal("10000"))
        response = self.client.post(
            f"/api/investments/payout-schedule/{self.schedule.pk}/create-return/",
            data={"amount": "150.00"},
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 201, response.data)
        ret = InvestReturn.objects.get(pk=response.data["return_id"])
        self.assertEqual(ret.sum, Decimal("150.00"))
        self.assertEqual(ret.payout_schedule_id, self.schedule.pk)


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class InvestPayoutScheduleLinkReturnsAPITest(APITestCase):
    """POST .../link-returns/ links existing unlinked InvestReturn rows to a schedule."""

    def setUp(self):
        self.user = User.objects.create_user(username="link_user", password="x")
        self.tenant = Tenant.objects.create(name="LinkTenant", subdomain="linktenant", is_active=True)
        self.host = "linktenant.example.com"
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.user, role=TenantUserRole.ROLE_ADMIN)
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="investments", is_enabled=True)
        self.client.force_authenticate(self.user)
        self.schedule = InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=date(2026, 6, 1),
            amount=Decimal("100.00"),
            currency="USD",
            return_type=InvestReturn.ReturnType.DIVIDEND,
            recipient=InvestReturn.Recipient.INVESTOR,
            created_by=self.user,
        )

    def _make_return(self, *, sum_=Decimal("40.00"), confirmed=True, payout_schedule=None):
        return InvestReturn.objects.create(
            tenant=self.tenant,
            payout_schedule=payout_schedule,
            date=date(2026, 6, 1),
            billing_date=date(2026, 6, 1),
            sum=sum_,
            currency="USD",
            type=InvestReturn.ReturnType.DIVIDEND,
            recipient=InvestReturn.Recipient.INVESTOR,
            confirmed=confirmed,
            created_by=self.user,
        )

    def test_links_returns_and_recomputes_payment_amount(self):
        r1 = self._make_return(sum_=Decimal("40.00"))
        r2 = self._make_return(sum_=Decimal("60.00"))
        response = self.client.post(
            f"/api/investments/payout-schedule/{self.schedule.pk}/link-returns/",
            data={"return_ids": [r1.pk, r2.pk]},
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 200, response.data)
        r1.refresh_from_db()
        r2.refresh_from_db()
        self.schedule.refresh_from_db()
        self.assertEqual(r1.payout_schedule_id, self.schedule.pk)
        self.assertEqual(r2.payout_schedule_id, self.schedule.pk)
        self.assertEqual(self.schedule.payment_amount, Decimal("100.00"))
        self.assertTrue(self.schedule.is_paid)

    def test_links_returns_regardless_of_legacy_company(self):
        # Legacy fixture (removed at stage 2): stale, mismatched company links no longer
        # block linking — invest companies are gone, one tenant is one company.
        legacy_a = InvestCompany.objects.create(tenant=self.tenant, name="Co A", created_by=self.user)
        legacy_b = InvestCompany.objects.create(tenant=self.tenant, name="Co B", created_by=self.user)
        InvestPayoutSchedule.objects.filter(pk=self.schedule.pk).update(company=legacy_a)
        foreign = self._make_return()
        InvestReturn.objects.filter(pk=foreign.pk).update(company=legacy_b)
        response = self.client.post(
            f"/api/investments/payout-schedule/{self.schedule.pk}/link-returns/",
            data={"return_ids": [foreign.pk]},
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 200, response.data)
        foreign.refresh_from_db()
        self.assertEqual(foreign.payout_schedule_id, self.schedule.pk)

    def test_unlinked_returns_list_ignores_company_param(self):
        unlinked_a = self._make_return()
        unlinked_b = self._make_return()
        response = self.client.get(
            "/api/investments/returns/?unlinked=true&company=5",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 200, response.data)
        ids = [row["id"] for row in response.data["results"]]
        self.assertEqual(sorted(ids), sorted([unlinked_a.pk, unlinked_b.pk]))

    def test_rejects_already_linked_return(self):
        other_schedule = InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=date(2026, 7, 1),
            amount=Decimal("10.00"),
            currency="USD",
            created_by=self.user,
        )
        linked = self._make_return(payout_schedule=other_schedule)
        response = self.client.post(
            f"/api/investments/payout-schedule/{self.schedule.pk}/link-returns/",
            data={"return_ids": [linked.pk]},
            format="json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 400, response.data)
        linked.refresh_from_db()
        self.assertEqual(linked.payout_schedule_id, other_schedule.pk)


class InvestPayoutScheduleCurrencyConversionTests(TestCase):
    """Payouts in another currency count toward a schedule at the CBU rate on the payout date.

    Regression: Lemonfit ONE recorded February's principal payouts in USD (12 384.49 $) against a
    UZS schedule (150 000 000). The rollup summed raw ``sum`` values, so linking them showed
    "paid 12 384.49" and reopened the schedule instead of closing it at ≈150.3M UZS.
    """

    def setUp(self):
        self.tenant = Tenant.objects.create(name="FxCo", subdomain="fxco", is_active=True)
        self.user = User.objects.create_user(username="fx-user", password="x")
        CbuExchangeRate.objects.create(date=date(2026, 2, 28), usd_uzs_rate=Decimal("12136.570000"))
        CbuExchangeRate.objects.create(date=date(2026, 3, 31), usd_uzs_rate=Decimal("12000.000000"))

    def _schedule(self, *, amount, currency, payout_date=date(2026, 2, 28)):
        return InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=payout_date,
            amount=amount,
            currency=currency,
            return_type=InvestReturn.ReturnType.PRINCIPAL,
            recipient=InvestReturn.Recipient.INVESTOR,
            created_by=self.user,
        )

    def _return(self, *, sum_, currency, on=date(2026, 2, 28), confirmed=True, schedule=None):
        return InvestReturn.objects.create(
            tenant=self.tenant,
            payout_schedule=schedule,
            date=on,
            billing_date=on.replace(day=1),
            sum=sum_,
            currency=currency,
            type=InvestReturn.ReturnType.PRINCIPAL,
            recipient=InvestReturn.Recipient.INVESTOR,
            confirmed=confirmed,
            created_by=self.user,
        )

    def test_usd_payouts_linked_to_uzs_schedule_convert_and_close_it(self):
        from django.db import transaction
        from apps.modules.investments.notification_services import link_returns_to_schedule

        schedule = self._schedule(amount=Decimal("150000000.00"), currency="UZS")
        r1 = self._return(sum_=Decimal("8525.34"), currency="USD")
        r2 = self._return(sum_=Decimal("3859.15"), currency="USD")

        with transaction.atomic():
            link_returns_to_schedule(schedule=schedule, return_ids=[r1.pk, r2.pk])

        schedule.refresh_from_db()
        # 8525.34 * 12136.57 = 103 468 385.68; 3859.15 * 12136.57 = 46 836 844.12
        self.assertEqual(schedule.payment_amount, Decimal("150305229.80"))
        self.assertTrue(schedule.is_paid)

    def test_uzs_payout_counts_toward_usd_schedule_at_cbu_rate(self):
        schedule = self._schedule(amount=Decimal("1000.00"), currency="USD")
        self._return(sum_=Decimal("6000000.00"), currency="UZS", on=date(2026, 3, 31), schedule=schedule)

        schedule.refresh_from_db()
        self.assertEqual(schedule.payment_amount, Decimal("500.00"))
        self.assertFalse(schedule.is_paid)

    def test_one_tap_remainder_converts_committed_foreign_payouts(self):
        from django.db import transaction
        from apps.modules.investments.notification_services import create_return_for_schedule

        schedule = self._schedule(amount=Decimal("150000000.00"), currency="UZS")
        # Pending (not yet confirmed) 5 000 $ on 31.03 still counts as committed: 60 000 000 UZS.
        self._return(
            sum_=Decimal("5000.00"), currency="USD", on=date(2026, 3, 31), confirmed=False, schedule=schedule,
        )

        with transaction.atomic():
            ret, was_created, _ = create_return_for_schedule(schedule=schedule, created_by=self.user)

        self.assertTrue(was_created)
        self.assertEqual(ret.sum, Decimal("90000000.00"))
        self.assertEqual(ret.currency, "UZS")

    def test_unavailable_rate_leaves_paid_status_untouched(self):
        schedule = self._schedule(amount=Decimal("150000000.00"), currency="UZS")
        InvestPayoutSchedule.objects.filter(pk=schedule.pk).update(
            payment_amount=Decimal("150000000.00"), is_paid=True
        )
        CbuExchangeRate.objects.all().delete()

        with patch(
            "apps.modules.investments.services.fetch_cbu_usd_uzs_rate",
            side_effect=CbuRateFetchError("ЦБ недоступен"),
        ) as mock_fetch, self.assertLogs("apps.modules.investments.notification_services", level="ERROR"):
            # Empty rate archive → conversion fails; the schedule must not be zeroed out.
            self._return(sum_=Decimal("100.00"), currency="USD", on=date(2026, 1, 15), schedule=schedule)
        mock_fetch.assert_not_called()

        schedule.refresh_from_db()
        self.assertEqual(schedule.payment_amount, Decimal("150000000.00"))
        self.assertTrue(schedule.is_paid)

    def test_missing_rate_uses_previous_archived_rate_without_network(self):
        schedule = self._schedule(amount=Decimal("150000000.00"), currency="UZS")
        with patch(
            "apps.modules.investments.services.fetch_cbu_usd_uzs_rate",
            side_effect=AssertionError("payout rollup must not fetch CBU rates"),
        ):
            # No archived rate for 15.03 → the 28.02 rate (12 136.57): 100 $ = 1 213 657 UZS.
            self._return(sum_=Decimal("100.00"), currency="USD", on=date(2026, 3, 15), schedule=schedule)
            schedule.refresh_from_db()
            data = InvestPayoutScheduleSerializer(schedule).data

        self.assertEqual(schedule.payment_amount, Decimal("1213657.00"))
        self.assertEqual(data["remaining_amount"], "148786343.00")

    def test_reminder_still_sent_while_converted_remainder_is_open(self):
        import datetime as dt
        from apps.modules.investments.notification_services import process_due_invest_payout_notifications

        self.user.telegram_chat_id = 777
        self.user.save(update_fields=["telegram_chat_id"])
        InvestNotificationConfig.objects.create(
            tenant=self.tenant, responsible_user=self.user, days_before=3, is_active=True,
        )
        schedule = self._schedule(amount=Decimal("1000.00"), currency="USD", payout_date=date(2026, 4, 2))
        # 6 000 000 UZS on 31.03 = 500 $ — half of the plan; raw 6 000 000 must not read as "covered".
        self._return(
            sum_=Decimal("6000000.00"), currency="UZS", on=date(2026, 3, 31), confirmed=False, schedule=schedule,
        )

        now = timezone.make_aware(dt.datetime.combine(date(2026, 3, 31), dt.time(9, 0)))
        with patch(
            "apps.modules.investments.notification_services._dispatch_payout_notification",
            return_value=True,
        ) as mock_send:
            sent = process_due_invest_payout_notifications(now_dt=now)

        self.assertEqual(sent, 1)
        self.assertEqual(mock_send.call_args.kwargs["schedule"].pk, schedule.pk)


class InvestNotificationTelegramDispatcherTests(TestCase):
    """Payout reminders go through TelegramDispatcher, so every sent card is persisted as a
    TelegramMessage with a TelegramMessageHistory row (previously the gateway was called
    directly and nothing was recorded)."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="DispCo", subdomain="dispco", is_active=True)
        self.user = User.objects.create_user(
            username="disp-user", password="x", telegram_chat_id=987654, telegram_from_id=555,
        )
        self.cfg = InvestNotificationConfig.objects.create(
            tenant=self.tenant,
            responsible_user=self.user,
            days_before=3,
            overdue_notify_every_days=3,
            is_active=True,
        )
        self.schedule = InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=date(2026, 6, 1),
            amount=Decimal("100"),
            currency="USD",
            created_by=self.user,
        )

    def _dispatch(self, *, gateway_response):
        from apps.modules.investments.notification_services import _dispatch_payout_notification

        with patch(
            "apps.modules.telegram_approvals.services.get_tenant_bot_token", return_value="BOT_TOKEN_X",
        ), patch_gateway(return_value=gateway_response):
            return _dispatch_payout_notification(
                schedule=self.schedule, config=self.cfg, text="<b>hello</b>", log=SimpleNamespace(pk=1)
            )

    def test_sent_card_is_persisted_with_history(self):
        from apps.modules.telegram_approvals.models import TelegramMessage, TelegramMessageHistory

        self.assertTrue(self._dispatch(gateway_response={"message_id": 999}))

        message = TelegramMessage.objects.get(tenant=self.tenant)
        self.assertEqual(message.recipient_id, "987654")
        self.assertEqual(message.message_id, 999)
        self.assertEqual(message.external_user_id, 555)
        history = TelegramMessageHistory.objects.get(telegram_message=message)
        self.assertEqual(history.action, TelegramMessageHistory.ACTION_SEND)
        self.assertEqual(history.text, "<b>hello</b>")
        self.assertEqual(history.buttons[0][0]["value"], f"invest_pay:{self.schedule.pk}")
        self.assertEqual(history.request_payload["bot_token"], "***")

    def test_group_chat_card_has_no_external_user(self):
        from apps.modules.telegram_approvals.models import TelegramMessage

        chat = TenantTelegramChat.objects.create(tenant=self.tenant, name="Инвест", chat_id="-100777")
        self.cfg.telegram_chat = chat
        self.cfg.save(update_fields=["telegram_chat"])

        self.assertTrue(self._dispatch(gateway_response={"message_id": 1000}))

        message = TelegramMessage.objects.get(tenant=self.tenant)
        self.assertEqual(message.recipient_id, "-100777")
        self.assertIsNone(message.external_user_id)

    def test_gateway_failure_records_nothing(self):
        from apps.modules.telegram_approvals.models import TelegramMessage

        self.assertFalse(self._dispatch(gateway_response=None))
        self.assertFalse(TelegramMessage.objects.filter(tenant=self.tenant).exists())


class InvestNotificationHourlyCronTests(TestCase):
    """The command filters tenants by notify_hour, so cron must run it every hour; repeated
    hourly runs must still send each reminder at most once per local day."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="HourCo", subdomain="hourco", is_active=True)
        self.user = User.objects.create_user(username="hour-user", password="x", telegram_chat_id=1)
        InvestNotificationConfig.objects.create(
            tenant=self.tenant,
            responsible_user=self.user,
            days_before=3,
            overdue_notify_every_days=0,
            notify_hour=14,
            is_active=True,
        )
        self.schedule = InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=date(2026, 5, 23),
            amount=Decimal("100"),
            currency="USD",
            created_by=self.user,
        )

    @patch_gateway()
    def test_accepted_reminder_is_not_repeated_and_refused_is(self, gw):
        import datetime as dt
        from apps.modules.investments.notification_services import (
            TASHKENT_TZ,
            process_due_invest_payout_notifications,
        )

        self.tenant.set_telegram_bot_token("123:HOURTOKEN")
        self.tenant.save(update_fields=["telegram_bot_token_enc"])
        for day, answer, expected_sends in ((20, QUEUED, 1), (21, CONNECTION_LOST, 1), (22, REFUSED, 2)):
            with self.subTest(outcome=answer.outcome):
                gw.reset_mock()
                gw.side_effect = answers(answer)
                for minute in (0, 30):
                    process_due_invest_payout_notifications(
                        now_dt=dt.datetime(2026, 5, day, 14, minute, tzinfo=TASHKENT_TZ)
                    )

                log = InvestPayoutNotificationLog.objects.get(sent_date=date(2026, 5, day))
                keys = sent_keys(gw)
                self.assertEqual(len(keys), expected_sends)
                self.assertEqual(len(set(keys)), expected_sends)
                self.assertEqual(keys[-1], f"t{self.tenant.pk}:invest-payout-log:{log.pk}")

    def test_crontab_runs_invest_notifications_hourly(self):
        from pathlib import Path
        from django.conf import settings as django_settings

        crontab = (Path(django_settings.BASE_DIR) / "cron" / "crontab").read_text()
        lines = [
            line for line in crontab.splitlines()
            if "run_invest_notifications" in line and not line.lstrip().startswith("#")
        ]
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("0 * * * * "), lines[0])

    def test_hourly_runs_send_once_and_only_in_notify_hour(self):
        import datetime as dt
        from apps.modules.investments.notification_services import (
            TASHKENT_TZ,
            process_due_invest_payout_notifications,
        )

        def at(hour, minute=0):
            return dt.datetime(2026, 5, 22, hour, minute, tzinfo=TASHKENT_TZ)

        with patch(
            "apps.modules.investments.notification_services._dispatch_payout_notification",
            return_value=True,
        ) as mock_send:
            sent_by_hour = [process_due_invest_payout_notifications(now_dt=at(h)) for h in range(24)]
            # A second run within the same notify_hour (e.g. cron retry) must not duplicate.
            sent_again = process_due_invest_payout_notifications(now_dt=at(14, 30))

        self.assertEqual(sent_by_hour[14], 1)
        self.assertEqual(sum(sent_by_hour), 1)
        self.assertEqual(sent_again, 0)
        self.assertEqual(mock_send.call_count, 1)
        self.assertEqual(
            InvestPayoutNotificationLog.objects.filter(schedule=self.schedule, sent_date=date(2026, 5, 22)).count(),
            1,
        )


class InvestNotificationLocalDateTests(TestCase):
    """'Today' is the Tashkent date: before 05:00 local the UTC date is still yesterday,
    which shifted the lead-time window and the dedup key by a day."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="TzCo", subdomain="tzco", is_active=True)
        self.user = User.objects.create_user(username="tz-user", password="x", telegram_chat_id=1)
        InvestNotificationConfig.objects.create(
            tenant=self.tenant,
            responsible_user=self.user,
            days_before=3,
            overdue_notify_every_days=3,
            notify_hour=3,
            is_active=True,
        )

    def _make_schedule(self, payout_date):
        return InvestPayoutSchedule.objects.create(
            tenant=self.tenant,
            payout_date=payout_date,
            amount=Decimal("100"),
            currency="USD",
            created_by=self.user,
        )

    def test_uses_tashkent_date_not_utc_date(self):
        import datetime as dt
        from apps.modules.investments.notification_services import process_due_invest_payout_notifications

        # 2026-05-21 22:00 UTC == 2026-05-22 03:00 Asia/Tashkent.
        now = dt.datetime(2026, 5, 21, 22, 0, tzinfo=dt.timezone.utc)
        upcoming = self._make_schedule(date(2026, 5, 25))  # local window 22..25; UTC window ends 24
        overdue = self._make_schedule(date(2026, 5, 19))  # 3 days overdue locally (2 by UTC date)

        with patch(
            "apps.modules.investments.notification_services._dispatch_payout_notification",
            return_value=True,
        ) as mock_send:
            sent = process_due_invest_payout_notifications(now_dt=now)

        self.assertEqual(sent, 2)
        self.assertEqual({c.kwargs["schedule"].pk for c in mock_send.call_args_list}, {upcoming.pk, overdue.pk})
        self.assertEqual(
            set(InvestPayoutNotificationLog.objects.values_list("sent_date", flat=True)),
            {date(2026, 5, 22)},
        )


@override_settings(BASE_DOMAIN="example.com", ALLOWED_HOSTS=["*"])
class InvestNotificationConfigApiTests(APITestCase):
    """PUT is limited to tenant admins/directors and only accepts this tenant's Telegram groups;
    GET stays available to every module user."""

    URL = "/api/investments/notification-config/"

    def setUp(self):
        self.tenant = Tenant.objects.create(name="NotifCfg", subdomain="notifcfg", is_active=True)
        self.host = "notifcfg.example.com"
        TenantModuleConfig.objects.create(tenant=self.tenant, module_key="investments", is_enabled=True)
        self.admin = User.objects.create_user(username="notif_admin", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=self.admin, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.admin, role=TenantUserRole.ROLE_ADMIN)
        self.investor = User.objects.create_user(username="notif_investor", password="x")
        TenantMembership.objects.create(tenant=self.tenant, user=self.investor, is_active=True)
        TenantUserRole.objects.create(tenant=self.tenant, user=self.investor, role=TenantUserRole.ROLE_INVESTOR)
        self.own_chat = TenantTelegramChat.objects.create(tenant=self.tenant, name="Свой", chat_id="-1001")
        other_tenant = Tenant.objects.create(name="OtherCfg", subdomain="othercfg", is_active=True)
        self.foreign_chat = TenantTelegramChat.objects.create(tenant=other_tenant, name="Чужой", chat_id="-1002")

    def _payload(self, **overrides):
        payload = {
            "responsible_user_id": self.admin.pk,
            "days_before": 3,
            "overdue_notify_every_days": 1,
            "notify_hour": 10,
            "is_active": True,
            "telegram_chat_id": None,
        }
        payload.update(overrides)
        return payload

    def _put(self, user, **overrides):
        self.client.force_authenticate(user)
        return self.client.put(self.URL, self._payload(**overrides), format="json", HTTP_HOST=self.host)

    def test_foreign_tenant_chat_rejected(self):
        res = self._put(self.admin, telegram_chat_id=self.foreign_chat.pk)
        self.assertEqual(res.status_code, 400)
        self.assertIn("telegram_chat_id", res.data)
        self.assertFalse(InvestNotificationConfig.objects.filter(tenant=self.tenant).exists())

    def test_unknown_chat_rejected(self):
        res = self._put(self.admin, telegram_chat_id=self.foreign_chat.pk + 1000)
        self.assertEqual(res.status_code, 400)
        self.assertIn("telegram_chat_id", res.data)

    def test_own_chat_accepted(self):
        res = self._put(self.admin, telegram_chat_id=self.own_chat.pk)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(InvestNotificationConfig.objects.get(tenant=self.tenant).telegram_chat_id, self.own_chat.pk)

    def test_module_user_without_admin_role_cannot_put(self):
        res = self._put(self.investor)
        self.assertEqual(res.status_code, 403)
        self.assertFalse(InvestNotificationConfig.objects.filter(tenant=self.tenant).exists())

    def test_module_user_without_admin_role_can_get(self):
        self.client.force_authenticate(self.investor)
        res = self.client.get(self.URL, HTTP_HOST=self.host)
        self.assertEqual(res.status_code, 200)
        self.assertIn("approver_candidates", res.data)
