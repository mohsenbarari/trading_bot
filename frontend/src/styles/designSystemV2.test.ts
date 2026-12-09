/// <reference types="node" />

import { readFileSync } from 'node:fs'
import path from 'node:path'
import postcss from 'postcss'
import { describe, expect, it } from 'vitest'

const tokenCss = readFileSync(
  path.resolve(process.cwd(), 'src/styles/design-system-v2.tokens.css'),
  'utf8',
)
const componentCss = readFileSync(
  path.resolve(process.cwd(), 'src/styles/design-system-v2.components.css'),
  'utf8',
)
const workspaceOverlayCss = readFileSync(
  path.resolve(process.cwd(), 'src/styles/design-system-v2.stage5-overlays.css'),
  'utf8',
)
const appPageSource = readFileSync(
  path.resolve(process.cwd(), 'src/components/ui/AppPage.vue'),
  'utf8',
)
const authFlowShellSource = readFileSync(
  path.resolve(process.cwd(), 'src/components/auth/AuthFlowShell.vue'),
  'utf8',
)

const expectedCanonicalVariables: Record<string, string> = {
  '--ui-v2-neutral-ink-950': '#0f233c',
  '--ui-v2-neutral-ink-900': '#12314a',
  '--ui-v2-neutral-ink-700': '#52697b',
  '--ui-v2-neutral-ink-500': '#94a3b8',
  '--ui-v2-neutral-border-300': '#8091a3',
  '--ui-v2-neutral-surface-100': '#f4f7fa',
  '--ui-v2-neutral-surface-50': '#f8fafc',
  '--ui-v2-neutral-white': '#ffffff',
  '--ui-v2-brand-action-600': '#f59e0b',
  '--ui-v2-brand-text-700': '#b45309',
  '--ui-v2-brand-icon-650': '#d97706',
  '--ui-v2-brand-subtle-100': '#fef3c7',
  '--ui-v2-danger-strong': '#b4232c',
  '--ui-v2-danger-subtle': '#fdecee',
  '--ui-v2-warning-strong': '#8a6110',
  '--ui-v2-warning-subtle': '#fff4d8',
  '--ui-v2-info-strong': '#176b8c',
  '--ui-v2-info-subtle': '#e8f5fa',
  '--ui-v2-success-strong': '#0f766e',
  '--ui-v2-success-subtle': '#eaf8f3',
  '--ui-v2-color-surface-page': 'var(--md-sys-color-surface)',
  '--ui-v2-color-surface-card': 'var(--md-sys-color-surface-container-lowest)',
  '--ui-v2-color-surface-subtle': 'var(--md-sys-color-surface-container-low)',
  '--ui-v2-color-surface-brand-soft': 'var(--md-sys-color-primary-container)',
  '--ui-v2-color-text-primary': 'var(--md-sys-color-on-surface)',
  '--ui-v2-color-text-strong': 'var(--md-sys-color-on-surface)',
  '--ui-v2-color-text-secondary': 'var(--md-sys-color-on-surface-variant)',
  '--ui-v2-color-text-placeholder': 'var(--md-sys-color-outline)',
  '--ui-v2-color-text-on-action': 'var(--md-sys-color-on-primary)',
  '--ui-v2-color-text-action': 'var(--md-sys-color-primary)',
  '--ui-v2-color-border-default': 'var(--md-sys-color-outline-variant)',
  '--ui-v2-color-border-focus': 'var(--md-sys-color-primary)',
  '--ui-v2-color-action-primary': 'var(--md-sys-color-primary)',
  '--ui-v2-color-icon-brand': 'var(--md-sys-color-primary)',
  '--ui-v2-color-status-danger-bg': 'var(--md-sys-color-error-container)',
  '--ui-v2-color-status-danger': 'var(--md-sys-color-error)',
  '--ui-v2-color-status-warning-bg': 'var(--md-ext-color-warning-container)',
  '--ui-v2-color-status-warning': 'var(--md-ext-color-warning)',
  '--ui-v2-color-status-info-bg': 'var(--md-ext-color-info-container)',
  '--ui-v2-color-status-info': 'var(--md-ext-color-info)',
  '--ui-v2-color-status-success-bg': 'var(--md-ext-color-success-container)',
  '--ui-v2-color-status-success': 'var(--md-ext-color-success)',
  '--ui-v2-color-action-secondary': 'var(--md-sys-color-surface-container-lowest)',
  '--ui-v2-color-action-disabled': 'var(--md-sys-color-surface-container-high)',
  '--ui-v2-color-action-danger': 'var(--md-sys-color-error)',
  '--ui-v2-color-text-disabled': 'var(--md-sys-color-outline)',
  '--ui-v2-spacing-2': '2px',
  '--ui-v2-spacing-4': '4px',
  '--ui-v2-spacing-8': '8px',
  '--ui-v2-spacing-12': '12px',
  '--ui-v2-spacing-16': '16px',
  '--ui-v2-spacing-20': '20px',
  '--ui-v2-spacing-24': '24px',
  '--ui-v2-spacing-32': '32px',
  '--ui-v2-radius-8': '8px',
  '--ui-v2-radius-12': '12px',
  '--ui-v2-radius-14': '14px',
  '--ui-v2-radius-16': '16px',
  '--ui-v2-radius-20': '20px',
  '--ui-v2-radius-full': '9999px',
  '--ui-v2-size-target-min': '48px',
  '--ui-v2-size-cta-min': '48px',
  '--ui-v2-size-bottom-nav': '80px',
  '--ui-v2-stroke-standard': '1px',
  '--ui-v2-stroke-focus': '3px',
}

function canonicalVariableBlock() {
  const match = tokenCss.match(
    /\/\* canonical-figma-variables:start \*\/([\s\S]*?)\/\* canonical-figma-variables:end \*\//,
  )
  if (!match?.[1]) throw new Error('Canonical Figma variable block is missing.')
  return match[1]
}

function parseVariables(source: string) {
  return Object.fromEntries(
    [...source.matchAll(/(--ui-v2-[a-z0-9-]+)\s*:\s*([^;]+);/g)].map((match) => {
      const name = match[1]
      const value = match[2]
      if (!name || !value) throw new Error('Malformed canonical Figma variable declaration.')
      return [name, value.trim()]
    }),
  )
}

describe('Design System V2 CSS contract', () => {
  it('keeps create-form actions in normal scroll flow instead of pinning them above keyboards', () => {
    const rules: import('postcss').Rule[] = []
    postcss.parse(workspaceOverlayCss).walkRules((rule) => {
      rules.push(rule)
    })
    const inlineActionsRule = rules.find((rule) =>
      rule.selector.includes('.ui-v2-workspace-inline-form-actions'),
    )
    const declarations = Object.fromEntries(
      inlineActionsRule?.nodes
        .filter((node) => node.type === 'decl')
        .map((node) => [node.prop, node.value]) ?? [],
    )

    expect(declarations).toMatchObject({
      position: 'static',
      display: 'grid',
    })
    expect(declarations.position).not.toMatch(/fixed|sticky/)
    expect(workspaceOverlayCss).toContain('.ui-v2-workspace-overlay-body')
    expect(workspaceOverlayCss).toContain('overflow-y: auto')
  })

  it('keeps live page and stack-workspace widths on the native product scale', () => {
    expect(componentCss).toMatch(
      /\[data-ui-system='v2'\][\s\S]*\.ui-page\s*\{\s*max-width:\s*var\(--ui-v2-layout-reading-max\);/,
    )
    expect(componentCss).toMatch(
      /\.ui-v2-workspace-adapter\.ui-workspace--narrow\s*\{\s*max-width:\s*var\(--ui-v2-layout-reading-max\);/,
    )
    expect(componentCss).toMatch(
      /@media \(max-width: 430px\)[\s\S]*padding-inline:\s*var\(--ui-v2-spacing-16\);/,
    )
    const appPageRule = appPageSource.match(/\.ui-page\s*\{([\s\S]*?)\}/)?.[1] ?? ''
    const authShellRule = authFlowShellSource.match(/\.auth-shell\s*\{([\s\S]*?)\}/)?.[1] ?? ''
    expect(appPageRule).not.toMatch(/^\s*max-width:/m)
    expect(authShellRule).not.toMatch(/^\s*width:/m)
  })

  it('does not paint a page-sized focus ring around programmatically focused invitation outcomes', () => {
    expect(componentCss).toMatch(
      /\[data-invite-outcome\]\[tabindex='-1'\]:focus-visible\s*\{[\s\S]*?outline:\s*none;/,
    )
    expect(componentCss).toMatch(
      /\[data-invite-outcome\]\[tabindex='-1'\]:focus-visible\s*\{[\s\S]*?box-shadow:\s*none;/,
    )
  })

  it('contains the exact 65 canonical Figma variables', () => {
    const variables = parseVariables(canonicalVariableBlock())

    expect(Object.keys(variables)).toHaveLength(65)
    expect(variables).toEqual(expectedCanonicalVariables)
  })

  it('keeps canonical aliases in the V2 namespace and defines official roles', () => {
    expect(tokenCss).not.toContain('--ds-')
    expect(tokenCss).toContain('--ui-v2-radius-control: var(--ui-v2-radius-12)')
    expect(tokenCss).toContain('--ui-v2-radius-card: var(--ui-v2-radius-14)')
    expect(tokenCss).toContain('--ui-v2-radius-panel: var(--ui-v2-radius-20)')
    expect(tokenCss).toContain('--ui-v2-radius-compact: var(--ui-v2-radius-8)')
    expect(tokenCss).toContain('--ui-v2-radius-container: var(--ui-v2-radius-16)')
    expect(tokenCss).toContain('--ui-v2-icon-size-small: var(--ui-v2-spacing-16)')
    expect(tokenCss).toContain('--ui-v2-icon-size-control: var(--ui-v2-spacing-20)')
    expect(tokenCss).toContain('--ui-v2-icon-size-large: var(--ui-v2-spacing-24)')
    expect(tokenCss).toContain('--ui-v2-layout-content-max: 1280px')
    expect(tokenCss).toContain('--ui-v2-layout-card-min: 220px')
    expect(tokenCss).toContain('--ui-v2-layout-type-label-min: 110px')
    expect(tokenCss).toContain('--ui-v2-layout-reading-max: 72ch')
    expect(tokenCss).toContain('--ui-v2-type-avatar-initial-line: normal')
  })

  it('has no root, document, body, or universal selectors', () => {
    const combinedCss = `${tokenCss}\n${componentCss}`
    const selectors: string[] = []
    postcss.parse(combinedCss).walkRules((rule) => {
      selectors.push(rule.selector)
    })

    expect(selectors.length).toBeGreaterThan(0)
    for (const selector of selectors) {
      expect(selector).not.toMatch(/(^|[\s>+~,(])(?::root|html|body|\*)(?=$|[\s>+~,.#:[)])/)
    }
  })

  it('only activates selectors below an explicit root or portal scope', () => {
    const selectors: string[] = []
    postcss.parse(`${tokenCss}\n${componentCss}`).walkRules((rule) => {
      selectors.push(rule.selector)
    })

    expect(selectors.length).toBeGreaterThan(0)
    for (const selector of selectors) {
      const normalizedSelector = selector.split("'").join('"')
      expect(normalizedSelector).toContain('[data-ui-system="v2"]')
      expect(normalizedSelector).toContain('[data-ui-system="v2-portal"]')
    }
  })

  it('allows informational text selection inside V2 scope without selecting chrome controls', () => {
    const rules: import('postcss').Rule[] = []
    postcss.parse(componentCss).walkRules((rule) => {
      rules.push(rule)
    })

    const scopeRule = rules.find(
      (rule) => rule.selector.includes('.ui-v2-scope') && !rule.selector.includes('app-route-v2-scope'),
    )
    const chromeRule = rules.find((rule) => /\[role=['"]tablist['"]\]/.test(rule.selector))
    const scopeDeclarations = Object.fromEntries(
      scopeRule?.nodes
        .filter((node) => node.type === 'decl')
        .map((node) => [node.prop, node.value]) ?? [],
    )
    const chromeDeclarations = Object.fromEntries(
      chromeRule?.nodes
        .filter((node) => node.type === 'decl')
        .map((node) => [node.prop, node.value]) ?? [],
    )

    expect(scopeDeclarations).toMatchObject({
      'user-select': 'text',
    })
    expect(chromeDeclarations).toMatchObject({
      'user-select': 'none',
    })
  })

  it('uses the approved motion durations and collapses them for reduced motion', () => {
    expect(tokenCss).toContain('--ui-v2-motion-micro: 140ms')
    expect(tokenCss).toContain('--ui-v2-motion-state: 180ms')
    expect(tokenCss).toMatch(
      /@media \(prefers-reduced-motion: reduce\)[\s\S]*--ui-v2-motion-micro: 1ms;[\s\S]*--ui-v2-motion-state: 1ms;/,
    )
    expect(componentCss.split("'").join('"')).toContain('[data-ui-v2-motion="decorative"]')
  })

  it('keeps the opt-in auth viewport fallback ordered and isolated from recovery', () => {
    const rules: import('postcss').Rule[] = []
    postcss.parse(componentCss).walkRules((rule) => {
      rules.push(rule)
    })

    const viewportFillRule = rules.find(
      (rule) => rule.selector.trim().endsWith('.ui-v2-auth-flow--viewport-fill'),
    )
    const declarations =
      viewportFillRule?.nodes
        .filter((node): node is import('postcss').Declaration => node.type === 'decl')
        .map((node) => [node.prop, node.value]) ?? []

    expect(viewportFillRule?.selector).toBe(
      ":where([data-ui-system='v2'], [data-ui-system='v2-portal']) .ui-v2-auth-flow--viewport-fill",
    )
    expect(declarations).toEqual([
      ['min-height', '100vh'],
      ['min-height', '100dvh'],
    ])
  })

  it('keeps Stage 3 route, toast, and security-layer motion on the reduced-motion tokens', () => {
    const rules: import('postcss').Rule[] = []
    postcss.parse(componentCss).walkRules((rule) => {
      rules.push(rule)
    })

    for (const selectorFragment of [
      '.app-route-v2-scope.ui-v2-route-fade-enter-active',
      '.ui-v2-toast-enter-active',
      '.ui-v2-session-fade-enter-active',
    ]) {
      const rule = rules.find((candidate) => candidate.selector.includes(selectorFragment))
      expect(rule?.type).toBe('rule')
      const declarations = Object.fromEntries(
        rule?.nodes.filter((node) => node.type === 'decl').map((node) => [node.prop, node.value]) ??
          [],
      )
      expect(declarations).toMatchObject({
        'transition-property': 'opacity',
        'transition-duration': 'var(--ui-v2-motion-state)',
      })
    }
  })

  it('raises V2 bottom-navigation labels and controls to canonical legibility targets', () => {
    const rules: import('postcss').Rule[] = []
    postcss.parse(componentCss).walkRules((rule) => {
      rules.push(rule)
    })

    const navigationItemRule = rules.find(
      (rule) =>
        rule.selector.includes('.ui-v2-bottom-nav-item.ui-v2-bottom-nav-item') &&
        !rule.selector.includes(':focus'),
    )
    const labelRule = rules.find((rule) =>
      rule.selector.includes('.ui-v2-bottom-nav-label.ui-v2-bottom-nav-label'),
    )
    const reducedMotionRule = rules.find(
      (rule) =>
        rule.parent?.type === 'atrule' &&
        rule.parent.params === '(prefers-reduced-motion: reduce)' &&
        rule.selector.includes('.ui-v2-bottom-nav-item'),
    )

    const itemDeclarations = Object.fromEntries(
      navigationItemRule?.nodes
        .filter((node) => node.type === 'decl')
        .map((node) => [node.prop, node.value]) ?? [],
    )
    const labelDeclarations = Object.fromEntries(
      labelRule?.nodes
        .filter((node) => node.type === 'decl')
        .map((node) => [node.prop, node.value]) ?? [],
    )
    const reducedMotionDeclarations = Object.fromEntries(
      reducedMotionRule?.nodes
        .filter((node) => node.type === 'decl')
        .map((node) => [node.prop, node.value]) ?? [],
    )

    expect(navigationItemRule?.selector.split("'").join('"')).toContain(
      '[data-ui-system="v2"][data-ui-system="v2"]',
    )
    expect(itemDeclarations).toMatchObject({
      'min-width': 'var(--ui-v2-size-target-min)',
      'min-height': 'var(--ui-v2-size-target-min)',
      'transition-duration': 'var(--ui-v2-motion-micro)',
    })
    expect(labelDeclarations).toMatchObject({
      'font-size': 'var(--ui-v2-type-label-small-size)',
      'line-height': 'var(--ui-v2-type-label-small-line)',
    })
    expect(reducedMotionDeclarations).toMatchObject({
      'transition-duration': 'var(--ui-v2-motion-micro)',
    })
  })

  it('keeps PWA completion actions on the canonical 48-pixel CTA target', () => {
    let actionRule: import('postcss').Rule | undefined
    postcss.parse(componentCss).walkRules((rule) => {
      if (!actionRule && rule.selector.includes('.ui-v2-pwa-actions .ui-button')) {
        actionRule = rule
      }
    })
    const declarations = Object.fromEntries(
      actionRule?.nodes
        .filter((node) => node.type === 'decl')
        .map((node) => [node.prop, node.value]) ?? [],
    )

    expect(declarations).toMatchObject({
      'min-height': 'var(--ui-v2-size-cta-min)',
    })
  })

  it('removes the empty Home PWA wrapper from flex layout flow', () => {
    let emptySectionRule: import('postcss').Rule | undefined
    postcss.parse(componentCss).walkRules((rule) => {
      if (!emptySectionRule && rule.selector.includes('.ui-v2-pwa-section:empty')) {
        emptySectionRule = rule
      }
    })
    const declarations = Object.fromEntries(
      emptySectionRule?.nodes
        .filter((node) => node.type === 'decl')
        .map((node) => [node.prop, node.value]) ?? [],
    )

    expect(emptySectionRule?.selector).toContain('.ui-v2-pwa-section:empty')
    expect(declarations).toMatchObject({ display: 'none' })
  })

  it('keeps the V2 security, connection, toast, and navigation layers in contract order', () => {
    const rules: import('postcss').Rule[] = []
    postcss.parse(componentCss).walkRules((rule) => {
      rules.push(rule)
    })

    const zIndexFor = (selectorFragment: string) => {
      const rule = rules.find((candidate) => candidate.selector.includes(selectorFragment))
      const declaration = rule?.nodes.find(
        (node): node is import('postcss').Declaration =>
          node.type === 'decl' && node.prop === 'z-index',
      )
      return declaration ? Number.parseInt(declaration.value, 10) : Number.NaN
    }

    const security = zIndexFor('.ui-v2-session-layer')
    const connection = zIndexFor('.ui-v2-connection-banner')
    const toast = zIndexFor('.ui-v2-toast-layer')

    expect(Number.isFinite(security)).toBe(true)
    expect(security).toBeGreaterThan(connection)
    expect(connection).toBeGreaterThan(toast)
    expect(toast).toBeGreaterThan(50)
  })

  it('overrides legacy white header content with readable V2 session tokens', () => {
    const rules: import('postcss').Rule[] = []
    postcss.parse(componentCss).walkRules((rule) => {
      rules.push(rule)
    })

    const titleRule = rules.find(
      (rule) =>
        rule.selector.includes('.ui-v2-session-header.ui-v2-session-header') &&
        rule.selector.trim().endsWith('h2'),
    )
    const iconRule = rules.find((rule) =>
      rule.selector.includes('.ui-v2-session-icon.ui-v2-session-icon'),
    )
    const declarations = (rule: import('postcss').Rule | undefined) =>
      Object.fromEntries(
        rule?.nodes.filter((node) => node.type === 'decl').map((node) => [node.prop, node.value]) ??
          [],
      )

    expect(declarations(titleRule)).toMatchObject({
      color: 'var(--ui-v2-color-text-strong)',
      'font-size': 'var(--ui-v2-type-section-size)',
    })
    expect(declarations(iconRule)).toMatchObject({
      color: 'var(--ui-v2-color-icon-brand)',
    })
  })

  it('wins the legacy focus cascade with an explicit three-pixel V2 ring', () => {
    let focusRule: import('postcss').Rule | undefined
    postcss.parse(componentCss).walkRules((rule) => {
      if (!focusRule && rule.selector.includes(':focus-visible')) focusRule = rule
    })

    expect(focusRule?.type).toBe('rule')
    if (!focusRule) return

    const normalizedSelector = focusRule.selector.split("'").join('"')
    expect(normalizedSelector).toContain(
      '[data-ui-system="v2"][data-ui-system="v2"][data-ui-system="v2"]',
    )
    expect(normalizedSelector).toContain(
      '[data-ui-system="v2-portal"][data-ui-system="v2-portal"][data-ui-system="v2-portal"]',
    )

    const declarations = Object.fromEntries(
      focusRule.nodes.filter((node) => node.type === 'decl').map((node) => [node.prop, node.value]),
    )
    expect(declarations).toMatchObject({
      outline: 'var(--ui-v2-stroke-focus) solid var(--ui-v2-color-border-focus)',
      'outline-offset': 'var(--ui-v2-spacing-2)',
      'border-color': 'var(--ui-v2-color-border-focus)',
      'box-shadow': 'none',
    })
  })
})
