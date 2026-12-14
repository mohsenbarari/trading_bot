import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'
import {
  M3_EXPECTED_ROUTE_COUNT,
  M3_REQUIRED_COLOR_ROLES,
  M3_STYLE_PATHS,
  assertDesignSystemM3Contract,
  checkIndexHtml,
  checkMainCss,
  checkRouteRegistry,
  collectM3GuardFindings,
  parseRouteContractEntries,
  parseRouterRoutePairs,
} from './lib/design-system-m3-guard.mjs'

const scriptDir = path.dirname(fileURLToPath(import.meta.url))
const frontendRoot = path.resolve(scriptDir, '..')

function read(relativePath) {
  return fs.readFileSync(path.join(frontendRoot, relativePath), 'utf8')
}

function currentSources() {
  return {
    styles: {
      tokens: read(M3_STYLE_PATHS.tokens),
      typography: read(M3_STYLE_PATHS.typography),
      motion: read(M3_STYLE_PATHS.motion),
      surfaces: read(M3_STYLE_PATHS.surfaces),
      overlays: read(M3_STYLE_PATHS.overlays),
      components: read(M3_STYLE_PATHS.components),
    },
    indexHtml: read('index.html'),
    mainCss: read('src/assets/main.css'),
    uiRouteContract: read('src/router/uiRouteContract.ts'),
    routerIndex: read('src/router/index.ts'),
  }
}

function withMutation(sources, mutate) {
  const next = structuredClone(sources)
  mutate(next)
  return next
}

function codes(findings) {
  return findings.map((finding) => finding.code)
}

function expectMutationToFail(sources, mutate, expectedCode) {
  const next = withMutation(sources, mutate)
  const findings = collectM3GuardFindings(next)
  expect(codes(findings)).toContain(expectedCode)
  expect(findings.every((finding) => typeof finding.file === 'string' && finding.detail)).toBe(true)
  expect(() => assertDesignSystemM3Contract(next)).toThrow(/Material Design 3 guard failed/)
}

describe('unified Material Design 3 guard', () => {
  const sources = currentSources()

  it('accepts the Stage 1 M3 foundation, theme bootstrap and 31-route registry', () => {
    expect(collectM3GuardFindings(sources)).toEqual([])
    expect(assertDesignSystemM3Contract(sources)).toEqual({
      colorRoles: 33,
      extTokens: 32,
      typescaleTokens: 27,
      motionTokens: 16,
      transitionClasses: 13,
      surfaceClasses: 7,
      overlaySelectors: 10,
      componentSelectors: 21,
      dsCompatTokens: 33,
      routes: M3_EXPECTED_ROUTE_COUNT,
    })
    expect(M3_REQUIRED_COLOR_ROLES).toContain('--md-sys-color-inverse-primary')
  })

  it('fails closed when a dark colour role disappears', () => {
    expectMutationToFail(
      sources,
      (next) => {
        next.styles.tokens = next.styles.tokens.replace(
          "  --md-sys-color-inverse-primary: #8c5a00;\n  --md-sys-color-shadow: #000000;\n\n  --md-ext-color-success",
          "  --md-sys-color-shadow: #000000;\n\n  --md-ext-color-success",
        )
      },
      'missing-m3-token',
    )
  })

  it('pins the Gold palette values instead of legacy amber surfaces', () => {
    expectMutationToFail(
      sources,
      (next) => {
        next.styles.tokens = next.styles.tokens.replace(
          '--md-sys-color-primary: #8c5a00;',
          '--md-sys-color-primary: #f59e0b;',
        )
      },
      'm3-token-value-drift',
    )
  })

  it('requires the reduced-motion collapse in motion.css', () => {
    expectMutationToFail(
      sources,
      (next) => {
        next.styles.motion = next.styles.motion.replace(
          '@media (prefers-reduced-motion: reduce) {',
          '@media (min-width: 1px) {',
        )
      },
      'missing-reduced-motion-block',
    )
  })

  it('rejects reintroducing the bare legacy fade recipe into M3 motion', () => {
    expectMutationToFail(
      sources,
      (next) => {
        next.styles.motion = `${next.styles.motion}\n.fade-enter-active { transition: opacity 200ms; }\n`
      },
      'bare-fade-reduced-motion',
    )
  })

  it('keeps the iOS text-entry zoom guard in typography.css', () => {
    expectMutationToFail(
      sources,
      (next) => {
        next.styles.typography = next.styles.typography.replace(
          'font-size: max(16px, 1rem);',
          'font-size: 0.875rem;',
        )
      },
      'm3-typography-input-zoom',
    )
  })

  it('keeps every tonal surface helper wired to an elevation level', () => {
    expectMutationToFail(
      sources,
      (next) => {
        next.styles.surfaces = next.styles.surfaces.replace(
          'box-shadow: var(--md-sys-elevation-level5);',
          'box-shadow: none;',
        )
      },
      'missing-m3-elevation-usage',
    )
  })

  it('keeps the overlay primitives on the translucent M3 scrim contract', () => {
    expectMutationToFail(
      sources,
      (next) => {
        next.styles.overlays = next.styles.overlays.replace(
          'background: var(--md-sys-color-scrim);',
          'background: rgba(15, 23, 42, 0.42);',
        )
      },
      'm3-overlay-opaque-scrim',
    )
    expectMutationToFail(
      sources,
      (next) => {
        next.styles.overlays = next.styles.overlays.replace('.ui-bottom-sheet__handle {', '.ui-bottom-sheet__grip {')
      },
      'missing-m3-overlay-selector',
    )
    expectMutationToFail(
      sources,
      (next) => {
        next.styles.overlays = next.styles.overlays.replaceAll('min-height: 48px;', 'min-height: 32px;')
      },
      'missing-m3-overlay-hit-target',
    )
    expectMutationToFail(
      sources,
      (next) => {
        next.styles.overlays = next.styles.overlays.replace('var(--md-sys-z-sheet)', '100')
      },
      'missing-m3-overlay-token',
    )
  })

  it('keeps the shared component primitives on the unified M3 contract', () => {
    expectMutationToFail(
      sources,
      (next) => {
        delete next.styles.components
      },
      'missing-m3-stylesheet',
    )
    expectMutationToFail(
      sources,
      (next) => {
        next.styles.components = next.styles.components.replace(
          '.ui-status-badge {',
          '.ui-status-pill {',
        )
      },
      'missing-m3-component-selector',
    )
    expectMutationToFail(
      sources,
      (next) => {
        next.styles.components = next.styles.components.replaceAll(
          'min-height: 48px;',
          'min-height: 32px;',
        )
      },
      'missing-m3-component-hit-target',
    )
    expectMutationToFail(
      sources,
      (next) => {
        next.styles.components = next.styles.components.replaceAll(
          'var(--md-sys-color-outline-variant)',
          'rgba(0, 0, 0, 0.1)',
        )
      },
      'missing-m3-component-token',
    )
    expectMutationToFail(
      sources,
      (next) => {
        next.styles.components = next.styles.components.replace(
          'width: min(100%, 1180px);',
          'width: min(100%, 900px);',
        )
      },
      'missing-m3-component-page-width',
    )
  })

  it('keeps index.html zoomable, colour-scheme aware and boot-recoverable', () => {
    expectMutationToFail(
      sources,
      (next) => {
        next.indexHtml = next.indexHtml.replace(
          'width=device-width, initial-scale=1.0, viewport-fit=cover',
          'width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover',
        )
      },
      'index-html-zoom',
    )
    expectMutationToFail(
      sources,
      (next) => {
        next.indexHtml = next.indexHtml.replace(
          '  <meta name="color-scheme" content="light dark">\n',
          '',
        )
      },
      'index-html-color-scheme',
    )
    expectMutationToFail(
      sources,
      (next) => {
        next.indexHtml = next.indexHtml
          .split('__startAppRecovery')
          .join('__appRecovery')
      },
      'index-html-boot-recovery',
    )
    expectMutationToFail(
      sources,
      (next) => {
        next.indexHtml = next.indexHtml.replace(
          '<meta name="referrer" content="no-referrer">',
          '',
        )
      },
      'index-html-referrer',
    )
  })

  it('keeps the Tailwind v4 @theme and the six M3 imports in main.css', () => {
    expect(sources.mainCss).toContain('@import "../styles/m3/components.css";')
    expectMutationToFail(
      sources,
      (next) => {
        next.mainCss = next.mainCss.replace('@import "../styles/m3/components.css";\n', '')
      },
      'main-css-import-order',
    )
    expectMutationToFail(
      sources,
      (next) => {
        next.mainCss = next.mainCss.replace('@import "../styles/m3/motion.css";\n', '')
      },
      'main-css-import-order',
    )
    expectMutationToFail(
      sources,
      (next) => {
        next.mainCss = next.mainCss.replace(
          "@theme {\n  --font-sans: 'Vazirmatn'",
          "@theme {\n  --font-sans: 'Inter'",
        )
      },
      'main-css-font-bridge',
    )
    expectMutationToFail(
      sources,
      (next) => {
        next.mainCss = next.mainCss.replace(
          '    --ds-safe-area-left: env(safe-area-inset-left, 0px);\n',
          '',
        )
      },
      'main-css-ds-compat',
    )
  })

  it('keeps all 31 routes registered in the contract and the router', () => {
    expect(parseRouteContractEntries(sources.uiRouteContract)).toHaveLength(31)
    expect(parseRouterRoutePairs(sources.routerIndex)).toHaveLength(31)
    expect(checkRouteRegistry(sources.uiRouteContract, sources.routerIndex)).toEqual([])

    const shortenedContract = sources.uiRouteContract.replace(
      "    path: '/login',\n",
      "    path: '/login-renamed',\n",
    )
    expect(codes(checkRouteRegistry(shortenedContract, sources.routerIndex))).toContain(
      'route-registry-drift',
    )

    const syntheticContract = `
export const uiRouteContract = [
  { path: '/', name: 'home', testId: 'route-home' },
] as const
`
    const syntheticRouter = `
const routes = [{ path: '/', name: 'home' }]
`
    expect(codes(checkRouteRegistry(syntheticContract, syntheticRouter))).toContain(
      'route-count-drift',
    )
  })

  it('reports one finding per problem and never throws on well-formed input', () => {
    expect(checkIndexHtml(sources.indexHtml)).toEqual([])
    expect(checkMainCss(sources.mainCss)).toEqual([])
    expect(collectM3GuardFindings(sources)).toHaveLength(0)
  })
})
