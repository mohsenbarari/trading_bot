import { createRouter, createWebHistory } from 'vue-router'
import { authGuard } from '../utils/auth'
import LoginView from '../views/LoginView.vue'
import SystemRecoveryView from '../views/SystemRecoveryView.vue'
import { decideChunkReload } from './chunkRecovery'
import { getUiRouteContractByName } from './uiRouteContract'
import {
  createSystemRecoveryLocation,
  SYSTEM_RECOVERY_FALLBACK_HREF,
  SYSTEM_RECOVERY_OUTCOME,
} from './systemRecovery'

function routeMeta(name: string, access: Record<string, boolean> = {}, routeDepth = 1) {
  const contract = getUiRouteContractByName(name)
  if (!contract) throw new Error(`Missing UI route contract for ${name}`)

  return {
    ...access,
    routeDepth,
    uiShellClass: contract.shellClass,
    uiV2Scope: contract.v2Scope,
    uiRouteTestId: contract.testId,
  }
}

const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes: [
    {
      path: '/',
      name: 'home',
      component: () => import('../views/DashboardView.vue'),
      meta: routeMeta('home', { requiresAuth: true }),
    },
    {
      path: '/setup-password',
      name: 'setup-password',
      component: () => import('../views/SetupPassword.vue'),
      meta: routeMeta('setup-password', { requiresAuth: true }, 2),
    },
    {
      path: '/login',
      name: 'login',
      component: LoginView,
      meta: routeMeta('login'),
    },
    {
      path: '/market',
      name: 'market',
      component: () => import('../views/MarketView.vue'),
      meta: routeMeta('market', { requiresAuth: true, requiresMarketAccess: true }),
    },
    {
      path: '/operations',
      name: 'operations',
      component: () => import('../views/OperationsView.vue'),
      meta: routeMeta('operations', { requiresAuth: true }),
    },
    {
      path: '/operations/customers',
      name: 'operations-customers',
      component: () => import('../views/CustomerWorkspaceView.vue'),
      meta: routeMeta(
        'operations-customers',
        { requiresAuth: true, requiresOwnerAccess: true },
        2,
      ),
    },
    {
      path: '/operations/customers/:relationId',
      name: 'operations-customers-detail',
      component: () => import('../views/CustomerWorkspaceView.vue'),
      meta: routeMeta(
        'operations-customers-detail',
        {
          requiresAuth: true,
          requiresOwnerAccess: true,
        },
        3,
      ),
    },
    {
      path: '/operations/accountants',
      name: 'operations-accountants',
      component: () => import('../views/AccountantWorkspaceView.vue'),
      meta: routeMeta(
        'operations-accountants',
        { requiresAuth: true, requiresOwnerAccess: true },
        2,
      ),
    },
    {
      path: '/operations/accountants/:relationId',
      name: 'operations-accountants-detail',
      component: () => import('../views/AccountantWorkspaceView.vue'),
      meta: routeMeta(
        'operations-accountants-detail',
        {
          requiresAuth: true,
          requiresOwnerAccess: true,
        },
        3,
      ),
    },
    {
      path: '/operations/storefront',
      name: 'operations-storefront',
      component: () => import('../views/BrokerStorefrontView.vue'),
      meta: routeMeta(
        'operations-storefront',
        { requiresAuth: true, requiresOwnerAccess: true },
        2,
      ),
    },
    {
      path: '/account',
      name: 'account',
      component: () => import('../views/AccountHubView.vue'),
      meta: routeMeta('account', { requiresAuth: true }),
    },
    {
      path: '/account/security',
      name: 'account-security',
      component: () => import('../views/SettingsView.vue'),
      meta: routeMeta('account-security', { requiresAuth: true }, 2),
    },
    {
      path: '/account/storage',
      name: 'account-storage',
      component: () => import('../views/SettingsView.vue'),
      meta: routeMeta('account-storage', { requiresAuth: true }, 2),
    },
    {
      path: '/account/notifications',
      name: 'account-notifications',
      component: () => import('../views/NotificationsView.vue'),
      meta: routeMeta('account-notifications', { requiresAuth: true }, 2),
    },
    {
      path: '/chat',
      name: 'messenger',
      component: () => import('../views/MessengerView.vue'),
      meta: routeMeta('messenger', { requiresAuth: true }),
    },
    {
      path: '/users/:id',
      name: 'public-profile',
      component: () => import('../views/ProfileWorkspaceView.vue'),
      meta: routeMeta('public-profile', { requiresAuth: true }, 2),
    },
    {
      path: '/profile',
      name: 'profile',
      component: () => import('../views/ProfileWorkspaceView.vue'),
      meta: routeMeta('profile', { requiresAuth: true }, 2),
    },
    {
      path: '/settings',
      name: 'settings',
      component: () => import('../views/SettingsView.vue'),
      meta: routeMeta('settings', { requiresAuth: true }, 2),
    },
    {
      path: '/admin',
      name: 'admin',
      redirect: { name: 'operations', query: {}, hash: '' },
      meta: routeMeta('admin', { requiresAuth: true, requiresAdmin: true }, 2),
    },
    {
      path: '/admin/invitations',
      name: 'admin-invitations',
      component: () => import('../views/AdminView.vue'),
      meta: routeMeta('admin-invitations', { requiresAuth: true, requiresAdmin: true }, 2),
    },
    {
      path: '/admin/channels',
      name: 'admin-channels',
      component: () => import('../views/AdminView.vue'),
      meta: routeMeta('admin-channels', { requiresAuth: true, requiresAdmin: true }, 2),
    },
    {
      path: '/admin/users',
      name: 'admin-users',
      component: () => import('../views/AdminView.vue'),
      meta: routeMeta('admin-users', { requiresAuth: true, requiresAdmin: true }, 2),
    },
    {
      path: '/admin/users/:id',
      name: 'admin-user-profile',
      component: () => import('../views/AdminView.vue'),
      meta: routeMeta('admin-user-profile', { requiresAuth: true, requiresAdmin: true }, 3),
    },
    {
      path: '/admin/commodities',
      name: 'admin-commodities',
      component: () => import('../views/AdminView.vue'),
      meta: routeMeta('admin-commodities', { requiresAuth: true, requiresAdmin: true }, 2),
    },
    {
      path: '/admin/messages',
      name: 'admin-messages',
      component: () => import('../views/AdminView.vue'),
      meta: routeMeta('admin-messages', { requiresAuth: true, requiresAdmin: true }, 2),
    },
    {
      path: '/admin/system',
      name: 'admin-system',
      component: () => import('../views/AdminView.vue'),
      meta: routeMeta('admin-system', { requiresAuth: true, requiresAdmin: true }, 2),
    },
    {
      path: '/i/:code',
      name: 'invite-landing',
      component: () => import('../views/InviteLanding.vue'),
      meta: routeMeta('invite-landing'),
    },
    {
      path: '/register',
      name: 'web-register',
      component: () => import('../views/WebRegister.vue'),
      meta: routeMeta('web-register'),
    },
    {
      path: '/notifications',
      name: 'notifications',
      redirect: { name: 'account-notifications', query: {}, hash: '' },
      meta: routeMeta('notifications', { requiresAuth: true }, 2),
    },
    {
      path: '/share-receive',
      name: 'share-receive',
      component: () => import('../views/ShareReceiveView.vue'),
      meta: routeMeta('share-receive', { requiresAuth: true }, 2),
    },
    {
      path: '/:pathMatch(.*)*',
      name: 'system-recovery',
      component: SystemRecoveryView,
      meta: routeMeta('system-recovery'),
    },
  ],
})

router.beforeEach(authGuard)

// Handle dynamic module load errors (e.g. after a new version is built)
router.onError((error, to) => {
  const isChunkLoadFailed =
    error.message.includes('Failed to fetch dynamically imported module') ||
    error.message.includes('Importing a module script failed') ||
    error.name === 'ChunkLoadError'

  if (isChunkLoadFailed) {
    const decision = decideChunkReload(to.path)

    if (decision.kind === 'reload') {
      console.warn('Chunk load failed; attempting one bounded hard reload')
      window.location.replace(decision.path)
      return
    }

    console.warn('Chunk load failed after the bounded retry; opening system recovery')
    void router
      .replace(createSystemRecoveryLocation(SYSTEM_RECOVERY_OUTCOME.DEEP_LINK_FAILURE))
      .catch(() => {
        window.location.replace(SYSTEM_RECOVERY_FALLBACK_HREF)
      })
  }
})

export default router
