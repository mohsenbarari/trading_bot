<script setup lang="ts">

const props = defineProps<{
  currentSearchIndex: number
  totalResults: number
  showInChatSearchList: boolean
}>()

const emit = defineEmits<{
  (e: 'next'): void
  (e: 'prev'): void
  (e: 'toggle-list'): void
}>()
</script>

<template>
  <div class="search-bottom-bar" dir="rtl">
    <!-- Left side: Calendar (Optional feature placeholder) -->
    <span class="nav-btn nav-btn--placeholder" v-if="!showInChatSearchList" aria-hidden="true">
      <svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2">
        <rect x="3" y="4" width="18" height="18" rx="2" ry="2"></rect>
        <line x1="16" y1="2" x2="16" y2="6"></line>
        <line x1="8" y1="2" x2="8" y2="6"></line>
        <line x1="3" y1="10" x2="21" y2="10"></line>
      </svg>
    </span>
    <div v-else></div> <!-- Layout Spacer -->
    
    <!-- Count -->
    <div class="search-count-badge" v-if="!showInChatSearchList">
       {{ currentSearchIndex + 1 }} از {{ totalResults }}
    </div>

    <!-- Right side: Navigation & List Toggle -->
    <div class="right-navs">
       <button v-if="!showInChatSearchList" type="button" class="nav-btn" aria-label="نتیجهٔ قبلی" v-ripple @click="$emit('prev')">
         <svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
           <polyline points="18 15 12 9 6 15"></polyline>
         </svg>
       </button>
       <button v-if="!showInChatSearchList" type="button" class="nav-btn" aria-label="نتیجهٔ بعدی" v-ripple @click="$emit('next')">
         <svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
           <polyline points="6 9 12 15 18 9"></polyline>
         </svg>
       </button>
       <button type="button" class="nav-btn toggle-list-btn" :aria-label="showInChatSearchList ? 'بازگشت به گفتگو' : 'نمایش فهرست نتایج'" v-ripple @click="$emit('toggle-list')">
         <!-- Chat Icon -> Return to chat, List Icon -> Show list -->
         <svg v-if="showInChatSearchList" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"></path>
         </svg>
         <svg v-else viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2">
            <line x1="8" y1="6" x2="21" y2="6"></line>
            <line x1="8" y1="12" x2="21" y2="12"></line>
            <line x1="8" y1="18" x2="21" y2="18"></line>
            <line x1="3" y1="6" x2="3.01" y2="6"></line>
            <line x1="3" y1="12" x2="3.01" y2="12"></line>
            <line x1="3" y1="18" x2="3.01" y2="18"></line>
         </svg>
       </button>
    </div>
  </div>
</template>

<style scoped>
.search-bottom-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  min-height: 56px;
  background: var(--md-sys-color-surface-container-low);
  color: var(--md-sys-color-on-surface);
  padding: 0 12px env(safe-area-inset-bottom, 0px);
  border-top: 1px solid var(--md-sys-color-outline-variant);
  width: 100%;
  flex-shrink: 0;
  direction: rtl;
}

.search-count-badge {
  font-size: 14px;
  color: var(--md-sys-color-on-surface-variant);
  font-weight: 500;
  background: var(--md-sys-color-surface-container);
  padding: 4px 12px;
  border-radius: 12px;
  direction: rtl; /* For Persian text */
}

.right-navs {
  display: flex;
  align-items: center;
  gap: 4px;
}

.nav-btn {
  background: none;
  border: none;
  cursor: pointer;
  padding: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  transition: background var(--messenger-motion-fast, 120ms) ease;
  color: var(--md-sys-color-on-surface-variant);
  width: var(--messenger-touch-target, 48px);
  height: var(--messenger-touch-target, 48px);
  min-width: var(--messenger-touch-target, 48px);
  min-height: var(--messenger-touch-target, 48px);
}

.nav-btn:hover {
  background: color-mix(in srgb, var(--md-sys-color-on-surface) 8%, transparent);
}

.nav-btn:active {
  background: color-mix(in srgb, var(--md-sys-color-on-surface) 14%, transparent);
  color: var(--md-sys-color-primary);
}

.nav-btn:focus-visible {
  outline: 3px solid color-mix(in srgb, var(--md-sys-color-primary) 60%, transparent);
  outline-offset: 2px;
}

.nav-btn--placeholder {
  cursor: default;
  opacity: 0.45;
}

.toggle-list-btn {
  margin-left: 8px; /* Give some visual separation */
}

@media (prefers-reduced-motion: reduce) {
  .nav-btn {
    transition: none;
  }
}
</style>
