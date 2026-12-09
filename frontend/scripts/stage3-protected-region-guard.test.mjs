import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'
import {
  DASHBOARD_MARKET_REGION_PATH,
  DASHBOARD_MARKET_REGION_SHA256,
  NATIVE_M3_DASHBOARD_MARKET_REGION_EVIDENCE,
  NATIVE_M3_DASHBOARD_MARKET_REGION_KIND,
  NATIVE_M3_DASHBOARD_MARKET_REGION_SHA256,
  assertNativeM3DashboardHeroTokens,
  dashboardMarketRegionEvidence,
  extractDashboardMarketSections,
  resolveDashboardMarketRegionDisposition,
} from './lib/stage3-protected-region-guard.mjs'

const scriptDir = path.dirname(fileURLToPath(import.meta.url))
const repoRoot = path.resolve(scriptDir, '..', '..')

function canonicalDashboardSource() {
  return fs.readFileSync(path.join(repoRoot, DASHBOARD_MARKET_REGION_PATH), 'utf8')
}

describe('Stage 3 protected Home market region', () => {
  it('binds the versioned six-section base contract', () => {
    const evidence = dashboardMarketRegionEvidence(canonicalDashboardSource())
    expect(evidence.sha256).toBe(NATIVE_M3_DASHBOARD_MARKET_REGION_SHA256)
    expect(evidence.bytes).toBe(4589)
    expect(evidence.sections.map(({ id, bytes }) => [id, bytes])).toEqual([
      ['market-computed', 447],
      ['open-market', 110],
      ['template-hero', 988],
      ['hero-disabled-css', 61],
      ['hero-focus-css', 220],
      ['hero-css', 2621],
    ])
  })

  it('keeps the historical f25c Home proof immutable beside the reviewed M3 successor', () => {
    expect(DASHBOARD_MARKET_REGION_SHA256).toBe(
      'f25c01dac38db208517047ffc0f2458e2c89868e988a6d7f68749221db106860',
    )
    expect(NATIVE_M3_DASHBOARD_MARKET_REGION_KIND).toBe('native-m3-dashboard-market-v1')
    expect(NATIVE_M3_DASHBOARD_MARKET_REGION_SHA256).toBe(
      '5d8d7c0357e2079d2743448c0d7dd409fa42fbac0e535180ea245cb24fc3ad02',
    )
    expect(NATIVE_M3_DASHBOARD_MARKET_REGION_EVIDENCE.sections.map(({ id }) => id)).toEqual([
      'market-computed',
      'open-market',
      'template-hero',
      'hero-disabled-css',
      'hero-focus-css',
      'hero-css',
    ])
  })

  it('admits only the reviewed Gold M3 hero successor', () => {
    const source = canonicalDashboardSource()
    const disposition = resolveDashboardMarketRegionDisposition(source)
    expect(disposition.kind).toBe(NATIVE_M3_DASHBOARD_MARKET_REGION_KIND)
    expect(disposition.evidence.sha256).toBe(NATIVE_M3_DASHBOARD_MARKET_REGION_SHA256)
    expect(disposition.evidence.bytes).toBe(NATIVE_M3_DASHBOARD_MARKET_REGION_EVIDENCE.bytes)
    expect(disposition.evidence.sections).toEqual(
      NATIVE_M3_DASHBOARD_MARKET_REGION_EVIDENCE.sections.map(({ id, bytes }) => ({ id, bytes })),
    )
    expect(disposition.kind).not.toBe('stage3-baseline')
  })

  it('fails closed when the M3 hero reintroduces a raw translucent white surface', () => {
    const source = canonicalDashboardSource()
    const heroSection = extractDashboardMarketSections(source).get('hero-css')
    expect(heroSection.includes('rgba(255, 255, 255')).toBe(false)
    expect(() => assertNativeM3DashboardHeroTokens(heroSection)).not.toThrow()
    expect(() => assertNativeM3DashboardHeroTokens(
      `${heroSection}\n.hero-btn--open { background: rgba(255, 255, 255, 0.96); }`,
    )).toThrow(/raw translucent surface/)

    const mutated = source.replace(
      heroSection,
      `${heroSection}\n/* stage10-unreviewed-hero-drift */`,
    )
    expect(mutated).not.toBe(source)
    expect(() => resolveDashboardMarketRegionDisposition(mutated)).toThrow(/drift/)
  })

  it('detects a mutation in every protected section', () => {
    const source = canonicalDashboardSource()
    const base = dashboardMarketRegionEvidence(source)
    for (const section of extractDashboardMarketSections(source).values()) {
      const insertionPoint = section.indexOf('\n')
      expect(insertionPoint).toBeGreaterThan(0)
      const mutatedSection = `${section.slice(0, insertionPoint + 1)}/* hostile-stage3-mutation */\n${section.slice(insertionPoint + 1)}`
      const mutated = source.replace(section, mutatedSection)
      expect(dashboardMarketRegionEvidence(mutated).sha256).not.toBe(base.sha256)
    }
  })

  it('fails closed when a required anchor is duplicated', () => {
    const source = canonicalDashboardSource()
    const duplicate = `${source}\nconst isMarketOpen = computed(() => marketRuntime.value.is_open)`
    expect(() => dashboardMarketRegionEvidence(duplicate)).toThrow(/exactly one anchor/)
  })

  it('does not use removable non-Market handlers as the open-market end anchor', () => {
    const source = canonicalDashboardSource()
    const openMarket = extractDashboardMarketSections(source).get('open-market')
    const withDifferentFollowingHandler = source.replace(
      openMarket,
      `${openMarket}\n\nasync function removableNonMarketHandlerFixture() {\n  return true\n}`,
    )
    expect(withDifferentFollowingHandler).not.toBe(source)
    expect(dashboardMarketRegionEvidence(withDifferentFollowingHandler).sha256).toBe(
      NATIVE_M3_DASHBOARD_MARKET_REGION_SHA256,
    )
  })
})
