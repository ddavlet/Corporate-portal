import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { RequestApprovalConfigPage } from './RequestApprovalConfigPage'

const getConfigMock = vi.fn()

vi.mock('../../lib/api', async () => {
  const actual = await vi.importActual<typeof import('../../lib/api')>('../../lib/api')
  return {
    ...actual,
    getRequestApprovalConfig: (...args: unknown[]) => getConfigMock(...args),
    listTelegramChats: vi.fn().mockResolvedValue([]),
    updateRequestApprovalConfig: vi.fn(),
  }
})

vi.mock('../../lib/useInvestmentFundingMode', () => ({
  useInvestmentFundingMode: () => false,
}))

const HINT = 'Банковские расходы классифицируются по счёту получателя автоматически'
const OWN_COMPANY_WARNING = /стороннего поставщика: он будет считаться вашей компанией/

const paymentType = (name: string) => ({
  payment_type: name,
  is_enabled: true,
  request_not_required_field_options: ['payment_purpose', 'category', 'vendor'],
  request_not_required_rules: [],
  purpose_candidates: [],
  purpose_exceptions: [],
  steps: [],
})

describe('RequestApprovalConfigPage: подсказка про банковские расходы', () => {
  beforeEach(() => {
    getConfigMock.mockReset()
    getConfigMock.mockResolvedValue({
      is_tenant_admin: true,
      payment_types: ['Наличные', 'Перечисление'].map(paymentType),
      approver_candidates: [],
    })
  })

  it('показывает подсказку у «Перечисление» и не показывает у «Наличные»', async () => {
    render(
      <MemoryRouter>
        <RequestApprovalConfigPage />
      </MemoryRouter>,
    )
    await screen.findAllByText('Исключения обязательности заявки')
    expect(screen.queryByText(HINT)).toBeNull()
    expect(screen.queryByText(OWN_COMPANY_WARNING)).toBeNull()

    fireEvent.click(screen.getByRole('tab', { name: 'Перечисление' }))
    expect(await screen.findByText(HINT)).toBeInTheDocument()
    expect(screen.getByText(OWN_COMPANY_WARNING)).toBeInTheDocument()
  })
})
