import { useRef, useState } from 'react'
import { Alert, Button, List, Popconfirm, Typography, message } from 'antd'
import { DeleteOutlined, FileOutlined, PaperClipOutlined } from '@ant-design/icons'
import {
  deleteCardAutoReviewAttachment,
  uploadCardAutoReviewAttachment,
  type CardAutoReviewAttachment,
  type CardAutoReviewAttachmentLimits,
  type CardAutoReviewResponse,
} from '../../lib/cardAutoRequestApi'

type Props = {
  requestId: number
  attachments: CardAutoReviewAttachment[]
  limits: CardAutoReviewAttachmentLimits
  onChange: (next: CardAutoReviewResponse) => void
}

function formatSize(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} МБ`
  return `${Math.max(1, Math.round(bytes / 1024))} КБ`
}

/** Checks the backend limits before sending, so a wrong file fails fast on a slow mobile connection. */
function localError(file: File, limits: CardAutoReviewAttachmentLimits): string | null {
  const ext = file.name.includes('.') ? file.name.split('.').pop()!.toLowerCase() : ''
  if (!limits.extensions.includes(ext)) return `Этот тип файла нельзя приложить. Можно: ${limits.extensions.join(', ')}`
  if (file.size > limits.max_size_bytes) return `Файл больше ${formatSize(limits.max_size_bytes)}`
  return null
}

/** Attachments of an auto-created card request in the Mini App: camera, gallery or files. */
export function CardAutoReviewAttachmentsWidget({ requestId, attachments, limits, onChange }: Props) {
  const inputRef = useRef<HTMLInputElement>(null)
  const [busy, setBusy] = useState<'upload' | number | null>(null)
  const [error, setError] = useState<string | null>(null)
  const isFull = attachments.length >= limits.max_files

  const upload = async (file: File) => {
    const problem = localError(file, limits)
    if (problem) {
      setError(problem)
      return
    }
    setBusy('upload')
    setError(null)
    try {
      onChange(await uploadCardAutoReviewAttachment(requestId, file))
      message.success('Файл добавлен')
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Не удалось загрузить файл')
    } finally {
      setBusy(null)
    }
  }

  const remove = async (attachmentId: number) => {
    setBusy(attachmentId)
    setError(null)
    try {
      onChange(await deleteCardAutoReviewAttachment(requestId, attachmentId))
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Не удалось удалить файл')
    } finally {
      setBusy(null)
    }
  }

  return (
    <div>
      <Typography.Text strong>Вложения</Typography.Text>
      <Typography.Text type="secondary" style={{ marginLeft: 8 }}>
        {attachments.length} из {limits.max_files}
      </Typography.Text>
      {error ? <Alert type="error" showIcon message={error} style={{ margin: '8px 0' }} /> : null}
      {attachments.length > 0 ? (
        <List
          size="small"
          style={{ margin: '6px 0' }}
          dataSource={attachments}
          renderItem={(item) => (
            <List.Item
              key={item.id}
              actions={
                item.can_delete
                  ? [
                      <Popconfirm
                        key="delete"
                        title="Удалить файл?"
                        okText="Удалить"
                        cancelText="Отмена"
                        onConfirm={() => void remove(item.id)}
                      >
                        <Button
                          type="text"
                          danger
                          size="small"
                          aria-label={`Удалить ${item.file_name}`}
                          icon={<DeleteOutlined />}
                          loading={busy === item.id}
                        />
                      </Popconfirm>,
                    ]
                  : []
              }
            >
              <List.Item.Meta
                avatar={<FileOutlined />}
                title={<Typography.Text ellipsis>{item.file_name}</Typography.Text>}
                description={`${item.created_by_full_name || 'Пользователь'} · ${formatSize(item.size_bytes)}`}
              />
            </List.Item>
          )}
        />
      ) : null}
      <input
        ref={inputRef}
        type="file"
        hidden
        data-testid="card-auto-review-file-input"
        accept={limits.extensions.map((e) => `.${e}`).join(',')}
        onChange={(e) => {
          const file = e.target.files?.[0]
          e.target.value = ''
          if (file) void upload(file)
        }}
      />
      {isFull ? null : (
        <Button
          block
          icon={<PaperClipOutlined />}
          style={{ marginTop: 6 }}
          loading={busy === 'upload'}
          onClick={() => inputRef.current?.click()}
        >
          Сфотографировать или выбрать файл
        </Button>
      )}
      <Typography.Paragraph type="secondary" style={{ fontSize: 12, margin: '4px 0 0' }}>
        {limits.extensions.join(', ').toUpperCase()} · до {formatSize(limits.max_size_bytes)} · не больше{' '}
        {limits.max_files} файлов
      </Typography.Paragraph>
    </div>
  )
}
