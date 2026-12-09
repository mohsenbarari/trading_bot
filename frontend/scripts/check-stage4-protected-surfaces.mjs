#!/usr/bin/env node
import fs from 'node:fs'
import path from 'node:path'
import process from 'node:process'
import { fileURLToPath } from 'node:url'
import {
  ADMIN_MESSAGES_PATH,
  ADMIN_MESSAGES_SHA256,
  MAIN_UIUX_INTEGRATION_MARKET_ALLOWED_PATHS,
  MAIN_UIUX_INTEGRATION_MARKET_KIND,
  MARKET_A_PLUS_C_ALLOWED_PATHS,
  MARKET_A_PLUS_C_KIND,
  MARKET_A_PLUS_C_LIFECYCLE_ALLOWED_PATHS,
  MARKET_A_PLUS_C_LIFECYCLE_KIND,
  MARKET_A_PLUS_C_PERIMETER_ALLOWED_PATHS,
  MARKET_A_PLUS_C_PERIMETER_KIND,
  MARKET_A_PLUS_C_LINEAR_METER_ALLOWED_PATHS,
  MARKET_A_PLUS_C_LINEAR_METER_KIND,
  MARKET_COMPACT_BUTTON_CONFIRM_ALLOWED_PATHS,
  MARKET_COMPACT_BUTTON_CONFIRM_KIND,
  MARKET_CUSTOMER_HISTORY_ACCESS_ALLOWED_PATHS,
  MARKET_CUSTOMER_HISTORY_ACCESS_KIND,
  MARKET_CROSS_SERVER_LOT_SUGGESTION_ALLOWED_PATHS,
  MARKET_CROSS_SERVER_LOT_SUGGESTION_KIND,
  MARKET_FEED_HEADING_REMOVAL_ALLOWED_PATHS,
  MARKET_FEED_HEADING_REMOVAL_KIND,
  MARKET_HISTORY_TERMINAL_VISUAL_ALLOWED_PATHS,
  MARKET_HISTORY_TERMINAL_VISUAL_KIND,
  MARKET_INFERENCE_CONFIRMATION_UX_ALLOWED_PATHS,
  MARKET_INFERENCE_CONFIRMATION_UX_KIND,
  MARKET_HISTORY_COMPACT_SUMMARY_ALLOWED_PATHS,
  MARKET_HISTORY_COMPACT_SUMMARY_KIND,
  MARKET_HISTORY_COMPACT_SEPARATION_ALLOWED_PATHS,
  MARKET_HISTORY_COMPACT_SEPARATION_KIND,
  MARKET_PACK_INFERENCE_ALLOWED_PATHS,
  MARKET_PACK_INFERENCE_KIND,
  MARKET_HISTORY_UNIFORM_LIVE_ALLOWED_PATHS,
  MARKET_HISTORY_UNIFORM_LIVE_KIND,
  MARKET_SECURITY_TYPE_ONLY_ALLOWED_PATHS,
  MARKET_SECURITY_TYPE_ONLY_KIND,
  NATIVE_M3_MARKET_KIND,
  NATIVE_M3_MARKET_EVIDENCE,
  MARKET_OVERTIME_REQUESTER_ACK_ALLOWED_PATHS,
  MARKET_OVERTIME_REQUESTER_ACK_KIND,
  STAGE6_MESSENGER_URL_PRIVACY_ALLOWED_PATHS,
  STAGE8_CREATECHANNEL_HELPPOPOVER_PLACEMENT_ALLOWED_PATHS,
  STAGE8_CREATECHANNEL_HELPPOPOVER_PLACEMENT_KIND,
  STAGE8_MESSENGER_UNNAMED_CONTROL_ALLOWED_PATHS,
  STAGE8_MESSENGER_UNNAMED_CONTROL_KIND,
  NATIVE_APP_MESSENGER_VISUAL_KIND,
  NATIVE_APP_ADMIN_MESSAGES_VISUAL_KIND,
  NATIVE_APP_TRADING_SETTINGS_VISUAL_KIND,
  NATIVE_M3_ADMIN_MESSAGES_KIND,
  NATIVE_M3_TRADING_SETTINGS_KIND,
  NATIVE_M3_CREATE_CHANNEL_KIND,
  NATIVE_M3_CREATE_CHANNEL_SHA256,
  NATIVE_M3_MESSENGER_KIND,
  STAGE4_BASE_COMMIT,
  STAGE4_BASE_TREE,
  STAGE4_ROUTE_CONTRACT_PATH,
  STAGE4_SHARED_DEPENDENCY_ISOLATION_PATHS,
  STAGE4_SCOPE_MANIFEST_PATH,
  STAGE6_TRADING_SETTINGS_RESET_DIALOG_KIND,
  TRADING_SETTINGS_PATH,
  TRADING_SETTINGS_SHA256,
  resolveAdminMessagesDisposition,
  resolveTradingSettingsDisposition,
  assertStage4RouteProtection,
  assertStage4RuntimeRouteProtection,
  assertStage4SharedDependencyIsolation,
  discoverStage4OwnedRuntimePaths,
  fileSha256,
  readFileEntries,
  resolveMarketRuntimeDisposition,
  resolveMessengerRuntimeDisposition,
} from './lib/stage4-protected-surface-guard.mjs'
import {
  DASHBOARD_MARKET_REGION_PATH,
  resolveDashboardMarketRegionDisposition,
} from './lib/stage3-protected-region-guard.mjs'

const scriptDir = path.dirname(fileURLToPath(import.meta.url))
const repoRoot = path.resolve(scriptDir, '..', '..')

function readRepoFile(repoPath, encoding = null) {
  return fs.readFileSync(path.join(repoRoot, repoPath), encoding)
}

function assertWholeFile(label, repoPath, expectedSha256) {
  const actual = fileSha256(readRepoFile(repoPath))
  if (actual !== expectedSha256) {
    throw new Error(`${label} whole-file drift: ${expectedSha256} -> ${actual}`)
  }
  return actual
}

try {
  const ownedPaths = discoverStage4OwnedRuntimePaths(repoRoot)
  const market = resolveMarketRuntimeDisposition(readFileEntries(repoRoot, ownedPaths.market))
  const messenger = resolveMessengerRuntimeDisposition(
    readFileEntries(repoRoot, ownedPaths.messenger),
  )

  const dashboard = resolveDashboardMarketRegionDisposition(
    readRepoFile(DASHBOARD_MARKET_REGION_PATH, 'utf8'),
  ).evidence

  const adminMessages = resolveAdminMessagesDisposition(readRepoFile(ADMIN_MESSAGES_PATH))
  const tradingSettings = resolveTradingSettingsDisposition(readRepoFile(TRADING_SETTINGS_PATH))
  const scopeManifest = JSON.parse(readRepoFile(STAGE4_SCOPE_MANIFEST_PATH, 'utf8'))
  const manifestRoutes = assertStage4RouteProtection(scopeManifest.routes)
  const runtimeRoutes = assertStage4RuntimeRouteProtection(
    readRepoFile(STAGE4_ROUTE_CONTRACT_PATH, 'utf8'),
  )
  const sharedDependencies = assertStage4SharedDependencyIsolation(
    new Map(
      STAGE4_SHARED_DEPENDENCY_ISOLATION_PATHS.map((repoPath) => [
        repoPath,
        readRepoFile(repoPath, 'utf8'),
      ]),
    ),
  )

  console.log(`PASS protected checkpoint anchor (${STAGE4_BASE_COMMIT}, tree ${STAGE4_BASE_TREE})`)
  if (market.kind === 'stage4-baseline') {
    console.log(
      `PASS Stage 4 Market runtime (${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MAIN_UIUX_INTEGRATION_MARKET_KIND) {
    console.log(
      `PASS main/UIUX Market integration disposition (exact ${MAIN_UIUX_INTEGRATION_MARKET_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MARKET_A_PLUS_C_KIND) {
    console.log(
      `PASS Market A+C visual/decision disposition (exact ${MARKET_A_PLUS_C_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MARKET_A_PLUS_C_LIFECYCLE_KIND) {
    console.log(
      `PASS Market A+C lifecycle-clarity disposition (exact ${MARKET_A_PLUS_C_LIFECYCLE_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MARKET_A_PLUS_C_PERIMETER_KIND) {
    console.log(
      `PASS Market A+C perimeter deadline/hourglass disposition (exact ${MARKET_A_PLUS_C_PERIMETER_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MARKET_A_PLUS_C_LINEAR_METER_KIND) {
    console.log(
      `PASS Market A+C linear deadline/terminal-clarity disposition (exact ${MARKET_A_PLUS_C_LINEAR_METER_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MARKET_COMPACT_BUTTON_CONFIRM_KIND) {
    console.log(
      `PASS Market compact button-local confirmation disposition (exact ${MARKET_COMPACT_BUTTON_CONFIRM_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MARKET_FEED_HEADING_REMOVAL_KIND) {
    console.log(
      `PASS Market redundant feed-heading removal disposition (exact ${MARKET_FEED_HEADING_REMOVAL_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MARKET_HISTORY_TERMINAL_VISUAL_KIND) {
    console.log(
      `PASS Market terminal-history minimal-clarity disposition (exact ${MARKET_HISTORY_TERMINAL_VISUAL_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MARKET_CUSTOMER_HISTORY_ACCESS_KIND) {
    console.log(
      `PASS Market customer read-only history access disposition (exact ${MARKET_CUSTOMER_HISTORY_ACCESS_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MARKET_OVERTIME_REQUESTER_ACK_KIND) {
    console.log(
      `PASS Market overtime requester local-acknowledgement disposition (exact ${MARKET_OVERTIME_REQUESTER_ACK_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MARKET_CROSS_SERVER_LOT_SUGGESTION_KIND) {
    console.log(
      `PASS Market cross-server lot suggestion identity disposition (exact ${MARKET_CROSS_SERVER_LOT_SUGGESTION_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MARKET_INFERENCE_CONFIRMATION_UX_KIND) {
    console.log(
      `PASS Market inference confirmation UX disposition (exact ${MARKET_INFERENCE_CONFIRMATION_UX_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MARKET_HISTORY_COMPACT_SUMMARY_KIND) {
    console.log(
      `PASS Market history compact summary disposition (exact ${MARKET_HISTORY_COMPACT_SUMMARY_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MARKET_HISTORY_COMPACT_SEPARATION_KIND) {
    console.log(
      `PASS Market history compact top-separation disposition (exact ${MARKET_HISTORY_COMPACT_SEPARATION_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MARKET_PACK_INFERENCE_KIND) {
    console.log(
      `PASS Market pack price-inference disposition (exact ${MARKET_PACK_INFERENCE_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MARKET_HISTORY_UNIFORM_LIVE_KIND) {
    console.log(
      `PASS Market uniform live-history disposition (exact ${MARKET_HISTORY_UNIFORM_LIVE_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === NATIVE_M3_MARKET_KIND) {
    console.log(
      `PASS ${NATIVE_M3_MARKET_KIND} (exact ${NATIVE_M3_MARKET_EVIDENCE.count}-file Gold M3 Market overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else if (market.kind === MARKET_SECURITY_TYPE_ONLY_KIND) {
    console.log(
      `PASS Market security exact type-only disposition (exact ${MARKET_SECURITY_TYPE_ONLY_ALLOWED_PATHS.length}-file overlay; ${market.evidence.count} files, ${market.evidence.contentBytes} bytes, ${market.evidence.pathSetSha256}, ${market.evidence.sha256})`,
    )
  } else {
    throw new Error(`unsupported Market runtime disposition: ${String(market.kind)}`)
  }
  if (messenger.kind === 'stage4-baseline') {
    console.log(
      `PASS Stage 4 Messenger runtime baseline (${messenger.evidence.count} files, ${messenger.evidence.contentBytes} bytes, ${messenger.evidence.pathSetSha256}, ${messenger.evidence.sha256})`,
    )
  } else if (messenger.kind === 'stage6-url-privacy') {
    console.log(
      `PASS Stage 6 Messenger URL-privacy disposition (exact ${STAGE6_MESSENGER_URL_PRIVACY_ALLOWED_PATHS.length}-file overlay; ${messenger.evidence.count} files, ${messenger.evidence.contentBytes} bytes, ${messenger.evidence.pathSetSha256}, ${messenger.evidence.sha256})`,
    )
  } else if (messenger.kind === STAGE8_CREATECHANNEL_HELPPOPOVER_PLACEMENT_KIND) {
    console.log(
      `PASS Stage 8 CreateChannel HelpPopover placement remediation (exact ${STAGE8_CREATECHANNEL_HELPPOPOVER_PLACEMENT_ALLOWED_PATHS.length}-file overlay; ${messenger.evidence.count} files, ${messenger.evidence.contentBytes} bytes, ${messenger.evidence.pathSetSha256}, ${messenger.evidence.sha256})`,
    )
  } else if (messenger.kind === STAGE8_MESSENGER_UNNAMED_CONTROL_KIND) {
    console.log(
      `PASS Stage 8 Messenger unnamed-control names (exact ${STAGE8_MESSENGER_UNNAMED_CONTROL_ALLOWED_PATHS.length}-file overlay; ${messenger.evidence.count} files, ${messenger.evidence.contentBytes} bytes, ${messenger.evidence.pathSetSha256}, ${messenger.evidence.sha256})`,
    )
  } else if (messenger.kind === NATIVE_APP_MESSENGER_VISUAL_KIND) {
    console.log(
      `PASS native-app-messenger-visual-v1 (${messenger.evidence.count} files, ${messenger.evidence.contentBytes} bytes, ${messenger.evidence.pathSetSha256}, ${messenger.evidence.sha256})`,
    )
  } else if (messenger.kind === NATIVE_M3_CREATE_CHANNEL_KIND) {
    console.log(
      `PASS native-m3-create-channel-v1 (exact CreateChannelView.vue ${NATIVE_M3_CREATE_CHANNEL_SHA256} inside byte-locked ${messenger.evidence.count} files, ${messenger.evidence.contentBytes} bytes, ${messenger.evidence.pathSetSha256}, ${messenger.evidence.sha256})`,
    )
  } else if (messenger.kind === NATIVE_M3_MESSENGER_KIND) {
    console.log(
      `PASS native-m3-messenger-v1 (:root M3 token bridge, P0-1 v-html-free ChatSearchGlobalList, exact ${messenger.evidence.count} files, ${messenger.evidence.contentBytes} bytes, ${messenger.evidence.pathSetSha256}, ${messenger.evidence.sha256})`,
    )
  } else {
    throw new Error(`unsupported Messenger runtime disposition: ${String(messenger.kind)}`)
  }
  console.log(
    `PASS Stage 4 Home market interior (${dashboard.sections.length} sections, ${dashboard.bytes} bytes, ${dashboard.sha256})`,
  )
  if (adminMessages.kind === 'stage4-baseline') {
    console.log(`PASS Stage 4 AdminMessagesView (${adminMessages.sha256})`)
  } else if (adminMessages.kind === NATIVE_APP_ADMIN_MESSAGES_VISUAL_KIND) {
    console.log(
      `PASS native-app-admin-messages-visual-v1 (${adminMessages.sha256}; Stage 4 baseline ${ADMIN_MESSAGES_SHA256} retained)`,
    )
  } else if (adminMessages.kind === NATIVE_M3_ADMIN_MESSAGES_KIND) {
    console.log(
      `PASS native-m3-admin-messages-v1 (${adminMessages.sha256}; Stage 4 baseline ${ADMIN_MESSAGES_SHA256} and native-app-admin-messages-visual-v1 retained)`,
    )
  } else {
    throw new Error(`unsupported AdminMessages disposition: ${String(adminMessages.kind)}`)
  }
  if (tradingSettings.kind === 'stage4-baseline') {
    console.log(`PASS Stage 4 TradingSettings (${tradingSettings.sha256})`)
  } else if (tradingSettings.kind === STAGE6_TRADING_SETTINGS_RESET_DIALOG_KIND) {
    console.log(
      `PASS TradingSettings Stage 6 reset-dialog disposition (${tradingSettings.sha256}; Stage 4 baseline ${TRADING_SETTINGS_SHA256} retained)`,
    )
  } else if (tradingSettings.kind === NATIVE_APP_TRADING_SETTINGS_VISUAL_KIND) {
    console.log(
      `PASS native-app-trading-settings-visual-v1 (${tradingSettings.sha256}; Stage 4 baseline ${TRADING_SETTINGS_SHA256} retained)`,
    )
  } else if (tradingSettings.kind === NATIVE_M3_TRADING_SETTINGS_KIND) {
    console.log(
      `PASS native-m3-trading-settings-v1 (${tradingSettings.sha256}; Stage 4 baseline ${TRADING_SETTINGS_SHA256} and native-app-trading-settings-visual-v1 retained)`,
    )
  } else {
    throw new Error(`unsupported TradingSettings disposition: ${String(tradingSettings.kind)}`)
  }
  console.log(
    `PASS Stage 4 route protection (${manifestRoutes.full} full/off, ${manifestRoutes.mixed} mixed; manifest + runtime ${runtimeRoutes.count}/${manifestRoutes.count})`,
  )
  console.log(
    `PASS shared dependency isolation (${sharedDependencies.reducedMotionSources} motion roots; ${sharedDependencies.protectedJalaliConsumers}/${sharedDependencies.stage7JalaliOptIns} protected/opt-in Jalali consumers; ${sharedDependencies.protectedEmptyStateConsumers}/${sharedDependencies.stage7EmptyStateOptIns} protected/opt-in empty states)`,
  )

  if (process.argv.includes('--list')) {
    console.log('Stage 4 Market runtime paths:')
    for (const repoPath of ownedPaths.market) console.log(repoPath)
    console.log('Stage 4 Messenger runtime paths:')
    for (const repoPath of ownedPaths.messenger) console.log(repoPath)
  }
} catch (error) {
  console.error(
    `FAIL protected-surface guard: ${error instanceof Error ? error.message : String(error)}`,
  )
  process.exitCode = 1
}
