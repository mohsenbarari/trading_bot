import postcss from 'postcss'
import ts from 'typescript'

/**
 * Unified Material Design 3 (Gold) guard.
 *
 * Stage 1 replaces four competing visual dialects with a single M3 token
 * foundation, so this guard owns: the M3 stylesheets, the theme bootstrap,
 * the Tailwind v4 `@theme` repair, the zoom/`color-scheme` index.html
 * contract, and the 30-route registry integrity.
 */

export const M3_STYLE_PATHS = Object.freeze({
  tokens: 'src/styles/m3/tokens.css',
  typography: 'src/styles/m3/typography.css',
  motion: 'src/styles/m3/motion.css',
  surfaces: 'src/styles/m3/surfaces.css',
  overlays: 'src/styles/m3/overlays.css',
  components: 'src/styles/m3/components.css',
})

export const M3_REQUIRED_COLOR_ROLES = Object.freeze([
  '--md-sys-color-primary',
  '--md-sys-color-on-primary',
  '--md-sys-color-primary-container',
  '--md-sys-color-on-primary-container',
  '--md-sys-color-secondary',
  '--md-sys-color-on-secondary',
  '--md-sys-color-secondary-container',
  '--md-sys-color-on-secondary-container',
  '--md-sys-color-tertiary',
  '--md-sys-color-on-tertiary',
  '--md-sys-color-tertiary-container',
  '--md-sys-color-on-tertiary-container',
  '--md-sys-color-error',
  '--md-sys-color-on-error',
  '--md-sys-color-error-container',
  '--md-sys-color-on-error-container',
  '--md-sys-color-surface',
  '--md-sys-color-surface-dim',
  '--md-sys-color-surface-bright',
  '--md-sys-color-surface-container-lowest',
  '--md-sys-color-surface-container-low',
  '--md-sys-color-surface-container',
  '--md-sys-color-surface-container-high',
  '--md-sys-color-surface-container-highest',
  '--md-sys-color-on-surface',
  '--md-sys-color-on-surface-variant',
  '--md-sys-color-outline',
  '--md-sys-color-outline-variant',
  '--md-sys-color-scrim',
  '--md-sys-color-inverse-surface',
  '--md-sys-color-inverse-on-surface',
  '--md-sys-color-inverse-primary',
  '--md-sys-color-shadow',
])

export const M3_REQUIRED_EXT_TOKENS = Object.freeze([
  '--md-ext-color-success',
  '--md-ext-color-on-success',
  '--md-ext-color-success-container',
  '--md-ext-color-on-success-container',
  '--md-ext-color-warning',
  '--md-ext-color-on-warning',
  '--md-ext-color-warning-container',
  '--md-ext-color-on-warning-container',
  '--md-ext-color-info',
  '--md-ext-color-on-info',
  '--md-ext-color-info-container',
  '--md-ext-color-on-info-container',
  '--md-ext-trade-buy-bg',
  '--md-ext-trade-buy-text',
  '--md-ext-trade-buy-solid',
  '--md-ext-trade-buy-on-solid',
  '--md-ext-trade-buy-shadow',
  '--md-ext-trade-sell-bg',
  '--md-ext-trade-sell-text',
  '--md-ext-trade-sell-solid',
  '--md-ext-trade-sell-on-solid',
  '--md-ext-trade-sell-shadow',
  '--md-ext-settlement-cash-bg',
  '--md-ext-settlement-cash-text',
  '--md-ext-settlement-tomorrow-bg',
  '--md-ext-settlement-tomorrow-text',
  '--md-ext-market-open-bg',
  '--md-ext-market-open-text',
  '--md-ext-market-open-border',
  '--md-ext-market-closed-bg',
  '--md-ext-market-closed-text',
  '--md-ext-market-closed-border',
])

export const M3_REQUIRED_SHAPE_TOKENS = Object.freeze([
  '--md-sys-shape-corner-none',
  '--md-sys-shape-corner-extra-small',
  '--md-sys-shape-corner-small',
  '--md-sys-shape-corner-medium',
  '--md-sys-shape-corner-large',
  '--md-sys-shape-corner-extra-large',
  '--md-sys-shape-corner-full',
])

export const M3_REQUIRED_ELEVATION_TOKENS = Object.freeze([
  '--md-sys-elevation-level0',
  '--md-sys-elevation-level1',
  '--md-sys-elevation-level2',
  '--md-sys-elevation-level3',
  '--md-sys-elevation-level4',
  '--md-sys-elevation-level5',
])

export const M3_REQUIRED_STATE_TOKENS = Object.freeze([
  '--md-sys-state-hover-opacity',
  '--md-sys-state-focus-opacity',
  '--md-sys-state-pressed-opacity',
  '--md-sys-state-dragged-opacity',
])

export const M3_REQUIRED_Z_TOKENS = Object.freeze([
  '--md-sys-z-sticky',
  '--md-sys-z-nav',
  '--md-sys-z-fab',
  '--md-sys-z-menu',
  '--md-sys-z-sheet',
  '--md-sys-z-dialog',
  '--md-sys-z-overtime',
  '--md-sys-z-security',
  '--md-sys-z-snackbar',
])


export const M3_REQUIRED_TYPESCALE_TOKENS = Object.freeze([
  '--md-sys-typescale-font-family',
  '--md-sys-typescale-display-small-size',
  '--md-sys-typescale-display-small-line',
  '--md-sys-typescale-headline-large-size',
  '--md-sys-typescale-headline-large-line',
  '--md-sys-typescale-headline-medium-size',
  '--md-sys-typescale-headline-medium-line',
  '--md-sys-typescale-headline-small-size',
  '--md-sys-typescale-headline-small-line',
  '--md-sys-typescale-title-large-size',
  '--md-sys-typescale-title-large-line',
  '--md-sys-typescale-title-medium-size',
  '--md-sys-typescale-title-medium-line',
  '--md-sys-typescale-title-small-size',
  '--md-sys-typescale-title-small-line',
  '--md-sys-typescale-body-large-size',
  '--md-sys-typescale-body-large-line',
  '--md-sys-typescale-body-medium-size',
  '--md-sys-typescale-body-medium-line',
  '--md-sys-typescale-body-small-size',
  '--md-sys-typescale-body-small-line',
  '--md-sys-typescale-label-large-size',
  '--md-sys-typescale-label-large-line',
  '--md-sys-typescale-label-medium-size',
  '--md-sys-typescale-label-medium-line',
  '--md-sys-typescale-label-small-size',
  '--md-sys-typescale-label-small-line',
])

export const M3_REQUIRED_MOTION_TOKENS = Object.freeze([
  '--md-sys-motion-easing-emphasized',
  '--md-sys-motion-easing-emphasized-decelerate',
  '--md-sys-motion-easing-emphasized-accelerate',
  '--md-sys-motion-easing-standard',
  '--md-sys-motion-easing-standard-decelerate',
  '--md-sys-motion-easing-standard-accelerate',
  '--md-sys-motion-duration-short1',
  '--md-sys-motion-duration-short2',
  '--md-sys-motion-duration-short3',
  '--md-sys-motion-duration-short4',
  '--md-sys-motion-duration-medium1',
  '--md-sys-motion-duration-medium2',
  '--md-sys-motion-duration-medium3',
  '--md-sys-motion-duration-medium4',
  '--md-sys-motion-duration-long1',
  '--md-sys-motion-duration-long2',
])

export const M3_REQUIRED_TRANSITION_CLASSES = Object.freeze([
  '.m3-route-tab-enter-active',
  '.m3-route-tab-leave-to',
  '.m3-route-push-enter-from',
  '.m3-route-push-leave-to',
  '.m3-route-pop-enter-from',
  '.m3-route-pop-leave-to',
  '.m3-sheet-enter-from',
  '.m3-sheet-leave-to',
  '.m3-sheet-scrim-enter-from',
  '.m3-dialog-enter-from',
  '.m3-dialog-leave-to',
  '.m3-menu-enter-from',
  '.m3-menu-leave-to',
])

export const M3_REQUIRED_SURFACE_CLASSES = Object.freeze([
  '.m3-surface-0',
  '.m3-surface-1',
  '.m3-surface-2',
  '.m3-surface-3',
  '.m3-surface-4',
  '.m3-surface-5',
  '.m3-state-layer',
])

/** Every `--ds-*` name that must survive the M3 bridge in main.css. */
export const M3_REQUIRED_DS_COMPAT_TOKENS = Object.freeze([
  '--ds-primary-500',
  '--ds-primary-700',
  '--ds-on-primary',
  '--ds-on-danger',
  '--ds-text-primary',
  '--ds-text-secondary',
  '--ds-text-muted',
  '--ds-text-placeholder',
  '--ds-bg-page',
  '--ds-bg-card',
  '--ds-bg-inset',
  '--ds-bg-subtle',
  '--ds-bg-hover',
  '--ds-border-light',
  '--ds-border-medium',
  '--ds-border-strong',
  '--ds-native-grouped-bg',
  '--ds-native-hairline',
  '--ds-radius-md',
  '--ds-shadow-md',
  '--ds-focus-ring',
  '--ds-safe-area-top',
  '--ds-safe-area-bottom',
  '--ds-safe-area-left',
  '--ds-safe-area-right',
  '--ds-trade-buy-bg',
  '--ds-trade-buy-text',
  '--ds-trade-sell-bg',
  '--ds-trade-sell-text',
  '--ds-market-open-bg',
  '--ds-market-open-text',
  '--ds-market-closed-bg',
  '--ds-gradient-primary',
])

export const M3_REQUIRED_MAIN_CSS_IMPORTS = Object.freeze([
  '@import "tailwindcss";',
  '@import "../styles/m3/tokens.css";',
  '@import "../styles/m3/typography.css";',
  '@import "../styles/m3/motion.css";',
  '@import "../styles/m3/surfaces.css";',
  '@import "../styles/m3/overlays.css";',
  '@import "../styles/m3/components.css";',
])

/**
 * Overlay primitives that must keep a single M3 contract: translucent scrim,
 * tonal containers, level-3 elevation, the shared z-index scale and 48px hit
 * targets with `env(safe-area-inset-bottom)` padding.
 */
export const M3_REQUIRED_OVERLAY_SELECTORS = Object.freeze([
  '.ui-sheet-backdrop',
  '.ui-bottom-sheet',
  '.ui-bottom-sheet__handle',
  '.ui-bottom-sheet__header',
  '.ui-bottom-sheet__body',
  '.ui-bottom-sheet__actions',
  '.ui-dialog-backdrop',
  '.ui-confirm-dialog',
  '.ui-responsive-dialog',
  '.ui-action-overflow__menu',
])

export const M3_REQUIRED_OVERLAY_TOKENS = Object.freeze([
  'var(--md-sys-color-scrim)',
  'var(--md-sys-color-surface-container-high)',
  'var(--md-sys-shape-corner-extra-large)',
  'var(--md-sys-elevation-level3)',
  'var(--md-sys-z-sheet)',
  'var(--md-sys-z-dialog)',
  'var(--md-sys-z-menu)',
  'env(safe-area-inset-bottom',
])

/**
 * Shared component primitives upgraded to unified M3 in Stage 2B. Every entry
 * must stay styled from `components.css` so no legacy dialect can regress.
 */
export const M3_REQUIRED_COMPONENT_SELECTORS = Object.freeze([
  '.ui-button',
  '.ui-button--primary',
  '.ui-button--secondary',
  '.ui-button--ghost',
  '.ui-button--danger',
  '.ui-icon-button',
  '.ui-input',
  '.ui-select',
  '.ui-textarea',
  '.ui-search-field',
  '.ui-checkbox__box',
  '.ui-list-item',
  '.ui-tabs__tab',
  '.ui-disclosure__toggle',
  '.ui-section-card',
  '.ui-danger-zone',
  '.ui-status-badge',
  '.ui-toast',
  '.ui-page--compact',
  '.ui-page--standard',
  '.ui-page--wide',
])

export const M3_REQUIRED_COMPONENT_TOKENS = Object.freeze([
  'var(--md-sys-color-surface-container-lowest)',
  'var(--md-sys-color-surface-container-low)',
  'var(--md-sys-color-outline)',
  'var(--md-sys-color-outline-variant)',
  'var(--md-sys-color-primary)',
  'var(--md-sys-color-on-primary)',
  'var(--md-sys-color-secondary-container)',
  'var(--md-sys-shape-corner-full)',
  'var(--md-sys-shape-corner-medium)',
  'var(--md-sys-elevation-level3)',
  'var(--md-sys-state-hover-opacity)',
  'var(--md-sys-state-pressed-opacity)',
])

export const M3_REQUIRED_COMPONENT_PAGE_WIDTHS = Object.freeze(['560px', '680px', '760px', '1180px'])


export const M3_EXPECTED_LIGHT_PRIMARY = '#8c5a00'
export const M3_EXPECTED_DARK_PRIMARY = '#f8bd48'
export const M3_EXPECTED_LIGHT_SURFACE = '#fcf9f4'
export const M3_EXPECTED_DARK_SURFACE = '#15130e'
export const M3_EXPECTED_ROUTE_COUNT = 30

const DARK_MEDIA_QUERY = /^\(prefers-color-scheme:\s*dark\)$/i
const DARK_MEDIA_ROOT = ":root:not([data-theme='light'])"
const DARK_ATTRIBUTE_ROOT = ":root[data-theme='dark']"

function violation(code, file, detail) {
  return { code, file, detail }
}


function parseCss(label, source) {
  try {
    return postcss.parse(source, { from: label })
  } catch (error) {
    throw new Error(
      `${label} is not valid CSS (${error instanceof Error ? error.message : String(error)})`,
    )
  }
}

function normalizeSelector(selector) {
  return selector.replace(/\s+/g, ' ').trim()
}

function scopeKeyFor(selectors, mediaParams) {
  const normalized = selectors.map(normalizeSelector)
  if (mediaParams) {
    if (!DARK_MEDIA_QUERY.test(mediaParams)) return null
    return normalized.includes(DARK_MEDIA_ROOT) || normalized.includes(DARK_ATTRIBUTE_ROOT)
      ? 'darkMedia'
      : null
  }
  if (normalized.length === 1 && normalized[0] === ':root') return 'light'
  if (normalized.includes(DARK_ATTRIBUTE_ROOT)) return 'dark'
  return null
}

function collectScopedTokens(root) {
  const scopes = { light: new Map(), dark: new Map(), darkMedia: new Map() }
  root.walkDecls((declaration) => {
    if (!declaration.prop.startsWith('--md-')) return
    const rule = declaration.parent?.type === 'rule' ? declaration.parent : null
    if (!rule) return
    let mediaParams = null
    let parent = rule.parent
    while (parent) {
      if (parent.type === 'atrule' && parent.name.toLowerCase() === 'media') {
        mediaParams = parent.params.trim()
      }
      parent = parent.parent
    }
    const scope = scopeKeyFor(rule.selectors ?? [], mediaParams)
    if (!scope) return
    scopes[scope].set(declaration.prop, declaration.value.trim())
  })
  return scopes
}

function requireTokens(findings, file, scopeName, tokens, actual) {
  for (const token of tokens) {
    if (actual.has(token)) continue
    findings.push(violation('missing-m3-token', file, `${scopeName} scope is missing ${token}`))
  }
}

function rulesMatching(root, pattern) {
  const matches = []
  root.walkRules((rule) => {
    const selectors = (rule.selectors ?? []).map(normalizeSelector)
    if (selectors.some((selector) => pattern.test(selector))) matches.push({ rule, selectors })
  })
  return matches
}

function declarationValue(rule, property) {
  let value = null
  rule.walkDecls((declaration) => {
    if (declaration.prop.toLowerCase() === property) value = declaration.value.trim()
  })
  return value
}

function checkTokenStylesheet(source) {
  const file = M3_STYLE_PATHS.tokens
  const findings = []
  const root = parseCss(file, source)
  const scopes = collectScopedTokens(root)

  requireTokens(findings, file, ':root (light)', M3_REQUIRED_COLOR_ROLES, scopes.light)
  requireTokens(findings, file, ':root (light)', M3_REQUIRED_EXT_TOKENS, scopes.light)
  requireTokens(findings, file, '[data-theme="dark"]', M3_REQUIRED_COLOR_ROLES, scopes.dark)
  requireTokens(findings, file, '[data-theme="dark"]', M3_REQUIRED_EXT_TOKENS, scopes.dark)
  requireTokens(
    findings,
    file,
    'prefers-color-scheme: dark',
    M3_REQUIRED_COLOR_ROLES,
    scopes.darkMedia,
  )
  requireTokens(
    findings,
    file,
    'prefers-color-scheme: dark',
    M3_REQUIRED_EXT_TOKENS,
    scopes.darkMedia,
  )
  requireTokens(findings, file, ':root (light)', M3_REQUIRED_SHAPE_TOKENS, scopes.light)
  requireTokens(findings, file, ':root (light)', M3_REQUIRED_STATE_TOKENS, scopes.light)
  requireTokens(findings, file, ':root (light)', M3_REQUIRED_Z_TOKENS, scopes.light)
  requireTokens(findings, file, ':root (light)', M3_REQUIRED_ELEVATION_TOKENS, scopes.light)
  requireTokens(findings, file, '[data-theme="dark"]', M3_REQUIRED_ELEVATION_TOKENS, scopes.dark)

  const expectValue = (scopeName, token, expected) => {
    const actual = scopes[scopeName].get(token)
    if (actual === undefined) return
    if (actual.toLowerCase() === expected) return
    findings.push(
      violation(
        'm3-token-value-drift',
        file,
        `${scopeName} ${token} must be ${expected}, got ${actual}`,
      ),
    )
  }
  expectValue('light', '--md-sys-color-primary', M3_EXPECTED_LIGHT_PRIMARY)
  expectValue('dark', '--md-sys-color-primary', M3_EXPECTED_DARK_PRIMARY)
  expectValue('darkMedia', '--md-sys-color-primary', M3_EXPECTED_DARK_PRIMARY)
  expectValue('light', '--md-sys-color-surface', M3_EXPECTED_LIGHT_SURFACE)
  expectValue('dark', '--md-sys-color-surface', M3_EXPECTED_DARK_SURFACE)
  expectValue('darkMedia', '--md-sys-color-surface', M3_EXPECTED_DARK_SURFACE)

  return findings
}


function checkTypographyStylesheet(source) {
  const file = M3_STYLE_PATHS.typography
  const findings = []
  const root = parseCss(file, source)
  const scopes = collectScopedTokens(root)

  requireTokens(findings, file, ':root (light)', M3_REQUIRED_TYPESCALE_TOKENS, scopes.light)

  const familyToken = scopes.light.get('--md-sys-typescale-font-family') ?? ''
  if (!/vazirmatn/i.test(familyToken)) {
    findings.push(
      violation(
        'm3-typography-family',
        file,
        '--md-sys-typescale-font-family must lead with Vazirmatn',
      ),
    )
  }

  const bodyRules = rulesMatching(root, /(?:^|[\s>+~,(])body(?:$|[\s>+~,.#[:)])/)
  const bodyFamily = bodyRules
    .map(({ rule }) => declarationValue(rule, 'font-family'))
    .find((value) => value !== null)
  if (bodyFamily !== 'var(--md-sys-typescale-font-family)') {
    findings.push(
      violation(
        'm3-typography-body',
        file,
        'body must use var(--md-sys-typescale-font-family) so every surface shares one family',
      ),
    )
  }
  const bodySynthesis = bodyRules
    .map(({ rule }) => declarationValue(rule, 'font-synthesis'))
    .find((value) => value !== null)
  if (bodySynthesis !== 'none') {
    findings.push(violation('m3-typography-body', file, 'body must set font-synthesis: none'))
  }

  const textEntryRules = rulesMatching(root, /:where\(input, textarea, select\)/)
  if (!textEntryRules.length) {
    findings.push(
      violation(
        'm3-typography-input-zoom',
        file,
        'text-entry controls need a :where(input, textarea, select) rule so iOS Safari never auto-zooms',
      ),
    )
  }
  for (const { rule, selectors } of textEntryRules) {
    const selector = selectors.join(', ')
    for (const excluded of ["[type='checkbox']", "[type='radio']", "[type='hidden']"]) {
      if (selector.includes(`:not(${excluded})`)) continue
      findings.push(
        violation('m3-typography-input-zoom', file, `text-entry rule must exclude ${excluded}`),
      )
    }
    const fontSize = declarationValue(rule, 'font-size') ?? ''
    if (!/^max\(16px,\s*1rem\)$/.test(fontSize)) {
      findings.push(
        violation(
          'm3-typography-input-zoom',
          file,
          `text-entry controls must declare font-size: max(16px, 1rem); got ${fontSize || 'nothing'}`,
        ),
      )
    }
  }

  const numericRules = rulesMatching(root, /^\.m3-num$/)
  if (
    !numericRules.some(
      ({ rule }) => declarationValue(rule, 'font-variant-numeric') === 'tabular-nums',
    )
  ) {
    findings.push(
      violation(
        'm3-typography-numbers',
        file,
        '.m3-num must declare font-variant-numeric: tabular-nums',
      ),
    )
  }

  return findings
}

function checkMotionStylesheet(source) {
  const file = M3_STYLE_PATHS.motion
  const findings = []
  const root = parseCss(file, source)
  const scopes = collectScopedTokens(root)

  requireTokens(findings, file, ':root (light)', M3_REQUIRED_MOTION_TOKENS, scopes.light)

  const selectors = []
  root.walkRules((rule) => {
    for (const selector of rule.selectors ?? []) selectors.push(normalizeSelector(selector))
  })
  for (const required of M3_REQUIRED_TRANSITION_CLASSES) {
    if (selectors.some((selector) => selector.split(',').some((part) => part.trim() === required))) {
      continue
    }
    findings.push(violation('missing-m3-transition-class', file, `${required} is not defined`))
  }

  for (const selector of selectors) {
    if (/\.fade-(?:enter|leave)-active/.test(selector)) {
      findings.push(
        violation(
          'bare-fade-reduced-motion',
          file,
          `M3 motion must not redefine the legacy fade recipe: ${selector}`,
        ),
      )
    }
  }

  let reducedMotionFound = false
  root.walkAtRules('media', (atRule) => {
    if (!/prefers-reduced-motion:\s*reduce/i.test(atRule.params)) return
    reducedMotionFound = true
    const durations = new Map()
    let hasTransitionNone = false
    let hasAnimationNone = false
    atRule.walkDecls((declaration) => {
      if (declaration.prop.startsWith('--md-sys-motion-duration-')) {
        durations.set(declaration.prop, declaration.value.trim())
      }
      if (declaration.prop === 'transition' && declaration.value.trim() === 'none') {
        hasTransitionNone = true
      }
      if (declaration.prop === 'animation' && declaration.value.trim() === 'none') {
        hasAnimationNone = true
      }
    })
    for (const [, value] of durations) {
      if (value === '1ms') continue
      findings.push(
        violation(
          'reduced-motion-duration',
          file,
          `reduced motion must collapse every duration to 1ms; found ${value}`,
        ),
      )
    }
    if (!durations.size) {
      findings.push(
        violation(
          'reduced-motion-duration',
          file,
          'reduced motion must collapse the duration tokens',
        ),
      )
    }
    if (!hasTransitionNone || !hasAnimationNone) {
      findings.push(
        violation(
          'reduced-motion-recipes',
          file,
          'reduced motion must disable the M3 transition recipes (transition/animation: none)',
        ),
      )
    }
  })
  if (!reducedMotionFound) {
    findings.push(
      violation(
        'missing-reduced-motion-block',
        file,
        'motion.css must declare @media (prefers-reduced-motion: reduce)',
      ),
    )
  }

  return findings
}

function checkOverlaysStylesheet(source) {
  const file = M3_STYLE_PATHS.overlays
  const findings = []
  const root = parseCss(file, source)
  const selectors = []
  root.walkRules((rule) => {
    for (const selector of rule.selectors ?? []) selectors.push(normalizeSelector(selector))
  })

  for (const required of M3_REQUIRED_OVERLAY_SELECTORS) {
    if (selectors.includes(required)) continue
    findings.push(
      violation('missing-m3-overlay-selector', file, `${required} is not defined`),
    )
  }

  for (const token of M3_REQUIRED_OVERLAY_TOKENS) {
    if (source.includes(token)) continue
    findings.push(
      violation('missing-m3-overlay-token', file, `overlays must use ${token}`),
    )
  }

  if (!/min-height:\s*48px/.test(source)) {
    findings.push(
      violation(
        'missing-m3-overlay-hit-target',
        file,
        'overlay close/action targets must keep a 48px minimum hit area',
      ),
    )
  }

  // The scrim must stay translucent: an opaque grey/black literal on a
  // backdrop is exactly the V2 defect this stylesheet replaces.
  root.walkRules((rule) => {
    const ruleSelectors = rule.selectors ?? []
    const isBackdrop = ruleSelectors.some((selector) =>
      normalizeSelector(selector).endsWith('-backdrop'),
    )
    if (!isBackdrop) return
    rule.walkDecls('background', (declaration) => {
      if (declaration.value.includes('var(--md-sys-color-scrim)')) return
      findings.push(
        violation(
          'm3-overlay-opaque-scrim',
          file,
          `${ruleSelectorLabel(ruleSelectors)} background must be var(--md-sys-color-scrim)`,
        ),
      )
    })
  })

  return findings
}

function ruleSelectorLabel(selectors) {
  return selectors.map((selector) => normalizeSelector(selector)).join(', ') || '(rule)'
}

function checkComponentsStylesheet(source) {
  const file = M3_STYLE_PATHS.components
  const findings = []
  const root = parseCss(file, source)
  const selectors = []
  root.walkRules((rule) => {
    for (const selector of rule.selectors ?? []) selectors.push(normalizeSelector(selector))
  })

  for (const required of M3_REQUIRED_COMPONENT_SELECTORS) {
    if (selectors.includes(required)) continue
    findings.push(
      violation('missing-m3-component-selector', file, `${required} is not defined`),
    )
  }

  for (const token of M3_REQUIRED_COMPONENT_TOKENS) {
    if (source.includes(token)) continue
    findings.push(violation('missing-m3-component-token', file, `components must use ${token}`))
  }

  for (const width of M3_REQUIRED_COMPONENT_PAGE_WIDTHS) {
    if (source.includes(`min(100%, ${width})`)) continue
    findings.push(
      violation(
        'missing-m3-component-page-width',
        file,
        `page widths must keep the ${width} reading step`,
      ),
    )
  }

  if (!/min-height:\s*48px/.test(source)) {
    findings.push(
      violation(
        'missing-m3-component-hit-target',
        file,
        'shared controls must keep a 48px minimum hit area',
      ),
    )
  }

  if (!/color-mix\(\s*in srgb/i.test(source)) {
    findings.push(
      violation(
        'missing-m3-component-state-layer',
        file,
        'component state layers must derive from color-mix(in srgb, ...)',
      ),
    )
  }

  if (!/font-size:\s*max\(16px,\s*1rem\)/.test(source)) {
    findings.push(
      violation(
        'm3-component-input-zoom',
        file,
        'text fields must keep the iOS zoom guard font-size: max(16px, 1rem)',
      ),
    )
  }

  return findings
}

function checkSurfacesStylesheet(source) {
  const file = M3_STYLE_PATHS.surfaces
  const findings = []
  const root = parseCss(file, source)
  const selectors = []
  root.walkRules((rule) => {
    for (const selector of rule.selectors ?? []) selectors.push(normalizeSelector(selector))
  })

  for (const required of M3_REQUIRED_SURFACE_CLASSES) {
    if (selectors.includes(required)) continue
    findings.push(violation('missing-m3-surface-class', file, `${required} is not defined`))
  }
  for (let level = 0; level <= 5; level += 1) {
    const token = `var(--md-sys-elevation-level${level})`
    if (source.includes(token)) continue
    findings.push(
      violation('missing-m3-elevation-usage', file, `.m3-surface-${level} must use ${token}`),
    )
  }
  for (const state of ['hover', 'focus-visible', 'active']) {
    const rule = rulesMatching(root, new RegExp(`\\.m3-state-layer:${state}::before`))[0]
    if (!rule) {
      findings.push(
        violation(
          'missing-m3-state-layer',
          file,
          `.m3-state-layer:${state} state overlay is missing`,
        ),
      )
    }
  }
  if (!/color-mix\(\s*in srgb,\s*currentColor/i.test(source)) {
    findings.push(
      violation(
        'missing-m3-state-layer',
        file,
        'state layers must derive from color-mix(in srgb, currentColor ...)',
      ),
    )
  }

  return findings
}

export function checkIndexHtml(source) {
  const file = 'index.html'
  const findings = []

  if (/user-scalable\s*=\s*no/i.test(source)) {
    findings.push(
      violation('index-html-zoom', file, 'index.html must not disable pinch zoom (user-scalable=no)'),
    )
  }
  if (/maximum-scale\s*=\s*1(?:\.0+)?(?![0-9])/i.test(source)) {
    findings.push(
      violation('index-html-zoom', file, 'index.html must not clamp zoom (maximum-scale=1)'),
    )
  }

  const viewport = /<meta\s+name="viewport"\s+content="([^"]*)"/i.exec(source)?.[1] ?? ''
  if (!/viewport-fit=cover/.test(viewport)) {
    findings.push(
      violation('index-html-viewport', file, 'viewport must declare viewport-fit=cover'),
    )
  }
  if (!/interactive-widget=resizes-content/.test(viewport)) {
    findings.push(
      violation(
        'index-html-viewport',
        file,
        'viewport must declare interactive-widget=resizes-content',
      ),
    )
  }
  if (!/<meta\s+name="color-scheme"\s+content="light dark"/i.test(source)) {
    findings.push(
      violation('index-html-color-scheme', file, 'index.html must declare color-scheme light dark'),
    )
  }
  if (!/<meta\s+name="theme-color"\s+content="#FCF9F4"/i.test(source)) {
    findings.push(
      violation(
        'index-html-theme-color',
        file,
        'index.html must declare the M3 light surface theme-color (#FCF9F4)',
      ),
    )
  }
  if (!/id="boot-loader"/.test(source)) {
    findings.push(
      violation('index-html-boot-recovery', file, 'the #boot-loader recovery surface is missing'),
    )
  }
  if (!/window\.__startAppRecovery/.test(source)) {
    findings.push(
      violation(
        'index-html-boot-recovery',
        file,
        'window.__startAppRecovery must survive the theme bootstrap',
      ),
    )
  }
  const referrerIndex = source.indexOf('name="referrer"')
  const firstScriptIndex = source.indexOf('<script')
  if (referrerIndex === -1 || firstScriptIndex === -1 || referrerIndex > firstScriptIndex) {
    findings.push(
      violation(
        'index-html-referrer',
        file,
        'the no-referrer meta must be declared before the first script',
      ),
    )
  }
  if (
    !/<script>\s*(\(function \(\) \{[\s\S]*?\}\)\(\))\s*<\/script>/u.test(source)
  ) {
    findings.push(
      violation(
        'index-html-boot-recovery',
        file,
        'the boot-recovery IIFE script must stay byte-identical for bootRecoveryHtml.test.ts',
      ),
    )
  }
  if (!/app_theme_mode/.test(source) || !/data-theme-mode/.test(source)) {
    findings.push(
      violation(
        'index-html-theme-bootstrap',
        file,
        'index.html must resolve the stored theme before first paint',
      ),
    )
  }

  return findings
}

export function checkMainCss(source) {
  const file = 'src/assets/main.css'
  const findings = []
  const lines = source
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean)

  M3_REQUIRED_MAIN_CSS_IMPORTS.forEach((expected, index) => {
    if (lines[index] === expected) return
    findings.push(
      violation(
        'main-css-import-order',
        file,
        `line ${index + 1} must be ${expected}; found ${lines[index] ?? 'nothing'}`,
      ),
    )
  })
  if (/\/\*\s*@theme/.test(source)) {
    findings.push(
      violation('main-css-theme-commented', file, 'the Tailwind v4 @theme block must be active'),
    )
  }
  if (!/@theme\s*\{/.test(source)) {
    findings.push(violation('main-css-theme-missing', file, 'main.css must declare @theme'))
  }
  if (!/--font-sans:\s*'Vazirmatn'/.test(source)) {
    findings.push(
      violation('main-css-font-bridge', file, "--font-sans must map to 'Vazirmatn'"),
    )
  }

  const defined = new Set(
    [...source.matchAll(/(?:^|[;{\s])(--ds-[a-z0-9-]+)\s*:/g)].map((match) => match[1]),
  )
  for (const token of M3_REQUIRED_DS_COMPAT_TOKENS) {
    if (defined.has(token)) continue
    findings.push(
      violation(
        'main-css-ds-compat',
        file,
        `${token} must stay defined so legacy surfaces never hit an undefined token`,
      ),
    )
  }

  return findings
}

function literalText(node) {
  if (ts.isStringLiteralLike(node)) return node.text
  if (ts.isNoSubstitutionTemplateLiteral(node)) return node.text
  return null
}

function unwrapToArray(node) {
  let current = node
  while (current) {
    if (ts.isArrayLiteralExpression(current)) return current
    if (
      ts.isAsExpression(current) ||
      ts.isSatisfiesExpression(current) ||
      ts.isParenthesizedExpression(current) ||
      ts.isTypeAssertionExpression(current)
    ) {
      current = current.expression
      continue
    }
    return null
  }
  return null
}

export function parseRouteContractEntries(source) {
  const sourceFile = ts.createSourceFile(
    'src/router/uiRouteContract.ts',
    source,
    ts.ScriptTarget.Latest,
    true,
    ts.ScriptKind.TS,
  )
  const entries = []
  const visit = (node) => {
    if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name)) {
      if (node.name.text === 'uiRouteContract' && node.initializer) {
        const array = unwrapToArray(node.initializer)
        for (const element of array?.elements ?? []) {
          if (!ts.isObjectLiteralExpression(element)) continue
          const entry = {}
          for (const property of element.properties) {
            if (!ts.isPropertyAssignment(property)) continue
            const name = ts.isIdentifier(property.name) ? property.name.text : null
            if (!name) continue
            const text = literalText(property.initializer)
            if (text !== null) entry[name] = text
          }
          entries.push(entry)
        }
      }
    }
    node.forEachChild(visit)
  }
  sourceFile.forEachChild(visit)
  return entries
}

export function parseRouterRoutePairs(source) {
  const sourceFile = ts.createSourceFile(
    'src/router/index.ts',
    source,
    ts.ScriptTarget.Latest,
    true,
    ts.ScriptKind.TS,
  )
  const pairs = []
  const visit = (node) => {
    if (ts.isObjectLiteralExpression(node)) {
      const values = new Map()
      for (const property of node.properties) {
        if (!ts.isPropertyAssignment(property)) continue
        const name = ts.isIdentifier(property.name) ? property.name.text : null
        if (name !== 'path' && name !== 'name') continue
        const text = literalText(property.initializer)
        if (text !== null) values.set(name, text)
      }
      if (values.has('path') && values.has('name')) {
        pairs.push({ path: values.get('path'), name: values.get('name') })
      }
    }
    node.forEachChild(visit)
  }
  sourceFile.forEachChild(visit)
  return pairs
}

export function checkRouteRegistry(contractSource, routerSource) {
  const contractFile = 'src/router/uiRouteContract.ts'
  const routerFile = 'src/router/index.ts'
  const findings = []
  const entries = parseRouteContractEntries(contractSource)

  if (entries.length !== M3_EXPECTED_ROUTE_COUNT) {
    findings.push(
      violation(
        'route-count-drift',
        contractFile,
        `expected ${M3_EXPECTED_ROUTE_COUNT} product routes, found ${entries.length}`,
      ),
    )
  }
  for (const entry of entries) {
    for (const key of ['path', 'name', 'testId']) {
      if (typeof entry[key] === 'string' && entry[key]) continue
      findings.push(
        violation(
          'invalid-route-entry',
          contractFile,
          `route entry is missing ${key}: ${JSON.stringify(entry)}`,
        ),
      )
    }
  }
  for (const key of ['path', 'name', 'testId']) {
    const values = entries.map((entry) => entry[key]).filter(Boolean)
    const duplicates = values.filter((value, index) => values.indexOf(value) !== index)
    for (const duplicate of new Set(duplicates)) {
      findings.push(violation('duplicate-route-value', contractFile, `duplicate ${key}: ${duplicate}`))
    }
  }

  const routerPairs = parseRouterRoutePairs(routerSource)
  if (routerPairs.length !== entries.length) {
    findings.push(
      violation(
        'route-registry-drift',
        routerFile,
        `router declares ${routerPairs.length} routes but the contract declares ${entries.length}`,
      ),
    )
  }
  const key = (pair) => `${pair.path}\u0000${pair.name}`
  const contractKeys = entries.map(key).sort()
  const routerKeys = routerPairs.map(key).sort()
  if (JSON.stringify(contractKeys) !== JSON.stringify(routerKeys)) {
    const missing = contractKeys.filter((value) => !routerKeys.includes(value))
    const extra = routerKeys.filter((value) => !contractKeys.includes(value))
    findings.push(
      violation(
        'route-registry-drift',
        routerFile,
        `router/contract mismatch (${missing.length} missing, ${extra.length} extra)`,
      ),
    )
  }

  return findings
}

/**
 * Run every Material Design 3 Stage 1 invariant against the supplied sources.
 * `sources` mirrors the repository layout so tests can mutate one file at a
 * time without touching the working tree.
 */
export function collectM3GuardFindings(sources) {
  const styles = sources?.styles ?? {}
  const findings = []

  for (const [key, repoPath] of Object.entries(M3_STYLE_PATHS)) {
    if (typeof styles[key] !== 'string') {
      findings.push(violation('missing-m3-stylesheet', repoPath, `${repoPath} is missing`))
    }
  }
  if (typeof styles.tokens === 'string') findings.push(...checkTokenStylesheet(styles.tokens))
  if (typeof styles.typography === 'string') {
    findings.push(...checkTypographyStylesheet(styles.typography))
  }
  if (typeof styles.motion === 'string') findings.push(...checkMotionStylesheet(styles.motion))
  if (typeof styles.surfaces === 'string') {
    findings.push(...checkSurfacesStylesheet(styles.surfaces))
  }
  if (typeof styles.overlays === 'string') {
    findings.push(...checkOverlaysStylesheet(styles.overlays))
  }
  if (typeof styles.components === 'string') {
    findings.push(...checkComponentsStylesheet(styles.components))
  }

  if (typeof sources?.indexHtml === 'string') {
    findings.push(...checkIndexHtml(sources.indexHtml))
  } else {
    findings.push(violation('missing-index-html', 'index.html', 'index.html is missing'))
  }

  if (typeof sources?.mainCss === 'string') {
    findings.push(...checkMainCss(sources.mainCss))
  } else {
    findings.push(
      violation('missing-main-css', 'src/assets/main.css', 'src/assets/main.css is missing'),
    )
  }

  if (typeof sources?.uiRouteContract === 'string' && typeof sources?.routerIndex === 'string') {
    findings.push(...checkRouteRegistry(sources.uiRouteContract, sources.routerIndex))
  } else {
    findings.push(
      violation(
        'missing-route-registry',
        'src/router/index.ts',
        'the route contract and router registry must both be readable',
      ),
    )
  }

  return findings.sort(
    (left, right) =>
      left.file.localeCompare(right.file) ||
      left.code.localeCompare(right.code) ||
      left.detail.localeCompare(right.detail),
  )
}

export function assertDesignSystemM3Contract(sources) {
  const findings = collectM3GuardFindings(sources)
  if (findings.length) {
    const summary = findings
      .slice(0, 20)
      .map((finding) => `[${finding.code}] ${finding.file} ${finding.detail}`)
      .join('\n')
    throw new Error(
      `Material Design 3 guard failed with ${findings.length} finding(s):\n${summary}`,
    )
  }
  return Object.freeze({
    colorRoles: M3_REQUIRED_COLOR_ROLES.length,
    extTokens: M3_REQUIRED_EXT_TOKENS.length,
    typescaleTokens: M3_REQUIRED_TYPESCALE_TOKENS.length,
    motionTokens: M3_REQUIRED_MOTION_TOKENS.length,
    transitionClasses: M3_REQUIRED_TRANSITION_CLASSES.length,
    surfaceClasses: M3_REQUIRED_SURFACE_CLASSES.length,
    overlaySelectors: M3_REQUIRED_OVERLAY_SELECTORS.length,
    componentSelectors: M3_REQUIRED_COMPONENT_SELECTORS.length,
    dsCompatTokens: M3_REQUIRED_DS_COMPAT_TOKENS.length,
    routes: M3_EXPECTED_ROUTE_COUNT,
  })
}

