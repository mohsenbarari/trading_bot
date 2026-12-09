#!/usr/bin/env node
import fs from 'node:fs'
import path from 'node:path'
import process from 'node:process'
import { fileURLToPath } from 'node:url'
import {
  M3_STYLE_PATHS,
  assertDesignSystemM3Contract,
  collectM3GuardFindings,
} from './lib/design-system-m3-guard.mjs'

const scriptDir = path.dirname(fileURLToPath(import.meta.url))
const frontendRoot = path.resolve(scriptDir, '..')

function readIfPresent(relativePath) {
  const absolutePath = path.join(frontendRoot, relativePath)
  if (!fs.existsSync(absolutePath)) return null
  return fs.readFileSync(absolutePath, 'utf8')
}

const sources = {
  styles: {
    tokens: readIfPresent(M3_STYLE_PATHS.tokens),
    typography: readIfPresent(M3_STYLE_PATHS.typography),
    motion: readIfPresent(M3_STYLE_PATHS.motion),
    surfaces: readIfPresent(M3_STYLE_PATHS.surfaces),
    overlays: readIfPresent(M3_STYLE_PATHS.overlays),
    components: readIfPresent(M3_STYLE_PATHS.components),
  },
  indexHtml: readIfPresent('index.html'),
  mainCss: readIfPresent('src/assets/main.css'),
  uiRouteContract: readIfPresent('src/router/uiRouteContract.ts'),
  routerIndex: readIfPresent('src/router/index.ts'),
}

const hasMissingSource = Object.values(sources.styles).some((source) => source === null)
  || sources.indexHtml === null
  || sources.mainCss === null
  || sources.uiRouteContract === null
  || sources.routerIndex === null

try {
  if (hasMissingSource) {
    const findings = collectM3GuardFindings(sources)
    for (const finding of findings) {
      console.error(`- [${finding.code}] ${finding.file} ${finding.detail}`)
    }
    throw new Error('required Material Design 3 source files are missing')
  }

  const summary = assertDesignSystemM3Contract(sources)
  console.log(
    `PASS Material Design 3 foundation (${summary.colorRoles} colour roles light+dark, `
      + `${summary.extTokens} domain tokens, ${summary.typescaleTokens} typescale tokens, `
      + `${summary.motionTokens} motion tokens, ${summary.transitionClasses} transition classes, `
      + `${summary.surfaceClasses} surface helpers, ${summary.overlaySelectors} overlay primitives, `
      + `${summary.componentSelectors} component primitives, `
      + `${summary.dsCompatTokens} compatibility tokens, `
      + `${summary.routes} routes)`,
  )
} catch (error) {
  console.error(
    `FAIL Material Design 3 foundation: ${error instanceof Error ? error.message : String(error)}`,
  )
  process.exitCode = 1
}
