import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { TgCardAutoRequestReviewPage } from './TgCardAutoRequestReviewPage'

const getMock = vi.fn()
const submitMock = vi.fn()

vi.mock('../../lib/cardAutoRequestApi', () => ({
  getCardAutoReview: (...a: unknown[]) => getMock(...a),
  submitCardAutoReview: (...a: unknown[]) => submitMock(...a),
  uploadCardAutoReviewAttachment: vi.fn(),
  deleteCardAutoReviewAttachment: vi.fn(),
}))

const review = {
  request: {
    id: 5821,
    amount: '2072379.00',
    currency: 'UZS',
    status: 'PAYED',
    expense_id: 347,
    expense_date: '2026-12-07',
    card_label: 'Основная корпоративная карта',
    vendor: '',
    payment_purpose: 'Ошхона махсулотлари(Продукты)',
    category: 'Продукты питания',
    description: 'UzCard: 2882 Эмитент взаиморасчёты',
  },
  options: {
    payment_purposes: [
      { name: 'Ошхона махсулотлари(Продукты)', category: 'Продукты питания' },
      { name: 'Медицинские расходники', category: 'Медицина' },
    ],
    attachment_limits: { max_files: 5, max_size_bytes: 10 * 1024 * 1024, extensions: ['jpg', 'pdf', 'png'] },
  },
  attachments: [
    {
      id: 9,
      file_name: 'chek_korzinka.jpg',
      size_bytes: 204800,
      file_path: 'requests/1/5821/chek_korzinka.jpg',
      created_at: '2026-12-07T05:00:00Z',
      created_by_full_name: 'Алишер',
      can_delete: true,
    },
  ],
  reviewed_by_name: '',
  reviewed_at: null,
  comments: [
    { id: 1, body: 'Заявка создана автоматически', created_at: '2026-12-07T00:45:00Z', created_by_full_name: 'Система' },
  ],
}

function renderPage(url = '/tg/card-auto-request?request_id=5821') {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <Routes>
        <Route path="/tg/card-auto-request" element={<TgCardAutoRequestReviewPage />} />
      </Routes>
    </MemoryRouter>,
  )
}

describe('TgCardAutoRequestReviewPage', () => {
  beforeEach(() => {
    getMock.mockReset()
    submitMock.mockReset()
  })

  it('shows the request, its current purpose and comments', async () => {
    getMock.mockResolvedValue(review)
    renderPage()
    expect(await screen.findByText('Автозаявка № 5821')).toBeInTheDocument()
    expect(getMock).toHaveBeenCalledWith(5821)
    expect(screen.getByText(/Основная корпоративная карта/)).toBeInTheDocument()
    expect(screen.getByText('Заявка создана автоматически')).toBeInTheDocument()
    expect(screen.getAllByText('Ошхона махсулотлари(Продукты)').length).toBeGreaterThan(0)
    expect(screen.getByText('chek_korzinka.jpg')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Сфотографировать или выбрать файл/ })).toBeInTheDocument()
  })

  it('does not send an empty save', async () => {
    getMock.mockResolvedValue(review)
    renderPage()
    await screen.findByText('Автозаявка № 5821')
    fireEvent.click(screen.getByRole('button', { name: 'Сохранить' }))
    expect(await screen.findByText(/Измените назначение платежа или добавьте комментарий/)).toBeInTheDocument()
    expect(submitMock).not.toHaveBeenCalled()
  })

  it('saves a comment', async () => {
    getMock.mockResolvedValue(review)
    submitMock.mockResolvedValue({ ...review, reviewed_by_name: 'Алишер', reviewed_at: '2026-12-07T05:00:00Z' })
    renderPage()
    await screen.findByText('Автозаявка № 5821')
    fireEvent.change(screen.getByPlaceholderText('Добавьте комментарий'), { target: { value: 'Продукты для кухни' } })
    fireEvent.click(screen.getByRole('button', { name: 'Сохранить' }))
    await waitFor(() => expect(submitMock).toHaveBeenCalledWith(5821, { comment: 'Продукты для кухни' }))
    expect(await screen.findByText(/Проверено: Алишер/)).toBeInTheDocument()
  })

  it('confirms without changes', async () => {
    getMock.mockResolvedValue(review)
    submitMock.mockResolvedValue(review)
    renderPage()
    await screen.findByText('Автозаявка № 5821')
    fireEvent.click(screen.getByRole('button', { name: 'Всё верно' }))
    await waitFor(() => expect(submitMock).toHaveBeenCalledWith(5821, { confirm: true }))
  })

  it('shows the load error', async () => {
    getMock.mockRejectedValue(new Error('Нет доступа к этой автозаявке'))
    renderPage()
    expect(await screen.findByText('Нет доступа к этой автозаявке')).toBeInTheDocument()
  })

  it('asks to open from the bot without request_id', () => {
    renderPage('/tg/card-auto-request')
    expect(screen.getByText(/кнопкой «Проверить заявку»/)).toBeInTheDocument()
    expect(getMock).not.toHaveBeenCalled()
  })
})
