<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import type { Component } from 'vue'
import { useRouter } from 'vue-router'
import {
  BriefcaseBusiness,
  ChevronLeft,
  Megaphone,
  MessageSquarePlus,
  Package,
  Settings,
  Store,
  UserPlus,
  Users,
} from 'lucide-vue-next'
import { WorkspaceNotice } from '../components/workspace'
import {
  AppButton,
  AppEmptyState,
  AppErrorState,
  AppInsetGroup,
  AppListItem,
  AppLoadingState,
  AppPage,
  AppTopBar,
} from '../components/ui'
import { canAccessAdminSection, type AdminSectionKey } from '../utils/adminAccess'
import {
  canAccessBrokerStorefront,
  currentUserSummary,
  isAuthoritativeCurrentUserSummary,
  loadCurrentUserSummary,
} from '../utils/currentUser'

const router = useRouter()
const identityState = ref<'loading' | 'ready' | 'stale' | 'error'>(
  isAuthoritativeCurrentUserSummary(currentUserSummary.value) ? 'stale' : 'loading',
)
const identityBusy = ref(false)

interface OperationAction {
  key: string
  title: string
  description?: string
  icon: Component
  action: () => void
}

interface AdminActionDefinition {
  key: AdminSectionKey
  title: string
  icon: Component
  routeName: string
}

const ADMIN_ACTION_DEFINITIONS: AdminActionDefinition[] = [
  { key: 'create_invitation', title: 'ارسال دعوت‌نامه', icon: UserPlus, routeName: 'admin-invitations' },
  { key: 'create_channel', title: 'ساخت کانال', icon: MessageSquarePlus, routeName: 'admin-channels' },
  { key: 'manage_users', title: 'مدیریت کاربران', icon: Users, routeName: 'admin-users' },
  { key: 'manage_commodities', title: 'مدیریت کالاها', icon: Package, routeName: 'admin-commodities' },
  { key: 'admin_messages', title: 'پیام‌های مدیریت', icon: Megaphone, routeName: 'admin-messages' },
  { key: 'settings', title: 'تنظیمات سیستم', icon: Settings, routeName: 'admin-system' },
]

const user = computed(() => currentUserSummary.value)
const hasIdentity = computed(() => isAuthoritativeCurrentUserSummary(user.value))
const userRole = computed(() => user.value?.role || '')
const isCustomer = computed(() => user.value?.is_customer === true)
const isAccountant = computed(() => user.value?.is_accountant === true)
// Inactive accounts lose every owner action: the backend fences their write
// surfaces, so offering customer/accountant entry points would dead-end.
const canUseOwnerRelations = computed(() => (
  hasIdentity.value
  && user.value?.account_status !== 'inactive'
  && !isCustomer.value
  && !isAccountant.value
))

const ownerActions = computed<OperationAction[]>(() => {
  const actions: OperationAction[] = []
  if (canUseOwnerRelations.value) {
    actions.push(
      {
        key: 'customers',
        title: 'مشتریان',
        description: 'مشتریان و کارمزدهای بازار اصلی',
        icon: Users,
        action: () => router.push({ name: 'operations-customers' }),
      },
      {
        key: 'accountants',
        title: 'حسابداران',
        description: 'گزارش‌گیری و دسترسی حسابداری',
        icon: BriefcaseBusiness,
        action: () => router.push({ name: 'operations-accountants' }),
      },
    )
  }
  if (canAccessBrokerStorefront(user.value)) {
    actions.push({
      key: 'storefront',
      title: 'وب‌اپ شخصی من',
      description: 'مدیریت ساب‌دامنه، دعوت مشتریان اختصاصی و سفارش‌ها',
      icon: Store,
      action: () => router.push({ name: 'operations-storefront' }),
    })
  }
  return actions
})

const adminActions = computed<OperationAction[]>(() => {
  if (!hasIdentity.value) return []
  const role = userRole.value
  return ADMIN_ACTION_DEFINITIONS
    .filter((definition) => canAccessAdminSection(role, definition.key))
    .map((definition) => ({
      key: definition.key,
      title: definition.title,
      icon: definition.icon,
      action: () => router.push({ name: definition.routeName }),
    }))
})

const hasOperationActions = computed(() => (
  ownerActions.value.length > 0 || adminActions.value.length > 0
))

async function refreshIdentity() {
  if (identityBusy.value) return
  identityBusy.value = true
  if (!hasIdentity.value) identityState.value = 'loading'
  try {
    const result = await loadCurrentUserSummary({ force: true })
    if (!isAuthoritativeCurrentUserSummary(result.user)) {
      identityState.value = 'error'
      return
    }
    identityState.value = result.state === 'stale' ? 'stale' : 'ready'
  } catch {
    identityState.value = hasIdentity.value ? 'stale' : 'error'
  } finally {
    identityBusy.value = false
  }
}

onMounted(refreshIdentity)
</script>

<template>
  <AppPage class="operations-page">
    <AppTopBar class="operations-top-bar" title="عملیات" :sticky="false" />

    <AppLoadingState
      v-if="identityState === 'loading' && !hasIdentity"
      class="operations-identity-loading"
      label="در حال دریافت عملیات"
    />
    <AppErrorState
      v-else-if="identityState === 'error' && !hasIdentity"
      class="operations-identity-error"
      title="عملیات بارگذاری نشد"
      message="تا اطلاعات حساب دریافت نشود، اقدامی نمایش داده نمی‌شود."
    >
      <template #actions>
        <AppButton type="button" class="operations-identity-retry" :loading="identityBusy" @click="refreshIdentity">تلاش دوباره</AppButton>
      </template>
    </AppErrorState>

    <template v-else-if="hasIdentity">
      <WorkspaceNotice
        v-if="identityState === 'stale'"
        class="operations-identity-stale"
        tone="warning"
        v2-scope
        title="اطلاعات حساب به‌روز نشد"
        message="اقدام‌های ذخیره‌شده قبلی نمایش داده شده‌اند."
      >
        <AppButton type="button" size="sm" variant="secondary" :loading="identityBusy" @click="refreshIdentity">به‌روزرسانی</AppButton>
      </WorkspaceNotice>

      <AppInsetGroup
        v-if="ownerActions.length"
        class="operations-action-group"
        title="روابط کاری"
      >
        <AppListItem
          v-for="action in ownerActions"
          :key="action.key"
          class="operations-action-tile operations-action-tile--relations"
          interactive
          :title="action.title"
          :description="action.description"
          @select="action.action"
        >
          <template #leading>
            <component :is="action.icon" :size="20" />
          </template>
          <template #trailing>
            <ChevronLeft :size="18" aria-hidden="true" />
          </template>
        </AppListItem>
      </AppInsetGroup>

      <AppInsetGroup
        v-if="adminActions.length"
        class="operations-action-group"
        title="مدیریت"
      >
        <AppListItem
          v-for="action in adminActions"
          :key="action.key"
          class="operations-action-tile operations-action-tile--admin"
          interactive
          :title="action.title"
          :description="action.description"
          @select="action.action"
        >
          <template #leading>
            <component :is="action.icon" :size="20" />
          </template>
          <template #trailing>
            <ChevronLeft :size="18" aria-hidden="true" />
          </template>
        </AppListItem>
      </AppInsetGroup>

      <AppEmptyState
        v-if="!hasOperationActions"
        class="operations-empty-state"
        title="اقدام فعالی در این بخش ندارید"
        message="برای ادامه کارهای شخصی و تنظیمات، به حساب بروید."
        tone="info"
        role="status"
      >
        <template #actions>
          <AppButton type="button" @click="router.push({ name: 'account' })">
            رفتن به حساب
          </AppButton>
        </template>
      </AppEmptyState>
    </template>
  </AppPage>
</template>

<style scoped>
.operations-page {
  display: flex;
  min-width: 0;
  min-height: 100%;
  flex-direction: column;
  gap: 0.85rem;
  /* Bottom navigation / desktop rail clearance is owned by `App.vue`. */
}

.operations-top-bar {
  margin-block-end: 0.35rem;
}

.operations-action-group {
  margin: 0;
}

.operations-action-tile {
  font-family: inherit;
}

.operations-action-tile :deep(.ui-list-item__leading) {
  display: inline-flex;
  width: 2.5rem;
  height: 2.5rem;
  align-items: center;
  justify-content: center;
  border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
}

.operations-action-tile--admin :deep(.ui-list-item__leading) {
  background: var(--md-sys-color-secondary-container);
  color: var(--md-sys-color-on-secondary-container);
}

.operations-empty-state {
  margin: 0;
}
</style>
