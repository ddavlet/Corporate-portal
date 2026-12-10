import { apiFetch, parseErrorBody } from './api'

export type CardAutoRequestConfigDto = {
  is_enabled?: boolean
  payment_purpose?: string
  category?: string
  company_payer?: string
  vendor_ref_id?: number | null
  match_text?: string
  notify_user_ids?: number[]
}

export type CardAutoRequestNotifyUser = { id: number; name: string; has_telegram: boolean }

export type CardAutoRequestConfigResponse = {
  wallet_id: number
  wallet_label: string
  currency: string
  is_enabled: boolean
  payment_purpose: string
  category: string
  company_payer: string
  vendor_ref_id: number | null
  match_text: string
  notify_user_ids: number[]
  updated_at: string | null
  options: {
    payment_purposes: Array<{ name: string; category: string }>
    vendors: Array<{ id: number; name: string }>
    default_company_payer: string
    users: CardAutoRequestNotifyUser[]
  }
}

/** 403 — настройку меняет только администратор; 404 — модуль/кошелёк недоступен. */
export class CardAutoRequestConfigUnavailableError extends Error {
  reason: 'forbidden' | 'unavailable'

  constructor(reason: 'forbidden' | 'unavailable') {
    super(reason === 'forbidden' ? 'Недостаточно прав' : 'Модуль недоступен')
    this.reason = reason
  }
}

const url = (walletId: number) => `/api/corporate-card/auto-request-configs/${walletId}/`

async function readConfig(res: Response): Promise<CardAutoRequestConfigResponse> {
  if (res.status === 403) throw new CardAutoRequestConfigUnavailableError('forbidden')
  if (res.status === 404) throw new CardAutoRequestConfigUnavailableError('unavailable')
  if (!res.ok) throw new Error(await parseErrorBody(res))
  const json = (await res.json().catch(() => null)) as CardAutoRequestConfigResponse | null
  if (!json) throw new Error('Пустой ответ от сервера')
  return json
}

export async function getCardAutoRequestConfig(walletId: number): Promise<CardAutoRequestConfigResponse> {
  return readConfig(await apiFetch(url(walletId)))
}

export async function saveCardAutoRequestConfig(
  walletId: number,
  dto: CardAutoRequestConfigDto,
): Promise<CardAutoRequestConfigResponse> {
  return readConfig(
    await apiFetch(url(walletId), {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(dto),
    }),
  )
}

export type CardAutoReviewComment = {
  id: number
  body: string
  created_at: string
  created_by_full_name: string
}

export type CardAutoReviewAttachment = {
  id: number
  file_name: string
  size_bytes: number
  file_path: string
  created_at: string
  created_by_full_name: string
  can_delete: boolean
}

export type CardAutoReviewAttachmentLimits = {
  max_files: number
  max_size_bytes: number
  extensions: string[]
}

export type CardAutoReviewResponse = {
  request: {
    id: number
    amount: string
    currency: string
    status: string
    expense_id: number | null
    expense_date: string | null
    card_label: string
    vendor: string
    payment_purpose: string
    category: string
    description: string
  }
  options: {
    payment_purposes: Array<{ name: string; category: string }>
    attachment_limits: CardAutoReviewAttachmentLimits
  }
  attachments: CardAutoReviewAttachment[]
  reviewed_by_name: string
  reviewed_at: string | null
  comments: CardAutoReviewComment[]
}

export type CardAutoReviewDto = {
  payment_purpose?: string
  comment?: string
  confirm?: boolean
}

const reviewUrl = (requestId: number) => `/api/requests/${requestId}/card-auto-review/`

async function readReview(res: Response): Promise<CardAutoReviewResponse> {
  if (res.status === 403) throw new Error('Нет доступа к этой автозаявке')
  if (res.status === 404) throw new Error('Автозаявка не найдена')
  if (!res.ok) throw new Error(await parseErrorBody(res))
  const json = (await res.json().catch(() => null)) as CardAutoReviewResponse | null
  if (!json) throw new Error('Пустой ответ от сервера')
  return json
}

export async function getCardAutoReview(requestId: number): Promise<CardAutoReviewResponse> {
  return readReview(await apiFetch(reviewUrl(requestId)))
}

export async function submitCardAutoReview(requestId: number, dto: CardAutoReviewDto): Promise<CardAutoReviewResponse> {
  return readReview(
    await apiFetch(reviewUrl(requestId), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(dto),
    }),
  )
}

export async function uploadCardAutoReviewAttachment(requestId: number, file: File): Promise<CardAutoReviewResponse> {
  const body = new FormData()
  body.append('file', file)
  return readReview(await apiFetch(`${reviewUrl(requestId)}attachments/`, { method: 'POST', body }))
}

export async function deleteCardAutoReviewAttachment(
  requestId: number,
  attachmentId: number,
): Promise<CardAutoReviewResponse> {
  return readReview(await apiFetch(`${reviewUrl(requestId)}attachments/${attachmentId}/`, { method: 'DELETE' }))
}
