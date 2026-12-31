export type SettlementType = 'cash' | 'tomorrow' | 'day_after_tomorrow'

export function normalizeSettlementType(value: unknown): SettlementType {
  if (value === 'day_after_tomorrow') return 'day_after_tomorrow'
  if (value === 'tomorrow') return 'tomorrow'
  return 'cash'
}

export function offerSettlementLabel(value: unknown): string {
  const normalized = normalizeSettlementType(value)
  if (normalized === 'day_after_tomorrow') return 'پس‌فردا ⚠️'
  if (normalized === 'tomorrow') return 'فردا 📆'
  return 'نقد حاضر ☀️'
}

export function tradeSettlementLabel(value: unknown): string {
  const normalized = normalizeSettlementType(value)
  if (normalized === 'day_after_tomorrow') return 'پس‌فردایی'
  if (normalized === 'tomorrow') return 'فردایی'
  return 'نقد حاضر'
}

export function offerDraftPrefix(tradeType: 'buy' | 'sell', settlementType: unknown): string {
  const tradeLabel = tradeType === 'buy' ? 'خ' : 'ف'
  const normalized = normalizeSettlementType(settlementType)
  if (normalized === 'day_after_tomorrow') return `${tradeLabel} پس`
  if (normalized === 'tomorrow') return `${tradeLabel} ف`
  return `${tradeLabel} نقد`
}
