/** Persian/Arabic-aware number, price and countdown formatting helpers. */

const PERSIAN_ZERO = 0x06f0
const PERSIAN_NINE = 0x06f9
const ARABIC_ZERO = 0x0660
const ARABIC_NINE = 0x0669
const ARABIC_DECIMAL_SEPARATOR = '\u066b'
const ARABIC_THOUSANDS_SEPARATOR = '\u066c'

const tomanFormatter = new Intl.NumberFormat('fa-IR', { maximumFractionDigits: 0 })
const quantityFormatter = new Intl.NumberFormat('fa-IR', { maximumFractionDigits: 3 })
const percentFormatter = new Intl.NumberFormat('fa-IR', { maximumFractionDigits: 2 })
const dateTimeFormatter = new Intl.DateTimeFormat('fa-IR', {
  dateStyle: 'short',
  timeStyle: 'short',
})

export const MAX_STOREFRONT_TEXT_LENGTH = 1000
export const MAX_CUSTOMER_NOTE_LENGTH = 300

function digitsToAscii(input: string): string {
  let output = ''
  for (const character of input) {
    const codePoint = character.codePointAt(0) ?? 0
    if (codePoint >= PERSIAN_ZERO && codePoint <= PERSIAN_NINE) {
      output += String(codePoint - PERSIAN_ZERO)
    } else if (codePoint >= ARABIC_ZERO && codePoint <= ARABIC_NINE) {
      output += String(codePoint - ARABIC_ZERO)
    } else if (character === ARABIC_DECIMAL_SEPARATOR) {
      output += '.'
    } else if (character === ARABIC_THOUSANDS_SEPARATOR) {
      output += ''
    } else {
      output += character
    }
  }
  return output
}

export function normalizeAsciiDigits(input: string): string {
  if (typeof input !== 'string' || input.length === 0) return ''
  return digitsToAscii(input)
}

export function formatToman(amount: number | null | undefined): string {
  if (amount === null || amount === undefined || !Number.isFinite(amount)) {
    return 'ناموجود'
  }
  return `${tomanFormatter.format(Math.round(amount))} تومان`
}

export function formatQuantity(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—'
  return quantityFormatter.format(value)
}

export function formatPercent(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—'
  return `${percentFormatter.format(value)}٪`
}

export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const parsed = new Date(iso)
  if (Number.isNaN(parsed.getTime())) return '—'
  try {
    return dateTimeFormatter.format(parsed)
  } catch {
    return '—'
  }
}

function padTwo(value: number): string {
  return value < 10 ? `0${value}` : String(value)
}

const PERSIAN_DIGITS = '۰۱۲۳۴۵۶۷۸۹'

export function toPersianDigits(value: string): string {
  return value.replace(/\d/g, (digit) => PERSIAN_DIGITS[Number(digit)] ?? digit)
}

export function normalizeIranMobileInput(raw: string): string {
  let digits = normalizeAsciiDigits(raw).replace(/[\s().-]+/g, '').trim()
  if (digits.startsWith('+98')) {
    digits = `0${digits.slice(3)}`
  } else if (digits.startsWith('0098')) {
    digits = `0${digits.slice(4)}`
  } else if (digits.startsWith('98') && digits.length === 12) {
    digits = `0${digits.slice(2)}`
  } else if (digits.startsWith('9') && digits.length === 10) {
    digits = `0${digits}`
  }
  return digits
}

export interface CountdownResult {
  remainingSeconds: number
  label: string
  expired: boolean
}

export function formatCountdown(
  expiresAtIso: string | null | undefined,
  nowMs: number,
): CountdownResult {
  if (!expiresAtIso) {
    return { remainingSeconds: 0, label: '—', expired: true }
  }
  const expiresAt = new Date(expiresAtIso)
  if (Number.isNaN(expiresAt.getTime()) || !Number.isFinite(nowMs)) {
    return { remainingSeconds: 0, label: '—', expired: true }
  }
  const remainingMs = expiresAt.getTime() - nowMs
  if (remainingMs <= 0) {
    return { remainingSeconds: 0, label: '۰۰:۰۰', expired: true }
  }
  const remainingSeconds = Math.ceil(remainingMs / 1000)
  const minutes = Math.floor(remainingSeconds / 60)
  const seconds = remainingSeconds % 60
  return {
    remainingSeconds,
    label: `${toPersianDigits(padTwo(minutes))}:${toPersianDigits(padTwo(seconds))}`,
    expired: false,
  }
}

export function isValidStorefrontText(
  text: string,
  maxLength: number = MAX_STOREFRONT_TEXT_LENGTH,
): boolean {
  if (typeof text !== 'string') return false
  const trimmed = text.trim()
  if (trimmed.length === 0) return false
  if (trimmed.length > maxLength) return false
  return !trimmed.includes('<') && !trimmed.includes('>')
}

export function isValidCustomerNote(note: string): boolean {
  if (typeof note !== 'string') return false
  const trimmed = note.trim()
  if (trimmed.length === 0) return true
  return isValidStorefrontText(trimmed, MAX_CUSTOMER_NOTE_LENGTH)
}

const QUANTITY_PATTERN = /^(?:\d+(?:\.\d*)?|\.\d+)$/

/** Return true if a valid decimal quantity string has more than `maxDecimals` decimal places. */
export function hasExcessQuantityDecimals(raw: string, maxDecimals = 3): boolean {
  const normalized = normalizeAsciiDigits(raw).replace(/\s+/g, '').replace(/,/g, '')
  if (!QUANTITY_PATTERN.test(normalized)) return false
  const dot = normalized.indexOf('.')
  if (dot < 0) return false
  return normalized.slice(dot + 1).length > maxDecimals
}

/** Parse a normalized ASCII decimal from Persian/Arabic user input. */
export function parseQuantityInput(raw: string): number | null {
  const normalized = normalizeAsciiDigits(raw).replace(/\s+/g, '').replace(/,/g, '')
  if (!normalized || normalized === '.' || !QUANTITY_PATTERN.test(normalized)) return null
  const value = Number(normalized)
  if (!Number.isFinite(value) || value <= 0) return null
  return value
}
