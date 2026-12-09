import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'
import {
  BINDING_PATHS,
  OFFICIAL_COUNTS,
  OFFICIAL_PHASES,
  assertBindingUnchanged,
  assertCleanOfficialBinding,
  assertEnvironmentSemantics,
  assertInteractionSemantics,
  assertMarketLifecycle,
  assertStateSemantics,
  assertPreSettleEvidence,
  buildPreSettleEvidence,
  buildSuccessSummary,
  canViewExpiredMarketHistory,
  classifyMarketLifecycleScenario,
  collectKeyAssertions,
  digestScenario,
  evaluateOfficialPass,
  hasListStateSurface,
  officialCounts,
  summarizeMarketLifecycle,
} from './lib/stage8-full-acceptance-contract.mjs'
import { NA_TAXONOMY } from './lib/stage8-full-acceptance-constants.mjs'
import {
  STAGE8_ROUTE_NAMES,
  deriveOfficialCounts,
  getRouteDescriptor,
} from './lib/stage8-full-acceptance-descriptors.mjs'
import {
  ADMIN_USER_ID,
  ENVIRONMENTS,
  PUBLIC_USER_ID,
  apiFixture,
  isErrorInjectablePath,
  isIdentityBootstrapPath,
  stateApplicability,
  interactionApplicability,
  environmentApplicability,
} from './lib/stage8-full-acceptance-runtime.mjs'

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..')
const browserSource = fs.readFileSync(
  path.join(repoRoot, 'frontend/scripts/stage8-full-acceptance-browser.mjs'),
  'utf8',
)
const runtimeSource = fs.readFileSync(
  path.join(repoRoot, 'frontend/scripts/lib/stage8-full-acceptance-runtime.mjs'),
  'utf8',
)

const ROUTES = [
  'home',
  'setup-password',
  'login',
  'market',
  'operations',
  'operations-customers',
  'operations-customers-detail',
  'operations-accountants',
  'operations-accountants-detail',
  'account',
  'account-security',
  'account-storage',
  'account-notifications',
  'messenger',
  'public-profile',
  'profile',
  'settings',
  'admin',
  'admin-invitations',
  'admin-channels',
  'admin-users',
  'admin-user-profile',
  'admin-commodities',
  'admin-messages',
  'admin-system',
  'invite-landing',
  'web-register',
  'notifications',
  'share-receive',
  'system-recovery',
]

function officialCounters() {
  const counts = officialCounts()
  return {
    accessCellsExpected: counts.accessExpected,
    accessCellsExecuted: counts.accessExecuted,
    accessCellsPassed: counts.accessPassed,
    routeViewportExpected: counts.viewportExpected,
    routeViewportExecuted: counts.viewportExecuted,
    routeViewportPassed: counts.viewportPassed,
    stateTotal: counts.stateTotal,
    stateExecuted: counts.stateExecuted,
    stateNotApplicable: counts.stateNotApplicable,
    statePassed: counts.statePassed,
    interactionTotal: counts.interactionTotal,
    interactionExecuted: counts.interactionExecuted,
    interactionNotApplicable: counts.interactionNotApplicable,
    interactionPassed: counts.interactionPassed,
    environmentTotal: counts.environmentTotal,
    environmentExecuted: counts.environmentExecuted,
    environmentNotApplicable: counts.environmentNotApplicable,
    environmentPassed: counts.environmentPassed,
  }
}

function officialInput(overrides = {}) {
  return {
    officialRun: true,
    failed: 0,
    sourceDriftCount: 0,
    uniqueIdCount: 960,
    duplicateIdCount: 0,
    counters: officialCounters(),
    server: { unknownApiRequests: 0, mutatingApiRequests: 0 },
    diagnosticTotals: {
      unexpectedConsole: 0,
      pageErrors: 0,
      externalRequests: 0,
      requestFailuresOutsideOffline: 0,
      unknownApiRequests: 0,
      mutatingApiRequests: 0,
      sourceDriftCount: 0,
    },
    taxonomyCounts: { productNotApplicable: 0, canonicalAlias: 0, harnessDeferred: 0 },
    ...overrides,
  }
}

describe('Stage 8 official pass invariants', () => {
  it('passes only the exact official matrix', () => {
    expect(evaluateOfficialPass(officialInput())).toEqual({ passed: true, failures: [] })
  })

  it.each([
    ['accessCellsExecuted', 269],
    ['accessCellsPassed', 269],
    ['routeViewportExecuted', 239],
    ['routeViewportPassed', 239],
    ['stateTotal', officialCounts().stateTotal - 1],
    ['stateExecuted', officialCounts().stateExecuted - 1],
    ['stateNotApplicable', officialCounts().stateNotApplicable - 1],
    ['statePassed', officialCounts().statePassed - 1],
    ['interactionTotal', officialCounts().interactionTotal - 1],
    ['interactionExecuted', officialCounts().interactionExecuted - 1],
    ['interactionNotApplicable', officialCounts().interactionNotApplicable - 1],
    ['interactionPassed', officialCounts().interactionPassed - 1],
    ['environmentTotal', officialCounts().environmentTotal - 1],
    ['environmentExecuted', officialCounts().environmentExecuted - 1],
    ['environmentNotApplicable', officialCounts().environmentNotApplicable - 1],
    ['environmentPassed', officialCounts().environmentPassed - 1],
  ])('fails when %s is mutated to %s', (key, value) => {
    const counters = officialCounters()
    counters[key] = value
    const result = evaluateOfficialPass(officialInput({ counters }))
    expect(result.passed).toBe(false)
    expect(result.failures.some((item) => item.includes(key))).toBe(true)
  })

  it('fails when any official phase is missing', () => {
    const result = evaluateOfficialPass(officialInput({ officialRun: false }))
    expect(result.passed).toBe(false)
    expect(result.failures.join(' ')).toMatch(/official phases/)
  })

  it('fails on sourceDrift', () => {
    const result = evaluateOfficialPass(officialInput({ sourceDriftCount: 1 }))
    expect(result.passed).toBe(false)
    expect(result.failures.join(' ')).toMatch(/sourceDrift/)
  })

  it('fails on duplicate or missing scenario ids', () => {
    expect(evaluateOfficialPass(officialInput({ uniqueIdCount: 959 })).passed).toBe(false)
    expect(evaluateOfficialPass(officialInput({ duplicateIdCount: 1 })).passed).toBe(false)
  })

  it('fails on failed scenarios', () => {
    expect(evaluateOfficialPass(officialInput({ failed: 1 })).passed).toBe(false)
  })

  it('fails on unknown, mutating, console, page, external, and non-offline request failures', () => {
    expect(
      evaluateOfficialPass(officialInput({ server: { unknownApiRequests: 1, mutatingApiRequests: 0 } }))
        .passed,
    ).toBe(false)
    expect(
      evaluateOfficialPass(officialInput({ server: { unknownApiRequests: 0, mutatingApiRequests: 1 } }))
        .passed,
    ).toBe(false)
    expect(
      evaluateOfficialPass(
        officialInput({
          diagnosticTotals: {
            unexpectedConsole: 1,
            pageErrors: 0,
            externalRequests: 0,
            requestFailuresOutsideOffline: 0,
          },
        }),
      ).passed,
    ).toBe(false)
    expect(
      evaluateOfficialPass(
        officialInput({
          diagnosticTotals: {
            unexpectedConsole: 0,
            pageErrors: 1,
            externalRequests: 0,
            requestFailuresOutsideOffline: 0,
          },
        }),
      ).passed,
    ).toBe(false)
    expect(
      evaluateOfficialPass(
        officialInput({
          diagnosticTotals: {
            unexpectedConsole: 0,
            pageErrors: 0,
            externalRequests: 1,
            requestFailuresOutsideOffline: 0,
          },
        }),
      ).passed,
    ).toBe(false)
    expect(
      evaluateOfficialPass(
        officialInput({
          diagnosticTotals: {
            unexpectedConsole: 0,
            pageErrors: 0,
            externalRequests: 0,
            requestFailuresOutsideOffline: 1,
            unknownApiRequests: 0,
            mutatingApiRequests: 0,
            sourceDriftCount: 0,
          },
        }),
      ).passed,
    ).toBe(false)
    expect(
      evaluateOfficialPass(
        officialInput({
          diagnosticTotals: {
            unexpectedConsole: 0,
            pageErrors: 0,
            externalRequests: 0,
            requestFailuresOutsideOffline: 0,
            unknownApiRequests: 1,
            mutatingApiRequests: 0,
            sourceDriftCount: 0,
          },
        }),
      ).passed,
    ).toBe(false)
    expect(
      evaluateOfficialPass(officialInput({ taxonomyCounts: { harnessDeferred: 1 } })).passed,
    ).toBe(false)
  })

  it('locks official phase names and unique id total', () => {
    expect(OFFICIAL_PHASES).toEqual(['access', 'viewport', 'state', 'interaction', 'environment'])
    expect(OFFICIAL_COUNTS.uniqueScenarioIds).toBe(960)
  })
})

describe('Stage 8 clean-source binding', () => {
  it('rejects dirty porcelain, staged, or worktree diffs', () => {
    expect(assertCleanOfficialBinding({ porcelain: ' M file', stagedDiff: '', worktreeDiff: '' })).not.toEqual(
      [],
    )
    expect(assertCleanOfficialBinding({ porcelain: '', stagedDiff: 'diff', worktreeDiff: '' })).not.toEqual([])
    expect(assertCleanOfficialBinding({ porcelain: '', stagedDiff: '', worktreeDiff: 'diff' })).not.toEqual([])
    expect(assertCleanOfficialBinding({ porcelain: '', stagedDiff: '', worktreeDiff: '' })).toEqual([])
  })

  it('detects each binding field drift', () => {
    const before = {
      branch: 'main',
      commit: 'aaa',
      tree: 'bbb',
      porcelain: '',
      stagedDiff: '',
      worktreeDiff: '',
      hashes: Object.fromEntries(BINDING_PATHS.map((rel) => [rel, 'h1'])),
    }
    for (const key of ['branch', 'commit', 'tree', 'porcelain', 'stagedDiff', 'worktreeDiff']) {
      const after = { ...before, hashes: { ...before.hashes }, [key]: 'changed' }
      expect(assertBindingUnchanged(before, after).some((item) => item.includes(key))).toBe(true)
    }
    const hashAfter = { ...before, hashes: { ...before.hashes, [BINDING_PATHS[0]]: 'h2' } }
    expect(assertBindingUnchanged(before, hashAfter).join(' ')).toMatch(BINDING_PATHS[0])
  })

  it('binds UserProfile and authority sources', () => {
    expect(BINDING_PATHS).toContain('frontend/src/components/UserProfile.vue')
    expect(BINDING_PATHS).toContain('frontend/src/components/UserProfile.test.ts')
    expect(BINDING_PATHS).toContain('frontend/src/router/index.ts')
    expect(BINDING_PATHS).toContain('frontend/src/utils/auth.ts')
    expect(BINDING_PATHS).toContain('models/user.py')
    expect(BINDING_PATHS).toContain('docs/uiux-stage8-acceptance-rollout/ACCEPTANCE_MATRIX.json')
  })

  it('forbids official dirty-run allowance in the runner', () => {
    expect(browserSource).not.toMatch(/ALLOWED_DIRTY/)
    expect(browserSource).toMatch(/assertCleanOfficialBinding/)
    expect(browserSource).toMatch(/evaluateOfficialPass/)
    expect(browserSource).toMatch(/selectedRoutes\.length === matrix\.routes\.length/)
    expect(browserSource).toMatch(/sourceDrift/)
  })
})

describe('Stage 8 applicability counts stay source-bound', () => {
  it('derives executed and N/A counts from route descriptors', () => {
    const derived = deriveOfficialCounts()
    let stateYes = 0
    let stateNo = 0
    let interactionYes = 0
    let interactionNo = 0
    let environmentYes = 0
    let environmentNo = 0
    for (const route of ROUTES) {
      for (const item of stateApplicability(route)) {
        if (item.applicable) stateYes += 1
        else stateNo += 1
      }
      for (const item of interactionApplicability(route)) {
        if (item.applicable) interactionYes += 1
        else interactionNo += 1
      }
      for (const environment of ENVIRONMENTS) {
        if (environmentApplicability(route, environment).applicable) environmentYes += 1
        else environmentNo += 1
      }
    }
    expect(ROUTES).toHaveLength(30)
    expect(stateYes + stateNo).toBe(240)
    expect(interactionYes + interactionNo).toBe(120)
    expect(environmentYes + environmentNo).toBe(90)
    expect(stateYes).toBe(derived.stateExecuted)
    expect(stateNo).toBe(derived.stateNotApplicable)
    expect(interactionYes).toBe(derived.interactionExecuted)
    expect(interactionNo).toBe(derived.interactionNotApplicable)
    expect(environmentYes).toBe(derived.environmentExecuted)
    expect(environmentNo).toBe(derived.environmentNotApplicable)
    expect(derived.uniqueScenarioIds).toBe(960)
    expect(OFFICIAL_COUNTS.stateExecuted).toBe(derived.stateExecuted)
  })
})

describe('Stage 8 descriptor contract is fail-closed', () => {
  it('does not fall back to all states or first render-route profile', () => {
    expect(runtimeSource).not.toMatch(/return ALL_STATES\.map\(yes\)/)
    expect(runtimeSource).not.toMatch(/deriveExpectedOutcome\(route, profile\)\.kind === 'render-route'/)
    expect(runtimeSource).toMatch(/descriptor\.renderProfileId/)
    expect(runtimeSource).toMatch(/stateApplicabilityFromDescriptor/)
  })

  it('marks stale N/A only where source cannot start a second in-flight GET', () => {
    expect(getRouteDescriptor('market').states.stale.applicable).toBe(false)
    expect(getRouteDescriptor('market').states.stale.reason).toMatch(/isFetching/)
    expect(getRouteDescriptor('operations-customers').states.stale.applicable).toBe(false)
    expect(getRouteDescriptor('operations-customers').states.stale.reason).toMatch(
      /\/api\/customers\/owner-relations/,
    )
    expect(getRouteDescriptor('operations-customers-detail').states.stale.applicable).toBe(false)
    expect(getRouteDescriptor('operations-accountants').states.stale.applicable).toBe(false)
    expect(getRouteDescriptor('operations-accountants-detail').states.stale.applicable).toBe(false)
    expect(getRouteDescriptor('admin-users').states.stale.applicable).toBe(false)
    expect(getRouteDescriptor('admin-users').states.stale.reason).toMatch(/usersRequestSequence/)
    expect(getRouteDescriptor('account-notifications').states.stale.applicable).toBe(false)
    expect(getRouteDescriptor('account-notifications').states.stale.reason).toMatch(/activeHistoryRequest/)
    expect(getRouteDescriptor('admin-commodities').states.stale.applicable).toBe(false)
    expect(getRouteDescriptor('admin-invitations').states.stale.applicable).toBe(false)
    expect(getRouteDescriptor('admin-invitations').states.stale.reason).toMatch(/pending-refresh-btn/)
    expect(getRouteDescriptor('messenger').states.loading.applicable).toBe(true)
    expect(getRouteDescriptor('messenger').states.loading.endpoint).toBe('/api/chat/conversations')
    expect(getRouteDescriptor('messenger').states.slow.applicable).toBe(true)
    expect(getRouteDescriptor('messenger').states.empty.applicable).toBe(true)
    expect(getRouteDescriptor('messenger').states.dense.applicable).toBe(true)
    expect(getRouteDescriptor('messenger').states.error.applicable).toBe(true)
    expect(getRouteDescriptor('messenger').states.offline.applicable).toBe(false)
    expect(getRouteDescriptor('messenger').states.stale.applicable).toBe(false)
    expect(getRouteDescriptor('operations-customers-detail').touch.selector).toMatch(/ds-workspace-back/)
    expect(getRouteDescriptor('operations-customers-detail').states.loading.endpoint).toBe(
      '/api/customers/owner-relations',
    )
    expect(getRouteDescriptor('operations-accountants-detail').states.loading.endpoint).toBe(
      '/api/accountants/owner-relations',
    )
  })

  it('binds applicable loading and slow cells to an injectable page-data endpoint', () => {
    expect(getRouteDescriptor('public-profile').states.loading.endpoint).toBe(
      `/api/users-public/${PUBLIC_USER_ID}`,
    )
    expect(getRouteDescriptor('admin-user-profile').states.loading.endpoint).toBe(
      `/api/users/${ADMIN_USER_ID}`,
    )
    expect(getRouteDescriptor('web-register').states.loading.endpoint).toBe(
      '/api/auth/registration-context',
    )
    for (const name of STAGE8_ROUTE_NAMES) {
      const descriptor = getRouteDescriptor(name)
      for (const state of ['loading', 'slow']) {
        const cell = descriptor.states[state]
        if (!cell.applicable) continue
        expect(cell.endpoint, `${name}/${state} missing injectable endpoint`).toMatch(/^\/api\//)
      }
    }
  })

  it('keeps general /settings free of session-list states', () => {
    const settings = getRouteDescriptor('settings')
    expect(settings.states.loading.applicable).toBe(false)
    expect(settings.states.empty.applicable).toBe(false)
    expect(settings.states.dense.applicable).toBe(false)
    expect(settings.states.stale.applicable).toBe(false)
    expect(settings.states.error.applicable).toBe(false)
    expect(settings.states.offline.applicable).toBe(false)
    expect(settings.states.loading.reason).toMatch(/account\/security/)
    expect(hasListStateSurface('settings')).toBe(false)
    expect(hasListStateSurface('account-security')).toBe(true)
  })

  it('renders denied admin subviews with senior-admin, not middle-admin', () => {
    expect(getRouteDescriptor('admin-channels').renderProfileId).toBe('senior-admin')
    expect(getRouteDescriptor('admin-commodities').renderProfileId).toBe('senior-admin')
    expect(getRouteDescriptor('admin-messages').renderProfileId).toBe('senior-admin')
    expect(getRouteDescriptor('admin-system').renderProfileId).toBe('senior-admin')
    expect(getRouteDescriptor('admin').renderProfileId).toBe('middle-admin')
    expect(getRouteDescriptor('admin-invitations').renderProfileId).toBe('middle-admin')
    expect(getRouteDescriptor('admin-users').renderProfileId).toBe('middle-admin')
  })

  it('makes login and web-register touch N/A and setup-password touch explicit', () => {
    expect(getRouteDescriptor('login').touch.applicable).toBe(false)
    expect(getRouteDescriptor('web-register').touch.applicable).toBe(false)
    expect(getRouteDescriptor('market').touch.applicable).toBe(false)
    expect(getRouteDescriptor('messenger').touch.selector).toMatch(/header-btn\.back-btn/)
    expect(getRouteDescriptor('setup-password').touch.applicable).toBe(true)
    expect(getRouteDescriptor('setup-password').touch.selector).toMatch(/password-toggle/)
    expect(getRouteDescriptor('invite-landing').touch.expectedName).toBe('web-register')
  })

  it('treats system-recovery home navigation as the expected guest landing', () => {
    const recovery = getRouteDescriptor('system-recovery')
    expect(recovery.touch.applicable).toBe(true)
    expect(recovery.touch.allowNavigation).toBe(true)
    expect(recovery.touch.expectedName).toBe('login')
    expect(recovery.states.normal.applicable).toBe(true)
    expect(recovery.states.loading.applicable).toBe(false)
  })

  it('requires a source reason for every N/A cell', () => {
    for (const route of ROUTES) {
      for (const item of stateApplicability(route)) {
        if (!item.applicable) expect(item.reason).toMatch(/\S/)
      }
      for (const item of interactionApplicability(route)) {
        if (!item.applicable) expect(item.reason).toMatch(/\S/)
      }
    }
    expect(deriveOfficialCounts().naReasons.every((item) => item.reason)).toBe(true)
  })

  it('binds the descriptor module into the official hash set', () => {
    expect(BINDING_PATHS).toContain('frontend/scripts/lib/stage8-full-acceptance-descriptors.mjs')
    expect(BINDING_PATHS).toContain('frontend/scripts/lib/stage8-full-acceptance-constants.mjs')
    expect(browserSource).toMatch(/getRouteDescriptor/)
    expect(browserSource).toMatch(/waitForPendingRequest/)
    expect(browserSource).toMatch(/waitForMountedPendingMidProbe/)
    expect(browserSource).not.toMatch(/s8stale/)
    expect(browserSource).toMatch(/unnamedFingerprints/)
    expect(browserSource).toMatch(/releaseHeldRequest/)
    expect(browserSource).toMatch(/holdEndpoint/)
    expect(runtimeSource).toMatch(/releaseHeldRequest/)
    expect(runtimeSource).toMatch(/shouldHoldLoadingPath/)
    expect(runtimeSource).toMatch(/offer-card-wrap/)
    expect(runtimeSource).toMatch(/offers-empty-state/)
    expect(runtimeSource).toMatch(/category: 'trade'/)
  })
})

describe('Stage 8 state-specific assertions', () => {
  const settled = {
    loadingVisible: false,
    settledVisible: true,
    emptyVisible: false,
    emptyNamed: false,
    listItemCount: 0,
    lastItemAccessible: true,
    denseVisible: false,
    errorVisible: false,
    offlineVisible: false,
    landedRecovery: false,
    staleOldVisible: false,
    staleFreshVisible: true,
    identityBootstrapBroken: false,
    identityRequestCount: 1,
    staleOldCompletedAt: 20,
    staleNewCompletedAt: 10,
    staleTargetHits: 2,
    documentOverflow: false,
    internalStripOverflow: false,
  }

  it('requires a real loading UI before settle and rejects remount storms', () => {
    expect(
      assertStateSemantics(
        settled,
        { loadingVisible: true, pendingRequest: true, identityRequestCount: 1 },
        'loading',
        'none',
        'render-route',
        'account-security',
      ),
    ).toEqual([])
    expect(
      assertStateSemantics(
        settled,
        { loadingVisible: true, pendingRequest: false },
        'loading',
        'none',
        'render-route',
        'account-security',
      ),
    ).toContain('loading mid-probe ran without a pending request')
    expect(
      assertStateSemantics(
        settled,
        { loadingVisible: false, pendingRequest: true },
        'loading',
        'none',
        'render-route',
        'account-security',
      ),
    ).toContain('loading UI not observed before settle')
    expect(
      assertStateSemantics(
        { ...settled, loadingVisible: true, settledVisible: false },
        { loadingVisible: true, pendingRequest: true },
        'loading',
        'none',
        'render-route',
        'account-security',
      ),
    ).toContain('loading did not settle')
    expect(
      assertStateSemantics(
        settled,
        { loadingVisible: true, pendingRequest: true, identityRequestCount: 4 },
        'loading',
        'none',
        'render-route',
        'account-security',
      ),
    ).toContain('loading remounted identity 4 times')
  })

  it('requires named empty UI without ordinary or dense rows', () => {
    expect(
      assertStateSemantics(
        { ...settled, emptyVisible: true, emptyNamed: true },
        null,
        'empty',
        'none',
        'render-route',
        'account-security',
      ),
    ).toEqual([])
    expect(assertStateSemantics(settled, null, 'empty', 'none', 'render-route', 'account-security')).toContain(
      'empty state UI not observed',
    )
    expect(
      assertStateSemantics(
        { ...settled, emptyVisible: true, emptyNamed: false },
        null,
        'empty',
        'none',
        'render-route',
        'account-security',
      ),
    ).toContain('empty state missing accessible name')
    expect(
      assertStateSemantics(
        { ...settled, emptyVisible: true, emptyNamed: true, listItemCount: 2 },
        null,
        'empty',
        'none',
        'render-route',
        'account-security',
      ),
    ).toContain('empty state still shows 2 items')
  })

  it('requires dense inventory, last-item access, and strip overflow isolation', () => {
    expect(
      assertStateSemantics(
        {
          ...settled,
          listItemCount: 24,
          lastItemAccessible: true,
          documentOverflow: true,
          internalStripOverflow: true,
        },
        null,
        'dense',
        'none',
        'render-route',
        'operations-customers',
      ),
    ).toEqual([])
    expect(
      assertStateSemantics(settled, null, 'dense', 'none', 'render-route', 'operations-customers'),
    ).toContain('dense list rendered 0 items')
    expect(
      assertStateSemantics(
        { ...settled, listItemCount: 24, lastItemAccessible: false },
        null,
        'dense',
        'none',
        'render-route',
        'operations-customers',
      ),
    ).toContain('dense last item is not accessible')
    expect(
      assertStateSemantics(
        {
          ...settled,
          listItemCount: 24,
          lastItemAccessible: true,
          documentOverflow: true,
          internalStripOverflow: false,
        },
        null,
        'dense',
        'none',
        'render-route',
        'operations-customers',
      ),
    ).toContain('dense document overflow is not confined to an internal strip')
  })

  it('requires error UI, healthy identity, and no recovery escape', () => {
    expect(
      assertStateSemantics(
        { ...settled, errorVisible: true },
        null,
        'error',
        'none',
        'render-route',
        'account-security',
      ),
    ).toEqual([])
    expect(assertStateSemantics(settled, null, 'error', 'none', 'render-route', 'account-security')).toContain(
      'error UI not observed',
    )
    expect(
      assertStateSemantics(
        { ...settled, errorVisible: true, landedRecovery: true },
        null,
        'error',
        'none',
        'render-route',
        'account-security',
      ),
    ).toContain('error state left the route for system recovery')
    expect(
      assertStateSemantics(
        { ...settled, errorVisible: true, identityBootstrapBroken: true },
        null,
        'error',
        'none',
        'render-route',
        'account-security',
      ),
    ).toContain('error state broke identity bootstrap')
  })

  it('requires slow to show loading then a non-empty/error settle', () => {
    expect(
      assertStateSemantics(
        settled,
        { loadingVisible: true, pendingRequest: true },
        'slow',
        'none',
        'render-route',
        'account-security',
      ),
    ).toEqual([])
    expect(
      assertStateSemantics(
        settled,
        { loadingVisible: false, pendingRequest: true },
        'slow',
        'none',
        'render-route',
        'account-security',
      ),
    ).toContain('slow state never showed loading')
    expect(
      assertStateSemantics(
        settled,
        { loadingVisible: true, pendingRequest: false },
        'slow',
        'none',
        'render-route',
        'account-security',
      ),
    ).toContain('slow mid-probe ran without a pending request')
    expect(
      assertStateSemantics(
        { ...settled, emptyVisible: true, listItemCount: 0 },
        { loadingVisible: true },
        'slow',
        'none',
        'render-route',
        'account-security',
      ),
    ).toContain('slow settled into premature empty')
    expect(
      assertStateSemantics(
        { ...settled, emptyVisible: true, listItemCount: 0 },
        { loadingVisible: true, pendingRequest: true },
        'slow',
        'none',
        'render-route',
        'profile',
      ),
    ).toEqual([])
    expect(
      assertStateSemantics(
        { ...settled, errorVisible: true, settledVisible: false },
        { loadingVisible: true, pendingRequest: true },
        'slow',
        'none',
        'render-route',
        'account-security',
      ),
    ).toContain('slow settled into premature error')
  })

  it('requires offline fallback without recovery', () => {
    expect(
      assertStateSemantics(
        { ...settled, offlineVisible: true },
        null,
        'offline',
        'none',
        'render-route',
        'account-security',
      ),
    ).toEqual([])
    expect(assertStateSemantics(settled, null, 'offline', 'none', 'render-route', 'account-security')).toContain(
      'offline/fallback UI not observed',
    )
    expect(
      assertStateSemantics(
        { ...settled, offlineVisible: true, landedRecovery: true },
        null,
        'offline',
        'none',
        'render-route',
        'account-security',
      ),
    ).toContain('offline state left the route for system recovery')
  })

  it('requires a real stale race that cannot overwrite newer state', () => {
    expect(assertStateSemantics(settled, null, 'stale', 'none', 'render-route', 'admin-users')).toEqual([])
    expect(
      assertStateSemantics(
        { ...settled, staleTargetHits: 1 },
        null,
        'stale',
        'none',
        'render-route',
        'admin-users',
      ),
    ).toContain('stale endpoint requested 1 times')
    expect(
      assertStateSemantics(
        { ...settled, staleOldVisible: true },
        null,
        'stale',
        'none',
        'render-route',
        'admin-users',
      ),
    ).toContain('stale response overwrote newer state')
    expect(
      assertStateSemantics(
        { ...settled, staleFreshVisible: false },
        null,
        'stale',
        'none',
        'render-route',
        'admin-users',
      ),
    ).toContain('fresh stale-race marker not observed')
    expect(
      assertStateSemantics(
        { ...settled, staleOldCompletedAt: 5, staleNewCompletedAt: 10 },
        null,
        'stale',
        'none',
        'render-route',
        'admin-users',
      ),
    ).toContain('stale race did not deliver the old response after the fresh one')
    expect(hasListStateSurface('account-security')).toBe(true)
    expect(hasListStateSurface('settings')).toBe(false)
  })
})

describe('Stage 8 interaction-specific assertions', () => {
  it('requires a real keyboard cycle, focus-visible, and no Escape mutation', () => {
    expect(
      assertInteractionSemantics(
        {
          focusInViewport: true,
          tabCycleObserved: true,
          focusVisible: true,
          escapeOpenedMutation: false,
          modalOpen: false,
        },
        'keyboard',
        'none',
      ),
    ).toEqual([])
    expect(
      assertInteractionSemantics({ focusInViewport: false, tabCycleObserved: true, focusVisible: true }, 'keyboard', 'none'),
    ).toContain('keyboard focus outside viewport')
    expect(
      assertInteractionSemantics({ focusInViewport: true, tabCycleObserved: false, focusVisible: true }, 'keyboard', 'none'),
    ).toContain('Tab/Shift+Tab cycle not observed')
    expect(
      assertInteractionSemantics({ focusInViewport: true, tabCycleObserved: true, focusVisible: false }, 'keyboard', 'none'),
    ).toContain('keyboard focus-visible was not observed')
    expect(
      assertInteractionSemantics(
        { focusInViewport: true, tabCycleObserved: true, focusVisible: true, modalOpen: true, focusInsideModal: false },
        'keyboard',
        'none',
      ),
    ).toContain('modal focus was not contained')
  })

  it('requires a real non-mutating pointer activation', () => {
    expect(assertInteractionSemantics({ touchActivated: true, mutatingProductRequest: false }, 'touch', 'none')).toEqual(
      [],
    )
    expect(assertInteractionSemantics({ touchActivated: false }, 'touch', 'none')).toContain(
      'touch/pointer did not activate a safe control',
    )
    expect(
      assertInteractionSemantics({ touchActivated: true, mutatingProductRequest: true }, 'touch', 'none'),
    ).toContain('touch activated a mutating product endpoint')
  })

  it('requires real 200% zoom geometry', () => {
    expect(
      assertInteractionSemantics(
        {
          visualScale: 2,
          documentOverflow: false,
          appOverflow: false,
          clippedControlCount: 0,
          clippedTextCount: 0,
          ctaAboveNav: true,
          bottomNavClipped: false,
          modalOpen: false,
        },
        'zoom-200',
        'none',
      ),
    ).toEqual([])
    expect(assertInteractionSemantics({ visualScale: 1, ctaAboveNav: true }, 'zoom-200', 'none')).toContain(
      'zoom scale 1 != 2',
    )
    expect(
      assertInteractionSemantics({ visualScale: 2, documentOverflow: true, ctaAboveNav: true }, 'zoom-200', 'none'),
    ).toContain('document overflow at 200% zoom')
    expect(
      assertInteractionSemantics(
        {
          visualScale: 2,
          documentOverflow: true,
          appOverflow: true,
          internalStripOverflow: true,
          clippedControlCount: 0,
          clippedTextCount: 0,
          ctaAboveNav: true,
          bottomNavClipped: false,
          modalOpen: false,
        },
        'zoom-200',
        'none',
      ),
    ).toEqual([])
  })

  it('requires Stage 7 reduced-motion tokens', () => {
    expect(
      assertInteractionSemantics({ reducedMotion: true, v2MotionMs: 1, protectedFadeMs: 200 }, 'reduced-motion', 'none'),
    ).toEqual([])
    expect(assertInteractionSemantics({ reducedMotion: false, v2MotionMs: 1 }, 'reduced-motion', 'none')).toContain(
      'prefers-reduced-motion is not reduce',
    )
    expect(
      assertInteractionSemantics({ reducedMotion: true, v2MotionMs: 180 }, 'reduced-motion', 'none'),
    ).toContain('NONE reduced-motion token 180ms')
    expect(
      assertInteractionSemantics({ reducedMotion: true, protectedFadeMs: 1 }, 'reduced-motion', 'full'),
    ).toContain('protected fade changed to 1ms')
    expect(
      assertInteractionSemantics({ reducedMotion: true, protectedFadeMs: 200 }, 'reduced-motion', 'mixed'),
    ).toEqual([])
  })
})

describe('Stage 8 environment separation', () => {
  it('keeps mobile-browser free of Telegram and standalone', () => {
    expect(
      assertEnvironmentSemantics(
        {
          environmentName: 'mobile-browser',
          hasTelegramBridge: false,
          standalone: false,
          serviceWorkerControlled: false,
        },
        'mobile-browser',
      ),
    ).toEqual([])
    expect(
      assertEnvironmentSemantics({ environmentName: 'mobile-browser', hasTelegramBridge: true }, 'mobile-browser'),
    ).toContain('mobile-browser injected a Telegram bridge')
    expect(
      assertEnvironmentSemantics({ environmentName: 'mobile-browser', standalone: true }, 'mobile-browser'),
    ).toContain('mobile-browser reported standalone display-mode')
  })

  it('names PWA as simulation and forbids claiming a blocked worker is installed', () => {
    expect(ENVIRONMENTS).toEqual(['mobile-browser', 'pwa-simulation', 'telegram-webview-non-messenger'])
    expect(
      assertEnvironmentSemantics(
        {
          environmentName: 'pwa-simulation',
          standalone: true,
          serviceWorkerControlled: false,
          hasTelegramBridge: false,
        },
        'pwa-simulation',
      ),
    ).toEqual([])
    expect(
      assertEnvironmentSemantics(
        { environmentName: 'pwa-simulation', standalone: true, serviceWorkerControlled: true },
        'pwa-simulation',
      ),
    ).toContain('pwa-simulation cannot claim an installed service worker while workers are blocked')
    expect(runtimeSource).not.toMatch(/ENVIRONMENTS = Object\.freeze\(\[\s*'mobile-browser',\s*'pwa',/)
  })

  it('injects Telegram only in the non-messenger WebView environment', () => {
    expect(
      assertEnvironmentSemantics(
        {
          environmentName: 'telegram-webview-non-messenger',
          hasTelegramBridge: true,
          telegramReadyCalled: true,
          userAgent: 'Mozilla Telegram WebView',
          standalone: false,
        },
        'telegram-webview-non-messenger',
      ),
    ).toEqual([])
    expect(
      assertEnvironmentSemantics(
        {
          environmentName: 'telegram-webview-non-messenger',
          hasTelegramBridge: false,
          telegramReadyCalled: false,
          userAgent: 'Mozilla',
        },
        'telegram-webview-non-messenger',
      ),
    ).not.toEqual([])
    expect(environmentApplicability('messenger', 'telegram-webview-non-messenger').applicable).toBe(false)
    expect(environmentApplicability('share-receive', 'telegram-webview-non-messenger').applicable).toBe(false)
    expect(environmentApplicability('admin-channels', 'telegram-webview-non-messenger').applicable).toBe(false)
    expect(environmentApplicability('settings', 'telegram-webview-non-messenger').applicable).toBe(true)
  })
})

describe('Stage 8 N/A taxonomy is fail-closed', () => {
  it('requires one of the three taxonomies on every N/A and forbids harness words in product N/A', () => {
    const derived = deriveOfficialCounts()
    expect(derived.taxonomy.harnessDeferred).toBe(0)
    expect(derived.taxonomy.productNotApplicable + derived.taxonomy.canonicalAlias).toBe(
      derived.stateNotApplicable + derived.interactionNotApplicable + derived.environmentNotApplicable,
    )
    for (const item of derived.naReasons) {
      expect(Object.values(NA_TAXONOMY)).toContain(item.taxonomy)
      if (item.taxonomy === NA_TAXONOMY.PRODUCT_NOT_APPLICABLE) {
        expect(item.reason).not.toMatch(/harness|fixture|injectable/i)
        expect(item.source?.file).toMatch(/\S/)
      }
      if (item.taxonomy === NA_TAXONOMY.CANONICAL_ALIAS) {
        expect(['account-notifications', 'operations']).toContain(item.source?.targetRoute)
      }
    }
  })

  it('keeps /notifications as a canonical alias and executes account-notifications separately', () => {
    const notifications = getRouteDescriptor('notifications')
    expect(notifications.states.loading.taxonomy).toBe(NA_TAXONOMY.CANONICAL_ALIAS)
    expect(notifications.states.normal.taxonomy).toBe(NA_TAXONOMY.CANONICAL_ALIAS)
    expect(notifications.touch.taxonomy).toBe(NA_TAXONOMY.CANONICAL_ALIAS)
    expect(getRouteDescriptor('account-notifications').states.loading.applicable).toBe(true)
    expect(getRouteDescriptor('account-notifications').states.empty.applicable).toBe(true)
    expect(getRouteDescriptor('account-notifications').states.normal.applicable).toBe(true)
  })

  it('derives 960 unique IDs from descriptor dimensions, not scattered literals', () => {
    const derived = deriveOfficialCounts()
    expect(derived.accessExpected).toBe(STAGE8_ROUTE_NAMES.length * 9)
    expect(derived.viewportExpected).toBe(STAGE8_ROUTE_NAMES.length * 8)
    expect(derived.stateTotal).toBe(STAGE8_ROUTE_NAMES.length * 8)
    expect(derived.interactionTotal).toBe(STAGE8_ROUTE_NAMES.length * 4)
    expect(derived.environmentTotal).toBe(STAGE8_ROUTE_NAMES.length * 3)
    expect(derived.uniqueScenarioIds).toBe(960)
    expect(browserSource).toMatch(/officialCounts\(\)/)
    expect(browserSource).toMatch(/taxonomyCounts/)
    expect(browserSource).toMatch(/buildSuccessSummary/)
    expect(browserSource).toMatch(/digestScenario/)
    expect(browserSource).toMatch(/preSettleEvidence/)
    expect(browserSource).toMatch(/summarizeMarketLifecycle/)
    expect(browserSource).toMatch(/assertMarketLifecycle/)
    expect(browserSource).toMatch(/schemaVersion: 4/)
  })

  it('executes identity page-data cells that have real UI', () => {
    expect(getRouteDescriptor('home').states.loading.identityPageData).toBe(true)
    expect(getRouteDescriptor('operations').states.error.identityPageData).toBe(true)
    expect(getRouteDescriptor('account').states.slow.identityPageData).toBe(true)
    expect(getRouteDescriptor('profile').states.loading.endpoint).toBe('/api/auth/me')
  })
})

describe('Stage 8 Market lifecycle assertions', () => {
  const healthy = {
    documentOverflow: false,
    ctaAboveNav: true,
    marketLifecycle: {
      deadlineMeterPresent: true,
      deadlineMeterRole: 'progressbar',
      legacyDeadlineVisualCount: 0,
      tradeRailCount: 0,
      overtimeStickerCount: 1,
      overtimeStickerName: 'وقت اضافه',
      overtimeStickerAnimated: true,
      overtimeProgressBound: true,
      expiredReadOnly: true,
      expiredDistinct: true,
      tradedReadOnly: true,
      tradedDistinct: true,
      partialTradedDistinct: true,
      fullTradedDistinct: true,
      sideActionInverted: false,
    },
  }

  it('requires the linear meter, hourglass, and three distinct terminal states', () => {
    expect(
      assertMarketLifecycle(healthy, {
        routeName: 'market',
        state: 'normal',
        expectedKind: 'render-route',
      }),
    ).toEqual([])
    expect(
      assertMarketLifecycle(
        { ...healthy, marketLifecycle: { ...healthy.marketLifecycle, deadlineMeterPresent: false } },
        { routeName: 'market', state: 'normal', expectedKind: 'render-route' },
      ),
    ).toContain('market linear deadline meter missing')
    expect(
      assertMarketLifecycle(
        { ...healthy, marketLifecycle: { ...healthy.marketLifecycle, overtimeStickerAnimated: true } },
        { routeName: 'market', state: 'normal', expectedKind: 'render-route', interaction: 'reduced-motion' },
      ),
    ).toContain('market hourglass is not static under reduced motion')
    expect(
      assertMarketLifecycle(healthy, { routeName: 'home', state: 'normal', expectedKind: 'render-route' }),
    ).toEqual([])
    expect(
      assertMarketLifecycle(
        { ...healthy, marketLifecycle: { ...healthy.marketLifecycle, displayCreatedAtIso: true } },
        { routeName: 'market', state: 'normal', expectedKind: 'render-route' },
      ),
    ).toContain('market created_at shows raw ISO')
  })

  it('does not require expired or traded history for customer or accountant profiles', () => {
    const withoutHistory = {
      ...healthy,
      marketLifecycle: {
        ...healthy.marketLifecycle,
        expiredReadOnly: false,
        expiredDistinct: false,
        tradedReadOnly: false,
        tradedDistinct: false,
        partialTradedDistinct: false,
        fullTradedDistinct: false,
      },
    }
    expect(canViewExpiredMarketHistory({ id: 'member', isCustomer: false, isAccountant: false })).toBe(true)
    expect(canViewExpiredMarketHistory({ id: 'customer', isCustomer: true, isAccountant: false })).toBe(false)
    expect(canViewExpiredMarketHistory({ id: 'accountant', isCustomer: false, isAccountant: true })).toBe(false)
    expect(
      assertMarketLifecycle(withoutHistory, {
        routeName: 'market',
        state: 'normal',
        expectedKind: 'render-route',
        profile: { id: 'customer', isCustomer: true, isAccountant: false },
      }),
    ).toEqual([])
    expect(
      assertMarketLifecycle(withoutHistory, {
        routeName: 'market',
        state: 'normal',
        expectedKind: 'render-route',
        profile: { id: 'member', isCustomer: false, isAccountant: false },
      }),
    ).toEqual([
      'market expired is not read-only and distinct',
      'market traded is not read-only and distinct',
      'market partial and full trade histories are not visually distinct',
    ])
  })

  it('records a redacted success summary for applicable scenarios', () => {
    const summary = buildSuccessSummary({
      id: 'state/market/member/normal',
      digest: 'abc',
      route: 'market',
      profile: 'member',
      expectedKind: 'render-route',
      viewport: { width: 390, height: 844 },
      state: 'normal',
      interaction: null,
      environment: 'mobile-browser',
      passed: true,
      failures: [],
      probe: healthy,
      diagnostics: { unexpectedConsole: 0 },
    })
    expect(summary.id).toBe('state/market/member/normal')
    expect(summary.lifecycleMarker.deadlineMeterPresent).toBe(true)
    expect(summary.unnamedInteractive).toBe(0)
    expect(summary.keyAssertions).not.toEqual(['passed'])
    expect(summary.keyAssertions).toEqual(
      expect.arrayContaining([
        'common-ui-no-overflow',
        'no-unnamed-interactive',
        'no-nested-interactive',
        'market-lifecycle-contract-passed',
      ]),
    )
    expect(summary.preSettleEvidence).toBeNull()
  })
})

describe('Stage 8 durable pre-settle evidence', () => {
  const midProbe = {
    pendingRequest: true,
    loadingVisible: true,
    identityRequestCount: 1,
  }
  const settledProbe = {
    settledVisible: true,
    loadingVisible: false,
  }

  it('binds a redacted loading summary into the scenario digest', () => {
    const preSettleEvidence = buildPreSettleEvidence({
      state: 'loading',
      kind: 'state',
      midProbe,
      probe: settledProbe,
      holdEndpoint: '/api/offers/page',
      recovered: false,
    })
    expect(preSettleEvidence).toMatchObject({
      applicable: true,
      observedBeforeRelease: true,
      pendingRequest: true,
      loadingVisible: true,
      endpointKey: '/api/offers/page',
      settledAfterRelease: true,
      settledLoadingVisible: false,
    })
    const scenario = {
      id: 'state/market/member/390x844/loading/none/mobile-browser',
      kind: 'state',
      route: 'market',
      profile: 'member',
      viewport: { width: 390, height: 844 },
      state: 'loading',
      passed: true,
      failures: [],
      preSettleEvidence,
    }
    const digest = digestScenario(scenario)
    expect(digest).toMatch(/^[0-9a-f]{64}$/u)
    expect(digestScenario({ ...scenario, preSettleEvidence: null })).not.toBe(digest)
    expect(
      digestScenario({
        ...scenario,
        preSettleEvidence: { ...preSettleEvidence, loadingVisible: false },
      }),
    ).not.toBe(digest)
    expect(assertPreSettleEvidence(preSettleEvidence, { state: 'loading' })).toEqual([])
  })

  it('fails loading/slow without a pending request or visible loading before release', () => {
    expect(
      assertPreSettleEvidence(
        buildPreSettleEvidence({
          state: 'slow',
          kind: 'state',
          midProbe: { pendingRequest: false, loadingVisible: true },
          probe: settledProbe,
          holdEndpoint: '/api/offers/page',
        }),
        { state: 'slow' },
      ),
    ).toContain('loading/slow without pendingRequest')
    expect(
      assertPreSettleEvidence(
        buildPreSettleEvidence({
          state: 'loading',
          kind: 'state',
          midProbe: { pendingRequest: true, loadingVisible: false },
          probe: settledProbe,
          holdEndpoint: '/api/offers/page',
        }),
        { state: 'loading' },
      ),
    ).toContain('loading/slow without loadingVisible before release')
    expect(assertPreSettleEvidence(null, { state: 'loading' })).toContain('pre-settle evidence missing')
  })

  it('fails a settled probe copied as pre-settle evidence and sensitive endpoints', () => {
    expect(
      assertPreSettleEvidence(
        {
          applicable: true,
          observedBeforeRelease: true,
          pendingRequest: false,
          loadingVisible: true,
          settledLoadingVisible: true,
          endpointKey: '/api/offers/page',
          state: 'loading',
        },
        { state: 'loading' },
      ),
    ).toContain('settled state recorded as pre-settle evidence')
    expect(
      buildPreSettleEvidence({
        state: 'loading',
        kind: 'state',
        midProbe,
        probe: settledProbe,
        holdEndpoint: '/api/offers/page?token=secret',
      }).endpointKey,
    ).toBe('')
    expect(
      assertPreSettleEvidence({
        applicable: true,
        observedBeforeRelease: true,
        pendingRequest: true,
        loadingVisible: true,
        endpointKey: '/api/offers/page?cursor=1',
        state: 'loading',
      }, { state: 'loading' }),
    ).toContain('endpoint key contains query')
    expect(
      assertPreSettleEvidence({
        applicable: true,
        observedBeforeRelease: true,
        pendingRequest: true,
        loadingVisible: true,
        endpointKey: '/api/auth/refresh?token=abc',
        state: 'loading',
      }, { state: 'loading' }),
    ).toEqual(expect.arrayContaining(['endpoint key contains query', 'endpoint key contains sensitive data']))
  })

  it('records only the assertions that apply to the scenario', () => {
    expect(
      collectKeyAssertions({
        state: 'loading',
        route: 'home',
        expectedKind: 'render-route',
        probe: { documentOverflow: false, appOverflow: false, unnamedInteractive: 0, nestedInteractive: 0 },
        preSettleEvidence: {
          loadingVisible: true,
          observedBeforeRelease: true,
          settledAfterRelease: true,
        },
      }),
    ).toEqual(
      expect.arrayContaining([
        'loading-observed-before-release',
        'settled-after-release',
      ]),
    )
    expect(
      collectKeyAssertions({
        state: 'error',
        route: 'operations',
        probe: { documentOverflow: false, unnamedInteractive: 0, nestedInteractive: 0 },
        preSettleEvidence: { retryVisibleBeforeRecovery: true, errorClearedAfterRetry: true },
      }),
    ).toEqual(expect.arrayContaining(['error-visible-before-retry', 'retry-recovered']))
    expect(
      collectKeyAssertions({
        interaction: 'keyboard',
        probe: { focusVisible: true, documentOverflow: false, unnamedInteractive: 0, nestedInteractive: 0 },
      }),
    ).toContain('keyboard-focus-visible')
  })
})

describe('Stage 8 Market lifecycle summary taxonomy', () => {
  it('never puts loading or error into historyHiddenByProfile', () => {
    const scenarios = [
      {
        id: 'state/market/customer/loading',
        route: 'market',
        profile: 'customer',
        state: 'loading',
        expectedKind: 'render-route',
      },
      {
        id: 'state/market/customer/error',
        route: 'market',
        profile: 'customer',
        state: 'error',
        expectedKind: 'render-route',
      },
      {
        id: 'state/market/customer/normal',
        route: 'market',
        profile: 'customer',
        state: 'normal',
        expectedKind: 'render-route',
        probe: { marketLifecycle: { deadlineMeterPresent: true } },
      },
      {
        id: 'state/market/member/normal',
        route: 'market',
        profile: 'member',
        state: 'normal',
        expectedKind: 'render-route',
        probe: {
          marketLifecycle: {
            deadlineMeterPresent: true,
            expiredDistinct: true,
            tradedDistinct: true,
            partialTradedDistinct: true,
            fullTradedDistinct: true,
          },
        },
      },
    ]
    expect(classifyMarketLifecycleScenario(scenarios[0])).toBe('loadingOrSlow')
    expect(classifyMarketLifecycleScenario(scenarios[1])).toBe('errorOrOffline')
    expect(classifyMarketLifecycleScenario(scenarios[2])).toBe('historyHiddenByProfile')
    expect(classifyMarketLifecycleScenario(scenarios[3])).toBe('fullLifecycleVisible')
    const summary = summarizeMarketLifecycle(scenarios)
    expect(summary.historyHiddenIds).toEqual(['state/market/customer/normal'])
    expect(summary.historyHiddenByProfile).toBe(1)
    expect(summary.loadingOrSlow).toBe(1)
    expect(summary.errorOrOffline).toBe(1)
    expect(summary.fullLifecycleVisible).toBe(1)
  })
})
