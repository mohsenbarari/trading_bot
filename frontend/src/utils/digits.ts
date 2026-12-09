/**
 * Digit normalization for public auth entry points.
 *
 * Persian (`۰-۹`, U+06F0–U+06F9) and Arabic-Indic (`٠-٩`, U+0660–U+0669)
 * digits are how most Iranian keyboards and SMS clients render numbers, while
 * every OTP/mobile endpoint only accepts ASCII `0-9`. Normalizing at the input
 * boundary keeps validation, masking, and payloads identical for both scripts
 * without ever rewriting unrelated characters (letters, spaces, `+`, `-`).
 */

const ASCII_ZERO = 0x30
const PERSIAN_ZERO = 0x06f0
const PERSIAN_NINE = 0x06f9
const ARABIC_INDIC_ZERO = 0x0660
const ARABIC_INDIC_NINE = 0x0669

/** Converts Persian and Arabic-Indic digits to ASCII and keeps every other character. */
export function normalizeAsciiDigits(input: string): string {
  if (!input) return ''
  let normalized = ''
  for (const character of input) {
    const codePoint = character.codePointAt(0) ?? 0
    if (codePoint >= PERSIAN_ZERO && codePoint <= PERSIAN_NINE) {
      normalized += String.fromCharCode(ASCII_ZERO + (codePoint - PERSIAN_ZERO))
      continue
    }
    if (codePoint >= ARABIC_INDIC_ZERO && codePoint <= ARABIC_INDIC_NINE) {
      normalized += String.fromCharCode(ASCII_ZERO + (codePoint - ARABIC_INDIC_ZERO))
      continue
    }
    normalized += character
  }
  return normalized
}

/**
 * Normalizes scripts first, then keeps ASCII digits only (dropping spaces,
 * separators, and letters) and optionally slices to `maxLength`.
 */
export function extractAsciiDigits(input: string, maxLength?: number): string {
  const digits = normalizeAsciiDigits(input).replace(/\D/gu, '')
  if (typeof maxLength !== 'number' || !Number.isFinite(maxLength)) return digits
  const limit = Math.max(0, Math.floor(maxLength))
  return digits.slice(0, limit)
}
