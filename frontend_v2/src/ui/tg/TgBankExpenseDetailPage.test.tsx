import { render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { TgBankExpenseDetailPage } from './TgBankExpenseDetailPage'

const apiFetchMock = vi.fn()

vi.mock('../../lib/api', () => ({
  apiFetch: (...args: unknown[]) => apiFetchMock(...args),
}))

vi.mock('../NoteCreateModal', () => ({ NoteCreateModal: () => null }))

const DETAIL = {
  id: 5,
  doc_date: '2026-10-01',
  process_date: '2026-10-01',
  doc_no: '15',
  account_no: '16401000000000000001',
  mfo: '00001',
  debit_turnover: '100',
  payment_purpose: 'Комиссия',
  request_required: false,
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={['/tg/bank/expenses/5']}>
      <Routes>
        <Route path="/tg/bank/expenses/:id" element={<TgBankExpenseDetailPage />} />
      </Routes>
    </MemoryRouter>,
  )
}

describe('TgBankExpenseDetailPage', () => {
  beforeEach(() => apiFetchMock.mockReset())

  it('показывает «Комиссия банка» для bank_fee', async () => {
    apiFetchMock.mockResolvedValue({ ok: true, status: 200, json: async () => ({ ...DETAIL, expense_class: 'bank_fee' }) })
    renderPage()
    expect(await screen.findByText('Комиссия банка')).toBeInTheDocument()
  })

  it('без expense_class — «Заявка не обязательна»', async () => {
    apiFetchMock.mockResolvedValue({ ok: true, status: 200, json: async () => DETAIL })
    renderPage()
    expect(await screen.findByText('Заявка не обязательна')).toBeInTheDocument()
  })
})
