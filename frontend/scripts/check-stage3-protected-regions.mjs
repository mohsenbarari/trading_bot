#!/usr/bin/env node
import fs from 'node:fs'
import path from 'node:path'
import process from 'node:process'
import { fileURLToPath } from 'node:url'
import {
  DASHBOARD_MARKET_REGION_PATH,
  NATIVE_M3_DASHBOARD_MARKET_REGION_KIND,
  resolveDashboardMarketRegionDisposition,
} from './lib/stage3-protected-region-guard.mjs'

const scriptDir = path.dirname(fileURLToPath(import.meta.url))
const repoRoot = path.resolve(scriptDir, '..', '..')
const workingPath = path.join(repoRoot, DASHBOARD_MARKET_REGION_PATH)

try {
  const disposition = resolveDashboardMarketRegionDisposition(
    fs.readFileSync(workingPath, 'utf8'),
  )
  const { evidence } = disposition
  if (disposition.kind === NATIVE_M3_DASHBOARD_MARKET_REGION_KIND) {
    console.log(
      `PASS Stage 10 Gold M3 Home market region (${NATIVE_M3_DASHBOARD_MARKET_REGION_KIND}, `
        + `${evidence.sections.length} sections, ${evidence.bytes} bytes, ${evidence.sha256})`,
    )
  } else {
    console.log(
      `PASS Stage 3 protected Home market region (${evidence.sections.length} sections, ${evidence.bytes} bytes, ${evidence.sha256})`,
    )
  }
} catch (error) {
  console.error(
    `FAIL Stage 3 protected Home market region: ${error instanceof Error ? error.message : String(error)}`,
  )
  process.exitCode = 1
}
