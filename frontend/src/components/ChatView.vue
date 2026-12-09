<script setup lang="ts">
import { ref, onMounted, computed, watch, onUnmounted, nextTick, defineAsyncComponent } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import MessengerLoadingScreen from './chat/MessengerLoadingScreen.vue'
import CustomerNameWithBadge from './CustomerNameWithBadge.vue'
import ChatHeader from './chat/ChatHeader.vue'
import ChatShell from './chat/containers/ChatShell.vue'
import ConversationListContainer from './chat/containers/ConversationListContainer.vue'
import ChatRoomContainer from './chat/containers/ChatRoomContainer.vue'
import { pushBackState, popBackState, popBackStateAfterHistory, clearBackStack, discardBackState } from '../composables/useBackButton'
import { useWebSocket } from '../composables/useWebSocket'

import type { ChatAlbumTimelineItem, ChatForwardTarget, ChatSelectionPurpose, ChatTimelineGroup, ChatTimelineItem, Conversation, Message, MessageReaction, PinnedMessageState } from '../types/chat'
import { WS_NOTIFICATION_EVENTS } from '../types/notifications'
import { useChatMedia } from '../composables/chat/useChatMedia'
import { useChatWebSocket } from '../composables/chat/useChatWebSocket'
import { formatIranDate, formatIranDateTime, formatIranTime, isTodayInIran, isYesterdayInIran } from '../utils/iranTime'
import { useChatMessages } from '../composables/chat/useChatMessages'
import { useChatScroll } from '../composables/chat/useChatScroll'
import { useNotificationStore } from '../stores/notifications'
import { useChatSessionStore } from '../stores/chat/session'
import { useMessagesStore } from '../stores/chat/messages'
import { useChatUiStore } from '../stores/chat/ui'
import { createChatRoomLifecycleRuntime } from '../services/chat/chatRoomLifecycle'
import {
  ensureFileCached,
  canShareFiles,
  shareMultipleFiles,
  shareFile as cachedShareFileGlobal,
} from '../composables/chat/useChatFileHandler'
import { MESSAGE_REACTION_CATALOG, recordRecentMessageReaction } from '../utils/messageReactions'
import {
  buildChatSendBody,
  buildChatSendEndpoint,
  isNamedRoomKind,
  resolveRoomConversationKey,
} from '../utils/chatRoomRouting'
import { resolveConversationProfileTarget } from '../utils/accountantChatIdentity'
import { currentUserSummary, isAdminRole } from '../utils/currentUser'
import { isUserOnline } from '../utils/userPresence'
import { markMessengerPerformance } from '../utils/messengerRefactor'
import { recordMessengerMetric, scheduleMessengerDiagnosticTask } from '../utils/messengerDiagnosticsMetrics'
import {
  buildMessengerConversationQuery,
  clearMessengerTimelineCache,
  createMessengerTimelineCache,
  getAlbumMessagesForMessage as getAlbumMessagesForMessageFromController,
  getAlbumMeta,
  getContextMenuMessageIds as getContextMenuMessageIdsFromController,
  getRouteQueryValue,
  groupMessengerMessages,
  normalizeMessageIds,
  sortMessageIdsByMessageOrder,
  toggleMessageSelectionBatch,
} from '../utils/chatTimelineController'
import {
  compareMessengerConversationActivity,
  getNextPinnedConversationOrder,
  isMandatoryPinnedConversation as isMandatoryPinnedConversationFromModel,
  isMessengerConversationPinned,
  sortMessengerConversations,
  summarizeTimelineRenderBudget,
} from '../utils/conversationListModel'
import {
  reduceMessengerOverlayState,
  type MessengerOverlayAction,
  type MessengerOverlayState,
} from '../utils/composerOverlayState'
import {
  buildMessengerContextMenuModel,
  getMessengerContextMenuStyle,
  type MessengerContextMenuModel,
} from '../utils/messageContextMenuModel'
import { useOverlayA11y } from './ui/useOverlayA11y'

const loadChatSearchGlobalList = () => import('./chat/ChatSearchGlobalList.vue')

const ChatNewConversationModal = defineAsyncComponent(() => import('./chat/ChatNewConversationModal.vue'))
const ChatGroupManagerModal = defineAsyncComponent(() => import('./chat/ChatGroupManagerModal.vue'))
const CreateChannelView = defineAsyncComponent(() => import('./CreateChannelView.vue'))
const AdminBroadcastModal = defineAsyncComponent(() => import('./AdminBroadcastModal.vue'))
const keepInactiveMessengerSurfacesMounted = Boolean(import.meta.env.VITEST)
const MESSENGER_INTERACTION_WARM_DEFER_MS = 3200
const MESSENGER_INITIAL_POLL_DEFER_MS = 4200
const MESSENGER_STATUS_POLL_DEFER_MS = 1800
const MESSENGER_PINNED_MESSAGE_DEFER_MS = 900

let interactionChunksWarmed = false
function warmMessengerInteractionChunks() {
  if (interactionChunksWarmed) return
  interactionChunksWarmed = true
  scheduleMessengerDiagnosticTask(() => {
    void loadChatSearchGlobalList().catch(() => null)
  }, { deferMs: MESSENGER_INTERACTION_WARM_DEFER_MS, timeoutMs: 1200, fallbackDelayMs: 240 })
}

// Props
const props = defineProps<{
  apiBaseUrl: string
  jwtToken: string | null
  currentUserId: number
  currentUserRole?: string | null
  currentUserIsAccountant?: boolean
  currentUserIsCustomer?: boolean
  targetUserId?: number
  targetUserName?: string
}>()

const router = useRouter()
const route = useRoute()
const notificationStore = useNotificationStore()
const chatSessionStore = useChatSessionStore()
const chatMessagesStore = useMessagesStore()
const chatUiStore = useChatUiStore()
const chatRoomLifecycle = createChatRoomLifecycleRuntime()
const registeredRoomLifecycleCleanups = new Set<number>()
const { on: onGlobalWs, off: offGlobalWs } = useWebSocket()

// Emits
const emit = defineEmits<{
  (e: 'navigate', view: string, payload?: any): void
  (e: 'back'): void
}>()

// State
const isLoading = ref(true)
const error = ref('')
const messagePanelError = ref('')

// Conversations & Messages
const conversations = ref<Conversation[]>([])
const selectedUserId = ref<number | null>(null)
const selectedUserName = ref('')
const messages = ref<Message[]>([])
const pinnedMessageState = ref<PinnedMessageState | null>(null)

// Selection State
const selectedMessages = ref<number[]>([])
const forwardMessageIds = ref<number[]>([])
const selectionModePurpose = ref<ChatSelectionPurpose>('default')
const activeAlbumSelectionId = ref<string | null>(null)
const isSelectionMode = computed(() => selectedMessages.value.length > 0)
const selectionMemoKey = computed(() => selectedMessages.value.join('|'))
const isAlbumDownloadSelectionMode = computed(() => {
  return isSelectionMode.value && selectionModePurpose.value === 'album-download' && Boolean(activeAlbumSelectionId.value)
})
const isAlbumForwardSelectionMode = computed(() => {
  return isSelectionMode.value && selectionModePurpose.value === 'album-forward' && Boolean(activeAlbumSelectionId.value)
})
const isAlbumShareSelectionMode = computed(() => {
  return isSelectionMode.value && selectionModePurpose.value === 'album-share' && Boolean(activeAlbumSelectionId.value)
})
const isAlbumActionSelectionMode = computed(() => isAlbumDownloadSelectionMode.value || isAlbumForwardSelectionMode.value || isAlbumShareSelectionMode.value)
const longPressTimer = ref<any>(null)
const selectionBackStateActive = ref(false)
let clearingSelectionFromBack = false

// Search State
const isSearchActive = ref(false)
const searchQuery = ref('')
const searchResults = ref<any[]>([])
const isSearching = ref(false)
const currentSearchIndex = ref(0)
const showInChatSearchList = ref(false)
const searchDebounceTimeout = ref<any>(null)

// UI State
const isLoadingMessages = ref(false)
const isInitialChatOpenSettling = ref(false)
const messagesContainer = ref<HTMLElement | null>(null)
const virtualTimelineRef = ref<{
  scrollToMessage: (messageId: number) => boolean
  scrollToBottom?: () => boolean
  scrollToUnreadOrBottom?: (currentUserId: number) => boolean
  preservePrependAnchor?: (messageId: number) => boolean
  cancelScrollIntent?: () => void
} | null>(null)
const isUserAtBottom = ref(true)
const unreadNewMessagesCount = ref(0)
const showScrollButton = ref(false)
const isMobile = ref(false)
const prefersReducedMotion = ref(false)
const contextMenu = ref<{
  visible: boolean
  x: number
  y: number
  message: Message | null
  messageIds: number[]
  style: Record<string, string> | null
  menuModel?: MessengerContextMenuModel | null
}>({ visible: false, x: 0, y: 0, message: null, messageIds: [], style: null })
const AVAILABLE_MESSAGE_REACTIONS = [...MESSAGE_REACTION_CATALOG] as const
const CONTEXT_MENU_SUPPORTS_FILE_SHARE = canShareFiles()
const pendingReactionMutationVersion = new Map<number, number>()
let reactionMutationVersion = 0
let consumeNextContextMenuClose = false

type MessageSeenMember = {
  user_id: number
  account_name: string
  full_name?: string | null
  avatar_file_id?: string | null
  customer_management_name?: string | null
  seen_at: string
}

const seenListModal = ref<{
  visible: boolean
  isLoading: boolean
  error: string
  messageId: number | null
  members: MessageSeenMember[]
}>({ visible: false, isLoading: false, error: '', messageId: null, members: [] })

// Input
const messageInput = ref('')
const isSending = ref(false)
const editingMessage = ref<Message | null>(null)
const chatInputBarRef = ref<{
  focusInput: (options?: { cursorToEnd?: boolean }) => void
  adjustTextareaHeight: () => void
} | null>(null)

const showStickerPicker = ref(false)
const isUploading = ref(false)

// Reply & Swipe State
const replyingToMessage = ref<Message | null>(null)
const touchStartX = ref(0)
const touchCurrentX = ref(0)
const swipedMessageId = ref<number | null>(null)
const isViewingReply = ref(false) 

// Forward State
const showForwardModal = ref(false)

// Attachment Bottom Sheet
const showAttachmentMenu = ref(false)
let pendingMediaCaptionReservation: { value: string; consumed: boolean } | null = null

type MessagesContainerMetrics = {
  clientHeight: number
  scrollHeight: number
  scrollTop: number
}

type PendingSelectionAnchor = {
  messageId: number
  offsetTop: number
  userId: number
}

type NewDirectChatTarget = {
  id: number
  account_name?: string | null
  full_name?: string | null
  avatar_file_id?: string | null
  chat_role_kind?: Conversation['chat_role_kind']
  chat_role_label?: string | null
  chat_accountant_owner_name?: string | null
  chat_accountant_owner_label?: string | null
  customer_management_name?: string | null
  customer_tier?: string | null
}

const BOTTOM_LAYOUT_LOCK_THRESHOLD_PX = 96
let messagesContainerResizeObserver: ResizeObserver | null = null
let initialOpenBottomLockTimer: number | null = null
let initialOpenBottomLockReleasedByUser = false
let previousMessagesContainerMetrics: MessagesContainerMetrics | null = null
let pendingSelectionAnchor: PendingSelectionAnchor | null = null
let suppressMissingRoomCleanupDuringRouteSync = false

// Status
const targetUserStatus = ref('آخرین بازدید اخیراً')

function resolveSelectedConversationName(userId: number | null, fallback = '') {
  if (userId == null) {
    return ''
  }

  const conversationName = conversations.value.find((conversation) => conversation.other_user_id === userId)?.other_user_name
  if (conversationName) {
    return conversationName
  }

  const normalizedFallback = fallback.trim()
  if (normalizedFallback) {
    return normalizedFallback
  }

  return ''
}

async function syncSelectedConversationRoute(userId: number | null, userName = '') {
  const currentQuery = getCurrentMessengerLocationQuery()
  const currentUserId = getRouteQueryValue(currentQuery.user_id)
  const currentUserName = getRouteQueryValue(currentQuery.user_name)
  const nextUserId = userId == null ? '' : String(userId)
  const nextUserName = resolveSelectedConversationName(userId, userName)

  if (currentUserId === nextUserId && currentUserName === nextUserName) {
    return
  }

  const nextQuery = buildMessengerConversationQuery(currentQuery, userId, nextUserName)
  replaceMessengerLocationQuery(nextQuery)
}

function getCurrentMessengerLocationQuery() {
  if (typeof window === 'undefined') {
    return route.query as Record<string, string | string[] | null | undefined>
  }

  const query: Record<string, string> = {}
  const params = new URLSearchParams(window.location.search)
  params.forEach((value, key) => {
    if (value) query[key] = value
  })
  return query
}

function replaceMessengerLocationQuery(nextQuery: Record<string, string>) {
  if (typeof window === 'undefined') {
    return
  }

  const params = new URLSearchParams()
  Object.entries(nextQuery).forEach(([key, value]) => {
    if (value) params.set(key, value)
  })
  const query = params.toString()
  const nextUrl = query ? `${route.path}?${query}` : route.path
  window.history.replaceState(window.history.state || {}, '', nextUrl)
}

function updateIsMobile() {
  isMobile.value = window.innerWidth < 768
}

function updateReducedMotionPreference() {
  prefersReducedMotion.value = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false
}

const DESKTOP_SPLIT_QUERY = '(min-width: 1024px)'
const isDesktopSplit = ref(false)
let desktopSplitMediaQuery: MediaQueryList | null = null

function applyDesktopSplitPreference(matches: boolean) {
  isDesktopSplit.value = matches === true
}

function updateDesktopSplitFromViewport() {
  if (typeof window === 'undefined') return
  const mediaQuery = window.matchMedia?.(DESKTOP_SPLIT_QUERY)
  if (!mediaQuery) {
    // Harnesses without matchMedia (older Vitest suites, SSR) stay single-pane.
    applyDesktopSplitPreference(false)
    return
  }
  applyDesktopSplitPreference(mediaQuery.matches)
}

function bindDesktopSplitListener() {
  if (typeof window === 'undefined') return
  unbindDesktopSplitListener()
  const mediaQuery = window.matchMedia?.(DESKTOP_SPLIT_QUERY)
  if (!mediaQuery) {
    applyDesktopSplitPreference(false)
    return
  }
  desktopSplitMediaQuery = mediaQuery
  applyDesktopSplitPreference(mediaQuery.matches)
  mediaQuery.addEventListener?.('change', handleDesktopSplitChange)
}

function handleDesktopSplitChange(event: MediaQueryListEvent) {
  applyDesktopSplitPreference(event.matches)
}

function unbindDesktopSplitListener() {
  desktopSplitMediaQuery?.removeEventListener?.('change', handleDesktopSplitChange)
  desktopSplitMediaQuery = null
}

function bindOverlayBackState(source: () => boolean, onBack: () => void, consumeProgrammaticClose?: () => boolean) {
  let backStateActive = false
  let closingFromBack = false

  watch(source, (isOpen) => {
    if (isOpen) {
      if (!backStateActive) {
        backStateActive = true
        pushBackState(() => {
          backStateActive = false
          closingFromBack = true
          onBack()
          closingFromBack = false
        })
      }
      return
    }

    if (backStateActive) {
      backStateActive = false
      if (!closingFromBack) {
        if (consumeProgrammaticClose?.()) {
          discardBackState()
        } else {
          popBackState()
        }
      }
    }
  })
}

function getComposerOverlayState(): MessengerOverlayState {
  return {
    attachmentOpen: showAttachmentMenu.value,
    stickerOpen: showStickerPicker.value,
    forwardOpen: showForwardModal.value,
    searchActive: isSearchActive.value,
    inChatSearchList: showInChatSearchList.value,
  }
}

function applyComposerOverlayAction(action: MessengerOverlayAction) {
  const nextState = reduceMessengerOverlayState(getComposerOverlayState(), action)
  showAttachmentMenu.value = nextState.attachmentOpen
  showStickerPicker.value = nextState.stickerOpen
  showForwardModal.value = nextState.forwardOpen
  isSearchActive.value = nextState.searchActive
  showInChatSearchList.value = nextState.inChatSearchList
  return nextState
}

function resetComposerDraftState() {
  editingMessage.value = null
  replyingToMessage.value = null
  messageInput.value = ''
  if (isMobile.value) {
    swipedMessageId.value = null
  }
}

function prepareConversationTransition() {
  initialOpenBottomLockReleasedByUser = false
  stopInitialOpenBottomLock()
  cancelProgrammaticTimelineScroll()
  isInitialChatOpenSettling.value = false
  applyComposerOverlayAction({ type: 'enter_conversation' })
  closeContextMenu()
  resetComposerDraftState()
}

function beginReplyTransition(msg: Message) {
  applyComposerOverlayAction({ type: 'enter_reply' })
  editingMessage.value = null
  if (isMobile.value) {
    swipedMessageId.value = null
  }
  handleReply(msg)
  closeContextMenuForAction()
}

function beginEditTransition(msg: Message) {
  applyComposerOverlayAction({ type: 'enter_editing' })
  replyingToMessage.value = null
  if (isMobile.value) {
    swipedMessageId.value = null
  }
  editingMessage.value = msg
  messageInput.value = msg.content
  closeContextMenuForAction()
  nextTick(() => {
    chatInputBarRef.value?.adjustTextareaHeight?.()
    chatInputBarRef.value?.focusInput?.({ cursorToEnd: true })
  })
}

const {
  isViewingReply: scrollIsViewingReply,
  scrollToBottom,
  forceScrollToBottom,
  cancelScrollIntent: cancelDomScrollIntent,
  handleScroll,
  scrollToUnreadOrBottom,
  scrollToMessage: scrollToMessageInDom
} = useChatScroll({
  messagesContainer,
  messages,
  currentUserId: props.currentUserId,
  unreadNewMessagesCount,
  markAsRead: () => messagesLogic?.markAsRead(),
  isUserAtBottom,
  showScrollButton
})

watch(scrollIsViewingReply, (val) => { isViewingReply.value = val })

watch(isInitialChatOpenSettling, (isSettling) => {
  if (isSettling) {
    startInitialOpenBottomLock()
  } else {
    initialOpenBottomLockReleasedByUser = false
    stopInitialOpenBottomLock()
    syncMessagesContainerMetrics()
  }
})

function scrollToMessage(msgId: number) {
  if (virtualTimelineRef.value?.scrollToMessage(msgId)) {
    isViewingReply.value = true
    window.setTimeout(() => {
      isViewingReply.value = false
    }, PROGRAMMATIC_SCROLL_PAGINATION_SUPPRESS_MS)
    return
  }

  scrollToMessageInDom(msgId)
}

function scrollToBottomForActiveTimeline() {
  if (virtualTimelineRef.value?.scrollToBottom?.()) {
    return
  }

  scrollToBottom()
}

function forceScrollToBottomForActiveTimeline() {
  if (virtualTimelineRef.value?.scrollToBottom?.()) {
    return
  }

  forceScrollToBottom()
}

function scrollToUnreadOrBottomForActiveTimeline() {
  if (props.currentUserId && virtualTimelineRef.value?.scrollToUnreadOrBottom?.(props.currentUserId)) {
    return
  }

  if (
    import.meta.env.VITE_MESSENGER_VIRTUAL_TIMELINE === 'true'
    && selectedRoomKind.value === 'direct'
    && timelineRenderBudget.value.virtualizationCandidate
  ) {
    let attempt = 0
    const retryVirtualUnreadScroll = () => {
      attempt += 1
      if (props.currentUserId && virtualTimelineRef.value?.scrollToUnreadOrBottom?.(props.currentUserId)) {
        return
      }
      if (attempt < 10) {
        window.setTimeout(retryVirtualUnreadScroll, 80)
        return
      }
      scrollToUnreadOrBottom()
    }
    window.setTimeout(retryVirtualUnreadScroll, 80)
    return
  }

  scrollToUnreadOrBottom()
}

function cancelProgrammaticTimelineScroll() {
  virtualTimelineRef.value?.cancelScrollIntent?.()
  cancelDomScrollIntent()
  isViewingReply.value = false
  scrollIsViewingReply.value = false
}

function stopInitialOpenBottomLock() {
  if (initialOpenBottomLockTimer !== null) {
    window.clearInterval(initialOpenBottomLockTimer)
    initialOpenBottomLockTimer = null
  }
}

function startInitialOpenBottomLock() {
  initialOpenBottomLockReleasedByUser = false
  stopInitialOpenBottomLock()
  forceScrollToBottomForActiveTimeline()
  initialOpenBottomLockTimer = window.setInterval(() => {
    if (!isInitialChatOpenSettling.value || !selectedUserId.value) {
      stopInitialOpenBottomLock()
      return
    }
    forceScrollToBottomForActiveTimeline()
    syncMessagesContainerMetrics()
  }, 120)
}

const unreadMentionMessages = computed(() => {
  if (!props.currentUserId) return []
  return messages.value.filter((m) => {
    if (m.sender_id === props.currentUserId) return false
    if (m.is_read) return false
    const mentions = Array.isArray(m.mentions) ? m.mentions : []
    return mentions.includes(props.currentUserId) || m.mention_all === true
  })
})

function handleScrollButtonClick() {
  if (unreadMentionMessages.value.length > 0) {
    const oldestMention = unreadMentionMessages.value[0]
    if (!oldestMention) {
      scrollToBottomForActiveTimeline()
      return
    }
    scrollToMessage(oldestMention.id)
  } else {
    scrollToBottomForActiveTimeline()
  }
}

watch([selectedUserId, selectedUserName], ([nextUserId, nextUserName]) => {
  void syncSelectedConversationRoute(nextUserId, nextUserName)
})

const messagesLogic = useChatMessages({
  apiBaseUrl: props.apiBaseUrl,
  jwtToken: props.jwtToken,
  currentUserId: props.currentUserId,
  selectedUserId,
  messages,
  conversations,
  error,
  messagePanelError,
  isLoadingMessages,
  isSending,
  unreadNewMessagesCount,
  isUserAtBottom,
  isViewingReply,
  isInitialChatOpenSettling,
  targetUserStatus,
  selectedUserName,
  messageInput,
  editingMessage,
  replyingToMessage,
  swipedMessageId,
  isMobile,
  showStickerPicker,
  scrollToBottom: scrollToBottomForActiveTimeline,
  scrollToUnreadOrBottom: scrollToUnreadOrBottomForActiveTimeline,
  scrollToMessage,
  forceScrollToBottom,
  focusMessageInput: (options?: { cursorToEnd?: boolean }) => {
    chatInputBarRef.value?.focusInput(options)
  },
  adjustTextareaHeight: () => {
    chatInputBarRef.value?.adjustTextareaHeight()
  },
  onNamedRoomUnavailable: async (conversationKey) => {
    if (selectedUserId.value !== conversationKey) {
      return
    }
    exitActiveConversationToList()
    void loadConversations()
  },
})

const {
  apiFetch,
  loadConversations,
  loadMessages,
  loadOlderMessages,
  markAsRead,
  sendMessage,
  sendMediaMessage,
  cancelTextMessage,
  cancelEdit,
  handleReply,
  cancelReply,
  startPolling,
  stopPolling,
  startStatusPolling,
  stopStatusPolling,
  hasOlderMessages,
  isLoadingOlderMessages
} = messagesLogic

const selectedConversation = computed(() => {
  return conversations.value.find(c => c.other_user_id === selectedUserId.value) ?? null
})

const selectedRoomKind = computed<'direct' | 'channel' | 'group'>(() => {
  const roomKind = selectedConversation.value?.room_kind
  return roomKind === 'channel' || roomKind === 'group' ? roomKind : 'direct'
})

const mediaLogic = useChatMedia({
  apiBaseUrl: props.apiBaseUrl,
  jwtToken: props.jwtToken,
  currentUserId: props.currentUserId,
  selectedUserId,
  selectedRoomKind,
  messages,
  error,
  isUploading,
  scrollToBottom,
  sendMediaMessage
})

const wsLogic = useChatWebSocket({
  selectedUserId,
  messageInput,
  messages,
  conversations,
  apiFetch,
  loadConversations,
  loadMessages,
  scrollToBottom,
  markAsRead,
  isUserAtBottom
})

const {
  imageCache,
  scheduleMediaHydration,
  downloadMedia,
  lightboxMedia,
  cancelUpload,
  cancelDocumentDownload,
  cancelMediaDownload,
  handleMediaClick: openMediaLightbox,
  setLightboxIndex,
  closeLightbox,
  handleMediaUploadWrapper
} = mediaLogic

type NormalizedLocation = {
  lat: number
  lng: number
  snapshot_id?: string | number
}

function normalizeLocationPayload(raw: unknown): NormalizedLocation | null {
  if (!raw || typeof raw !== 'object') {
    return null
  }

  const candidate = raw as Record<string, unknown>
  const lat = Number(candidate.lat ?? candidate.latitude)
  const lng = Number(candidate.lng ?? candidate.longitude)

  if (!Number.isFinite(lat) || !Number.isFinite(lng)) {
    return null
  }

  const normalized: NormalizedLocation = { lat, lng }
  const snapshotId = candidate.snapshot_id
  if (typeof snapshotId === 'string' || typeof snapshotId === 'number') {
    normalized.snapshot_id = snapshotId
  }

  return normalized
}

const selectedLocation = ref<NormalizedLocation | null>(null)

function handleLocationClick(msg: Message) {
  try {
    const loc = JSON.parse(msg.content)
    const normalized = normalizeLocationPayload(loc)
    if (!normalized) {
      throw new Error('Invalid location payload')
    }
    selectedLocation.value = normalized
  } catch {
    console.error('Failed to parse location data')
  }
}

const handleCancelSend = (msg: any) => {
  if (msg.message_type === 'text') {
    cancelTextMessage(msg.id);
  } else {
    cancelUpload(msg.id);
  }
};

const handleCancelDownload = (msg: Message) => {
  if (msg.message_type === 'document') {
    cancelDocumentDownload(msg.id)
    return
  }

  cancelMediaDownload(msg.id)
}

function closeLocationModal() {
  selectedLocation.value = null
}

const {
  typingUsers,
  activityTextByConversation,
  isTyping,
  handleTypingWrapper,
  sendTypingSignal
} = wsLogic

const MIN_LOAD_OLDER_PREFETCH_PX = 240
const MAX_LOAD_OLDER_PREFETCH_PX = 720
const LOAD_OLDER_PREFETCH_VIEWPORT_RATIO = 0.85
const PROGRAMMATIC_SCROLL_PAGINATION_SUPPRESS_MS = 8000

function getOlderMessagesPrefetchThreshold(container: HTMLElement) {
  const viewportLead = Math.round(container.clientHeight * LOAD_OLDER_PREFETCH_VIEWPORT_RATIO)
  return Math.max(
    MIN_LOAD_OLDER_PREFETCH_PX,
    Math.min(MAX_LOAD_OLDER_PREFETCH_PX, viewportLead),
  )
}

function captureMessagesContainerMetrics(container = messagesContainer.value): MessagesContainerMetrics | null {
  if (!container) return null

  return {
    clientHeight: container.clientHeight,
    scrollHeight: container.scrollHeight,
    scrollTop: container.scrollTop,
  }
}

function syncMessagesContainerMetrics(container = messagesContainer.value) {
  previousMessagesContainerMetrics = captureMessagesContainerMetrics(container)
}

function handleMessagesContainerResize() {
  const container = messagesContainer.value
  if (!container) return

  const previousMetrics = previousMessagesContainerMetrics
  const nextMetrics = captureMessagesContainerMetrics(container)
  if (!nextMetrics) return

  if (
    previousMetrics
    && previousMetrics.clientHeight > 0
    && nextMetrics.clientHeight > 0
  ) {
    const previousDistanceFromBottom = previousMetrics.scrollHeight - previousMetrics.scrollTop - previousMetrics.clientHeight
    const layoutSizeChanged = previousMetrics.clientHeight !== nextMetrics.clientHeight
      || previousMetrics.scrollHeight !== nextMetrics.scrollHeight
    if (
      layoutSizeChanged
      && (
        previousDistanceFromBottom <= BOTTOM_LAYOUT_LOCK_THRESHOLD_PX
        || (isInitialChatOpenSettling.value && !initialOpenBottomLockReleasedByUser)
      )
    ) {
      const adjustedScrollTop = nextMetrics.scrollHeight - nextMetrics.clientHeight - Math.max(0, previousDistanceFromBottom)
      const maxScrollTop = Math.max(0, nextMetrics.scrollHeight - nextMetrics.clientHeight)
      container.scrollTop = Math.max(0, Math.min(adjustedScrollTop, maxScrollTop))
      nextMetrics.scrollTop = container.scrollTop
    }
  }

  previousMessagesContainerMetrics = nextMetrics
}

function releaseInitialOpenBottomLockForUserScroll(container = messagesContainer.value) {
  if (!container || !isInitialChatOpenSettling.value || initialOpenBottomLockTimer === null) {
    return false
  }

  const distanceFromBottom = container.scrollHeight - container.scrollTop - container.clientHeight
  if (distanceFromBottom <= BOTTOM_LAYOUT_LOCK_THRESHOLD_PX) {
    return false
  }

  initialOpenBottomLockReleasedByUser = true
  stopInitialOpenBottomLock()
  cancelDomScrollIntent()
  syncMessagesContainerMetrics(container)
  return true
}

function captureSelectionAnchor(messageId: number) {
  if (!isLoadingOlderMessages.value || !selectedUserId.value) {
    return
  }

  const container = messagesContainer.value
  const target = document.getElementById(`msg-${messageId}`)
  if (!container || !target) {
    return
  }

  const containerRect = container.getBoundingClientRect()
  const targetRect = target.getBoundingClientRect()

  pendingSelectionAnchor = {
    messageId,
    offsetTop: targetRect.top - containerRect.top,
    userId: selectedUserId.value,
  }
}

function restorePendingSelectionAnchor(container: HTMLElement, userId: number) {
  const anchor = pendingSelectionAnchor
  if (!anchor || anchor.userId !== userId) {
    return false
  }

  pendingSelectionAnchor = null

  const target = document.getElementById(`msg-${anchor.messageId}`)
  if (!target) {
    return false
  }

  const containerRect = container.getBoundingClientRect()
  const targetRect = target.getBoundingClientRect()
  const currentOffsetTop = targetRect.top - containerRect.top
  const offsetDelta = currentOffsetTop - anchor.offsetTop

  if (Math.abs(offsetDelta) < 1) {
    return true
  }

  const maxScrollTop = Math.max(0, container.scrollHeight - container.clientHeight)
  container.scrollTop = Math.max(0, Math.min(container.scrollTop + offsetDelta, maxScrollTop))
  return true
}

function captureSelectionAnchorForItem(item: any) {
  if (!isLoadingOlderMessages.value) {
    return
  }

  if (item?.type === 'album' && Array.isArray(item.messages) && item.messages.length > 0) {
    captureSelectionAnchor(item.messages[0].id)
    return
  }

  if (typeof item?.id === 'number') {
    captureSelectionAnchor(item.id)
  }
}

function attachMessagesContainerResizeObserver(container: HTMLElement | null) {
  messagesContainerResizeObserver?.disconnect()
  messagesContainerResizeObserver = null

  if (!container || typeof ResizeObserver === 'undefined') {
    syncMessagesContainerMetrics(container)
    return
  }

  syncMessagesContainerMetrics(container)
  messagesContainerResizeObserver = new ResizeObserver(() => {
    handleMessagesContainerResize()
  })
  messagesContainerResizeObserver.observe(container)
}

function getViewportAnchorMessageId(container: HTMLElement) {
  const containerRect = container.getBoundingClientRect()
  const candidates = Array.from(container.querySelectorAll<HTMLElement>('.message-bubble[id^="msg-"]'))
    .map((element) => {
      const rect = element.getBoundingClientRect()
      return {
        element,
        rect,
        distance: Math.abs(rect.top - containerRect.top),
      }
    })
    .filter(({ rect }) => rect.bottom > containerRect.top && rect.top < containerRect.bottom)
    .sort((left, right) => left.distance - right.distance)

  const anchorElement = candidates[0]?.element
  if (!anchorElement) return null
  const id = Number(anchorElement.id.replace(/^msg-/, ''))
  return Number.isFinite(id) && id > 0 ? id : null
}

const handleMessagesScroll = async () => {
  handleScroll()

  const container = messagesContainer.value
  const userId = selectedUserId.value

  releaseInitialOpenBottomLockForUserScroll(container)

  if (
    !container
    || !userId
    || isLoadingMessages.value
    || isInitialChatOpenSettling.value
    || isLoadingOlderMessages.value
    || isViewingReply.value
    || !hasOlderMessages.value
  ) {
    return
  }

  if (container.scrollTop > getOlderMessagesPrefetchThreshold(container)) {
    return
  }

  const prependAnchorMessageId = getViewportAnchorMessageId(container)
    ?? messages.value.find(message => message.id > 0)?.id
    ?? null
  const previousHeight = container.scrollHeight
  const previousTop = container.scrollTop
  const loadedCount = await loadOlderMessages(userId)

  if (loadedCount <= 0) {
    return
  }

  await nextTick()
  const restoredSelectionAnchor = restorePendingSelectionAnchor(container, userId)
  if (!restoredSelectionAnchor) {
    const preservedVirtualAnchor = prependAnchorMessageId !== null
      ? virtualTimelineRef.value?.preservePrependAnchor?.(prependAnchorMessageId) === true
      : false

    if (!preservedVirtualAnchor) {
      const newHeight = container.scrollHeight
      container.scrollTop = previousTop + (newHeight - previousHeight)
    }
  }
  syncMessagesContainerMetrics(container)
}

const isSelectedUserDeleted = computed(() => {
  const conv = conversations.value.find(c => c.other_user_id === selectedUserId.value)
  return conv?.room_kind && conv.room_kind !== 'direct' ? false : !!conv?.other_user_is_deleted
})

const pinnedMessage = computed(() => pinnedMessageState.value?.message ?? null)

const selectedRoomMemberCount = computed(() => selectedConversation.value?.member_count ?? null)
const selectedRoomIsMandatory = computed(() => !!selectedConversation.value?.is_mandatory)
const selectedRoomIsSystem = computed(() => !!selectedConversation.value?.is_system)
const isSelectedManagementRoom = computed(() => selectedRoomKind.value === 'group' && selectedRoomIsSystem.value)
const selectedAvatarFileId = computed(() => selectedConversation.value?.avatar_file_id ?? null)
const selectedChatRoleKind = computed(() => selectedConversation.value?.chat_role_kind ?? null)
const selectedChatRoleLabel = computed(() => selectedConversation.value?.chat_role_label ?? null)
const currentMessengerOwnerAccountName = computed(() => {
  const summary = currentUserSummary.value
  const ownerName = summary?.accountant_owner_account_name || summary?.customer_owner_account_name || summary?.account_name || ''
  return ownerName.trim()
})
const selectedAccountantOwnerLabel = computed(() => {
  const conversation = selectedConversation.value
  if (!conversation || conversation.chat_role_kind !== 'accountant') return null

  const otherOwnerName = (conversation.chat_accountant_owner_name || '').trim()
  if (otherOwnerName && otherOwnerName === currentMessengerOwnerAccountName.value) {
    return null
  }

  return conversation.chat_accountant_owner_label ?? null
})
const isCurrentUserCustomer = computed(() => props.currentUserIsCustomer === true)
const canStartNewConversation = computed(() => true)
const canCreateGroup = computed(() => !isCurrentUserCustomer.value)
const canCreateOptionalChannel = computed(() => (props.currentUserRole ?? null) === 'مدیر ارشد')
const canSendAdminBroadcast = computed(() => (props.currentUserRole ?? null) === 'مدیر ارشد')

const canSendToSelectedRoom = computed(() => {
  if (selectedRoomKind.value === 'direct') return true
  if (selectedRoomKind.value === 'group') return true
  return selectedConversation.value?.can_send !== false
})

const isSelectedRoomReadOnly = computed(() => {
  return selectedRoomKind.value !== 'direct' && !canSendToSelectedRoom.value
})

const canManagePinnedMessages = computed(() => {
  if (!selectedUserId.value) return false
  if (isSelectedManagementRoom.value) return false
  if (selectedRoomKind.value === 'direct') return true
  return selectedConversation.value?.member_role === 'admin'
})

function isPinnedMessageInContext(msg?: Message | null) {
  return Boolean(pinnedMessage.value && msg && pinnedMessage.value.id === msg.id)
}

function canPinMessageInContext(msg?: Message | null, messageIds: number[] = []) {
  if (!msg) return false
  if (messageIds.length !== 1) return false
  if (msg.is_deleted) return false
  if (!isPersistedMessageId(msg.id)) return false
  return canManagePinnedMessages.value
}

function canViewSeenListInContext(msg?: Message | null, messageIds: number[] = []) {
  if (!msg) return false
  if (messageIds.length === 0) return false
  if (selectedRoomKind.value !== 'group') return false
  if (msg.sender_id !== props.currentUserId) return false
  if (msg.is_deleted) return false
  return isPersistedMessageId(msg.id)
}

function canEditMessageInContext(msg?: Message | null, messageIds: number[] = []) {
  if (!msg) return false
  if (messageIds.length !== 1) return false
  if (msg.sender_id !== props.currentUserId) return false
  if (msg.message_type !== 'text') return false
  if ((msg as any).forwarded_from_id || (msg as any).forwarded_from_name) return false
  const msgTime = new Date(msg.created_at).getTime()
  return (Date.now() - msgTime) <= 48 * 60 * 60 * 1000
}

function canDeleteMessageIdsInContext(messageIds: number[]) {
  const normalizedMessageIds = normalizeMessageIds(messageIds)
  if (normalizedMessageIds.length === 0) return false

  return normalizedMessageIds.every((messageId) => {
    const msg = messages.value.find(message => message.id === messageId)
    return isDeletableMessage(msg)
  })
}

const isContextMessagePinned = computed(() => {
  return isPinnedMessageInContext(contextMenu.value.message)
})

const canPinContextMessage = computed(() => {
  return canPinMessageInContext(contextMenu.value.message, contextMenu.value.messageIds)
})

const canViewContextSeenList = computed(() => {
  return canViewSeenListInContext(contextMenu.value.message, contextMenu.value.messageIds)
})

const selectedRoomStatusText = computed(() => {
  if (selectedRoomKind.value === 'direct') {
    return targetUserStatus.value
  }
  if (isSelectedManagementRoom.value) return 'پیام مدیریت'
  return selectedRoomKind.value === 'group' ? 'گروه' : 'کانال'
})

const selectedConversationActivityText = computed(() => {
  if (selectedUserId.value == null) return ''
  return activityTextByConversation.value[selectedUserId.value] || ''
})

function isMandatoryPinnedConversation(conv: Conversation) {
  return isMandatoryPinnedConversationFromModel(conv)
}

function isConversationPinned(conv: Conversation) {
  return isMessengerConversationPinned(conv)
}

function getNextLocalPinOrder() {
  return getNextPinnedConversationOrder(conversations.value)
}

function compareConversationActivity(a: Conversation, b: Conversation) {
  return compareMessengerConversationActivity(a, b)
}

function isSameConversation(left: Conversation, right: Conversation) {
  if (left.room_kind === 'direct' || right.room_kind === 'direct') {
    return left.room_kind === right.room_kind && Number(left.other_user_id) === Number(right.other_user_id)
  }
  return left.room_kind === right.room_kind && Number(left.chat_id) === Number(right.chat_id)
}

function patchConversationState(target: Conversation, patch: Partial<Conversation>) {
  conversations.value = conversations.value.map((conversation) => (
    isSameConversation(conversation, target)
      ? { ...conversation, ...patch }
      : conversation
  ))
}

function upsertConversationState(nextConversation: Conversation) {
  const currentIndex = conversations.value.findIndex((conversation) => isSameConversation(conversation, nextConversation))
  if (currentIndex === -1) {
    conversations.value = [nextConversation, ...conversations.value]
    return
  }

  conversations.value = conversations.value.map((conversation, index) => (
    index === currentIndex
      ? { ...conversation, ...nextConversation }
      : conversation
  ))
}

function removeConversationStateByKey(conversationKey: number) {
  conversations.value = conversations.value.filter((conversation) => conversation.other_user_id !== conversationKey)
}

function upsertNamedRoomConversation(
  roomKind: 'group' | 'channel',
  chatId: number,
  patch: Partial<Conversation> & { other_user_name?: string },
) {
  const conversationKey = resolveRoomConversationKey(roomKind, chatId) ?? -Math.abs(chatId)
  const existing = conversations.value.find((conversation) => (
    conversation.other_user_id === conversationKey
    || (conversation.room_kind === roomKind && conversation.chat_id === chatId)
  ))

  upsertConversationState({
    id: existing?.id ?? chatId,
    other_user_name: patch.other_user_name || existing?.other_user_name || (roomKind === 'group' ? 'گروه' : 'کانال'),
    last_message_content: existing?.last_message_content ?? null,
    last_message_type: existing?.last_message_type ?? null,
    last_message_at: existing?.last_message_at ?? null,
    unread_count: existing?.unread_count ?? 0,
    ...existing,
    ...patch,
    chat_id: chatId,
    room_kind: roomKind,
    other_user_id: conversationKey,
  })

  if (selectedUserId.value === conversationKey && patch.other_user_name) {
    selectedUserName.value = patch.other_user_name
  }
}

function getPinnedMessagePreview(msg: Message | null | undefined) {
  if (!msg) return ''
  if (msg.is_deleted) return 'پیام حذف شد'
  if (msg.message_type === 'image') return 'تصویر'
  if (msg.message_type === 'video') return 'ویدئو'
  if (msg.message_type === 'voice') return 'پیام صوتی'
  if (msg.message_type === 'sticker') return 'استیکر'
  if (msg.message_type === 'location') return 'موقعیت'
  if (msg.message_type === 'document') {
    try {
      const parsed = JSON.parse(msg.content)
      if (typeof parsed?.file_name === 'string' && parsed.file_name.trim()) {
        return parsed.file_name
      }
    } catch {
      // noop
    }
    return 'فایل'
  }
  return msg.content || 'پیام سنجاق‌شده'
}

const pinnedMessageMetaText = computed(() => {
  const msg = pinnedMessage.value
  if (!msg) return ''
  if (selectedRoomKind.value === 'direct') return 'برای رفتن به پیام ضربه بزنید'
  return msg.sender_name || 'پیام سنجاق‌شده'
})

let pinnedMessageRequestId = 0
let pinnedMessageLoadTimer: number | null = null

function cancelScheduledPinnedMessageLoad() {
  if (pinnedMessageLoadTimer == null) return
  window.clearTimeout(pinnedMessageLoadTimer)
  pinnedMessageLoadTimer = null
}

function schedulePinnedMessageStateLoad(conversationKey: number) {
  cancelScheduledPinnedMessageLoad()
  pinnedMessageLoadTimer = window.setTimeout(() => {
    pinnedMessageLoadTimer = null
    if (selectedUserId.value !== conversationKey) return
    void loadPinnedMessageState()
  }, MESSENGER_PINNED_MESSAGE_DEFER_MS)
}

async function loadPinnedMessageState() {
  const conversation = selectedConversation.value
  const conversationKey = selectedUserId.value
  const requestId = ++pinnedMessageRequestId

  if (!conversation || !conversationKey) {
    pinnedMessageState.value = null
    return
  }

  try {
    const nextState = conversation.room_kind === 'direct'
      ? await apiFetch(`/chat/direct/${conversationKey}/pinned-message`)
      : await apiFetch(`/chat/rooms/${conversation.chat_id}/pinned-message`)

    if (requestId !== pinnedMessageRequestId || selectedUserId.value !== conversationKey) {
      return
    }

    pinnedMessageState.value = nextState?.message ? nextState : { ...nextState, message: null }
  } catch {
    if (requestId === pinnedMessageRequestId && selectedUserId.value === conversationKey) {
      pinnedMessageState.value = null
    }
  }
}

async function handlePinnedMessageToggle(targetMessage: Message, pinned: boolean) {
  if (!isPersistedMessageId(targetMessage.id)) return

  try {
    const nextState = await apiFetch(`/chat/messages/${targetMessage.id}/pin`, {
      method: 'POST',
      body: JSON.stringify({ pinned }),
    })
    pinnedMessageState.value = nextState?.message ? nextState : { ...nextState, message: null }
  } catch (err) {
    const message = err instanceof Error ? err.message : 'عملیات سنجاق پیام انجام نشد'
    showInlineToast(message)
  }
}

const sortedConversations = computed(() => {
  return sortMessengerConversations(conversations.value)
})

const totalUnread = computed(() => {
  return conversations.value.reduce((sum, c) => sum + c.unread_count, 0)
})

function isDeletableMessage(msg?: Message | null) {
  if (!msg) return false
  if (msg.sender_id !== props.currentUserId) return false
  const msgTime = new Date(msg.created_at).getTime()
  return (Date.now() - msgTime) <= 48 * 60 * 60 * 1000
}

function isPersistedMessageId(messageId: number) {
  return Number.isInteger(messageId) && messageId > 0
}

function removeLocalOnlyMessage(msg?: Message | null) {
  if (!msg) return

  if (msg.message_type === 'text' || msg.message_type === 'sticker') {
    cancelTextMessage(msg.id)
    return
  }

  cancelUpload(msg.id)

  const index = messages.value.findIndex(message => message.id === msg.id)
  if (index !== -1) {
    messages.value.splice(index, 1)
  }
}

function normalizeMessageReactions(rawReactions: unknown): MessageReaction[] {
  if (!Array.isArray(rawReactions)) {
    return []
  }

  return rawReactions
    .map((reaction) => {
      if (!reaction || typeof reaction !== 'object') {
        return null
      }

      const candidate = reaction as Record<string, unknown>
      const emoji = typeof candidate.emoji === 'string' ? candidate.emoji : ''
      const userId = Number(candidate.user_id)
      if (!emoji || !Number.isFinite(userId)) {
        return null
      }

      return {
        emoji,
        user_id: userId,
      }
    })
    .filter((reaction): reaction is MessageReaction => Boolean(reaction))
}

function buildOptimisticMessageReactions(rawReactions: unknown, currentUserId: number, emoji: string): MessageReaction[] {
  const normalized = normalizeMessageReactions(rawReactions)
  const previousOwnReaction = normalized.find((reaction) => Number(reaction.user_id) === currentUserId)
  const withoutOwnReaction = normalized.filter((reaction) => Number(reaction.user_id) !== currentUserId)

  if (previousOwnReaction?.emoji === emoji) {
    return withoutOwnReaction
  }

  return [
    ...withoutOwnReaction,
    {
      emoji,
      user_id: currentUserId,
    },
  ]
}

function applyMessageReactionState(messageId: number, reactions: unknown) {
  const messageIndex = messages.value.findIndex((message) => message.id === messageId)
  const normalizedReactions = normalizeMessageReactions(reactions)

  if (messageIndex !== -1) {
    const existingMessage = messages.value[messageIndex]
    if (!existingMessage) {
      return
    }

    messages.value[messageIndex] = {
      ...existingMessage,
      reactions: normalizedReactions,
    }
  }

  if (contextMenu.value.message?.id === messageId) {
    contextMenu.value = {
      ...contextMenu.value,
      message: contextMenu.value.message
        ? { ...contextMenu.value.message, reactions: normalizedReactions }
        : null,
    }
  }
}

function resetSelectionContext() {
  selectionModePurpose.value = 'default'
  activeAlbumSelectionId.value = null
}

const canEdit = computed(() => {
  return canEditMessageInContext(contextMenu.value.message, contextMenu.value.messageIds)
})

const canDelete = computed(() => {
  return canDeleteMessageIdsInContext(contextMenu.value.messageIds)
})

const canDeleteSelected = computed(() => {
   if (selectedMessages.value.length === 0) return false;
   return selectedMessages.value.every(id => {
      const msg = messages.value.find(m => m.id === id);
      if (!msg) return false;
      if (msg.sender_id !== props.currentUserId) return false;
      const msgTime = new Date(msg.created_at).getTime();
      return (Date.now() - msgTime) <= 48 * 60 * 60 * 1000;
   });
})

const canCopySelected = computed(() => {
   if (selectedMessages.value.length === 0) return false;
   return selectedMessages.value.every(id => {
      const msg = messages.value.find(m => m.id === id);
      return msg && msg.message_type === 'text';
   });
})

function getAlbumMessagesForMessage(msg: Message) {
  return getAlbumMessagesForMessageFromController(msg, messages.value)
}

function getContextMenuMessageIds(msg: Message) {
  return getContextMenuMessageIdsFromController(msg, messages.value)
}

async function toggleMessageReaction(msg: Message, emoji: string) {
  if (!isPersistedMessageId(msg.id)) {
    return
  }

  const currentMessage = messages.value.find((candidate) => candidate.id === msg.id) ?? msg
  const previousReactions = normalizeMessageReactions(currentMessage.reactions)
  const optimisticReactions = buildOptimisticMessageReactions(previousReactions, props.currentUserId, emoji)
  const mutationVersion = ++reactionMutationVersion
  pendingReactionMutationVersion.set(msg.id, mutationVersion)
  applyMessageReactionState(msg.id, optimisticReactions)

  try {
    const updatedMessage = await apiFetch(`/chat/messages/${msg.id}/reaction`, {
      method: 'POST',
      body: JSON.stringify({ emoji }),
    })

    if (pendingReactionMutationVersion.get(msg.id) !== mutationVersion) {
      return
    }

    pendingReactionMutationVersion.delete(msg.id)
    applyMessageReactionState(msg.id, updatedMessage?.reactions)

    const persistedOwnReaction = normalizeMessageReactions(updatedMessage?.reactions).find(
      (reaction) => Number(reaction.user_id) === props.currentUserId,
    )
    if (persistedOwnReaction?.emoji) {
      recordRecentMessageReaction(persistedOwnReaction.emoji)
    }
  } catch (err) {
    if (pendingReactionMutationVersion.get(msg.id) !== mutationVersion) {
      return
    }

    pendingReactionMutationVersion.delete(msg.id)
    applyMessageReactionState(msg.id, previousReactions)
    console.error('Failed to toggle message reaction:', err)
    alert('خطا در ثبت ری‌اکشن')
  }
}

function openForwardModalForIds(messageIds: number[]) {
  const normalized = sortMessageIdsByChatOrder(messageIds)
  if (normalized.length === 0) return

  forwardMessageIds.value = normalized
  applyComposerOverlayAction({ type: 'open_forward' })
}

function sortMessageIdsByChatOrder(messageIds: number[]) {
  return sortMessageIdsByMessageOrder(messageIds, messages.value)
}

function toggleSelectionBatch(messageIds: number[]) {
  const result = toggleMessageSelectionBatch(selectedMessages.value, messageIds, messages.value)
  selectedMessages.value = result.selectedMessageIds
  if (result.cleared) resetSelectionContext()
}

function buildForwardContent(message: Message, forwardedAlbumId: string | null, forwardedAlbumIndex?: number) {
  if (message.message_type !== 'image' && message.message_type !== 'video') {
    return message.content
  }

  try {
    const parsed = JSON.parse(message.content)
    if (!parsed || typeof parsed !== 'object') {
      return message.content
    }

    if (forwardedAlbumId) {
      parsed.album_id = forwardedAlbumId
      parsed.album_index = typeof forwardedAlbumIndex === 'number' ? forwardedAlbumIndex : 0
    } else {
      delete parsed.album_id
      delete parsed.album_index
    }

    return JSON.stringify(parsed)
  } catch {
    return message.content
  }
}

function normalizeForwardedSourceName(value: unknown) {
  return typeof value === 'string' ? value.trim() : ''
}

function resolveForwardSource(message: Message) {
  const existingForwardName = normalizeForwardedSourceName((message as any).forwarded_from_name_override)
    || normalizeForwardedSourceName((message as any).forwarded_from_name)
  const existingForwardedFromRaw = (message as any).forwarded_from_id
  const existingForwardedFromId = typeof existingForwardedFromRaw === 'number' && existingForwardedFromRaw > 0
    ? existingForwardedFromRaw
    : null

  if (existingForwardName) {
    return {
      forwardedFromId: existingForwardedFromId,
      forwardedFromNameOverride: existingForwardName,
    }
  }

  const messageRoomKind = (message as any).room_kind
  const messageChatId = (message as any).chat_id
  const isCurrentChannelMessage = selectedRoomKind.value === 'channel'
    && (!messageChatId || messageChatId === selectedConversation.value?.chat_id)
  const isChannelMessage = messageRoomKind === 'channel' || isCurrentChannelMessage

  if (isChannelMessage) {
    const channelName = normalizeForwardedSourceName(selectedConversation.value?.other_user_name)
      || normalizeForwardedSourceName(selectedUserName.value)
    if (channelName) {
      return {
        forwardedFromId: null,
        forwardedFromNameOverride: channelName,
      }
    }
  }

  return {
    forwardedFromId: message.sender_id,
    forwardedFromNameOverride: null,
  }
}

function prepareForwardBatch(messageIds: number[]) {
  const orderedIds = sortMessageIdsByChatOrder(messageIds)
  const selectedSet = new Set(orderedIds)
  const albumAssignments = new Map<number, { albumId: string, albumIndex: number }>()
  const visitedAlbumIds = new Set<string>()

  orderedIds.forEach((messageId) => {
    const message = messages.value.find(candidate => candidate.id === messageId)
    if (!message) return

    const albumMeta = getAlbumMeta(message)
    if (!albumMeta.albumId || visitedAlbumIds.has(albumMeta.albumId)) return

    visitedAlbumIds.add(albumMeta.albumId)
    const albumMessages = getAlbumMessagesForMessage(message)
    if (albumMessages.length <= 1) return

    const isWholeAlbumSelected = albumMessages.every(albumMessage => selectedSet.has(albumMessage.id))
    if (!isWholeAlbumSelected) return

    const forwardedAlbumId = globalThis.crypto?.randomUUID?.()
      ?? `forward_album_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`

    albumMessages.forEach((albumMessage, index) => {
      if (!selectedSet.has(albumMessage.id)) return
      albumAssignments.set(albumMessage.id, { albumId: forwardedAlbumId, albumIndex: index })
    })
  })

  return orderedIds
    .map((messageId) => {
      const message = messages.value.find(candidate => candidate.id === messageId)
      if (!message) return null

      const albumAssignment = albumAssignments.get(message.id)
      const forwardSource = resolveForwardSource(message)

      return {
        message,
        content: buildForwardContent(message, albumAssignment?.albumId ?? null, albumAssignment?.albumIndex),
        forwardedFromId: forwardSource.forwardedFromId,
        forwardedFromNameOverride: forwardSource.forwardedFromNameOverride,
      }
    })
    .filter((item): item is {
      message: Message
      content: string
      forwardedFromId: number | null
      forwardedFromNameOverride: string | null
    } => Boolean(item))
}

async function deleteMessagesByIds(messageIds: number[], confirmMessage: string) {
  const normalized = normalizeMessageIds(messageIds)
  if (normalized.length === 0) return false

  if (!confirm(confirmMessage)) return false

  try {
    for (const msgId of normalized) {
      const msg = messages.value.find(message => message.id === msgId)
      if (!isDeletableMessage(msg)) continue

      if (!isPersistedMessageId(msgId)) {
        removeLocalOnlyMessage(msg)
        continue
      }

      await messagesLogic.apiFetch(`/chat/messages/${msgId}`, { method: 'DELETE' })
      const index = messages.value.findIndex(message => message.id === msgId)
      if (index !== -1) messages.value.splice(index, 1)
    }

    return true
  } catch (err) {
    console.error('Failed to delete messages:', err)
    alert('خطا در حذف پیام')
    return false
  }
}

function hydrateRenderedMedia(item: any) {
  if (item?.type === 'album') {
    const albumMessages = Array.isArray(item.messages) ? item.messages : []
    albumMessages.forEach((message: Message) => {
      scheduleMediaHydration(message.content, message.message_type, {
        // Keep the broader no-auto-download policy, but allow visible album images
        // to hydrate to their real file so received albums stop staying semi-blurry.
        allowNetwork: message.message_type === 'image'
      })
    })
    return
  }

  if (item?.content) {
    scheduleMediaHydration(item.content, item.message_type)
  }
}

const timelineControllerCache = createMessengerTimelineCache()

// Per-ISO-string cache for `formatDateForSeparator`. `formatIranDate(...)`
// is expensive on weak devices, and `groupedMessages` re-runs on every
// reactive tick. Same `created_at` string always resolves to the same
// Persian date label, so memoize by that string.
const dateSeparatorLabelCache = new Map<string, string>()

const groupedMessages = computed(() => groupMessengerMessages(messages.value, formatDateForSeparator, timelineControllerCache))
const timelineRenderBudget = computed(() => summarizeTimelineRenderBudget(groupedMessages.value))

function isAlbumTimelineItem(item: ChatTimelineItem): item is ChatAlbumTimelineItem {
  return 'type' in item && item.type === 'album'
}

function getTimelineItemMessage(item: ChatTimelineItem): Message {
  return isAlbumTimelineItem(item) ? item.messages[0]! : item
}

function getTimelineItemAlbumItems(item: ChatTimelineItem): Message[] {
  return isAlbumTimelineItem(item) ? item.messages : []
}

function scrollToTimelineGroup(group: ChatTimelineGroup) {
  const firstItem = group.items[0]
  if (!firstItem) return
  scrollToMessage(getTimelineItemMessage(firstItem).id)
}

function formatTime(dateStr: string) {
  return formatIranTime(dateStr)
}

function formatDateForSeparator(dateStr: string): string {
    if (!dateStr) return ''

    if (isTodayInIran(dateStr)) return 'امروز';
    if (isYesterdayInIran(dateStr)) return 'دیروز';

    // `formatIranDate(...)` is expensive on weak devices and
    // `groupedMessages` re-runs on every reactive tick. For non-today/
    // non-yesterday messages the resulting Persian date string is stable
    // given the same ISO input, so cache by ISO string.
    const cached = dateSeparatorLabelCache.get(dateStr)
    if (cached !== undefined) return cached

    const label = formatIranDate(dateStr);
    dateSeparatorLabelCache.set(dateStr, label)
    return label
}

const performSearch = () => {
    if (!searchQuery.value.trim()) {
        searchResults.value = []
        currentSearchIndex.value = 0
        return
    }
    if (searchDebounceTimeout.value) clearTimeout(searchDebounceTimeout.value)
    searchDebounceTimeout.value = setTimeout(async () => {
        isSearching.value = true
        try {
            const params = new URLSearchParams()
            params.append('q', searchQuery.value)
            if (selectedUserId.value) {
                params.append('chat_id', selectedUserId.value.toString())
            }
            const response = await messagesLogic.apiFetch(`/chat/search?${params.toString()}`)
            searchResults.value = response
            currentSearchIndex.value = 0 // Reset index on new search
            
            // If we are in-chat and got results, jump to the first one automatically
            if (selectedUserId.value && response.length > 0) {
              setTimeout(() => {
                scrollToMessage(response[0].id)
              }, 300)
            }
        } finally {
            isSearching.value = false
        }
    }, 500)
}

const toggleSearch = () => {
  const willOpenSearch = !isSearchActive.value
  if (willOpenSearch) {
    applyComposerOverlayAction({ type: 'enter_search' })
    searchQuery.value = ''
    searchResults.value = []
    currentSearchIndex.value = 0
    nextTick(() => {
      const input = document.getElementById('search-input')
      if (input) input.focus()
    })
  } else {
    applyComposerOverlayAction({ type: 'close_search' })
    searchQuery.value = ''
    searchResults.value = []
    currentSearchIndex.value = 0
  }
}

const nextSearchResult = async () => {
    if (searchResults.value.length === 0) return
    currentSearchIndex.value = (currentSearchIndex.value + 1) % searchResults.value.length
    const targetMsg = searchResults.value[currentSearchIndex.value]
    
    if (selectedUserId.value) {
        const isLoaded = messages.value.some(m => m.id === targetMsg.id)
        if (!isLoaded) {
            await loadMessages(selectedUserId.value, false, targetMsg.id)
        }
    }
    nextTick(() => {
        scrollToMessage(targetMsg.id)
    })
}

const prevSearchResult = async () => {
    if (searchResults.value.length === 0) return
    currentSearchIndex.value = (currentSearchIndex.value - 1 + searchResults.value.length) % searchResults.value.length
    const targetMsg = searchResults.value[currentSearchIndex.value]
    
    if (selectedUserId.value) {
        const isLoaded = messages.value.some(m => m.id === targetMsg.id)
        if (!isLoaded) {
            await loadMessages(selectedUserId.value, false, targetMsg.id)
        }
    }
    nextTick(() => {
        scrollToMessage(targetMsg.id)
    })
}
const handleToggleInChatList = () => {
    showInChatSearchList.value = !showInChatSearchList.value
    if (!showInChatSearchList.value && searchResults.value.length > 0) {
        const targetMsg = searchResults.value[currentSearchIndex.value]
        setTimeout(() => {
            scrollToMessage(targetMsg.id)
        }, 150)
    }
}
const handleSearchResultClick = async (msg: any) => {
    if (!selectedUserId.value) {
    applyComposerOverlayAction({ type: 'close_search' })
        searchResults.value = []
        currentSearchIndex.value = 0
        const otherId = msg.sender_id === props.currentUserId ? msg.receiver_id : msg.sender_id;
        selectedUserId.value = otherId;
        const conv = sortedConversations.value.find(c => c.other_user_id === otherId)
        selectedUserName.value = conv ? conv.other_user_name : 'User'
        pushBackState(() => {
          exitActiveConversationToList()
        })
        await loadMessages(otherId, false, msg.id)
        nextTick(() => scrollToMessage(msg.id))
    } else {
        showInChatSearchList.value = false
        const idx = searchResults.value.findIndex(r => r.id === msg.id)
        if (idx !== -1) currentSearchIndex.value = idx
        
        const isLoaded = messages.value.some(m => m.id === msg.id)
        if (isLoaded) {
            setTimeout(() => scrollToMessage(msg.id), 150)
        } else {
            await loadMessages(selectedUserId.value!, false, msg.id)
            setTimeout(() => scrollToMessage(msg.id), 250)
        }
    }
}

const toggleSelection = (msgId: number) => {
    const index = selectedMessages.value.indexOf(msgId)
    if (index === -1) {
        selectedMessages.value.push(msgId)
    } else {
        selectedMessages.value.splice(index, 1)
        if (selectedMessages.value.length === 0) {
          resetSelectionContext()
        }
    }
}

function startAlbumDownloadSelection(msg: Message, messageIds: number[]) {
  const albumId = getAlbumMeta(msg).albumId
  const normalized = sortMessageIdsByChatOrder(messageIds)
  if (!albumId || normalized.length === 0) return

  activeAlbumSelectionId.value = albumId
  selectionModePurpose.value = 'album-download'
  selectedMessages.value = normalized
}

function startAlbumForwardSelection(msg: Message, messageIds: number[]) {
  const albumId = getAlbumMeta(msg).albumId
  const normalized = sortMessageIdsByChatOrder(messageIds)
  if (!albumId || normalized.length === 0) return

  activeAlbumSelectionId.value = albumId
  selectionModePurpose.value = 'album-forward'
  selectedMessages.value = normalized
}

function startAlbumShareSelection(msg: Message, messageIds: number[]) {
  const albumId = getAlbumMeta(msg).albumId
  const normalized = sortMessageIdsByChatOrder(messageIds)
  if (!albumId || normalized.length === 0) return

  activeAlbumSelectionId.value = albumId
  selectionModePurpose.value = 'album-share'
  selectedMessages.value = normalized
}

function isAlbumInDownloadSelection(item: any) {
  if (!isAlbumActionSelectionMode.value || item?.type !== 'album' || !Array.isArray(item.messages) || item.messages.length === 0) {
    return false
  }

  return getAlbumMeta(item.messages[0]).albumId === activeAlbumSelectionId.value
}

function handleAlbumDownloadItemToggle(msg: Message) {
  if (!isAlbumActionSelectionMode.value) return
  if (getAlbumMeta(msg).albumId !== activeAlbumSelectionId.value) return
  toggleSelection(msg.id)
}

function handleGroupedItemSelection(item: any) {
  if (isAlbumActionSelectionMode.value) {
    return
  }

  captureSelectionAnchorForItem(item)

  if (item?.type === 'album' && Array.isArray(item.messages)) {
    toggleSelectionBatch(item.messages.map((message: Message) => message.id))
    return
  }

  if (typeof item?.id === 'number') {
    toggleSelection(item.id)
  }
}

const clearSelection = () => {
  pendingSelectionAnchor = null
  selectedMessages.value = []
  resetSelectionContext()
}

const selectConversation = (conv: Conversation) => {
  prepareConversationTransition()
  const wasAlreadyInConversation = selectedUserId.value != null
  selectedUserId.value = conv.other_user_id
  selectedUserName.value = conv.other_user_name
  messagePanelError.value = ''
  warmMessengerInteractionChunks()
  loadMessages(conv.other_user_id)
  if (!wasAlreadyInConversation) {
    pushBackState(() => {
      exitActiveConversationToList()
    })
  }
}

function openConversationFromRoute(targetId: number, fallbackName = '') {
  if (!Number.isInteger(targetId) || targetId === 0) {
    return
  }

  const resolvedName = resolveSelectedConversationName(targetId, fallbackName)

  if (targetId > 0) {
    startNewChat(targetId, resolvedName)
    return
  }

  prepareConversationTransition()
  const wasAlreadyInConversation = selectedUserId.value != null
  selectedUserId.value = targetId
  selectedUserName.value = resolvedName
  messagePanelError.value = ''
  warmMessengerInteractionChunks()
  void loadMessages(targetId)
  if (!wasAlreadyInConversation) {
    pushBackState(() => {
      exitActiveConversationToList()
    })
  }
}

const startNewChat = (userId: number, userName: string) => {
  prepareConversationTransition()
  const existingConversation = conversations.value.find((conversation) => conversation.other_user_id === userId)
  if (!existingConversation) {
    conversations.value.unshift({
      id: userId,
      other_user_id: userId,
      other_user_name: userName,
      last_message_content: null,
      last_message_type: null,
      last_message_at: null,
      unread_count: 0,
      room_kind: 'direct',
    })
  }
  const wasAlreadyInConversation = selectedUserId.value != null
  selectedUserId.value = userId
  selectedUserName.value = userName
  messagePanelError.value = ''
  warmMessengerInteractionChunks()
  loadMessages(userId)
  if (!wasAlreadyInConversation) {
    pushBackState(() => {
      exitActiveConversationToList()
    })
  }
}

const startNewChatFromTarget = (target: NewDirectChatTarget) => {
  const userId = Number(target.id)
  if (!Number.isInteger(userId) || userId <= 0) return

  const userName =
    (target.customer_management_name || '').trim() ||
    (target.full_name || '').trim() ||
    (target.account_name || '').trim() ||
    'گفتگوی جدید'
  prepareConversationTransition()
  const existingConversation = conversations.value.find((conversation) => conversation.other_user_id === userId)
  if (!existingConversation) {
    conversations.value.unshift({
      id: userId,
      other_user_id: userId,
      other_user_name: userName,
      profile_user_id: userId,
      profile_account_name: (target.account_name || '').trim() || null,
      avatar_file_id: target.avatar_file_id ?? null,
      chat_role_kind: target.chat_role_kind ?? null,
      chat_role_label: target.chat_role_label ?? null,
      chat_accountant_owner_name: target.chat_accountant_owner_name ?? null,
      chat_accountant_owner_label: target.chat_accountant_owner_label ?? null,
      last_message_content: null,
      last_message_type: null,
      last_message_at: null,
      unread_count: 0,
      room_kind: 'direct',
    })
  }
  const wasAlreadyInConversation = selectedUserId.value != null
  selectedUserId.value = userId
  selectedUserName.value = userName
  messagePanelError.value = ''
  warmMessengerInteractionChunks()
  loadMessages(userId)
  if (!wasAlreadyInConversation) {
    pushBackState(() => {
      exitActiveConversationToList()
    })
  }
}

function ensureRouteConversationPlaceholder(targetId: number, fallbackName = '') {
  if (conversations.value.some((conversation) => conversation.other_user_id === targetId)) {
    return
  }

  if (targetId <= 0 && !fallbackName) {
    return
  }

  const isNamedRoom = targetId < 0
  conversations.value.unshift({
    id: isNamedRoom ? Math.abs(targetId) : targetId,
    other_user_id: targetId,
    other_user_name: fallbackName || selectedUserName.value || 'گفتگوی جدید',
    last_message_content: null,
    last_message_type: null,
    last_message_at: null,
    unread_count: 0,
    room_kind: isNamedRoom ? 'group' : 'direct',
    chat_id: isNamedRoom ? Math.abs(targetId) : undefined,
  })
}

async function loadConversationsAfterRouteOpen(targetId: number, fallbackName = '') {
  suppressMissingRoomCleanupDuringRouteSync = true
  try {
    await loadConversations()
    if (selectedUserId.value !== targetId) {
      return
    }

    ensureRouteConversationPlaceholder(targetId, fallbackName)
    selectedUserName.value = resolveSelectedConversationName(targetId, selectedUserName.value || fallbackName)
  } finally {
    suppressMissingRoomCleanupDuringRouteSync = false
  }
}

const showNewChatModal = ref(false)
const showGroupManagerModal = ref(false)
const showChannelManagerModal = ref(false)
const showAdminBroadcastModal = ref(false)
const groupManagerChatId = ref<number | null>(null)
const channelManagerChatId = ref<number | null>(null)
let discardNextGroupManagerHistoryClose = false
let discardNextChannelManagerHistoryClose = false
const newChatModalBackStateActive = ref(false)
let closingNewChatModalFromBack = false

function closeNewChatModalForAction() {
  if (newChatModalBackStateActive.value) {
    newChatModalBackStateActive.value = false
    discardBackState()
  }
  showNewChatModal.value = false
}

const handleNewChatSearch = (target: NewDirectChatTarget | number, fallbackName = '') => {
    closeNewChatModalForAction()
    if (typeof target === 'number') {
      startNewChat(target, fallbackName)
      return
    }
    startNewChatFromTarget(target)
}

function openNewConversation() {
  showNewChatModal.value = true
}

function openGroupCreation() {
  if (!canCreateGroup.value) {
    showInlineToast(
      isCurrentUserCustomer.value
        ? 'مشتری در این فاز اجازه ساخت گروه جدید را ندارد'
        : 'اجازه ساخت گروه جدید وجود ندارد'
    )
    return
  }
  closeNewChatModalForAction()
  groupManagerChatId.value = null
  showGroupManagerModal.value = true
}

function openChannelCreation() {
  if (!canCreateOptionalChannel.value) return
  closeNewChatModalForAction()
  channelManagerChatId.value = null
  showChannelManagerModal.value = true
}

function openAdminBroadcastModal() {
  if (!canSendAdminBroadcast.value) return
  closeNewChatModalForAction()
  showAdminBroadcastModal.value = true
}

function closeGroupManager() {
  showGroupManagerModal.value = false
  groupManagerChatId.value = null
}

function closeAdminBroadcastModal() {
  showAdminBroadcastModal.value = false
}

function closeChannelManager() {
  channelManagerChatId.value = null
  showChannelManagerModal.value = false
  if (selectedUserId.value != null) {
    selectedUserName.value = resolveSelectedConversationName(selectedUserId.value)
  }
}

function clearActiveConversationState() {
  resetComposerDraftState()
  selectedUserId.value = null
  selectedUserName.value = ''
  messages.value = []
  error.value = ''
  messagePanelError.value = ''
  unreadNewMessagesCount.value = 0
  applyComposerOverlayAction({ type: 'close_composer_overlays' })
  closeContextMenu()
}

function exitActiveConversationToList() {
  clearActiveConversationState()
  void syncSelectedConversationRoute(null, '')
}

function clearMissingNamedRoomSelection() {
  if (suppressMissingRoomCleanupDuringRouteSync) {
    return
  }

  const activeConversationId = selectedUserId.value
  if (!activeConversationId || activeConversationId >= 0) {
    return
  }

  const stillExists = conversations.value.some((conversation) => conversation.other_user_id === activeConversationId)
  if (stillExists) {
    return
  }

  exitActiveConversationToList()
}

async function handleChannelManagerOpenChannel(payload: { chatId: number; title: string }) {
  channelManagerChatId.value = null
  const conversationKey = resolveRoomConversationKey('channel', payload.chatId) ?? -Math.abs(payload.chatId)
  discardNextChannelManagerHistoryClose = true
  showChannelManagerModal.value = false
  upsertNamedRoomConversation('channel', payload.chatId, {
    other_user_name: payload.title,
  })

  const existingConversation = conversations.value.find((conversation) => (
    conversation.room_kind === 'channel' && conversation.chat_id === payload.chatId
  ))

  if (existingConversation) {
    selectConversation(existingConversation)
    await syncSelectedConversationRoute(existingConversation.other_user_id, existingConversation.other_user_name)
    return
  }

  prepareConversationTransition()
  selectedUserId.value = conversationKey
  selectedUserName.value = payload.title
  messagePanelError.value = ''
  void loadMessages(conversationKey)
  await syncSelectedConversationRoute(conversationKey, payload.title)
}

async function handleChannelManagerConversationRefresh(channel?: {
  id: number
  title: string
  avatar_file_id?: string | null
  member_count?: number
  is_system?: boolean
  is_mandatory?: boolean
} | null) {
  if (!channel) {
    void (async () => {
      await loadConversations()
      if (selectedUserId.value != null) {
        selectedUserName.value = resolveSelectedConversationName(selectedUserId.value, selectedUserName.value)
      }
    })()
    return
  }

  upsertNamedRoomConversation('channel', channel.id, {
    other_user_name: channel.title,
    avatar_file_id: channel.avatar_file_id ?? null,
    member_count: channel.member_count ?? null,
    is_system: channel.is_system,
    is_mandatory: channel.is_mandatory,
  })

  const conversationKey = resolveRoomConversationKey('channel', channel.id) ?? -Math.abs(channel.id)
  if (selectedUserId.value === conversationKey) {
    selectedUserName.value = channel.title
    await syncSelectedConversationRoute(conversationKey, channel.title)
  }
}

function openSelectedRoomManager() {
  if (!selectedConversation.value?.chat_id) return

  if (selectedRoomKind.value === 'group') {
    groupManagerChatId.value = selectedConversation.value.chat_id
    showGroupManagerModal.value = true
    return
  }

  if (selectedRoomKind.value === 'channel') {
    channelManagerChatId.value = selectedConversation.value.chat_id
    showChannelManagerModal.value = true
  }
}

async function handleGroupCreated(group: { id: number; title: string }) {
  discardNextGroupManagerHistoryClose = true
  showGroupManagerModal.value = false
  groupManagerChatId.value = null
  const conversationKey = resolveRoomConversationKey('group', group.id) ?? -Math.abs(group.id)
  upsertNamedRoomConversation('group', group.id, {
    other_user_name: group.title,
  })
  const wasAlreadyInConversation = selectedUserId.value != null
  prepareConversationTransition()
  selectedUserId.value = conversationKey
  selectedUserName.value = group.title
  messagePanelError.value = ''
  void loadMessages(conversationKey)
  await syncSelectedConversationRoute(conversationKey, group.title)
  if (!wasAlreadyInConversation) {
    pushBackState(() => {
      exitActiveConversationToList()
    })
  }
}

async function handleGroupUpdated(group: { id: number; title: string }) {
  const conversationKey = resolveRoomConversationKey('group', group.id) ?? -Math.abs(group.id)
  const shouldRefreshSelectedTitle = selectedUserId.value === conversationKey
  upsertNamedRoomConversation('group', group.id, {
    other_user_name: group.title,
  })
  if (shouldRefreshSelectedTitle) {
    selectedUserName.value = group.title
    await syncSelectedConversationRoute(conversationKey, group.title)
  }
}

async function handleGroupLeft(chatId: number) {
  const managedChatId = groupManagerChatId.value
  showGroupManagerModal.value = false
  groupManagerChatId.value = null
  const explicitConversationKey = resolveRoomConversationKey('group', chatId)
  const managedConversationKey = resolveRoomConversationKey('group', managedChatId)
  const routeConversationKey = Number(getRouteQueryValue(route.query.user_id as string | string[] | undefined) || 0)
  const shouldClearCurrentGroup = [explicitConversationKey, managedConversationKey]
    .filter((value): value is number => typeof value === 'number' && Number.isFinite(value))
    .some((conversationKey) => selectedUserId.value === conversationKey || routeConversationKey === conversationKey)
  if (shouldClearCurrentGroup) {
    exitActiveConversationToList()
  }
  const conversationKeyToRemove = explicitConversationKey ?? managedConversationKey
  if (typeof conversationKeyToRemove === 'number') {
    removeConversationStateByKey(conversationKeyToRemove)
  }
}

async function handleChannelLeft(chatId: number) {
  const managedChatId = channelManagerChatId.value
  showChannelManagerModal.value = false
  channelManagerChatId.value = null
  const explicitConversationKey = resolveRoomConversationKey('channel', chatId)
  const managedConversationKey = resolveRoomConversationKey('channel', managedChatId)
  const routeConversationKey = Number(getRouteQueryValue(route.query.user_id as string | string[] | undefined) || 0)
  const shouldClearCurrentChannel = [explicitConversationKey, managedConversationKey]
    .filter((value): value is number => typeof value === 'number' && Number.isFinite(value))
    .some((conversationKey) => selectedUserId.value === conversationKey || routeConversationKey === conversationKey)
  if (shouldClearCurrentChannel) {
    exitActiveConversationToList()
  }
  const conversationKeyToRemove = explicitConversationKey ?? managedConversationKey
  if (typeof conversationKeyToRemove === 'number') {
    removeConversationStateByKey(conversationKeyToRemove)
  }
}

type ConversationListAction = 'pin' | 'unpin' | 'move-pin-up' | 'move-pin-down' | 'mute' | 'unmute' | 'mark-unread' | 'delete' | 'leave' | 'unfollow'

function clearSelectedConversationIfMatches(conv: Conversation) {
  if (selectedUserId.value !== conv.other_user_id) return
  exitActiveConversationToList()
}

async function handleConversationAction(payload: { action: ConversationListAction; conv: Conversation }) {
  const { action, conv } = payload
  let shouldReloadConversations = false

  try {
    if (conv.room_kind !== 'direct' && !conv.chat_id) {
      throw new Error('اطلاعات این گفتگو کامل نیست. لطفا دوباره تلاش کنید.')
    }

    if (action === 'pin' || action === 'unpin') {
      const endpoint = conv.room_kind === 'direct'
        ? `/chat/direct/${conv.other_user_id}/pin`
        : `/chat/rooms/${conv.chat_id}/pin`
      await apiFetch(endpoint, {
        method: 'POST',
        body: JSON.stringify({ pinned: action === 'pin' }),
      })
      patchConversationState(conv, {
        is_pinned: action === 'pin',
        pinned_at: action === 'pin' ? new Date().toISOString() : null,
        pin_order: action === 'pin' ? getNextLocalPinOrder() : null,
      })
    } else if (action === 'move-pin-up' || action === 'move-pin-down') {
      const endpoint = conv.room_kind === 'direct'
        ? `/chat/direct/${conv.other_user_id}/pin-order`
        : `/chat/rooms/${conv.chat_id}/pin-order`
      await apiFetch(endpoint, {
        method: 'POST',
        body: JSON.stringify({ direction: action === 'move-pin-up' ? 'up' : 'down' }),
      })
      shouldReloadConversations = true
    } else if (action === 'mute' || action === 'unmute') {
      const endpoint = conv.room_kind === 'direct'
        ? `/chat/direct/${conv.other_user_id}/mute`
        : `/chat/rooms/${conv.chat_id}/mute`
      await apiFetch(endpoint, {
        method: 'POST',
        body: JSON.stringify({ muted: action === 'mute' }),
      })
      patchConversationState(conv, { is_muted: action === 'mute' })
      notificationStore.setConversationMuted(conv.other_user_id, action === 'mute')
    } else if (action === 'mark-unread') {
      const endpoint = conv.room_kind === 'direct'
        ? `/chat/direct/${conv.other_user_id}/mark-unread`
        : `/chat/rooms/${conv.chat_id}/mark-unread`
      await apiFetch(endpoint, {
        method: 'POST',
        body: JSON.stringify({ unread: true }),
      })
      patchConversationState(conv, { unread_count: Math.max(1, Number(conv.unread_count || 0)) })
      notificationStore.incrementChatUnread(conv.other_user_id)
    } else if (action === 'delete') {
      await apiFetch(`/chat/direct/${conv.other_user_id}`, { method: 'DELETE' })
      clearSelectedConversationIfMatches(conv)
      removeConversationStateByKey(conv.other_user_id)
    } else if (action === 'leave') {
      await apiFetch(`/chat/groups/${conv.chat_id}/leave`, { method: 'POST' })
      clearSelectedConversationIfMatches(conv)
      removeConversationStateByKey(conv.other_user_id)
    } else if (action === 'unfollow') {
      await apiFetch(`/chat/channels/${conv.chat_id}/unfollow`, { method: 'POST' })
      clearSelectedConversationIfMatches(conv)
      removeConversationStateByKey(conv.other_user_id)
    }

    if (shouldReloadConversations) {
      await loadConversations()
    }
  } catch (err) {
    const message = err instanceof Error ? err.message : 'عملیات گفتگو انجام نشد'
    showInlineToast(message)
  }
}

const showContextMenu = (event: Event, msg: Message) => {
  if (isAlbumActionSelectionMode.value) return

  const messageIds = getContextMenuMessageIds(msg)

  let clientX = 0
  let clientY = 0
  if (event instanceof MouseEvent) {
    event.preventDefault()
    clientX = event.clientX
    clientY = event.clientY
  } else if (event instanceof TouchEvent && event.touches.length > 0) {
    const touch = event.touches[0]
    if (touch) {
      clientX = touch.clientX
      clientY = touch.clientY
    }
  }

  const menuModel = buildMessengerContextMenuModel({
    messageType: msg.message_type,
    isAlbumSelection: messageIds.length > 1,
    supportsFileShare: CONTEXT_MENU_SUPPORTS_FILE_SHARE,
    canEdit: canEditMessageInContext(msg, messageIds),
    canDelete: canDeleteMessageIdsInContext(messageIds),
    canPin: canPinMessageInContext(msg, messageIds),
    canViewSeenList: canViewSeenListInContext(msg, messageIds),
    isPinnedMessage: isPinnedMessageInContext(msg),
    showReactionRow: !msg.is_deleted && AVAILABLE_MESSAGE_REACTIONS.length > 0,
    hasOverflowReactions: AVAILABLE_MESSAGE_REACTIONS.length > 6,
    isReactionPickerExpanded: false,
  })
  const style = getMessengerContextMenuStyle({
    x: clientX,
    y: clientY,
    menuWidth: menuModel.menuWidth,
    menuHeight: menuModel.menuHeight,
    viewportWidth: typeof window !== 'undefined' ? window.innerWidth : 400,
    viewportHeight: typeof window !== 'undefined' ? window.innerHeight : 800,
  })

  contextMenu.value = {
    visible: true,
    x: Number.parseFloat(style.left) || clientX,
    y: Number.parseFloat(style.top) || clientY,
    message: msg,
    messageIds,
    style,
    menuModel,
  }
  markMessengerPerformance('message-context-menu-open')
}

function closeContextMenu() {
  contextMenu.value = { visible: false, x: 0, y: 0, message: null, messageIds: [], style: null, menuModel: null }
}

function closeContextMenuForAction() {
  if (contextMenu.value.visible) {
    consumeNextContextMenuClose = true
  }
  closeContextMenu()
}

function closeSeenListModal() {
  seenListModal.value = { visible: false, isLoading: false, error: '', messageId: null, members: [] }
}

const seenListContainerRef = ref<HTMLElement | null>(null)
const seenListOpen = computed(() => seenListModal.value.visible)
const seenListDescription = computed(() => undefined as string | undefined)
const { titleId: seenListTitleId } = useOverlayA11y({
  open: seenListOpen,
  description: seenListDescription,
  containerRef: seenListContainerRef,
  close: closeSeenListModal,
})

function closeCurrentOverlayThen(closeCurrent: () => void, openNext: () => void) {
  closeCurrent()
  void nextTick(() => {
    openNext()
  })
}

function closeTransientActionSurfacesForNavigation() {
  if (contextMenu.value.visible) {
    closeContextMenu()
  }
  if (showForwardModal.value) {
    closeForwardModal()
  }
  if (lightboxMedia.value) {
    closeLightbox()
  }
}

const handleMessageClick = (event: Event, msg: Message) => {
    if (isAlbumActionSelectionMode.value) {
      event.preventDefault()
      return
    }

    if (isSelectionMode.value) {
      event.preventDefault()
      captureSelectionAnchor(msg.id)
      toggleSelection(msg.id)
      return
    }

    showContextMenu(event, msg)
}

const handleMessageReactionToggle = ({ msg, emoji }: { msg: Message, emoji: string }) => {
  void toggleMessageReaction(msg, emoji)
}

const handleContextMenuReaction = (emoji: string) => {
  const msg = contextMenu.value.message
  closeContextMenuForAction()
  if (!msg) {
    return
  }
  void toggleMessageReaction(msg, emoji)
}

const handleMediaInteraction = (msg: Message) => {
  if (isAlbumActionSelectionMode.value) {
    handleAlbumDownloadItemToggle(msg)
    return
  }

  if (isSelectionMode.value) {
    captureSelectionAnchor(msg.id)
    const messageIds = getContextMenuMessageIds(msg)
    if (messageIds.length > 1) {
      toggleSelectionBatch(messageIds)
    } else {
      toggleSelection(msg.id)
    }
    return
  }

  openMediaLightbox(msg)
}

const handleEditMessage = () => {
  const msg = contextMenu.value.message;
  if (!msg) return;
  beginEditTransition(msg)
};

const handleDeleteMessage = async () => {
  const messageIds = normalizeMessageIds(contextMenu.value.messageIds)
  if (messageIds.length === 0) return

  const deleted = await deleteMessagesByIds(
    messageIds,
    messageIds.length > 1 ? 'آیا از حذف این آلبوم اطمینان دارید؟' : 'آیا از حذف این پیام اطمینان دارید؟'
  )

  if (deleted) {
    if (pinnedMessage.value && messageIds.includes(pinnedMessage.value.id)) {
      pinnedMessageState.value = null
    }
    closeContextMenuForAction()
  }
}

async function handlePinMessage() {
  const msg = contextMenu.value.message
  if (!msg) {
    closeContextMenuForAction()
    return
  }
  closeContextMenuForAction()
  await handlePinnedMessageToggle(msg, !isContextMessagePinned.value)
}

async function handlePinnedBannerUnpin() {
  const msg = pinnedMessage.value
  if (!msg) return
  await handlePinnedMessageToggle(msg, false)
}

function handlePinnedBannerClick() {
  if (!pinnedMessage.value) return
  void scrollToMessage(pinnedMessage.value.id)
}

const handleCopyMessage = () => {
  const msg = contextMenu.value.message;
  if (!msg || msg.message_type !== 'text') { closeContextMenuForAction(); return; }
  navigator.clipboard.writeText(msg.content).then(() => closeContextMenuForAction());
};

const handleSaveMedia = () => {
  const msg = contextMenu.value.message;
  if (!msg) { closeContextMenuForAction(); return; }
  try {
    const parsed = JSON.parse(msg.content);
    const fileId = parsed?.file_id;
    if (!fileId) return;
    const cachedUrl = imageCache.value[fileId];
    if (!cachedUrl) {
      // Download first, then save
      downloadMedia(msg);
      closeContextMenuForAction();
      return;
    }
    // Trigger browser download via hidden <a> tag
    const ext = msg.message_type === 'video' ? 'mp4' : 'jpg';
    const a = document.createElement('a');
    a.href = cachedUrl;
    a.download = `${fileId}.${ext}`;
    a.style.display = 'none';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
  } catch (e) {
    console.error('Save media error:', e);
  }
  closeContextMenuForAction();
};

const getMediaFileId = (msg: Message) => {
  try {
    const parsed = JSON.parse(msg.content)
    return typeof parsed?.file_id === 'string' && parsed.file_id ? parsed.file_id : null
  } catch {
    return null
  }
}

const buildMediaDownloadUrl = (fileId: string) => {
  const token = props.jwtToken ? encodeURIComponent(props.jwtToken) : ''
  return `${props.apiBaseUrl}/api/chat/files/${encodeURIComponent(fileId)}?token=${token}`
}

const triggerBrowserDownload = (url: string, fileName: string) => {
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = fileName
  anchor.style.display = 'none'
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
}

const buildMediaDownloadFileName = (msg: Message, index = 0, totalCount = 1) => {
  const fileId = getMediaFileId(msg) || `media_${msg.id}`
  const extension = msg.message_type === 'video' ? 'mp4' : 'jpg'
  return totalCount > 1
    ? `${String(index + 1).padStart(2, '0')}_${fileId}.${extension}`
    : `${fileId}.${extension}`
}

async function saveMessageMediaToDevice(msg: Message, index = 0, totalCount = 1) {
  if (msg.message_type !== 'image' && msg.message_type !== 'video') return

  const fileId = getMediaFileId(msg)
  if (!fileId) return

  const fileName = buildMediaDownloadFileName(msg, index, totalCount)
  const cachedUrl = imageCache.value[fileId] || msg.local_blob_url
  if (cachedUrl) {
    triggerBrowserDownload(cachedUrl, fileName)
    return
  }

  const downloadUrl = buildMediaDownloadUrl(fileId)

  try {
    const response = await fetch(downloadUrl)
    if (!response.ok) throw new Error(`Download failed with status ${response.status}`)

    const blob = await response.blob()
    const objectUrl = URL.createObjectURL(blob)
    triggerBrowserDownload(objectUrl, fileName)
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000)
  } catch (error) {
    console.error('Album media download failed, falling back to direct URL:', error)
    triggerBrowserDownload(downloadUrl, fileName)
  }
}

function handleSaveAlbum() {
  const msg = contextMenu.value.message
  const messageIds = normalizeMessageIds(contextMenu.value.messageIds)
  if (!msg || messageIds.length <= 1) {
    closeContextMenuForAction()
    return
  }

  startAlbumDownloadSelection(msg, messageIds)
  closeContextMenuForAction()
}

function inferMediaMime(msg: Message): string {
  if (msg.message_type === 'image') return 'image/jpeg'
  if (msg.message_type === 'video') return 'video/mp4'
  if (msg.message_type === 'voice') return 'audio/webm'
  if (msg.message_type === 'document') {
    try {
      const parsed = JSON.parse(msg.content)
      if (typeof parsed?.mime_type === 'string' && parsed.mime_type) return parsed.mime_type
    } catch { /* noop */ }
    return 'application/octet-stream'
  }
  return 'application/octet-stream'
}

function inferMediaFileName(msg: Message, fileId: string, index = 0): string {
  try {
    const parsed = JSON.parse(msg.content)
    if (typeof parsed?.file_name === 'string' && parsed.file_name.trim()) return parsed.file_name
  } catch { /* noop */ }
  const prefix = String(index + 1).padStart(2, '0')
  if (msg.message_type === 'image') return `${prefix}_${fileId}.jpg`
  if (msg.message_type === 'video') return `${prefix}_${fileId}.mp4`
  if (msg.message_type === 'voice') return `${prefix}_${fileId}.webm`
  return `${prefix}_${fileId}`
}

async function ensureMessageBlobInFileCache(msg: Message): Promise<string | null> {
  const fileId = getMediaFileId(msg)
  if (!fileId) return null
  try {
    const entry = await ensureFileCached(fileId, inferMediaFileName(msg, fileId), {
      mimeType: inferMediaMime(msg),
      localUrl: imageCache.value[fileId] || msg.local_blob_url || undefined,
      fileUrl: buildMediaDownloadUrl(fileId),
    })
    return entry ? fileId : null
  } catch {
    return null
  }
}

function showInlineToast(text: string) {
  const id = 'chat-file-share-toast'
  const existing = document.getElementById(id)
  if (existing) { try { existing.remove() } catch { /* noop */ } }
  const toast = document.createElement('div')
  toast.id = id
  toast.textContent = text
  toast.style.cssText = [
    'position:fixed', 'left:50%', 'bottom:90px', 'transform:translateX(-50%)',
    'background:var(--md-sys-color-inverse-surface)', 'color:var(--md-sys-color-inverse-on-surface)', 'padding:10px 16px',
    'border-radius:10px', 'font-size:13px', 'z-index:2147483600',
    'max-width:88vw', 'text-align:center', 'box-shadow:var(--md-sys-elevation-level3)',
    'direction:rtl', 'font-family:inherit', 'pointer-events:none',
    'transition:opacity .25s ease', 'opacity:1',
  ].join(';')
  document.body.appendChild(toast)
  setTimeout(() => { toast.style.opacity = '0' }, 2200)
  setTimeout(() => { try { toast.remove() } catch { /* noop */ } }, 2600)
}

async function handleShareMessage() {
  const msg = contextMenu.value.message
  closeContextMenuForAction()
  if (!msg) return
  const fileId = getMediaFileId(msg)
  if (!fileId) {
    showInlineToast('این پیام قابل اشتراک‌گذاری نیست')
    return
  }
  const seeded = await ensureMessageBlobInFileCache(msg)
  if (!seeded) {
    showInlineToast('اشتراک‌گذاری این فایل در این مرورگر پشتیبانی نمی‌شود')
    return
  }
  const shared = await cachedShareFileGlobal(
    fileId,
    inferMediaFileName(msg, fileId),
    inferMediaMime(msg),
    buildMediaDownloadUrl(fileId),
  )
  if (!shared) showInlineToast('اشتراک‌گذاری این فایل در این مرورگر پشتیبانی نمی‌شود')
}

function handleShareAlbum() {
  const msg = contextMenu.value.message
  const messageIds = normalizeMessageIds(contextMenu.value.messageIds)
  if (!msg || messageIds.length <= 1) {
    closeContextMenuForAction()
    return
  }
  startAlbumShareSelection(msg, messageIds)
  closeContextMenuForAction()
}

async function handleShareSelectedAlbumMessages() {
  const orderedMessages = sortMessageIdsByChatOrder(selectedMessages.value)
    .map((id) => messages.value.find((m) => m.id === id))
    .filter((m): m is Message => Boolean(m))

  if (orderedMessages.length === 0) {
    clearSelection()
    return
  }

  const fileIds: string[] = []
  for (const m of orderedMessages) {
    const fid = await ensureMessageBlobInFileCache(m)
    if (fid) fileIds.push(fid)
  }
  if (fileIds.length === 0) {
    showInlineToast('اشتراک‌گذاری این فایل‌ها در این مرورگر پشتیبانی نمی‌شود')
    clearSelection()
    return
  }
  const ok = await shareMultipleFiles(fileIds)
  if (!ok) showInlineToast('اشتراک‌گذاری این فایل‌ها در این مرورگر پشتیبانی نمی‌شود')
  clearSelection()
}

async function handleDownloadSelectedAlbumMessages() {
  const orderedMessages = sortMessageIdsByChatOrder(selectedMessages.value)
    .map((messageId) => messages.value.find(message => message.id === messageId))
    .filter((message): message is Message => {
      return Boolean(message) && (message!.message_type === 'image' || message!.message_type === 'video')
    })

  if (orderedMessages.length === 0) {
    clearSelection()
    return
  }

  for (const [index, message] of orderedMessages.entries()) {
    await saveMessageMediaToDevice(message, index, orderedMessages.length)

    if (index < orderedMessages.length - 1) {
      await new Promise((resolve) => window.setTimeout(resolve, 140))
    }
  }

  clearSelection()
}

const handleDeleteSelected = async () => {
  if (selectedMessages.value.length === 0) return
  const deleted = await deleteMessagesByIds(selectedMessages.value, 'آیا از حذف پیام‌های انتخاب شده اطمینان دارید؟')
  if (deleted) clearSelection()
}

const handleCopySelected = () => {
    const textToCopy = selectedMessages.value.map(id => {
        const msg = messages.value.find(m => m.id === id);
        return msg?.message_type === 'text' ? msg.content : '';
    }).filter(Boolean).join('\n\n');
    
    if (textToCopy) navigator.clipboard.writeText(textToCopy).then(() => clearSelection());
}

const handleReplySelected = () => {
    if (selectedMessages.value.length === 1) {
        const msg = messages.value.find(m => m.id === selectedMessages.value[0]);
        if (msg) {
            handleReply(msg);
            clearSelection();
        }
    }
}

function openForwardModal() {
  const normalized = sortMessageIdsByChatOrder(selectedMessages.value)
  if (normalized.length === 0) return
  forwardMessageIds.value = normalized
  applyComposerOverlayAction({ type: 'open_forward' })
}

async function handleSendVoice(blob: Blob, durationMs: number) {
  if (!selectedUserId.value || !blob) return
  if (isSelectedRoomReadOnly.value) return
  const file = new File([blob], `voice_${Date.now()}.webm`, { type: blob.type || 'audio/webm' })
  // Pack durationMs into the file object so handleMediaUploadWrapper can extract it
  ;(file as any).durationMs = durationMs
  await handleMediaUploadWrapper(file, null, 0, 1, { roomKindOverride: selectedRoomKind.value })
}

async function handleSendLocation(lat: number, lng: number) {
  if (!selectedUserId.value) return
  if (isSelectedRoomReadOnly.value) return
  const normalized = normalizeLocationPayload({ lat, lng })
  if (!normalized) return

  const content = JSON.stringify(normalized)
  try {
    const endpoint = buildChatSendEndpoint(selectedUserId.value)
    const payload = buildChatSendBody(selectedUserId.value, {
      content,
      message_type: 'location',
    })
    const newMsg = await messagesLogic.apiFetch(endpoint, {
      method: 'POST',
      body: JSON.stringify(payload)
    })
    messages.value.push(newMsg)
    scrollToBottom()
  } catch (e: any) {
    error.value = e.message
  }
}

function closeForwardModal() {
  forwardMessageIds.value = []
  applyComposerOverlayAction({ type: 'close_forward' })
}

async function forwardSelectedMessages(targets: ChatForwardTarget | ChatForwardTarget[]) {
  const targetList = Array.isArray(targets) ? targets : [targets]
  const supportedTargets = targetList.filter(
    (target): target is ChatForwardTarget => target.kind === 'user' || isNamedRoomKind(target.kind)
  )
  const hasUnsupportedTargets = targetList.length !== supportedTargets.length

  if (supportedTargets.length === 0) {
    if (hasUnsupportedTargets) alert('هدایت پیام به این مقصد هنوز فعال نشده است')
    return
  }

  const forwardIds = sortMessageIdsByChatOrder(
    forwardMessageIds.value.length > 0 ? forwardMessageIds.value : selectedMessages.value,
  )
  if (forwardIds.length === 0) {
    closeForwardModal()
    return
  }

  const preparedBatch = prepareForwardBatch(forwardIds)
  if (preparedBatch.length === 0) {
    closeForwardModal()
    return
  }

  const getTargetKey = (target: ChatForwardTarget) => `${target.kind}:${target.id}`
  const getConversationIdForTarget = (target: ChatForwardTarget) => {
    if (isNamedRoomKind(target.kind)) {
      return resolveRoomConversationKey(target.kind, target.id) ?? target.id
    }
    return target.id
  }
  const findConversationForTarget = (target: ChatForwardTarget) => {
    if (isNamedRoomKind(target.kind)) {
      const conversationId = getConversationIdForTarget(target)
      return conversations.value.find(conversation => (
        conversation.room_kind === target.kind
        && (conversation.chat_id === target.id || conversation.other_user_id === conversationId)
      ))
    }

    return conversations.value.find(conversation => (
      (conversation.room_kind === 'direct' || !conversation.room_kind) && conversation.other_user_id === target.id
    ))
  }
  const previewSource = preparedBatch.at(-1)?.message
  const getForwardPreviewText = (message: Message | undefined) => {
    if (!message) return ''
    if (message.message_type === 'image') return 'تصویر'
    if (message.message_type === 'video') return 'ویدئو'
    if (message.message_type === 'voice') return 'پیام صوتی'
    if (message.message_type === 'location') return 'موقعیت مکانی'
    return message.content || ''
  }
  const forwardedPreviewContent = preparedBatch.length > 1
    ? `${preparedBatch.length} پیام هدایت شد`
    : getForwardPreviewText(previewSource) || 'پیام هدایت شد'
  const patchForwardedTargetConversation = (target: ChatForwardTarget) => {
    const targetConversationId = getConversationIdForTarget(target)
    const targetConversation = findConversationForTarget(target)
    if (target.kind === 'user') {
      if (targetConversation) {
        patchConversationState(targetConversation, {
          last_message_at: new Date().toISOString(),
          last_message_type: previewSource?.message_type || targetConversation.last_message_type,
          last_message_content: forwardedPreviewContent,
        })
      }
      return
    }

    upsertNamedRoomConversation(target.kind, target.id, {
      other_user_name: targetConversation?.other_user_name || target.title,
      last_message_at: new Date().toISOString(),
      last_message_type: previewSource?.message_type || targetConversation?.last_message_type || 'text',
      last_message_content: forwardedPreviewContent,
    })
    if (selectedUserId.value === targetConversationId) {
      selectedUserName.value = targetConversation?.other_user_name || target.title
    }
  }

  // Close modal and clear selection immediately so the UI unblocks.
  // Sending happens in parallel in the background.
  selectedMessages.value = []
  forwardMessageIds.value = []
  applyComposerOverlayAction({ type: 'close_forward' })

  // Build flat (target, item) send tasks so we can parallelize across
  // both targets and items, not sequentially per-target then per-item.
  type ForwardTask = {
    target: ChatForwardTarget
    item: (typeof preparedBatch)[number]
  }
  const tasks: ForwardTask[] = []
  for (const target of supportedTargets) {
    for (const item of preparedBatch) {
      tasks.push({ target, item })
    }
  }

  const failuresByTarget = new Map<string, number>()
  const titleByTarget = new Map<string, string>()
  const totalByTarget = new Map<string, number>()
  supportedTargets.forEach((target) => {
    const targetKey = getTargetKey(target)
    titleByTarget.set(targetKey, target.title)
    totalByTarget.set(targetKey, preparedBatch.length)
  })

  // Adaptive concurrency: keep weak devices safe, boost on capable devices.
  // Each task is a single lightweight POST (no file upload), so we can push
  // higher than upload concurrency. Cap relative to task count.
  const navAny = navigator as any
  const hwCores = typeof navAny?.hardwareConcurrency === 'number' ? navAny.hardwareConcurrency : 4
  const memGb = typeof navAny?.deviceMemory === 'number' ? navAny.deviceMemory : 4
  const baseConcurrency = hwCores >= 8 && memGb >= 4 ? 8
    : hwCores >= 4 ? 6
    : 3
  const concurrency = Math.max(2, Math.min(baseConcurrency, tasks.length))

  isSending.value = true
  const runWorker = async () => {
    while (true) {
      const task = tasks.shift()
      if (!task) return
      try {
        const targetConversationId = getConversationIdForTarget(task.target)
        const endpoint = buildChatSendEndpoint(targetConversationId)
        const payload = buildChatSendBody(targetConversationId, {
          content: task.item.content,
          message_type: task.item.message.message_type,
        })
        if (task.item.forwardedFromId !== null) {
          payload.forwarded_from_id = task.item.forwardedFromId
        }
        if (task.item.forwardedFromNameOverride) {
          payload.forwarded_from_name_override = task.item.forwardedFromNameOverride
        }

        await messagesLogic.apiFetch(endpoint, {
          method: 'POST',
          body: JSON.stringify(payload)
        })
      } catch (forwardError) {
        console.error('Failed to forward message:', task.item.message.id, 'to', task.target.id, forwardError)
        const targetKey = getTargetKey(task.target)
        failuresByTarget.set(targetKey, (failuresByTarget.get(targetKey) ?? 0) + 1)
      }
    }
  }

  try {
    const workers = Array.from({ length: concurrency }, () => runWorker())
    await Promise.all(workers)

    const fullyFailedTargets: string[] = []
    let anySuccess = false
    supportedTargets.forEach((target) => {
      const targetKey = getTargetKey(target)
      const failed = failuresByTarget.get(targetKey) ?? 0
      const total = totalByTarget.get(targetKey) ?? 0
      if (failed >= total) {
        fullyFailedTargets.push(titleByTarget.get(targetKey) ?? target.title)
      } else {
        anySuccess = true
      }
    })

    if (!anySuccess) {
      alert('خطا در هدایت پیام‌ها')
      return
    }

    if (fullyFailedTargets.length > 0) {
      alert(`بخشی از پیام‌ها برای این مقاصد هدایت نشدند: ${fullyFailedTargets.join('، ')}`)
    } else if (hasUnsupportedTargets) {
      alert('برخی مقصدها هنوز برای هدایت پشتیبانی نمی‌شوند')
    }

    supportedTargets.forEach((target) => {
      const targetKey = getTargetKey(target)
      const failed = failuresByTarget.get(targetKey) ?? 0
      const total = totalByTarget.get(targetKey) ?? 0
      if (failed < total) {
        patchForwardedTargetConversation(target)
      }
    })

    // If only one target, open that chat (previous UX). For multi-target, stay on current chat.
    if (supportedTargets.length === 1) {
      const only = supportedTargets[0]!
      const targetConversationId = getConversationIdForTarget(only)
      const targetConversation = findConversationForTarget(only)
      const targetName = targetConversation?.other_user_name || only.title

      if (isNamedRoomKind(only.kind)) {
        showAttachmentMenu.value = false
        showStickerPicker.value = false
      }

      if (selectedUserId.value !== targetConversationId) {
        selectedUserId.value = targetConversationId
        selectedUserName.value = targetName
        void loadMessages(targetConversationId)
      } else {
        selectedUserName.value = targetName
        void loadMessages(targetConversationId, true)
      }
    }
  } finally {
    isSending.value = false
  }
}

async function handleRecoveryAction(payload: {
  action: 'approve' | 'reject' | 'request_identity'
  recoveryId: string
  userId?: number | null
}) {
  const actionPath = payload.action === 'approve'
    ? 'approve'
    : payload.action === 'reject'
      ? 'reject'
      : 'request-identity'

  try {
    const response = await apiFetch(`/sessions/recovery/${payload.recoveryId}/${actionPath}`, {
      method: 'POST',
    })
    if (!response.ok) {
      const data = await response.json().catch(() => ({}))
      throw new Error(data?.detail || 'انجام این عملیات ممکن نشد')
    }

    if (selectedUserId.value && selectedRoomKind.value === 'direct') {
      void loadMessages(selectedUserId.value, true)
    }
  } catch (err: any) {
    window.alert(err?.message || 'انجام این عملیات ممکن نشد')
  }
}

function handleRecoveryRealtimeUpdate(payload: { user_id?: number | string }) {
  const recoveryUserId = Number(payload?.user_id)
  if (!Number.isFinite(recoveryUserId)) {
    return
  }
  if (selectedRoomKind.value !== 'direct' || selectedUserId.value !== recoveryUserId) {
    return
  }

  void loadMessages(recoveryUserId, true)
}

const handleReplyMessage = () => {
  const msg = contextMenu.value.message
  if (!msg) return
  beginReplyTransition(msg)
}

const handleForwardMessage = () => {
  const msg = contextMenu.value.message
  const messageIds = normalizeMessageIds(contextMenu.value.messageIds)

  if (msg && messageIds.length > 1) {
    closeCurrentOverlayThen(closeContextMenuForAction, () => {
      startAlbumForwardSelection(msg, messageIds)
    })
    return
  }

  closeCurrentOverlayThen(closeContextMenuForAction, () => {
    openForwardModalForIds(messageIds)
  })
}

async function handleSeenListMessage() {
  const msg = contextMenu.value.message
  const conversation = selectedConversation.value
  closeContextMenuForAction()
  if (!msg || !conversation?.chat_id || selectedRoomKind.value !== 'group') {
    return
  }

  seenListModal.value = {
    visible: true,
    isLoading: true,
    error: '',
    messageId: msg.id,
    members: [],
  }

  try {
    const members = await apiFetch(`/chat/rooms/${conversation.chat_id}/messages/${msg.id}/seen`)
    seenListModal.value = {
      visible: true,
      isLoading: false,
      error: '',
      messageId: msg.id,
      members: Array.isArray(members) ? members : [],
    }
  } catch (err) {
    seenListModal.value = {
      visible: true,
      isLoading: false,
      error: err instanceof Error ? err.message : 'دریافت بازدیدها انجام نشد',
      messageId: msg.id,
      members: [],
    }
  }
}

function formatSeenAt(value: string | null | undefined) {
  return formatIranDateTime(value, { month: 'long', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}

function getSeenMemberDisplayName(member: MessageSeenMember) {
  return member.customer_management_name?.trim() || member.full_name || member.account_name || 'کاربر'
}

function handleForwardSelectedAlbumMessages() {
  const orderedIds = sortMessageIdsByChatOrder(selectedMessages.value)
  if (orderedIds.length === 0) {
    clearSelection()
    return
  }

  // Reset purpose before opening modal so the forward modal isn't considered a selection mode.
  selectionModePurpose.value = 'default'
  activeAlbumSelectionId.value = null
  forwardMessageIds.value = orderedIds
  applyComposerOverlayAction({ type: 'open_forward' })
}

function handleAlbumReplyItem(msg: Message) {
  beginReplyTransition(msg)
}

function handleAlbumForwardItem(msg: Message) {
  openForwardModalForIds([msg.id])
}

async function handleAlbumDeleteItem(msg: Message) {
  await deleteMessagesByIds([msg.id], 'آیا از حذف این مدیا اطمینان دارید؟')
}

function handleLightboxNavigate(index: number) {
  setLightboxIndex(index)
}

function handleLightboxReply(msgId: number) {
  const msg = messages.value.find(message => message.id === msgId)
  if (!msg) return

  closeCurrentOverlayThen(closeLightbox, () => {
    beginReplyTransition(msg)
  })
}

function handleLightboxForward(msgId: number) {
  closeCurrentOverlayThen(closeLightbox, () => {
    openForwardModalForIds([msgId])
  })
}

async function handleLightboxShare(msgId: number) {
  const msg = messages.value.find(message => message.id === msgId)
  if (!msg) return
  const fileId = getMediaFileId(msg)
  if (!fileId) {
    showInlineToast('این پیام قابل اشتراک‌گذاری نیست')
    return
  }
  const seeded = await ensureMessageBlobInFileCache(msg)
  if (!seeded) {
    showInlineToast('اشتراک‌گذاری این فایل در این مرورگر پشتیبانی نمی‌شود')
    return
  }
  const shared = await cachedShareFileGlobal(
    fileId,
    inferMediaFileName(msg, fileId),
    inferMediaMime(msg),
    buildMediaDownloadUrl(fileId),
  )
  if (!shared) showInlineToast('اشتراک‌گذاری این فایل در این مرورگر پشتیبانی نمی‌شود')
}

async function handleLightboxDelete(msgId: number) {
  const deleted = await deleteMessagesByIds([msgId], 'آیا از حذف این مدیا اطمینان دارید؟')
  if (deleted) {
    closeLightbox()
  }
}

async function goBack() {
  if (contextMenu.value.visible) {
    closeContextMenu()
    return
  }

  if (selectedUserId.value) {
    popBackStateAfterHistory(exitActiveConversationToList)
  } else {
    emit('back')
  }
}

function navigateToPublicProfile(target?: {
  id?: number | null
  account_name?: string
  highlight_accountant_user_id?: number | null
  highlight_accountant_relation_display_name?: string | null
} | null) {
  const normalizedId = Number(target?.id)
  if (!Number.isInteger(normalizedId) || normalizedId <= 0) {
    return
  }

  closeTransientActionSurfacesForNavigation()

  window.setTimeout(() => {
    void router.push({
      name: 'public-profile',
      params: { id: String(normalizedId) },
    })
  }, 0)
}

function viewProfile() {
  if (selectedUserId.value && selectedRoomKind.value === 'direct') {
    const conversationProfileTarget = resolveConversationProfileTarget(selectedConversation.value)
    navigateToPublicProfile(conversationProfileTarget ?? {
      id: selectedUserId.value,
    })
    return
  }

  navigateToPublicProfile({ id: props.currentUserId })
}

function openPublicProfile(payload?: {
  id?: number | null
  account_name?: string
  highlight_accountant_user_id?: number | null
  highlight_accountant_relation_display_name?: string | null
}) {
  navigateToPublicProfile(payload)
}

const handleCall = () => alert('قابلیت تماس به زودی اضافه می‌شود')

function handleTypingForCurrentRoom() {
  if (!selectedUserId.value) {
    return
  }
  handleTypingWrapper()
}

const SWIPE_THRESHOLD = 100 
const handleTouchStart = (e: TouchEvent, msg: Message) => {
  if (e.touches.length > 0) {
    const touch = e.touches[0]
    if (touch) {
      touchStartX.value = touch.clientX
      touchCurrentX.value = touch.clientX
      swipedMessageId.value = msg.id
    }
  }
}
const handleTouchMove = (e: TouchEvent, msg: Message) => {
  if (swipedMessageId.value !== msg.id) return
  if (e.touches.length > 0) {
    const touch = e.touches[0]
    if (touch) {
      touchCurrentX.value = touch.clientX
      if (Math.abs(touchCurrentX.value - touchStartX.value) > 10) {
        if (longPressTimer.value) {
          clearTimeout(longPressTimer.value)
          longPressTimer.value = null
        }
      }
    }
  }
}

const handleTouchEnd = (e: TouchEvent, msg: Message) => {
  if (swipedMessageId.value !== msg.id) return
  const diff = touchStartX.value - touchCurrentX.value
  const isSent = msg.sender_id === props.currentUserId
  const isValidSwipe = isSent ? (diff > SWIPE_THRESHOLD) : (diff < -SWIPE_THRESHOLD)

  if (isValidSwipe) handleReply(msg)
  swipedMessageId.value = null
  touchStartX.value = 0
  touchCurrentX.value = 0
}

watch(selectedUserId, (newVal) => {
  chatRoomLifecycle.enterRoom(newVal)
  pendingSelectionAnchor = null
  clearMessengerTimelineCache(timelineControllerCache)
  dateSeparatorLabelCache.clear()
  if (newVal) {
    if (!registeredRoomLifecycleCleanups.has(newVal)) {
      registeredRoomLifecycleCleanups.add(newVal)
      chatRoomLifecycle.registerRoomCleanup(newVal, () => {
        closeContextMenu()
        closeLightbox()
        closeLocationModal()
        showInChatSearchList.value = false
        chatUiStore.clearRoomOverlays()
        chatSessionStore.clearRoomRuntime(newVal)
      })
    }
    pinnedMessageState.value = null
    schedulePinnedMessageStateLoad(newVal)
    if (newVal > 0 && selectedRoomKind.value === 'direct') {
      startStatusPolling(newVal, { initialDelayMs: MESSENGER_STATUS_POLL_DEFER_MS })
    } else {
      stopStatusPolling()
    }
    nextTick(() => {
      syncMessagesContainerMetrics()
    })
  } else {
    cancelScheduledPinnedMessageLoad()
    stopStatusPolling()
    previousMessagesContainerMetrics = null
    pinnedMessageState.value = null
    chatSessionStore.setActiveRoom(null)
  }
})

watch(selectedConversation, (conversation) => {
  const conversationKey = selectedUserId.value
  if (!conversation || !conversationKey) return
  chatSessionStore.setActiveRoom(conversationKey, {
    kind: selectedRoomKind.value,
    title: conversation.other_user_name,
    avatarFileId: conversation.avatar_file_id ?? null,
    statusText: selectedConversationActivityText.value,
  })
  pinnedMessageState.value = null
  schedulePinnedMessageStateLoad(conversationKey)
})

watch(messages, (nextMessages) => {
  const conversationKey = selectedUserId.value
  if (!conversationKey) return
  chatMessagesStore.setMessages(conversationKey, nextMessages)
}, { deep: false })

watch([isSearchActive, searchQuery], () => {
  chatUiStore.setSearch(isSearchActive.value, searchQuery.value)
})

watch([selectedMessages, selectionModePurpose], () => {
  chatUiStore.setSelection(selectedMessages.value, selectionModePurpose.value)
}, { deep: false })

watch(messagesContainer, (container) => {
  attachMessagesContainerResizeObserver(container)
})

watch(() => timelineRenderBudget.value.itemCount, (itemCount) => {
  recordMessengerMetric('timeline-render-item-count', itemCount, 'count', {
    groupCount: timelineRenderBudget.value.groupCount,
    mediaItemCount: timelineRenderBudget.value.mediaItemCount,
    virtualizationCandidate: timelineRenderBudget.value.virtualizationCandidate ? 'true' : 'false',
  })
}, { flush: 'post' })

onMounted(async () => {
  isLoading.value = true
  updateReducedMotionPreference()
  bindDesktopSplitListener()

  if (props.targetUserId) {
    isLoading.value = false
    openConversationFromRoute(props.targetUserId, props.targetUserName || '')
    void loadConversationsAfterRouteOpen(props.targetUserId, props.targetUserName || '')
  } else {
    await loadConversations()
    isLoading.value = false
  }

  onGlobalWs(WS_NOTIFICATION_EVENTS.sessionRecoveryUpdate, handleRecoveryRealtimeUpdate)
  startPolling({ initialDelayMs: MESSENGER_INITIAL_POLL_DEFER_MS })
  updateIsMobile()
  window.addEventListener('resize', updateIsMobile)
  nextTick(() => {
    attachMessagesContainerResizeObserver(messagesContainer.value)
  })
})

watch(() => props.targetUserId, (newId) => {
  if (newId && newId !== selectedUserId.value) {
    openConversationFromRoute(newId, props.targetUserName || '')
  }
})

watch(conversations, () => {
  clearMissingNamedRoomSelection()
})

watch(isSelectionMode, (isEnabled) => {
  if (isEnabled) {
    markMessengerPerformance('selection-mode-enter')
    recordMessengerMetric('selection-selected-count', selectedMessages.value.length, 'count', {
      purpose: selectionModePurpose.value,
    })
    applyComposerOverlayAction({ type: 'enter_selection' })
    if (!selectionBackStateActive.value) {
      selectionBackStateActive.value = true
      pushBackState(() => {
        clearingSelectionFromBack = true
        clearSelection()
        clearingSelectionFromBack = false
      })
    }
    return
  }

  markMessengerPerformance('selection-mode-exit')
  recordMessengerMetric('selection-selected-count', 0, 'count', {
    purpose: selectionModePurpose.value,
  })

  if (selectionBackStateActive.value) {
    selectionBackStateActive.value = false
    if (!clearingSelectionFromBack) {
      popBackState()
    }
  }
})

watch(showAttachmentMenu, (isOpen) => {
  if (isOpen) {
    applyComposerOverlayAction({ type: 'close_sticker' })
  }
})

watch(showNewChatModal, (isOpen) => {
  if (isOpen) {
    if (!newChatModalBackStateActive.value) {
      newChatModalBackStateActive.value = true
      pushBackState(() => {
        newChatModalBackStateActive.value = false
        closingNewChatModalFromBack = true
        showNewChatModal.value = false
        closingNewChatModalFromBack = false
      })
    }
    return
  }

  if (newChatModalBackStateActive.value) {
    newChatModalBackStateActive.value = false
    if (!closingNewChatModalFromBack) {
      popBackState()
    }
  }
})

bindOverlayBackState(() => showForwardModal.value, () => {
  closeForwardModal()
})

bindOverlayBackState(() => contextMenu.value.visible, () => {
  closeContextMenu()
}, () => {
  const shouldConsume = consumeNextContextMenuClose
  consumeNextContextMenuClose = false
  return shouldConsume
})

bindOverlayBackState(() => showStickerPicker.value, () => {
  applyComposerOverlayAction({ type: 'close_sticker' })
})

bindOverlayBackState(() => isSearchActive.value, () => {
  applyComposerOverlayAction({ type: 'close_search' })
  searchQuery.value = ''
  searchResults.value = []
  currentSearchIndex.value = 0
})

bindOverlayBackState(() => showInChatSearchList.value, () => {
  showInChatSearchList.value = false
})

bindOverlayBackState(() => Boolean(selectedLocation.value), () => {
  closeLocationModal()
})

bindOverlayBackState(() => Boolean(lightboxMedia.value), () => {
  closeLightbox()
})

bindOverlayBackState(() => seenListModal.value.visible, () => {
  closeSeenListModal()
})

bindOverlayBackState(() => showGroupManagerModal.value, () => {
  closeGroupManager()
}, () => {
  const shouldDiscard = discardNextGroupManagerHistoryClose
  discardNextGroupManagerHistoryClose = false
  return shouldDiscard
})

bindOverlayBackState(() => showChannelManagerModal.value, () => {
  closeChannelManager()
}, () => {
  const shouldDiscard = discardNextChannelManagerHistoryClose
  discardNextChannelManagerHistoryClose = false
  return shouldDiscard
})

bindOverlayBackState(() => showAdminBroadcastModal.value, () => {
  closeAdminBroadcastModal()
})

function handleToggleAttachment(composerValue?: string) {
  const canOpenAttachment = !(selectedRoomKind.value === 'channel' && !canSendToSelectedRoom.value)
  if (!canOpenAttachment) {
    return
  }
  if (!showAttachmentMenu.value) {
    const nextComposerValue = typeof composerValue === 'string' ? composerValue : messageInput.value
    if (nextComposerValue !== messageInput.value) {
      messageInput.value = nextComposerValue
    }
    const trimmedComposerValue = nextComposerValue.trim()
    pendingMediaCaptionReservation = trimmedComposerValue
      ? {
          value: trimmedComposerValue,
          consumed: false,
        }
      : null
  }
  applyComposerOverlayAction({ type: 'toggle_attachment', canOpen: canOpenAttachment })
}

function claimComposerCaptionForMedia(albumId?: string | null, albumIndex?: number) {
  if (!pendingMediaCaptionReservation) {
    const trimmedComposerValue = messageInput.value.trim()
    if (!trimmedComposerValue) {
      return { caption: '', onCaptionApplied: undefined as (() => void) | undefined }
    }

    pendingMediaCaptionReservation = {
      value: trimmedComposerValue,
      consumed: false,
    }
  }

  if (!pendingMediaCaptionReservation || pendingMediaCaptionReservation.consumed) {
    return { caption: '', onCaptionApplied: undefined as (() => void) | undefined }
  }

  const normalizedAlbumIndex = typeof albumIndex === 'number' ? albumIndex : 0
  const shouldUseCaption = !albumId || normalizedAlbumIndex === 0
  if (!shouldUseCaption) {
    return { caption: '', onCaptionApplied: undefined as (() => void) | undefined }
  }

  const reservedCaption = pendingMediaCaptionReservation.value
  pendingMediaCaptionReservation.consumed = true

  return {
    caption: reservedCaption,
    onCaptionApplied: () => {
      if (messageInput.value.trim() === reservedCaption) {
        messageInput.value = ''
      }

      if (pendingMediaCaptionReservation?.value === reservedCaption) {
        pendingMediaCaptionReservation = null
      }
    },
  }
}

async function handleAttachmentMediaSelection(
  file: File,
  albumId?: string | null,
  albumIndex?: number,
  albumSize?: number,
) {
  const { caption, onCaptionApplied } = claimComposerCaptionForMedia(albumId, albumIndex)
  await handleMediaUploadWrapper(file, albumId, albumIndex, albumSize, {
    caption,
    onCaptionApplied,
    roomKindOverride: selectedRoomKind.value,
  })
}

async function handleAttachmentFileSelection(file: File) {
  await handleMediaUploadWrapper(file, null, 0, 1, {
    sendAsDocument: true,
    roomKindOverride: selectedRoomKind.value,
  })
}

const chatRoomContainerState = computed(() => ({
  selectedUserId: selectedUserId.value,
  isSearchActive: isSearchActive.value,
  showInChatSearchList: showInChatSearchList.value,
  searchResults: searchResults.value,
  searchQuery: searchQuery.value,
  sortedConversations: sortedConversations.value,
  currentUserId: props.currentUserId,
  isLoadingMessages: isLoadingMessages.value,
  isInitialChatOpenSettling: isInitialChatOpenSettling.value,
  prefersReducedMotion: prefersReducedMotion.value,
  pinnedMessage: pinnedMessage.value,
  isLoadingOlderMessages: isLoadingOlderMessages.value,
  messagePanelError: messagePanelError.value,
  messages: messages.value,
  groupedMessages: groupedMessages.value,
  timelineRenderBudget: timelineRenderBudget.value,
  isSelectionMode: isSelectionMode.value,
  activeAlbumSelectionId: activeAlbumSelectionId.value,
  selectionMemoKey: selectionMemoKey.value,
  selectedMessages: selectedMessages.value,
  selectedUserName: selectedUserName.value,
  imageCache: imageCache.value,
  isSelectedManagementRoom: isSelectedManagementRoom.value,
  showScrollButton: showScrollButton.value,
  unreadMentionMessages: unreadMentionMessages.value,
  unreadNewMessagesCount: unreadNewMessagesCount.value,
  currentSearchIndex: currentSearchIndex.value,
  isAlbumDownloadSelectionMode: isAlbumDownloadSelectionMode.value,
  isAlbumForwardSelectionMode: isAlbumForwardSelectionMode.value,
  isAlbumShareSelectionMode: isAlbumShareSelectionMode.value,
  messageInput: messageInput.value,
  showStickerPicker: showStickerPicker.value,
  editingMessage: editingMessage.value,
  replyingToMessage: replyingToMessage.value,
  canDeleteSelected: canDeleteSelected.value,
  canCopySelected: canCopySelected.value,
  isSending: isSending.value,
  isSelectedUserDeleted: isSelectedUserDeleted.value,
  isSelectedRoomReadOnly: isSelectedRoomReadOnly.value,
  readOnlyBannerText: selectedRoomKind.value === 'channel'
    ? 'فقط مدیران کانال امکان ارسال پیام دارند.'
    : undefined,
  selectedRoomKind: selectedRoomKind.value,
  isUploading: isUploading.value,
  showAttachmentMenu: showAttachmentMenu.value,
  showForwardModal: showForwardModal.value,
  keepInactiveMessengerSurfacesMounted,
  contextMenu: contextMenu.value,
  canEdit: canEdit.value,
  canDelete: canDelete.value,
  canPinContextMessage: canPinContextMessage.value,
  canViewContextSeenList: canViewContextSeenList.value,
  isContextMessagePinned: isContextMessagePinned.value,
  availableMessageReactions: [...AVAILABLE_MESSAGE_REACTIONS],
  lightboxMedia: lightboxMedia.value,
  selectedLocation: selectedLocation.value,
}))

const chatRoomContainerHandlers = {
  setMessagesContainer: (element: Element | null) => {
    messagesContainer.value = element instanceof HTMLElement ? element : null
  },
  setVirtualTimelineRef: (component: any) => {
    virtualTimelineRef.value = component && typeof component.scrollToMessage === 'function'
      ? component
      : null
  },
  setChatInputBarRef: (component: any) => {
    chatInputBarRef.value = component
  },
  updateMessageInput: (value: string) => {
    messageInput.value = value
  },
  updateStickerPickerOpen: (value: boolean) => {
    showStickerPicker.value = value
  },
  updateAttachmentMenu: (value: boolean) => {
    showAttachmentMenu.value = value
  },
  handleSendText: (text: string) => {
    messageInput.value = text
    sendMessage()
  },
  retryLoadMessages: () => {
    messagePanelError.value = ''
    if (selectedUserId.value) {
      void loadMessages(selectedUserId.value)
    }
  },
  handleMessagesScroll,
  scrollToTimelineGroup,
  getTimelineItemMessage,
  isAlbumTimelineItem,
  getTimelineItemAlbumItems,
  isAlbumInDownloadSelection,
  handleReply,
  handleGroupedItemSelection,
  handleMessageClick,
  showContextMenu,
  scrollToMessage,
  handleMediaInteraction,
  handleLocationClick,
  downloadMedia,
  handleCancelSend,
  handleCancelDownload,
  handleAlbumReplyItem,
  handleAlbumForwardItem,
  handleAlbumDeleteItem,
  handleAlbumDownloadItemToggle,
  handleMessageReactionToggle,
  handleRecoveryAction,
  openPublicProfile,
  hydrateRenderedMedia,
  handleScrollButtonClick,
  nextSearchResult,
  prevSearchResult,
  handleToggleInChatList,
  clearSelection,
  handleDownloadSelectedAlbumMessages,
  handleForwardSelectedAlbumMessages,
  handleShareSelectedAlbumMessages,
  cancelEdit,
  cancelReply,
  handleDeleteSelected,
  handleReplySelected,
  handleCopySelected,
  openForwardModal,
  handleToggleAttachment,
  handleSendVoice,
  handleTypingForCurrentRoom,
  handleAttachmentMediaSelection,
  handleAttachmentFileSelection,
  handleSendLocation,
  closeForwardModal,
  forwardSelectedMessages,
  handleContextMenuReaction,
  handleReplyMessage,
  handleForwardMessage,
  handleSeenListMessage,
  handleCopyMessage,
  handleEditMessage,
  handleDeleteMessage,
  handlePinMessage,
  closeContextMenu,
  handleSaveMedia,
  handleSaveAlbum,
  handleShareMessage,
  handleShareAlbum,
  closeLightbox,
  handleLightboxNavigate,
  handleLightboxReply,
  handleLightboxForward,
  handleLightboxShare,
  handleLightboxDelete,
  closeLocationModal,
  handleSearchResultClick,
}

onUnmounted(() => {
  chatRoomLifecycle.leaveRoom(selectedUserId.value)
  stopInitialOpenBottomLock()
  cancelScheduledPinnedMessageLoad()
  messagesContainerResizeObserver?.disconnect()
  messagesContainerResizeObserver = null
  window.removeEventListener('resize', updateIsMobile)
  unbindDesktopSplitListener()
  offGlobalWs(WS_NOTIFICATION_EVENTS.sessionRecoveryUpdate, handleRecoveryRealtimeUpdate)
  stopPolling()
  stopStatusPolling()
  clearBackStack()
})

// Types/Typescript requires this to be exposed properly
defineExpose({
  startNewChat,
  __testHooks: {
    state: {
      messages,
      conversations,
      selectedUserId,
      selectedLocation,
      showScrollButton,
      unreadNewMessagesCount,
      contextMenu,
      lightboxMedia,
      selectedMessages,
      selectionModePurpose,
      activeAlbumSelectionId,
      forwardMessageIds,
      showForwardModal,
      showNewChatModal,
      showAttachmentMenu,
      showStickerPicker,
      showGroupManagerModal,
      showChannelManagerModal,
      showAdminBroadcastModal,
      groupManagerChatId,
      channelManagerChatId,
      selectedUserName,
      selectedRoomKind,
      isSearchActive,
      isSearching,
      searchQuery,
      searchResults,
      currentSearchIndex,
      showInChatSearchList,
      longPressTimer,
      messageInput,
      editingMessage,
      replyingToMessage,
      isInitialChatOpenSettling,
      pendingSelectionAnchor: () => pendingSelectionAnchor,
      timelineRenderBudget,
    },
    normalizeLocationPayload,
    handleLocationClick,
    handleCancelSend,
    handleCancelDownload,
    closeLocationModal,
    captureMessagesContainerMetrics,
    getOlderMessagesPrefetchThreshold,
    syncMessagesContainerMetrics,
    handleMessagesContainerResize,
    releaseInitialOpenBottomLockForUserScroll,
    captureSelectionAnchor,
    restorePendingSelectionAnchor,
    handleMessagesScroll,
    isMandatoryPinnedConversation,
    isConversationPinned,
    getNextLocalPinOrder,
    getComposerOverlayState,
    applyComposerOverlayAction,
    compareConversationActivity,
    isSameConversation,
    patchConversationState,
    getPinnedMessagePreview,
    isDeletableMessage,
    isPersistedMessageId,
    removeLocalOnlyMessage,
    normalizeMessageIds,
    normalizeMessageReactions,
    buildOptimisticMessageReactions,
    applyMessageReactionState,
    getAlbumMeta,
    getAlbumMessagesForMessage,
    getContextMenuMessageIds,
    buildForwardContent,
    prepareForwardBatch,
    formatTime,
    formatDateForSeparator,
    isUserOnline,
    handleScrollButtonClick,
    performSearch,
    toggleSearch,
    nextSearchResult,
    prevSearchResult,
    toggleSelection,
    handleToggleInChatList,
    handleSearchResultClick,
    openConversationFromRoute,
    handleNewChatSearch,
    openNewConversation,
    openGroupCreation,
    openChannelCreation,
    openAdminBroadcastModal,
    closeGroupManager,
    closeChannelManager,
    closeAdminBroadcastModal,
    startAlbumDownloadSelection,
    startAlbumForwardSelection,
    startAlbumShareSelection,
    isAlbumInDownloadSelection,
    handleAlbumDownloadItemToggle,
    handleGroupedItemSelection,
    clearMissingNamedRoomSelection,
    handleChannelManagerOpenChannel,
    handleChannelManagerConversationRefresh,
    openSelectedRoomManager,
    handleGroupCreated,
    handleGroupUpdated,
    handleGroupLeft,
    handleChannelLeft,
    handleConversationAction,
    hydrateRenderedMedia,
    openForwardModal,
    closeForwardModal,
    forwardSelectedMessages,
    handleSendVoice,
    handleSendLocation,
    handleRecoveryAction,
    handleRecoveryRealtimeUpdate,
    handleShareAlbum,
    handleSaveAlbum,
    saveMessageMediaToDevice,
    inferMediaMime,
    inferMediaFileName,
    ensureMessageBlobInFileCache,
    handleShareSelectedAlbumMessages,
    handleDownloadSelectedAlbumMessages,
    handleDeleteSelected,
    handleCopySelected,
    handleReplySelected,
    handleReplyMessage,
    handleEditMessage,
    handleForwardMessage,
    handleSeenListMessage,
    handleForwardSelectedAlbumMessages,
    handleAlbumReplyItem,
    handleAlbumForwardItem,
    handleAlbumDeleteItem,
    handleLightboxNavigate,
    handleLightboxReply,
    handleLightboxForward,
    handleLightboxShare,
    handleLightboxDelete,
    goBack,
    viewProfile,
    openPublicProfile,
    handleTypingForCurrentRoom,
    handleTouchStart,
    handleTouchMove,
    handleTouchEnd,
  },
})
</script>


<template>
  <ChatShell>
    <!-- Header - Telegram Style -->
    <ChatHeader
      :isSelectionMode="isSelectionMode"
      :selectedUserId="selectedUserId"
      :selectedUserName="selectedUserName"
      :selectedAvatarFileId="selectedAvatarFileId"
      :selectedChatRoleKind="selectedChatRoleKind"
      :selectedChatRoleLabel="selectedChatRoleLabel"
      :selectedAccountantOwnerLabel="selectedAccountantOwnerLabel"
      :selectedRoomKind="selectedRoomKind"
      :apiBaseUrl="apiBaseUrl"
      :targetUserStatus="selectedRoomStatusText"
      :activityStatusText="selectedConversationActivityText"
      :isTyping="isTyping"
      :totalUnread="totalUnread"
      :isSearchActive="isSearchActive"
      :searchQuery="searchQuery"
      :searchResults="searchResults"
      :currentSearchIndex="currentSearchIndex"
      :selectedMessagesCount="selectedMessages.length"
      :roomMemberCount="selectedRoomMemberCount"
      :isRoomMandatory="selectedRoomIsMandatory"
      :isRoomSystem="selectedRoomIsSystem"
      :canCreateGroup="canCreateGroup"
      :canCreateChannel="canCreateOptionalChannel"
      :canSendAdminBroadcast="canSendAdminBroadcast"
      @back="goBack"
      @view-profile="viewProfile"
      @toggle-search="toggleSearch"
      @search="(val: string) => { searchQuery = val; performSearch(); }"
      @result-click="handleSearchResultClick"
      @call="handleCall"
      @clear-selection="clearSelection"
      @manage-room="openSelectedRoomManager"
      @create-group="openGroupCreation"
      @create-channel="openChannelCreation"
      @admin-broadcast="openAdminBroadcastModal"
      :isDeleted="isSelectedUserDeleted"
    />

    <div
      v-if="selectedUserId && pinnedMessage"
      class="pinned-message-banner"
      :class="{ 'pinned-message-banner--split': isDesktopSplit }"
    >
      <button
        type="button"
        class="pinned-message-open"
        aria-label="نمایش پیام سنجاق‌شده"
        @click="handlePinnedBannerClick"
      >
        <span class="pinned-message-accent" aria-hidden="true"></span>
        <span class="pinned-message-copy">
          <span class="pinned-message-label">پیام سنجاق‌شده</span>
          <span class="pinned-message-meta">{{ pinnedMessageMetaText }}</span>
          <span class="pinned-message-preview">{{ getPinnedMessagePreview(pinnedMessage) }}</span>
        </span>
      </button>
      <button
        v-if="canManagePinnedMessages"
        class="pinned-message-dismiss"
        type="button"
        aria-label="برداشتن پیام سنجاق‌شده"
        @click.stop="handlePinnedBannerUnpin"
      >
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <line x1="18" y1="6" x2="6" y2="18"></line>
          <line x1="6" y1="6" x2="18" y2="18"></line>
        </svg>
      </button>
    </div>

    <!-- Loading -->
    <div v-if="isLoading" class="loading-state">
      <MessengerLoadingScreen
        mode="list"
        title="در حال بارگذاری…"
      />
    </div>

    <!-- Error -->
    <div v-else-if="error" class="error-state" role="alert">
      <p>{{ error }}</p>
      <button type="button" @click="error = ''; loadConversations()">تلاش مجدد</button>
    </div>

    <div v-else class="chat-workspace" :class="{ 'chat-workspace--split': isDesktopSplit }">
      <div v-if="!selectedUserId || isDesktopSplit" class="chat-workspace__sidebar">
        <ConversationListContainer
          :isSearchActive="isSearchActive"
          :selectedUserId="selectedUserId"
          :searchResults="searchResults"
          :searchQuery="searchQuery"
          :conversations="sortedConversations"
          :currentUserId="currentUserId"
          :typingUsers="typingUsers"
          :activityTextByConversation="activityTextByConversation"
          :apiBaseUrl="apiBaseUrl"
          :canStartNewConversation="canStartNewConversation"
          :desktopSplit="isDesktopSplit"
          @select-result="handleSearchResultClick"
          @select-conversation="selectConversation"
          @conversation-action="handleConversationAction"
          @new-conversation="openNewConversation"
        />
      </div>

      <div v-if="selectedUserId || isDesktopSplit" class="chat-workspace__main">
        <ChatRoomContainer
          :state="chatRoomContainerState"
          :handlers="chatRoomContainerHandlers"
        />
      </div>
    </div>

    <!-- New Conversation Search Modal (outside v-if/v-else chain so it's always available) -->
    <ChatNewConversationModal
      v-if="showNewChatModal || keepInactiveMessengerSurfacesMounted"
      :show="showNewChatModal"
      :canStartDirectChat="canStartNewConversation"
      :canCreateGroup="canCreateGroup"
      @close="showNewChatModal = false"
      @start-chat="handleNewChatSearch"
      @create-group="openGroupCreation"
    />

    <ChatGroupManagerModal
      v-if="showGroupManagerModal || keepInactiveMessengerSurfacesMounted"
      :show="showGroupManagerModal"
      :groupId="groupManagerChatId"
      :currentUserId="props.currentUserId"
      @close="closeGroupManager"
      @created="handleGroupCreated"
      @updated="handleGroupUpdated"
      @left="handleGroupLeft"
      @open-public-profile="openPublicProfile"
    />

    <div v-if="showChannelManagerModal" class="channel-manager-overlay">
      <div class="channel-manager-sheet">
        <CreateChannelView
          :apiBaseUrl="props.apiBaseUrl"
          :jwtToken="props.jwtToken"
          :currentUserId="props.currentUserId"
          :showCloseButton="true"
          :initialChannelId="channelManagerChatId"
          @close="closeChannelManager"
          @refresh-conversations="handleChannelManagerConversationRefresh"
          @open-channel="handleChannelManagerOpenChannel"
          @left="handleChannelLeft"
          @open-public-profile="openPublicProfile"
        />
      </div>
    </div>
    <AdminBroadcastModal
      v-if="showAdminBroadcastModal"
      @close="closeAdminBroadcastModal"
      @sent="void loadConversations()"
    />

    <div v-if="seenListModal.visible" class="seen-list-overlay" @click.self="closeSeenListModal">
      <section
        ref="seenListContainerRef"
        class="seen-list-sheet"
        role="dialog"
        aria-modal="true"
        :aria-labelledby="seenListTitleId"
        tabindex="-1"
      >
        <header class="seen-list-header">
          <button type="button" class="seen-list-close" @click="closeSeenListModal" aria-label="بستن بازدیدها">
            <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <line x1="18" y1="6" x2="6" y2="18"></line>
              <line x1="6" y1="6" x2="18" y2="18"></line>
            </svg>
          </button>
          <h2 :id="seenListTitleId">بازدیدها</h2>
        </header>

        <div v-if="seenListModal.isLoading" class="seen-list-state">در حال دریافت...</div>
        <div v-else-if="seenListModal.error" class="seen-list-state is-error">{{ seenListModal.error }}</div>
        <div v-else-if="seenListModal.members.length === 0" class="seen-list-state">هنوز کسی این پست را ندیده است</div>
        <div v-else class="seen-list-members">
          <div v-for="member in seenListModal.members" :key="member.user_id" class="seen-list-member">
            <div class="seen-list-avatar" aria-hidden="true">
              {{ getSeenMemberDisplayName(member).slice(0, 1) }}
            </div>
            <div class="seen-list-copy">
              <strong>
                <CustomerNameWithBadge
                  v-if="member.customer_management_name"
                  :name="getSeenMemberDisplayName(member)"
                  compact
                />
                <template v-else>{{ getSeenMemberDisplayName(member) }}</template>
              </strong>
              <span>{{ formatSeenAt(member.seen_at) }}</span>
            </div>
          </div>
        </div>
      </section>
    </div>
    </ChatShell>
</template>

<style scoped>
.chat-view {
  --messenger-desktop-sidebar-width: 340px;
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  bottom: 0;
  display: flex;
  flex-direction: column;
  padding-top: env(safe-area-inset-top, 0px);
  background-color: var(--messenger-surface-page, var(--md-sys-color-surface));
  color: var(--messenger-text-strong, var(--md-sys-color-on-surface));
  z-index: 100;
}

/* Single-pane (mobile / <1024px) workspace wrapper. */
.chat-workspace {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  position: relative;
}

.chat-workspace__sidebar,
.chat-workspace__main {
  flex: 1;
  min-height: 0;
  min-width: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  position: relative;
}

/* Desktop >=1024px 2-pane split: RTL sidebar (right) + conversation pane. */
@media (min-width: 1024px) {
  .chat-workspace--split {
    display: grid;
    grid-template-columns: var(--messenger-desktop-sidebar-width, 340px) minmax(0, 1fr);
    align-items: stretch;
  }

  .chat-workspace--split .chat-workspace__sidebar {
    border-inline-end: 1px solid var(--md-sys-color-outline-variant);
    overflow: hidden;
  }

  .chat-workspace--split .chat-workspace__main {
    min-width: 0;
  }

  .pinned-message-banner--split {
    left: auto;
    right: auto;
    inset-inline-start: calc(var(--messenger-desktop-sidebar-width, 340px) + 12px);
    inset-inline-end: 12px;
  }
}

.pinned-message-banner {
  position: absolute;
  top: calc(var(--messenger-header-height, 56px) + env(safe-area-inset-top, 0px) + 4px);
  left: 12px;
  right: 12px;
  z-index: 980;
  display: flex;
  align-items: center;
  padding: 10px 12px;
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: var(--md-sys-shape-corner-large);
  background: color-mix(in srgb, var(--md-sys-color-surface-container-low) 92%, transparent);
  box-shadow: var(--md-sys-elevation-level2);
  backdrop-filter: blur(18px);
  text-align: right;
}

.pinned-message-open {
  min-width: 0;
  min-height: 48px;
  flex: 1;
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 0;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: right;
  cursor: pointer;
}

.pinned-message-open:focus-visible,
.pinned-message-dismiss:focus-visible {
  outline: 3px solid color-mix(in srgb, var(--md-sys-color-primary) 44%, transparent);
  outline-offset: 2px;
}

.pinned-message-accent {
  width: 4px;
  align-self: stretch;
  border-radius: var(--md-sys-shape-corner-full);
  background: var(--md-sys-color-primary);
}

.pinned-message-copy {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
  flex: 1;
}

.pinned-message-label {
  color: var(--md-sys-color-primary);
  font-size: 0.72rem;
  font-weight: 900;
}

.pinned-message-meta {
  color: var(--md-sys-color-on-surface);
  font-size: 0.78rem;
  font-weight: 800;
}

.pinned-message-preview {
  color: var(--md-sys-color-on-surface-variant);
  font-size: 0.82rem;
  font-weight: 700;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.pinned-message-dismiss {
  width: 48px;
  height: 48px;
  flex: 0 0 48px;
  border: 0;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--md-sys-color-on-surface-variant);
  background: var(--md-sys-color-surface-container-high);
  cursor: pointer;
}

.channel-manager-overlay {
  position: fixed;
  inset: 0;
  z-index: 2200;
  background: var(--messenger-overlay-medium, color-mix(in srgb, var(--md-sys-color-scrim) 94%, transparent));
  backdrop-filter: blur(10px);
  display: flex;
  align-items: stretch;
  justify-content: center;
  padding: 0;
}

.channel-manager-sheet {
  width: min(100vw, 560px);
  height: 100dvh;
  overflow: hidden;
  background: var(--messenger-manager-shell-bg, var(--md-sys-color-surface));
}

.seen-list-overlay {
  position: fixed;
  inset: 0;
  z-index: 2300;
  display: flex;
  align-items: flex-end;
  justify-content: center;
  padding: 16px;
  background: var(--messenger-overlay-medium, color-mix(in srgb, var(--md-sys-color-scrim) 94%, transparent));
  backdrop-filter: blur(8px);
}

.seen-list-sheet {
  width: min(100%, 420px);
  max-height: min(72dvh, 560px);
  overflow: hidden;
  border-radius: var(--md-sys-shape-corner-extra-large);
  border: 1px solid var(--messenger-border-subtle, var(--md-sys-color-outline-variant));
  background: var(--messenger-panel-bg, var(--md-sys-color-surface-container-low));
  box-shadow: var(--messenger-shadow-panel, var(--md-sys-elevation-level3));
  direction: rtl;
}

.seen-list-header {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 14px 16px 10px;
  border-bottom: 1px solid var(--messenger-border-subtle, var(--md-sys-color-outline-variant));
}

.seen-list-header h2 {
  margin: 0;
  font-size: 16px;
  font-weight: 800;
  color: var(--messenger-text-strong, var(--md-sys-color-on-surface));
}

.seen-list-close {
  width: 48px;
  height: 48px;
  border: none;
  border-radius: 50%;
  background: var(--messenger-action-hover-bg, color-mix(in srgb, var(--md-sys-color-on-surface) 8%, transparent));
  color: var(--messenger-text-secondary, var(--md-sys-color-on-surface-variant));
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
}

.seen-list-members {
  max-height: calc(min(72dvh, 560px) - 61px);
  overflow-y: auto;
  padding: 6px 0;
}

.seen-list-member {
  display: flex;
  align-items: center;
  gap: 12px;
  min-height: 48px;
  padding: 10px 16px;
}

.seen-list-avatar {
  width: 40px;
  height: 40px;
  border-radius: 50%;
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  display: flex;
  align-items: center;
  justify-content: center;
  font-weight: 800;
  flex: 0 0 auto;
}

.seen-list-copy {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.seen-list-copy strong {
  font-size: 14px;
  color: var(--messenger-text-strong, var(--md-sys-color-on-surface));
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.seen-list-copy span {
  font-size: 11px;
  color: var(--messenger-text-secondary, var(--md-sys-color-on-surface-variant));
}

.seen-list-state {
  padding: 30px 18px;
  text-align: center;
  font-size: 13px;
  color: var(--messenger-text-secondary, var(--md-sys-color-on-surface-variant));
}

.seen-list-state.is-error {
  color: var(--md-sys-color-error);
}

@media (min-width: 700px) {
  .channel-manager-overlay {
    padding: 24px;
    align-items: center;
  }

  .channel-manager-sheet {
    height: min(94dvh, 920px);
    border-radius: var(--messenger-radius-sheet, var(--md-sys-shape-corner-large));
    box-shadow: var(--messenger-shadow-panel, var(--md-sys-elevation-level3));
  }

  .seen-list-overlay {
    align-items: center;
  }
}

.error-state p {
  margin: 0;
  color: var(--messenger-text-secondary, var(--md-sys-color-on-surface-variant));
  font-size: 15px;
  text-align: center;
}

.error-state button {
  margin-top: 12px;
  min-height: 48px;
  padding: 8px 16px;
  background: var(--md-sys-color-primary);
  color: var(--md-sys-color-on-primary);
  border: none;
  border-radius: var(--md-sys-shape-corner-medium);
  cursor: pointer;
}

.loading-state,
.error-state {
  flex: 1;
  padding-top: 60px;
  width: 100%;
  display: flex;
  flex-direction: column;
  justify-content: center;
  align-items: center;
}

@media (prefers-reduced-motion: reduce) {
  .pinned-message-banner,
  .seen-list-sheet,
  .chat-workspace {
    transition: none;
    animation: none;
  }
}
</style>
