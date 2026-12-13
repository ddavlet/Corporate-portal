import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { message } from 'antd'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { CardAutoReviewAttachment, CardAutoReviewResponse } from '../../lib/cardAutoRequestApi'
import { CardAutoReviewAttachmentsWidget } from './CardAutoReviewAttachmentsWidget'

const uploadMock = vi.fn()
const deleteMock = vi.fn()

vi.mock('../../lib/cardAutoRequestApi', () => ({
  uploadCardAutoReviewAttachment: (...a: unknown[]) => uploadMock(...a),
  deleteCardAutoReviewAttachment: (...a: unknown[]) => deleteMock(...a),
}))

const limits = { max_files: 2, max_size_bytes: 1024 * 1024, extensions: ['jpg', 'pdf'] }

function row(id: number, overrides: Partial<CardAutoReviewAttachment> = {}): CardAutoReviewAttachment {
  return {
    id,
    file_name: `file${id}.pdf`,
    size_bytes: 2048,
    file_path: `requests/1/5821/file${id}.pdf`,
    created_at: '2026-12-07T05:00:00Z',
    created_by_full_name: 'Алишер',
    can_delete: true,
    ...overrides,
  }
}

const nextResponse = { attachments: [] } as unknown as CardAutoReviewResponse

function renderWidget(attachments: CardAutoReviewAttachment[] = [], onChange = vi.fn()) {
  render(
    <CardAutoReviewAttachmentsWidget requestId={5821} attachments={attachments} limits={limits} onChange={onChange} />,
  )
  return onChange
}

function pick(file: File) {
  fireEvent.change(screen.getByTestId('card-auto-review-file-input'), { target: { files: [file] } })
}

describe('CardAutoReviewAttachmentsWidget', () => {
  beforeEach(() => {
    uploadMock.mockReset()
    deleteMock.mockReset()
    vi.spyOn(message, 'success').mockImplementation(() => undefined as never)
  })

  it('uploads a picked file and passes the new state up', async () => {
    uploadMock.mockResolvedValue(nextResponse)
    const onChange = renderWidget()
    const file = new File(['%PDF'], 'chek.pdf', { type: 'application/pdf' })

    pick(file)

    await waitFor(() => expect(uploadMock).toHaveBeenCalledWith(5821, file))
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(nextResponse))
  })

  it('refuses a wrong file type without calling the server', async () => {
    renderWidget()

    pick(new File(['x'], 'virus.exe', { type: 'application/octet-stream' }))

    expect(await screen.findByText(/Этот тип файла нельзя приложить/)).toBeInTheDocument()
    expect(uploadMock).not.toHaveBeenCalled()
  })

  it('refuses a file over the size limit', async () => {
    renderWidget()

    pick(new File([new Uint8Array(2 * 1024 * 1024)], 'big.jpg', { type: 'image/jpeg' }))

    expect(await screen.findByText(/Файл больше/)).toBeInTheDocument()
    expect(uploadMock).not.toHaveBeenCalled()
  })

  it('shows the server error', async () => {
    uploadMock.mockRejectedValue(new Error('Заявка закрыта: вложения больше не меняются.'))
    renderWidget()

    pick(new File(['%PDF'], 'chek.pdf', { type: 'application/pdf' }))

    expect(await screen.findByText('Заявка закрыта: вложения больше не меняются.')).toBeInTheDocument()
  })

  it('deletes an own file after confirmation', async () => {
    deleteMock.mockResolvedValue(nextResponse)
    const onChange = renderWidget([row(7)])

    fireEvent.click(screen.getByRole('button', { name: 'Удалить file7.pdf' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Удалить' }))

    await waitFor(() => expect(deleteMock).toHaveBeenCalledWith(5821, 7))
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(nextResponse))
  })

  it('has no delete button on files of other people', () => {
    renderWidget([row(7, { can_delete: false, created_by_full_name: 'Дилноза' })])

    expect(screen.getByText('file7.pdf')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Удалить file7.pdf' })).not.toBeInTheDocument()
  })

  it('hides the add button when the limit is reached', () => {
    renderWidget([row(1), row(2)])

    expect(screen.getByText('2 из 2')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Сфотографировать или выбрать файл/ })).not.toBeInTheDocument()
  })
})
