import { describe, expect, it } from 'vitest'
import {
  MAX_COMMISSION_THOUSAND_TOMAN,
  MAX_COMMISSION_TOMAN,
  THOUSAND_TOMAN,
  formatExactToman,
  parseThousandTomanInput,
  tomanToThousandInput,
} from './brokerCommissionUnit'

describe('brokerCommissionUnit constants', () => {
  it('exposes the thousand-Toman conversion and commission bounds', () => {
    expect(THOUSAND_TOMAN).toBe(1_000)
    expect(MAX_COMMISSION_TOMAN).toBe(500_000_000)
    expect(MAX_COMMISSION_THOUSAND_TOMAN).toBe(500_000)
  })
})

describe('tomanToThousandInput', () => {
  it('converts exact Toman to a plain thousand-Toman string', () => {
    expect(tomanToThousandInput(300_000)).toBe('300')
    expect(tomanToThousandInput(0)).toBe('0')
    expect(tomanToThousandInput(125_500)).toBe('125.5')
    expect(tomanToThousandInput(1_000)).toBe('1')
    expect(tomanToThousandInput(1)).toBe('0.001')
    expect(tomanToThousandInput(1_200)).toBe('1.2')
    expect(tomanToThousandInput(999)).toBe('0.999')
  })

  it('never emits trailing decimal zeros', () => {
    expect(tomanToThousandInput(300_000)).toBe('300')
    expect(tomanToThousandInput(300_000)).not.toContain('.')
    expect(tomanToThousandInput(125_000)).toBe('125')
  })

  it('returns an empty string for nullish and non-finite input', () => {
    expect(tomanToThousandInput(null)).toBe('')
    expect(tomanToThousandInput(undefined)).toBe('')
    expect(tomanToThousandInput(Number.NaN)).toBe('')
    expect(tomanToThousandInput(Number.POSITIVE_INFINITY)).toBe('')
  })
})

describe('parseThousandTomanInput', () => {
  it('parses ASCII and Persian digit inputs into exact Toman', () => {
    expect(parseThousandTomanInput('300')).toEqual({ toman: 300_000, error: null })
    expect(parseThousandTomanInput('۳۰۰')).toEqual({ toman: 300_000, error: null })
    expect(parseThousandTomanInput('٣٠٠')).toEqual({ toman: 300_000, error: null })
    expect(parseThousandTomanInput('125.5')).toEqual({ toman: 125_500, error: null })
    expect(parseThousandTomanInput('۱۲۵٫۵')).toEqual({ toman: 125_500, error: null })
    expect(parseThousandTomanInput('0')).toEqual({ toman: 0, error: null })
  })

  it('treats empty or whitespace-only input as no value and no error', () => {
    expect(parseThousandTomanInput('')).toEqual({ toman: null, error: null })
    expect(parseThousandTomanInput('   ')).toEqual({ toman: null, error: null })
    expect(parseThousandTomanInput('۰۰')).toEqual({ toman: 0, error: null })
  })

  it('strips thousands separators, spaces and underscores', () => {
    expect(parseThousandTomanInput('300,000')).toEqual({ toman: 300_000_000, error: null })
    expect(parseThousandTomanInput('۳۰۰٬۰۰۰')).toEqual({
      toman: 300_000_000,
      error: null,
    })
    expect(parseThousandTomanInput('1 250')).toEqual({ toman: 1_250_000, error: null })
    expect(parseThousandTomanInput('1_250')).toEqual({ toman: 1_250_000, error: null })
    expect(parseThousandTomanInput('1،250')).toEqual({ toman: 1_250_000, error: null })
  })

  it('converts without floating-point drift', () => {
    expect(parseThousandTomanInput('0.1')).toEqual({ toman: 100, error: null })
    expect(parseThousandTomanInput('1.005')).toEqual({ toman: 1_005, error: null })
    expect(parseThousandTomanInput('19.999')).toEqual({ toman: 19_999, error: null })
    expect(parseThousandTomanInput('0.001')).toEqual({ toman: 1, error: null })
    expect(parseThousandTomanInput('499999.999')).toEqual({
      toman: 499_999_999,
      error: null,
    })
  })

  it('accepts the exact maximum bound', () => {
    expect(parseThousandTomanInput('500000')).toEqual({
      toman: 500_000_000,
      error: null,
    })
  })

  it('rejects more than three decimal places', () => {
    const result = parseThousandTomanInput('1.2345')
    expect(result.toman).toBeNull()
    expect(result.error).toBeTruthy()
    expect(result.error).toContain('اعشار')
  })

  it('rejects negative values', () => {
    const result = parseThousandTomanInput('-5')
    expect(result.toman).toBeNull()
    expect(result.error).toBeTruthy()
    expect(result.error).toContain('منفی')
  })

  it('rejects non-numeric input', () => {
    const result = parseThousandTomanInput('abc')
    expect(result.toman).toBeNull()
    expect(result.error).toBeTruthy()
    expect(parseThousandTomanInput('.').error).toBeTruthy()
    expect(parseThousandTomanInput('12.3.4').error).toBeTruthy()
  })

  it('rejects amounts above the commission ceiling', () => {
    const overWhole = parseThousandTomanInput('500001')
    expect(overWhole.toman).toBeNull()
    expect(overWhole.error).toBeTruthy()
    expect(overWhole.error).toContain('۵۰۰')

    const overFraction = parseThousandTomanInput('500000.001')
    expect(overFraction.toman).toBeNull()
    expect(overFraction.error).toBeTruthy()

    const huge = parseThousandTomanInput('99999999999999999999')
    expect(huge.toman).toBeNull()
    expect(huge.error).toBeTruthy()
  })
})

describe('formatExactToman', () => {
  it('formats exact integer Toman with Persian grouping', () => {
    expect(formatExactToman(300_000)).toBe('۳۰۰٬۰۰۰ تومان')
    expect(formatExactToman(0)).toBe('۰ تومان')
    expect(formatExactToman(125_500)).toBe('۱۲۵٬۵۰۰ تومان')
  })

  it('returns an empty string for nullish input', () => {
    expect(formatExactToman(null)).toBe('')
    expect(formatExactToman(undefined)).toBe('')
  })

  it('truncates fractional Toman values consistently', () => {
    expect(formatExactToman(300_000.9)).toBe('۳۰۰٬۰۰۰ تومان')
  })
})

describe('round-trip formatting', () => {
  it('round-trips Toman -> thousand input -> Toman for boundary values', () => {
    const samples = [0, 1, 999, 1_000, 1_001, 125_500, 300_000, 499_999_999, 500_000_000]
    for (const toman of samples) {
      const input = tomanToThousandInput(toman)
      const parsed = parseThousandTomanInput(input)
      expect(parsed.error).toBeNull()
      expect(parsed.toman).toBe(toman)
    }
  })

  it('round-trips formatted Toman readouts for representative values', () => {
    expect(formatExactToman(parseThousandTomanInput(tomanToThousandInput(125_500)).toman)).toBe(
      '۱۲۵٬۵۰۰ تومان',
    )
    expect(formatExactToman(parseThousandTomanInput('۳۰۰').toman)).toBe('۳۰۰٬۰۰۰ تومان')
  })
})
