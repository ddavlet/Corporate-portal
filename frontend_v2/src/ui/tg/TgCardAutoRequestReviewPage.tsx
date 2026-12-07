import { useCallback, useEffect, useState } from 'react'
import { Alert, Button, Card, Empty, Input, List, Select, Space, Spin, Tag, Typography, message } from 'antd'
import { useSearchParams } from 'react-router-dom'
import {
  getCardAutoReview,
  submitCardAutoReview,
  type CardAutoReviewDto,
  type CardAutoReviewResponse,
} from '../../lib/cardAutoRequestApi'

const COMMENT_MAX_LENGTH = 4000
const NOTHING_TO_SAVE = 'Измените поставщика или назначение, либо добавьте комментарий'

const dateTimeFormatter = new Intl.DateTimeFormat('ru-RU', {
  day: '2-digit',
  month: '2-digit',
  year: 'numeric',
  hour: '2-digit',
  minute: '2-digit',
  timeZone: 'Asia/Tashkent',
})

function formatDateTime(value?: string | null): string {
  if (!value) return ''
  const d = new Date(value)
  return Number.isNaN(d.getTime()) ? '' : dateTimeFormatter.format(d)
}

function formatDate(value?: string | null): string {
  if (!value) return '—'
  const [y, m, d] = value.split('-')
  return y && m && d ? `${d}.${m}.${y}` : value
}

function formatAmount(value: string, currency: string): string {
  const n = Number(value)
  const text = Number.isFinite(n) ? n.toLocaleString('ru-RU', { maximumFractionDigits: 2 }) : value
  return `${text} ${currency}`
}

/** Mini App screen for an auto-created card request: fix vendor / payment purpose, comment, confirm. */
export function TgCardAutoRequestReviewPage() {
  const [searchParams] = useSearchParams()
  const requestId = Number(searchParams.get('request_id') || 0)
  const isRequestValid = Number.isInteger(requestId) && requestId > 0

  const [data, setData] = useState<CardAutoReviewResponse | null>(null)
  const [loading, setLoading] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [vendorId, setVendorId] = useState<number | null>(null)
  const [purpose, setPurpose] = useState('')
  const [comment, setComment] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [saving, setSaving] = useState<'save' | 'confirm' | null>(null)

  const apply = useCallback((next: CardAutoReviewResponse) => {
    setData(next)
    setVendorId(next.request.vendor_ref_id)
    setPurpose(next.request.payment_purpose)
  }, [])

  useEffect(() => {
    window.Telegram?.WebApp?.ready?.()
    if (!isRequestValid) return
    let cancelled = false
    setLoading(true)
    setLoadError(null)
    getCardAutoReview(requestId)
      .then((res) => {
        if (!cancelled) apply(res)
      })
      .catch((e: unknown) => {
        if (!cancelled) setLoadError(e instanceof Error ? e.message : 'Не удалось загрузить заявку')
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [apply, isRequestValid, requestId])

  const send = async (kind: 'save' | 'confirm') => {
    if (!data) return
    const dto: CardAutoReviewDto = {}
    if (kind === 'confirm') {
      dto.confirm = true
    } else {
      if (vendorId !== data.request.vendor_ref_id) dto.vendor_ref_id = vendorId
      if (purpose && purpose !== data.request.payment_purpose) dto.payment_purpose = purpose
    }
    const trimmed = comment.trim()
    if (trimmed) dto.comment = trimmed
    if (Object.keys(dto).length === 0) {
      setError(NOTHING_TO_SAVE)
      return
    }
    setSaving(kind)
    setError(null)
    try {
      apply(await submitCardAutoReview(requestId, dto))
      setComment('')
      message.success(kind === 'confirm' ? 'Отмечено как проверенное' : 'Сохранено')
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Не удалось сохранить')
    } finally {
      setSaving(null)
    }
  }

  if (!isRequestValid) {
    return (
      <div className="tg-create-page">
        <Alert type="warning" showIcon message="Откройте эту страницу кнопкой «Проверить заявку» в сообщении бота." />
      </div>
    )
  }

  if (loading) {
    return (
      <div className="tg-create-page" style={{ textAlign: 'center', padding: 24 }}>
        <Spin />
      </div>
    )
  }

  if (loadError || !data) {
    return (
      <div className="tg-create-page">
        <Alert type="error" showIcon message={loadError || 'Заявка не загружена'} />
      </div>
    )
  }

  const r = data.request
  return (
    <div className="tg-create-page">
      <Card className="tg-create-card" bordered>
        <Space style={{ width: '100%', justifyContent: 'space-between' }} align="start">
          <Typography.Title level={4} style={{ margin: 0 }}>
            Автозаявка № {r.id}
          </Typography.Title>
          <Tag color="green">Оплачено</Tag>
        </Space>
        <Typography.Paragraph type="secondary" style={{ margin: '4px 0 0' }}>
          {formatAmount(r.amount, r.currency)} · {formatDate(r.expense_date)}
          {r.card_label ? ` · ${r.card_label}` : ''}
        </Typography.Paragraph>
        {r.description ? (
          <Typography.Paragraph type="secondary" ellipsis={{ rows: 2, expandable: true }} style={{ margin: '4px 0 0' }}>
            {r.description}
          </Typography.Paragraph>
        ) : null}
        {data.reviewed_by_name ? (
          <Alert
            type="success"
            showIcon
            style={{ marginTop: 12 }}
            message={`Проверено: ${data.reviewed_by_name}${data.reviewed_at ? `, ${formatDateTime(data.reviewed_at)}` : ''}`}
          />
        ) : null}
      </Card>

      <Card className="tg-create-card" bordered style={{ marginTop: 12 }}>
        {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 12 }} /> : null}
        <Typography.Text strong>Поставщик</Typography.Text>
        <Select
          aria-label="Поставщик"
          style={{ width: '100%', margin: '6px 0 12px' }}
          allowClear
          showSearch
          optionFilterProp="label"
          placeholder="Не указан"
          value={vendorId ?? undefined}
          onChange={(v) => {
            setVendorId(v ?? null)
            setError(null)
          }}
          options={data.options.vendors.map((v) => ({ value: v.id, label: v.name }))}
        />
        <Typography.Text strong>Назначение платежа</Typography.Text>
        <Select
          aria-label="Назначение платежа"
          style={{ width: '100%', margin: '6px 0 12px' }}
          showSearch
          value={purpose || undefined}
          onChange={(v) => {
            setPurpose(v)
            setError(null)
          }}
          options={data.options.payment_purposes.map((p) => ({ value: p.name, label: p.name }))}
        />
        <Typography.Text strong>Комментарий</Typography.Text>
        <Input.TextArea
          style={{ marginTop: 6 }}
          rows={3}
          value={comment}
          maxLength={COMMENT_MAX_LENGTH}
          onChange={(e) => {
            setComment(e.target.value)
            setError(null)
          }}
          placeholder="Добавьте комментарий"
        />
        <Space direction="vertical" style={{ width: '100%', marginTop: 12 }}>
          <Button type="primary" block loading={saving === 'save'} onClick={() => void send('save')}>
            Сохранить
          </Button>
          <Button block loading={saving === 'confirm'} onClick={() => void send('confirm')}>
            Всё верно
          </Button>
        </Space>
      </Card>

      <Card className="tg-create-card" bordered style={{ marginTop: 12 }}>
        <Typography.Text strong>Комментарии</Typography.Text>
        {data.comments.length === 0 ? (
          <Empty description="Пока нет комментариев" />
        ) : (
          <List
            dataSource={data.comments}
            renderItem={(item) => (
              <List.Item key={item.id}>
                <List.Item.Meta
                  title={
                    <span>
                      <Typography.Text strong>{item.created_by_full_name || 'Пользователь'}</Typography.Text>
                      <Typography.Text type="secondary" style={{ marginLeft: 8, fontWeight: 400 }}>
                        {formatDateTime(item.created_at)}
                      </Typography.Text>
                    </span>
                  }
                  description={
                    <Typography.Paragraph style={{ whiteSpace: 'pre-wrap', marginBottom: 0 }}>{item.body}</Typography.Paragraph>
                  }
                />
              </List.Item>
            )}
          />
        )}
      </Card>
    </div>
  )
}
