<script setup lang="ts">
import { Clock } from 'lucide-vue-next'
import AppButton from '../ui/AppButton.vue'
import AppEmptyState from '../ui/AppEmptyState.vue'
import AppInsetGroup from '../ui/AppInsetGroup.vue'
import AppListItem from '../ui/AppListItem.vue'
import AppLoadingState from '../ui/AppLoadingState.vue'
import AppStatusBadge from '../ui/AppStatusBadge.vue'
import WorkspaceNotice from './WorkspaceNotice.vue'

interface RelationSessionLike {
  id: number | string
  deviceName?: string
  device_name?: string | null
  platform?: string | null
  isPrimary?: boolean
  is_primary?: boolean
  isCurrent?: boolean
  is_current?: boolean
  lastActiveLabel?: string
  last_active_at?: string | null
  [key: string]: unknown
}

const props = withDefaults(
  defineProps<{
    sessions: RelationSessionLike[]
    loading?: boolean
    error?: string
    notice?: string
    heading?: string
    emptyTitle?: string
    emptyMessage?: string
    loadingLabel?: string
    retryLabel?: string
    terminateLabel?: string
    describeSession?: (session: RelationSessionLike) => string
  }>(),
  {
    loading: false,
    error: '',
    notice: '',
    heading: 'نشست‌های فعال',
    emptyTitle: 'نشست فعالی وجود ندارد',
    emptyMessage: 'برای این رابطه نشست فعالی ثبت نشده است.',
    loadingLabel: 'در حال دریافت نشست‌ها',
    retryLabel: 'تلاش دوباره',
    terminateLabel: 'پایان نشست',
  },
)

const emit = defineEmits<{
  retry: []
  terminate: [session: RelationSessionLike]
}>()

function isPrimary(session: RelationSessionLike): boolean {
  return Boolean(session.isPrimary ?? session.is_primary)
}

function isCurrent(session: RelationSessionLike): boolean {
  return Boolean(session.isCurrent ?? session.is_current)
}

function deviceLabel(session: RelationSessionLike): string {
  return session.deviceName || session.device_name || session.platform || 'دستگاه بدون نام'
}

function sessionDescription(session: RelationSessionLike): string {
  if (props.describeSession) return props.describeSession(session)
  const parts = [session.platform ?? '', session.lastActiveLabel ?? ''].filter(Boolean)
  return parts.join(' · ')
}
</script>

<template>
  <section class="relation-sessions-tab">
    <header class="relation-sessions-tab__toolbar">
      <h3 class="relation-sessions-tab__heading">{{ heading }}</h3>
      <AppButton size="sm" variant="secondary" :loading="loading" @click="emit('retry')">
        نوسازی
      </AppButton>
    </header>

    <WorkspaceNotice v-if="notice" tone="success" title="نشست پایان یافت" :message="notice" />

    <WorkspaceNotice
      v-if="error"
      tone="danger"
      role="alert"
      title="خطا در دریافت نشست‌ها"
      :message="error"
    >
      <AppButton size="sm" variant="secondary" :loading="loading" @click="emit('retry')">
        {{ retryLabel }}
      </AppButton>
    </WorkspaceNotice>

    <AppLoadingState v-if="loading && !sessions.length" :label="loadingLabel" />

    <AppEmptyState
      v-else-if="!error && !sessions.length"
      role="status"
      :title="emptyTitle"
      :message="emptyMessage"
    />

    <AppInsetGroup v-if="sessions.length">
      <AppListItem
        v-for="session in sessions"
        :key="session.id"
        :title="deviceLabel(session)"
        :description="sessionDescription(session)"
      >
        <template #leading>
          <Clock :size="18" />
        </template>
        <template #trailing>
          <div class="relation-sessions-tab__actions">
            <AppStatusBadge :tone="isPrimary(session) ? 'primary' : 'neutral'">
              {{ isPrimary(session) ? 'اصلی' : 'فرعی' }}
            </AppStatusBadge>
            <AppStatusBadge v-if="isCurrent(session)" tone="success">همین دستگاه</AppStatusBadge>
            <AppButton size="sm" variant="ghost" @click.stop="emit('terminate', session)">
              {{ terminateLabel }}
            </AppButton>
          </div>
        </template>
      </AppListItem>
    </AppInsetGroup>
  </section>
</template>

<style scoped>
.relation-sessions-tab {
  display: grid;
  gap: 0.75rem;
  min-inline-size: 0;
}

.relation-sessions-tab__toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
}

.relation-sessions-tab__heading {
  margin: 0;
  font-size: var(--md-sys-typescale-title-small-size);
  line-height: var(--md-sys-typescale-title-small-line);
  font-weight: 700;
  color: var(--md-sys-color-on-surface);
}

.relation-sessions-tab__actions {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: 0.4rem;
}

@media (prefers-reduced-motion: reduce) {
  .relation-sessions-tab {
    transition: none;
  }
}
</style>
