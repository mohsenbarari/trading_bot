import { normalizeAsciiDigits } from './digits'

export const THOUSAND_TOMAN = 1_000
export const MAX_COMMISSION_TOMAN = 500_000_000
export const MAX_COMMISSION_THOUSAND_TOMAN = 500_000

/**
 * Converts an exact Toman amount into the thousand-Toman input string used by
 * commission fields. Returns a plain decimal string with no trailing zeros.
 */
export function tomanToThousandInput(toman: number | null | undefined): string {
  if (toman === null || toman === undefined) return ''
  if (typeof toman !== 'number' || !Number.isFinite(toman)) return ''
  const truncated = Math.trunc(toman)
  if (truncated === 0) return '0'
  const sign = truncated < 0 ? '-' : ''
  const absolute = Math.abs(truncated)
  const whole = Math.floor(absolute / THOUSAND_TOMAN)
  const remainder = absolute % THOUSAND_TOMAN
  if (remainder === 0) return `${sign}${whole}`
  const fraction = String(remainder).padStart(3, '0').replace(/0+$/, '')
  return `${sign}${whole}.${fraction}`
}

/**
 * Parses a thousand-Toman input (Persian/Arabic digits allowed) into an exact
 * integer Toman amount using string arithmetic to avoid floating-point drift.
 */
export function parseThousandTomanInput(
  raw: string,
): { toman: number | null; error: string | null } {
  const normalized = normalizeAsciiDigits(String(raw ?? ''))
    .replace(/[\s,_٬،]/g, '')
    .replace(/٫/g, '.')
    .trim()
  if (!normalized) return { toman: null, error: null }
  if (normalized.startsWith('-')) {
    return { toman: null, error: 'مبلغ نمی‌تواند منفی باشد.' }
  }
  const match = /^(\d*)(?:\.(\d*))?$/.exec(normalized)
  if (!match || (!match[1] && !match[2])) {
    return {
      toman: null,
      error: 'فقط عدد نامنفی با حداکثر ۳ رقم اعشار مجاز است.',
    }
  }
  const wholePart = match[1] || '0'
  const fractionPart = match[2] ?? ''
  if (fractionPart.length > 3) {
    return { toman: null, error: 'حداکثر ۳ رقم اعشار مجاز است.' }
  }
  const whole = Number(wholePart)
  if (!Number.isFinite(whole) || whole > MAX_COMMISSION_THOUSAND_TOMAN) {
    return { toman: null, error: 'مقدار باید بین ۰ تا ۵۰۰٬۰۰۰٬۰۰۰ تومان باشد.' }
  }
  const fraction = fractionPart.padEnd(3, '0')
  const toman = whole * THOUSAND_TOMAN + Number(fraction)
  if (!Number.isSafeInteger(toman) || toman < 0 || toman > MAX_COMMISSION_TOMAN) {
    return { toman: null, error: 'مقدار باید بین ۰ تا ۵۰۰٬۰۰۰٬۰۰۰ تومان باشد.' }
  }
  return { toman, error: null }
}

/** Formats an exact integer Toman amount for display in Persian. */
export function formatExactToman(toman: number | null | undefined): string {
  if (toman === null || toman === undefined) return ''
  if (typeof toman !== 'number' || !Number.isFinite(toman)) return ''
  const truncated = Math.trunc(toman)
  return `${truncated.toLocaleString('fa-IR')} تومان`
}
