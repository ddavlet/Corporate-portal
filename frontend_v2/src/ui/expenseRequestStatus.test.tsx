import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { renderExpenseRequestStatusTag } from './expenseRequestStatus'

describe('renderExpenseRequestStatusTag', () => {
  it('показывает «Комиссия банка» для bank_fee', () => {
    render(renderExpenseRequestStatusTag({ request_required: false, expense_class: 'bank_fee' }))
    expect(screen.getByText('Комиссия банка')).toBeInTheDocument()
  })
  it('показывает «Перевод между своими» для own_transfer', () => {
    render(renderExpenseRequestStatusTag({ request_required: false, expense_class: 'own_transfer' }))
    expect(screen.getByText('Перевод между своими')).toBeInTheDocument()
  })
  it('без expense_class — «Заявка не обязательна»', () => {
    render(renderExpenseRequestStatusTag({ request_required: false }))
    expect(screen.getByText('Заявка не обязательна')).toBeInTheDocument()
  })
  it('обязательна и не оплачена — «Без заявки (обязательна)»', () => {
    render(renderExpenseRequestStatusTag({ request_required: true, has_paid_request: false, expense_class: 'request_required' }))
    expect(screen.getByText('Без заявки (обязательна)')).toBeInTheDocument()
  })
  it('bank_fee при required=true — прежний тег', () => {
    render(renderExpenseRequestStatusTag({ request_required: true, has_paid_request: false, expense_class: 'bank_fee' }))
    expect(screen.getByText('Без заявки (обязательна)')).toBeInTheDocument()
    expect(screen.queryByText('Комиссия банка')).toBeNull()
  })
  it('оплачено — «Заявка оплачена»', () => {
    render(renderExpenseRequestStatusTag({ request_required: true, has_paid_request: true }))
    expect(screen.getByText('Заявка оплачена')).toBeInTheDocument()
  })
})
