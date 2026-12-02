import { Tag, Tooltip } from 'antd'
import type { BankExpenseClass } from '../lib/api'

export type ExpenseRequestStatusInput = {
  request_required?: boolean
  has_paid_request?: boolean
  expense_class?: BankExpenseClass | null
}

export const BANK_EXPENSE_CLASS_LABELS: Partial<Record<BankExpenseClass, string>> = {
  bank_fee: 'Комиссия банка',
  own_transfer: 'Перевод между своими',
}

export function shouldHighlightMissingRequiredRequest(input: ExpenseRequestStatusInput): boolean {
  return input.request_required === true && input.has_paid_request === false
}

export function renderExpenseRequestStatusTag(input: ExpenseRequestStatusInput) {
  if (input.request_required !== true) {
    const classLabel = input.expense_class ? BANK_EXPENSE_CLASS_LABELS[input.expense_class] : undefined
    return <Tag>{classLabel ?? 'Заявка не обязательна'}</Tag>
  }
  if (input.has_paid_request === false) {
    return (
      <Tooltip title="По этому расходу заявка обязательна, но оплаченная заявка не найдена.">
        <Tag color="gold">Без заявки (обязательна)</Tag>
      </Tooltip>
    )
  }
  return <Tag color="success">Заявка оплачена</Tag>
}
