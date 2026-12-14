import { afterEach, describe, expect, it } from 'vitest'
import {
  applyStorefrontTheme,
  DEFAULT_PRIMARY_COLOR,
  mixHexColor,
  normalizeHexColor,
  pickContrastForeground,
  relativeLuminance,
} from './theme'

afterEach(() => {
  document.documentElement.removeAttribute('style')
  document.title = ''
  document.head.querySelectorAll('meta[name="theme-color"]').forEach((node) => node.remove())
})

describe('normalizeHexColor', () => {
  it('accepts strict six digit hex colors and normalizes case', () => {
    expect(normalizeHexColor('#8c5a00')).toBe('#8C5A00')
    expect(normalizeHexColor('  #FFD700 ')).toBe('#FFD700')
  })

  it('falls back for malformed, short or injected values', () => {
    expect(normalizeHexColor('#abc')).toBe(DEFAULT_PRIMARY_COLOR)
    expect(normalizeHexColor('red')).toBe(DEFAULT_PRIMARY_COLOR)
    expect(normalizeHexColor('javascript:alert(1)')).toBe(DEFAULT_PRIMARY_COLOR)
    expect(normalizeHexColor(null)).toBe(DEFAULT_PRIMARY_COLOR)
    expect(normalizeHexColor(undefined, '#123456')).toBe('#123456')
    expect(normalizeHexColor('bad', 'also-bad')).toBe(DEFAULT_PRIMARY_COLOR)
  })
})

describe('pickContrastForeground', () => {
  it('uses dark text on light gold/yellow primaries', () => {
    expect(pickContrastForeground('#FFD700')).toBe('#1F1B16')
    expect(pickContrastForeground('#FFFFFF')).toBe('#1F1B16')
    expect(pickContrastForeground('#FCF9F4')).toBe('#1F1B16')
  })

  it('uses white text on dark primaries', () => {
    expect(pickContrastForeground('#000000')).toBe('#FFFFFF')
    expect(pickContrastForeground('#1B5E20')).toBe('#FFFFFF')
  })

  it('computes W3C relative luminance monotonically', () => {
    expect(relativeLuminance('#000000')).toBeCloseTo(0, 6)
    expect(relativeLuminance('#FFFFFF')).toBeCloseTo(1, 6)
    expect(relativeLuminance('#808080')).toBeGreaterThan(0.15)
  })
})

describe('mixHexColor', () => {
  it('mixes toward white and black', () => {
    expect(mixHexColor('#8C5A00', '#FFFFFF', 1)).toBe('#FFFFFF')
    expect(mixHexColor('#8C5A00', '#000000', 1)).toBe('#000000')
    expect(mixHexColor('#8C5A00', '#FFFFFF', 0)).toBe('#8C5A00')
  })

  it('clamps ratios outside 0..1', () => {
    expect(mixHexColor('#8C5A00', '#FFFFFF', 4)).toBe('#FFFFFF')
    expect(mixHexColor('#8C5A00', '#FFFFFF', -2)).toBe('#8C5A00')
  })
})

describe('applyStorefrontTheme', () => {
  it('applies tenant CSS variables, document title and theme-color meta', () => {
    applyStorefrontTheme({ brand_name: 'طلای علی', primary_color: '#8c5a00' })

    const style = document.documentElement.style
    expect(style.getPropertyValue('--sf-primary')).toBe('#8C5A00')
    expect(style.getPropertyValue('--sf-on-primary')).toBe('#FFFFFF')
    expect(style.getPropertyValue('--sf-primary-soft')).toMatch(/^#[0-9A-F]{6}$/)
    expect(style.getPropertyValue('--sf-primary-border')).toMatch(/^#[0-9A-F]{6}$/)
    expect(style.getPropertyValue('--sf-primary-hover')).toMatch(/^#[0-9A-F]{6}$/)
    expect(document.title).toBe('طلای علی')

    const meta = document.head.querySelector('meta[name="theme-color"]')
    expect(meta?.getAttribute('content')).toBe('#8C5A00')
    expect(document.head.querySelectorAll('meta[name="theme-color"]').length).toBe(1)
  })

  it('keeps a single theme-color meta on repeated calls and falls back for blank brand', () => {
    applyStorefrontTheme({ brand_name: '', primary_color: 'not-a-color' })
    applyStorefrontTheme({ brand_name: '   ', primary_color: '#FFD700' })

    expect(document.head.querySelectorAll('meta[name="theme-color"]').length).toBe(1)
    const meta = document.head.querySelector('meta[name="theme-color"]')
    expect(meta?.getAttribute('content')).toBe('#FFD700')
    expect(document.title).toBe('تالاهاب')
    expect(document.documentElement.style.getPropertyValue('--sf-on-primary')).toBe(
      '#1F1B16',
    )
  })
})
