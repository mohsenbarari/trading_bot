<script setup lang="ts">
import { useRoute, useRouter } from 'vue-router'
import { computed, defineAsyncComponent, ref, watch } from 'vue'
import AppDesignSystemScope from './components/ui/AppDesignSystemScope.vue'
import { useRouteTransition } from './composables/useRouteTransition'
import {
  getUiRouteContractByName,
  UI_ROUTE_PROTECTION,
  UI_ROUTE_SHELL,
  UI_V2_SCOPE,
} from './router/uiRouteContract'
import { isAppConnecting } from './utils/auth'
import { usePWAInstall } from './utils/pwaInstall'

const route = useRoute()
const router = useRouter()
const AuthenticatedShell = defineAsyncComponent(
  () => import('./components/AppAuthenticatedShell.vue'),
)
usePWAInstall()

// Track whether the router's FIRST navigation (which includes loading the
// lazy-loaded route component chunk from the network) has completed.
// Until then we show a full-screen spinner instead of a blank white page.
const isFirstRouteReady = ref(false)
router.isReady().then(() => {
  isFirstRouteReady.value = true
})

const shellClass = computed(() => {
  const value = route.meta.uiShellClass
  return Object.values(UI_ROUTE_SHELL).includes(
    value as (typeof UI_ROUTE_SHELL)[keyof typeof UI_ROUTE_SHELL],
  )
    ? value
    : UI_ROUTE_SHELL.SYSTEM_RECOVERY
})
const v2Scope = computed(() => {
  const value = route.meta.uiV2Scope
  return Object.values(UI_V2_SCOPE).includes(
    value as (typeof UI_V2_SCOPE)[keyof typeof UI_V2_SCOPE],
  )
    ? value
    : UI_V2_SCOPE.OFF
})
const isStandardAuthenticatedShell = computed(
  () => shellClass.value === UI_ROUTE_SHELL.STANDARD_AUTHENTICATED,
)
const isFocusedAuthenticatedShell = computed(
  () => shellClass.value === UI_ROUTE_SHELL.FOCUSED_AUTHENTICATED,
)
const isProtectedLegacyShell = computed(() => shellClass.value === UI_ROUTE_SHELL.PROTECTED_LEGACY)
const isSystemRecoveryShell = computed(() => shellClass.value === UI_ROUTE_SHELL.SYSTEM_RECOVERY)
function hasStoredSessionCredential() {
  try {
    return (
      Boolean(localStorage.getItem('auth_token')) || Boolean(localStorage.getItem('refresh_token'))
    )
  } catch {
    return false
  }
}

type AppBootWindow = Window & { __appBootTimeoutId?: unknown }
const isAuthenticatedSystemRecovery = computed(() => {
  // Reading the route identity here ensures credentials are re-evaluated on
  // every visit. Web Storage writes in the same tab do not emit `storage`.
  if (route.name !== 'system-recovery' || !isSystemRecoveryShell.value) return false
  return hasStoredSessionCredential()
})
const shouldRenderAuthenticatedShell = computed(
  () =>
    isFirstRouteReady.value &&
    (isFocusedAuthenticatedShell.value ||
      isStandardAuthenticatedShell.value ||
      isProtectedLegacyShell.value ||
      isAuthenticatedSystemRecovery.value),
)
const shouldScopeRoute = computed(
  () => isFirstRouteReady.value && v2Scope.value === UI_V2_SCOPE.ROUTE,
)
const informationalCopyExcludedRouteNames = new Set(['admin-messages', 'admin-system'])
const allowsInformationalCopy = computed(() => {
  if (!isFirstRouteReady.value) return false
  if (isProtectedLegacyShell.value) return false
  if (v2Scope.value === UI_V2_SCOPE.OFF) return false
  if (typeof route.name === 'string' && informationalCopyExcludedRouteNames.has(route.name)) {
    return false
  }
  return true
})
const allowsReducedMotionRouteTransition = computed(
  () =>
    isFirstRouteReady.value &&
    getUiRouteContractByName(route.name)?.protection === UI_ROUTE_PROTECTION.NONE &&
    v2Scope.value === UI_V2_SCOPE.SECTION,
)
// Typography unification is intentionally opt-in by the immutable route
// contract. The marker is bound to the individual route vnode, rather than
// the shared shell, so a concurrently leaving FULL/MIXED route never inherits
// the entering NONE route's typography during the legacy fade.
const usesApprovedPersianTypography = computed(
  () => getUiRouteContractByName(route.name)?.protection === UI_ROUTE_PROTECTION.NONE,
)
const persianTypographyRouteClass = computed(() =>
  usesApprovedPersianTypography.value ? 'app-route--persian-typography' : undefined,
)
// Directional M3 route transitions. Protected legacy surfaces (Market,
// Messenger, …) keep the approved fade; every non-legacy route uses the
// RTL-aware tab/push/pop recipe resolved by `useRouteTransition`.
const { transitionName: m3RouteTransitionName } = useRouteTransition()
const routeTransitionName = computed(() =>
  isProtectedLegacyShell.value ? 'fade' : m3RouteTransitionName.value,
)
const reducedMotionRouteClass = computed(() =>
  allowsReducedMotionRouteTransition.value ? 'app-reduced-motion-route' : undefined,
)
const pathKeyedSectionRouteNames = new Set([
  'operations-customers',
  'operations-customers-detail',
  'operations-accountants',
  'operations-accountants-detail',
])
const sharedSectionRouteKeyByName = new Map([
  ['admin-users', 'admin-user-directory'],
  ['admin-user-profile', 'admin-user-directory'],
])
const unscopedRouteKey = computed(() => {
  if (v2Scope.value !== UI_V2_SCOPE.SECTION || typeof route.name !== 'string') {
    return `legacy:${route.fullPath}`
  }

  const sharedKey = sharedSectionRouteKeyByName.get(route.name)
  if (sharedKey) return `section:${sharedKey}`
  return pathKeyedSectionRouteNames.has(route.name)
    ? `section:${route.path}`
    : `legacy:${route.fullPath}`
})
const shouldReserveDailyNavigation = computed(
  () =>
    route.name !== 'messenger' &&
    route.name !== 'market' &&
    (isStandardAuthenticatedShell.value ||
      isProtectedLegacyShell.value ||
      isAuthenticatedSystemRecovery.value),
)

watch(
  isFirstRouteReady,
  (ready) => {
    if (!ready) return

    document.documentElement.setAttribute('data-app-mounted', '1')
    document.documentElement.removeAttribute('data-app-boot-timeout')

    const appWindow = window as AppBootWindow
    const bootTimeoutId = appWindow.__appBootTimeoutId
    if (typeof bootTimeoutId === 'number') {
      window.clearTimeout(bootTimeoutId)
      delete appWindow.__appBootTimeoutId
    }
  },
  { immediate: true },
)
</script>

<template>
  <div
    class="app-shell h-full flex flex-col font-sans text-gray-900 antialiased selection:bg-primary-500 selection:text-white overflow-hidden"
    :class="{ 'app-copyable-info': allowsInformationalCopy }"
  >
    <!-- Global Connecting State -->
    <AppDesignSystemScope
      v-if="isFirstRouteReady && isStandardAuthenticatedShell && isAppConnecting"
      as="aside"
      class="ui-v2-connection-banner app-connection-banner"
      role="status"
      aria-live="polite"
    >
      <svg
        class="ui-v2-connection-banner__spinner"
        xmlns="http://www.w3.org/2000/svg"
        fill="none"
        viewBox="0 0 24 24"
        aria-hidden="true"
        data-ui-v2-motion="decorative"
      >
        <circle cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
        <path
          fill="currentColor"
          d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"
        ></path>
      </svg>
      ارتباط در حال بازیابی است…
    </AppDesignSystemScope>
    <div
      v-else-if="isFirstRouteReady && isProtectedLegacyShell && isAppConnecting"
      class="app-connection-banner app-connection-banner--legacy"
      role="status"
      aria-live="polite"
    >
      <svg
        class="app-connection-banner__spinner"
        xmlns="http://www.w3.org/2000/svg"
        fill="none"
        viewBox="0 0 24 24"
        aria-hidden="true"
      >
        <circle cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
        <path
          fill="currentColor"
          d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"
        ></path>
      </svg>
      در حال اتصال...
    </div>

    <!-- Page Content Container -->
    <div
      class="app-route-scroll flex-1 relative overflow-y-auto overflow-x-hidden min-h-0 bg-transparent"
      :class="{
        'app-route-scroll--no-daily-nav': !shouldReserveDailyNavigation,
        'app-route-scroll--market-frozen': route.name === 'market',
      }"
    >
      <!-- `index.html` #boot-loader already paints the branded cold-boot state
           until `data-app-mounted="1"`; this inert placeholder only keeps the
           flex geometry stable while the first route chunk downloads. -->
      <div v-if="!isFirstRouteReady" class="app-boot-placeholder" aria-hidden="true"></div>
      <RouterView v-else v-slot="{ Component }">
        <transition :name="routeTransitionName" :mode="isProtectedLegacyShell ? undefined : 'out-in'">
          <AppDesignSystemScope
            v-if="shouldScopeRoute"
            :key="`v2:${route.path}`"
            as="div"
            :class="['app-route-v2-scope', persianTypographyRouteClass]"
          >
            <component :is="Component" />
          </AppDesignSystemScope>
          <component
            v-else
            :is="Component"
            :key="unscopedRouteKey"
            :class="[reducedMotionRouteClass, persianTypographyRouteClass]"
          />
        </transition>
      </RouterView>
    </div>

    <AppDesignSystemScope
      v-if="
        shouldRenderAuthenticatedShell &&
        (isFocusedAuthenticatedShell ||
          isStandardAuthenticatedShell ||
          isAuthenticatedSystemRecovery)
      "
      as="div"
      class="app-authenticated-shell-v2"
    >
      <AuthenticatedShell
        v2-scope
        :show-daily-navigation="isStandardAuthenticatedShell || isAuthenticatedSystemRecovery"
      />
    </AppDesignSystemScope>
    <AuthenticatedShell v-else-if="shouldRenderAuthenticatedShell" />
  </div>
</template>

<style>
.app-shell {
  background: var(--ds-app-background);
  color: var(--md-sys-color-on-surface);
}

/* Market A+C is an owner-frozen surface. Native-app variables and shared
 * controls remain available to every other route, while this route keeps the
 * exact legacy shell and primitive geometry that was accepted on main. */
.app-route-scroll--market-frozen {
  background: linear-gradient(160deg, #fefce8 0%, #ffffff 40%, #fffbeb 100%);
}

/* Bound to each route vnode so concurrent leave/enter fades retain the old
 * typography on protected routes. Mono and LTR descendants retain their own
 * explicit font/direction declarations. */
.app-route--persian-typography {
  font-family: Vazirmatn, Tahoma, Arial, sans-serif;
  font-synthesis: none;
}

.app-route-v2-scope {
  min-height: 100%;
  box-sizing: border-box;
}

/* Inert cold-boot placeholder: `index.html` #boot-loader owns the visible
 * branded spinner, so App.vue must not paint a second one. */
.app-boot-placeholder {
  min-height: 100%;
  background: var(--ds-app-background);
}

/* Single bottom-clearance layer (P1-8): the scroll container owns the
 * navigation clearance so routes never double-pad the same space. */
.app-route-scroll:not(.app-route-scroll--no-daily-nav) {
  padding-bottom: calc(var(--md-sys-nav-bar-height, 80px) + var(--ds-safe-area-bottom, 0px));
  scroll-padding-bottom: calc(
    var(--md-sys-nav-bar-height, 80px) + var(--ds-safe-area-bottom, 0px)
  );
}

.app-authenticated-shell-v2 {
  display: contents;
}

/* M3 tonal warning surface shared by the V2 banner and the legacy branch. */
.app-connection-banner {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 0.5rem;
  box-sizing: border-box;
  min-height: var(--ds-native-row-min-height, 48px);
  padding-top: var(--ds-safe-area-top, 0px);
  padding-inline: var(--ds-page-padding, 16px);
  padding-block-end: 0.375rem;
  background: var(--md-ext-color-warning-container);
  color: var(--md-ext-color-on-warning-container);
  font-size: var(--ds-font-sm);
  font-weight: 700;
}

.app-connection-banner--legacy {
  position: fixed;
  top: 0;
  inset-inline: 0;
  z-index: var(--md-sys-z-snackbar, 180);
  box-shadow: var(--md-sys-elevation-level1);
}

.app-connection-banner__spinner,
.ui-v2-connection-banner__spinner {
  width: 1rem;
  height: 1rem;
  flex: 0 0 auto;
  animation: app-connection-spin 1s linear infinite;
}

@keyframes app-connection-spin {
  to {
    transform: rotate(360deg);
  }
}

@media (min-width: 1024px) {
  .app-route-scroll:not(.app-route-scroll--no-daily-nav) {
    padding-bottom: 0;
    scroll-padding-bottom: var(--ds-safe-area-bottom, 0px);
    padding-inline-start: var(--md-sys-nav-rail-width, 88px);
  }
}

.app-route-scroll--no-daily-nav {
  padding-bottom: 0;
  scroll-padding-bottom: var(--ds-safe-area-bottom);
}

.app-route-scroll--no-daily-nav
  :is(button, a[href], input, textarea, select, [role='button'], [tabindex]) {
  scroll-margin-bottom: var(--ds-safe-area-bottom);
}

/* Global Transitions */
.fade-enter-active,
.fade-leave-active {
  transition: opacity 0.2s ease;
}

.fade-enter-from,
.fade-leave-to {
  opacity: 0;
}

@media (prefers-reduced-motion: reduce) {
  .app-reduced-motion-route.fade-enter-active,
  .app-reduced-motion-route.fade-leave-active {
    transition: none;
  }

  .app-connection-banner__spinner,
  .ui-v2-connection-banner__spinner {
    animation: none;
  }
}
</style>
