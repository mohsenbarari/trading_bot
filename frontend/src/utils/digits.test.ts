import { describe, expect, it } from 'vitest'
import { extractAsciiDigits, normalizeAsciiDigits } from './digits'

describe('normalizeAsciiDigits', () => {
  it('converts Persian digits to ASCII', () => {
    expect(normalizeAsciiDigits('۰۱۲۳۴۵۶۷۸۹')).toBe('0123456789')
  })

  it('converts Arabic-Indic digits to ASCII', () => {
    expect(normalizeAsciiDigits('٠١٢٣٤٥٦٧٨٩')).toBe('0123456789')
  })

  it('leaves unrelated characters untouched', () => {
    expect(normalizeAsciiDigits('+۹۸ (۱۲) ۳۴-۵۶')).toBe('+98 (12) 34-56')
    expect(normalizeAsciiDigits('سلام ۱۲۳')).toBe('سلام 123')
  })

  it('keeps pure ASCII input byte identical and tolerates empty input', () => {
    expect(normalizeAsciiDigits('09123456789')).toBe('09123456789')
    expect(normalizeAsciiDigits('')).toBe('')
  })
})

describe('extractAsciiDigits', () => {
  it('normalizes a mixed-script phone number and strips formatting', () => {
    expect(extractAsciiDigits('۰۹۱۲ ۳۴۵ ۶۷۸۹')).toBe('09123456789')
    expect(extractAsciiDigits('٠٩١٢-٣٤٥-٦٧٨٩')).toBe('09123456789')
  })

  it('produces the same value for both digit scripts and ASCII digits', () => {
    const ascii = extractAsciiDigits('12345')
    expect(extractAsciiDigits('۱۲۳۴۵')).toBe(ascii)
    expect(extractAsciiDigits('١٢٣٤٥')).toBe(ascii)
  })

  it('drops every non-digit character', () => {
    expect(extractAsciiDigits('12a4۵!')).toBe('1245')
    expect(extractAsciiDigits('')).toBe('')
  })

  it('slices to maxLength when provided', () => {
    expect(extractAsciiDigits('۱۲۳۴۵۶۷', 5)).toBe('12345')
    expect(extractAsciiDigits('1234567890', 10)).toBe('1234567890')
    expect(extractAsciiDigits('123', 0)).toBe('')
    expect(extractAsciiDigits('12345')).toBe('12345')
  })
})
