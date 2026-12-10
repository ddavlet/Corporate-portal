import { useEffect } from 'react'
import { Navigate, Route, Routes, useNavigate, useParams } from 'react-router-dom'
import { AppShell } from '../ui/AppShell'
import { LoginPage } from '../ui/LoginPage'
import { NotificationsPage } from '../ui/NotificationsPage'
import { CashRegisterTransferRoute, CashRoute } from '../ui/CashRoute'
import { CashSectionPage } from '../ui/CashSectionPage'
import { BankPage } from '../ui/BankPage'
import { BankSectionPage } from '../ui/BankSectionPage'
import { BankAccountPage } from '../ui/BankAccountPage'
import { CorporateCardPage } from '../ui/CorporateCardPage'
import { CorporateCardSectionPage } from '../ui/CorporateCardSectionPage'
import { PayrollPage } from '../ui/PayrollPage'
import { ReportsPage } from '../ui/reports/ReportsPage'
import { ReportDetailPage } from '../ui/reports/ReportDetailPage'
import { ReportNotFoundPage } from '../ui/reports/ReportNotFoundPage'
import {
  InvestmentCollectRoute,
  InvestmentCreateRoute,
  InvestmentsRoute,
  InvestReturnCreateRoute,
} from '../ui/investments/InvestmentsRoute'
import { PublicInvestmentsSchedulePage } from '../ui/PublicInvestmentsSchedulePage'
import { ClientsDebtPage } from '../ui/ClientsDebtPage'
import { BudgetsPage } from '../ui/BudgetsPage'
import { ContractsPage } from '../ui/ContractsPage'
import { PayrollDocumentDetailPage } from '../ui/PayrollDocumentDetailPage'
import { PayrollCardReviewPage } from '../ui/PayrollCardReviewPage'
import { CashExpenseDetailPage } from '../ui/CashExpenseDetailPage'
import { BankExpenseDetailPage } from '../ui/BankExpenseDetailPage'
import {
  RequestCreateRoute,
  RequestDetailPage,
  RequestFormConfigPage,
  RequestApprovalConfigPage,
  AutoRequestsConfigPage,
  RequestMonthAuditPage,
  RequestsRoute,
} from '../ui/requests'
import { SettingsPage } from '../ui/SettingsPage'
import { TenantIntegrationConfigPage } from '../ui/settings/TenantIntegrationConfigPage'
import { UserRolesSettingsPage } from '../ui/settings/UserRolesSettingsPage'
import { CashRegistersSettingsPage } from '../ui/settings/CashRegistersSettingsPage'
import { CashWithdrawalConfigPage } from '../ui/settings/CashWithdrawalConfigPage'
import { CashDeskConfigPage } from '../ui/settings/CashDeskConfigPage'
import { DividendPayoutRulesPage } from '../ui/settings/DividendPayoutRulesPage'
import { TelegramChatsConfigPage } from '../ui/settings/TelegramChatsConfigPage'
import { InvestmentApprovalConfigPage } from '../ui/settings/InvestmentApprovalConfigPage'
import { InvestmentProjectApprovalConfigPage } from '../ui/settings/InvestmentProjectApprovalConfigPage'
import { InvestmentFormConfigPage } from '../ui/settings/InvestmentFormConfigPage'
import { InvestmentFundingConfigPage } from '../ui/settings/InvestmentFundingConfigPage'
import { InvestmentNotificationConfigPage } from '../ui/settings/InvestmentNotificationConfigPage'
import { InvestmentReportConfigPage } from '../ui/settings/InvestmentReportConfigPage'
import { ReportRulesSettingsPage } from '../ui/settings/ReportRulesSettingsPage'
import { ReportTemplateSettingsPage } from '../ui/settings/ReportTemplateSettingsPage'
import { TasksConfigPage } from '../ui/settings/TasksConfigPage'
import { PayrollSettingsPage } from '../ui/settings/PayrollSettingsPage'
import { AdminRouteGate } from '../ui/admin/AdminRouteGate'
import { TasksPage } from '../ui/tasks/TasksPage'
import { TgWebAppLayout } from '../ui/tg/TgWebAppLayout'
import { TgHomePage } from '../ui/tg/TgHomePage'
import { TgRequestsPage } from '../ui/tg/TgRequestsPage'
import { TgRequestCreatePage } from '../ui/tg/TgRequestCreatePage'
import { TgRequestDetailPage } from '../ui/tg/TgRequestDetailPage'
import { TgPaymentConfirmPage } from '../ui/tg/TgPaymentConfirmPage'
import { TgCommentPage } from '../ui/tg/TgCommentPage'
import { TgCardAutoRequestReviewPage } from '../ui/tg/TgCardAutoRequestReviewPage'
import { TgInvestmentsPage } from '../ui/tg/TgInvestmentsPage'
import { TgInvestmentsProjectsPage } from '../ui/tg/TgInvestmentsProjectsPage'
import { TgInvestmentsReturnsPage } from '../ui/tg/TgInvestmentsReturnsPage'
import { TgInvestmentsSchedulePage } from '../ui/tg/TgInvestmentsSchedulePage'
import { TgInvestmentsCreatePage } from '../ui/tg/TgInvestmentsCreatePage'
import { TgInvestmentsCollectPage } from '../ui/tg/TgInvestmentsCollectPage'
import { TgInvestmentsReturnCreatePage } from '../ui/tg/TgInvestmentsReturnCreatePage'
import { TgCashPage } from '../ui/tg/TgCashPage'
import { TgCashRegisterTransferPage } from '../ui/tg/TgCashRegisterTransferPage'
import { TgCashListPage } from '../ui/tg/TgCashListPage'
import { TgCashExpenseDetailPage } from '../ui/tg/TgCashExpenseDetailPage'
import { TgBankPage } from '../ui/tg/TgBankPage'
import { TgBankListPage } from '../ui/tg/TgBankListPage'
import { TgBankAccountMovementsPage } from '../ui/tg/TgBankAccountMovementsPage'
import { TgBankExpenseDetailPage } from '../ui/tg/TgBankExpenseDetailPage'
import { TgTasksPage } from '../ui/tg/TgTasksPage'
import { useAuth } from '../ui/auth'
import { ModuleAccessProvider } from '../ui/moduleAccess'
import { CompanyProvider, useCompany } from '../ui/company'
import { setUnauthorizedHandler } from '../lib/api'
import { PwaUpdateBridge } from '../ui/PwaUpdateBridge'
import { DesktopOnlyRoute } from '../ui/DesktopOnlyRoute'
import { HomeRoute } from '../ui/HomeRoute'

function CashExpenseLegacyRedirect() {
  const { id } = useParams()
  return <Navigate to={`/cash/expenses/${id}`} replace />
}

function BankExpenseLegacyRedirect() {
  const { id } = useParams()
  return <Navigate to={`/bank/expenses/${id}`} replace />
}

/** Remounts the shell (menu, module access, pages, their state) whenever the shared-host company changes. */
function CompanyScopedShell() {
  const { current } = useCompany()
  return (
    <ModuleAccessProvider key={current ?? ''}>
      <AppShell />
    </ModuleAccessProvider>
  )
}

export function App() {
  const navigate = useNavigate()
  const { accessToken, logout } = useAuth()

  useEffect(() => {
    setUnauthorizedHandler(() => {
      logout()
      navigate('/login', { replace: true })
    })
    return () => setUnauthorizedHandler(null)
  }, [logout, navigate])

  return (
    <>
    <PwaUpdateBridge />
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route path="/public/investments/schedule/:token" element={<PublicInvestmentsSchedulePage />} />

      <Route path="/tg/*" element={<TgWebAppLayout />}>
        <Route index element={<TgHomePage />} />
        <Route path="requests" element={<TgRequestsPage />} />
        <Route path="investments" element={<TgInvestmentsPage />} />
        {/* Компаний внутри тенанта больше нет: старые ссылки ведут на раздел инвестиций. */}
        <Route path="investments/companies" element={<Navigate to="/tg/investments" replace />} />
        <Route path="investments/projects" element={<TgInvestmentsProjectsPage />} />
        <Route path="investments/projects/new" element={<TgInvestmentsCreatePage />} />
        <Route path="investments/projects/collect" element={<TgInvestmentsCollectPage />} />
        <Route path="investments/schedule" element={<TgInvestmentsSchedulePage />} />
        <Route path="investments/returns" element={<TgInvestmentsReturnsPage />} />
        <Route path="investments/returns/new" element={<TgInvestmentsReturnCreatePage />} />
        <Route path="requests/new" element={<TgRequestCreatePage />} />
        <Route path="requests/:id" element={<TgRequestDetailPage />} />
        <Route path="cash" element={<TgCashPage />} />
        <Route path="cash/transfer" element={<TgCashRegisterTransferPage />} />
        <Route path="cash/all" element={<TgCashListPage mode="all" />} />
        <Route path="cash/expenses" element={<TgCashListPage mode="expenses" />} />
        <Route path="cash/revenues" element={<TgCashListPage mode="revenues" />} />
        <Route path="cash/expenses/:id" element={<TgCashExpenseDetailPage />} />
        <Route path="bank" element={<TgBankPage />} />
        <Route path="bank/all" element={<TgBankListPage mode="all" />} />
        <Route path="bank/expenses" element={<TgBankListPage mode="expenses" />} />
        <Route path="bank/revenues" element={<TgBankListPage mode="revenues" />} />
        <Route path="bank/expenses/:id" element={<TgBankExpenseDetailPage />} />
        <Route path="bank/accounts/:walletId/:mode" element={<TgBankAccountMovementsPage />} />
        <Route path="tasks" element={<TgTasksPage />} />
        <Route path="payment" element={<TgPaymentConfirmPage />} />
        <Route path="comment" element={<TgCommentPage />} />
        <Route path="card-auto-request" element={<TgCardAutoRequestReviewPage />} />
      </Route>

      <Route
        path="/"
        element={
          accessToken ? (
            <CompanyProvider>
              <CompanyScopedShell />
            </CompanyProvider>
          ) : (
            <Navigate to="/login" replace />
          )
        }
      >
        <Route index element={<HomeRoute />} />
        <Route path="notifications" element={<NotificationsPage />} />
        <Route path="requests" element={<RequestsRoute />} />
        <Route path="requests/new" element={<RequestCreateRoute />} />
        <Route path="requests/:id" element={<RequestDetailPage />} />
        {/* A phone gets the actions on their own full-screen addresses; the desktop opens them as modals on /investments. */}
        <Route path="investments" element={<InvestmentsRoute />} />
        <Route path="investments/returns/new" element={<InvestReturnCreateRoute />} />
        <Route path="investments/collect" element={<InvestmentCollectRoute />} />
        <Route path="investments/new" element={<InvestmentCreateRoute />} />
        {/* «Касса» on a phone is one action, «Перевести между кассами», on its own full-screen address. */}
        <Route path="cash" element={<CashRoute />} />
        <Route path="cash/transfer" element={<CashRegisterTransferRoute />} />
        {/* No phone layout yet: on a phone these show «Раздел недоступен в приложении» instead of the page. */}
        <Route element={<DesktopOnlyRoute />}>
          <Route path="requests/audit" element={<RequestMonthAuditPage />} />
          <Route path="requests/auto-config" element={<AutoRequestsConfigPage />} />
          <Route path="cash/all" element={<CashSectionPage mode="all" />} />
          <Route path="cash/expenses" element={<CashSectionPage mode="expenses" />} />
          <Route path="cash/revenues" element={<CashSectionPage mode="revenues" />} />
          <Route path="cash/expenses/:id" element={<CashExpenseDetailPage />} />
          <Route path="cash/:id" element={<CashExpenseLegacyRedirect />} />
          <Route path="bank" element={<BankPage />} />
          <Route path="bank/all" element={<BankSectionPage mode="all" />} />
          <Route path="bank/expenses" element={<BankSectionPage mode="expenses" />} />
          <Route path="bank/revenues" element={<BankSectionPage mode="revenues" />} />
          <Route path="bank/expenses/:id" element={<BankExpenseDetailPage />} />
          <Route path="bank/accounts/:walletId" element={<BankAccountPage />} />
          <Route path="bank/:id" element={<BankExpenseLegacyRedirect />} />
          <Route path="corporate-card" element={<CorporateCardPage />} />
          <Route path="corporate-card/all" element={<CorporateCardSectionPage mode="all" />} />
          <Route path="corporate-card/expenses" element={<CorporateCardSectionPage mode="expenses" />} />
          <Route path="corporate-card/revenues" element={<CorporateCardSectionPage mode="revenues" />} />
          <Route path="payroll" element={<PayrollPage />} />
          <Route path="payroll/card-review" element={<PayrollCardReviewPage />} />
          <Route path="reports" element={<ReportsPage />} />
          <Route path="reports/:template/:report" element={<ReportDetailPage />} />
          <Route path="reports/*" element={<ReportNotFoundPage />} />
          <Route path="clients-debt" element={<ClientsDebtPage />} />
          <Route path="budgets" element={<BudgetsPage />} />
          <Route path="contracts" element={<ContractsPage />} />
          <Route path="payroll/:id" element={<PayrollDocumentDetailPage />} />
          <Route path="settings" element={<SettingsPage />} />
          <Route path="settings/request-form-config" element={<RequestFormConfigPage />} />
          <Route path="settings/request-approval-config" element={<RequestApprovalConfigPage />} />
          <Route path="settings/investment-funding-config" element={<InvestmentFundingConfigPage />} />
          <Route path="settings/investment-form-config" element={<InvestmentFormConfigPage />} />
          <Route path="settings/investment-notification-config" element={<InvestmentNotificationConfigPage />} />
          <Route path="settings/investment-report" element={<InvestmentReportConfigPage />} />
          <Route path="settings/investment-approval-config" element={<InvestmentApprovalConfigPage />} />
          <Route path="settings/investment-project-approval-config" element={<InvestmentProjectApprovalConfigPage />} />
          <Route path="settings/dividend-payout-rules" element={<DividendPayoutRulesPage />} />
          <Route path="settings/tenant-integration-config" element={<TenantIntegrationConfigPage />} />
          <Route path="settings/users-roles" element={<UserRolesSettingsPage />} />
          <Route path="settings/cash-registers" element={<CashRegistersSettingsPage />} />
          <Route path="settings/cash-withdrawal-config" element={<CashWithdrawalConfigPage />} />
          <Route path="settings/cash-desk-config" element={<CashDeskConfigPage />} />
          <Route path="settings/telegram-chats" element={<TelegramChatsConfigPage />} />
          <Route path="settings/pnl-report-config" element={<ReportRulesSettingsPage report="pnl" />} />
          <Route path="settings/cashflow-report-config" element={<ReportRulesSettingsPage report="cashflow" />} />
          <Route path="settings/report-templates" element={<ReportTemplateSettingsPage />} />
          <Route path="settings/tasks-config" element={<TasksConfigPage />} />
          <Route path="settings/payroll-config" element={<PayrollSettingsPage />} />
          <Route path="admin" element={<AdminRouteGate />} />
          <Route path="tasks" element={<TasksPage />} />
        </Route>
      </Route>

      <Route path="*" element={<Navigate to="/requests" replace />} />
    </Routes>
    </>
  )
}

