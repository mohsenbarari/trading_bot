import { describe, expect, it } from 'vitest'
import {
  formatCountdown,
  formatQuantity,
  formatToman,
  hasExcessQuantityDecimals,
  isValidCustomerNote,
  isValidStorefrontText,
  normalizeAsciiDigits,
  normalizeIranMobileInput,
  parseQuantityInput,
} from './format'

describe('normalizeAsciiDigits', () => {
  it('converts Persian and Arabic-Indic digits plus separators', () => {
    expect(normalizeAsciiDigits('۰۹۱۲۳۴۵۶۷۸۹')).toBe('09123456789')
    expect(normalizeAsciiDigits('٠٩١٢')).toBe('0912')
    expect(normalizeAsciiDigits('۱٫۲۵')).toBe('1.25')
    expect(normalizeAsciiDigits('۱٬۲۵۰')).toBe('1250')
    expect(normalizeAsciiDigits('')).toBe('')
  })

  it('normalizes Iranian mobile prefixes and separators', () => {
    expect(normalizeIranMobileInput('+98 912-345-6789')).toBe('09123456789')
    expect(normalizeIranMobileInput('۰۰۹۸۹۱۲۳۴۵۶۷۸۹')).toBe('09123456789')
    expect(normalizeIranMobileInput('9123456789')).toBe('09123456789')
  })
})

describe('formatting helpers', () => {
  it('formats Toman amounts and missing values', () => {
    expect(formatToman(10_000_000)).toContain('تومان')
    expect(formatToman(10_000_000)).not.toContain('10000000')
    expect(formatToman(null)).toBe('ناموجود')
    expect(formatToman(undefined)).toBe('ناموجود')
    expect(formatToman(Number.NaN)).toBe('ناموجود')
  })

  it('formats quantities and strictly sanitizes invalid input', () => {
    expect(formatQuantity(1.25)).toMatch(/[۰-۹]/)
    expect(formatQuantity(null)).toBe('—')
    expect(parseQuantityInput('۱٫۵')).toBe(1.5)
    expect(parseQuantityInput('0')).toBeNull()
    expect(parseQuantityInput('-5')).toBeNull()
    expect(parseQuantityInput('1abc5')).toBeNull()
    expect(parseQuantityInput('1.2.3')).toBeNull()
    expect(parseQuantityInput('')).toBeNull()
    expect(parseQuantityInput('abc')).toBeNull()
    expect(hasExcessQuantityDecimals('1.234')).toBe(false)
    expect(hasExcessQuantityDecimals('۱٫۲۳۴۵')).toBe(true)
  })
})

describe('formatCountdown', () => {
  const now = Date.parse('2026-12-14T12:00:00+00:00')

  it('returns remaining seconds and a Persian label', () => {
    const result = formatCountdown('2026-12-14T12:01:05+00:00', now)
    expect(result.remainingSeconds).toBe(65)
    expect(result.expired).toBe(false)
    expect(result.label).toBe('۰۱:۰۵')
  })

  it('marks past or invalid deadlines as expired', () => {
    expect(formatCountdown('2026-12-14T11:59:00+00:00', now)).toEqual({
      remainingSeconds: 0,
      label: '۰۰:۰۰',
      expired: true,
    })
    expect(formatCountdown(null, now).expired).toBe(true)
    expect(formatCountdown('not-a-date', now).expired).toBe(true)
  })
})

describe('storefront text validation', () => {
  it('rejects angle brackets, empty and over-long text', () => {
    expect(isValidStorefrontText('سلام')).toBe(true)
    expect(isValidStorefrontText('<script>')).toBe(false)
    expect(isValidStorefrontText('a > b')).toBe(false)
    expect(isValidStorefrontText('   ')).toBe(false)
    expect(isValidStorefrontText('x'.repeat(1001))).toBe(false)
    expect(isValidStorefrontText('x'.repeat(300), 300)).toBe(true)
  })

  it('validates optional customer notes with the 300 character limit', () => {
    expect(isValidCustomerNote('')).toBe(true)
    expect(isValidCustomerNote('یادداشت کوتاه')).toBe(true)
    expect(isValidCustomerNote('x'.repeat(301))).toBe(false)
    expect(isValidCustomerNote('note <b>')).toBe(false)
  })
})
