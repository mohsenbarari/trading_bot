<template>
  <div
    class="message-wrapper"
    @click="handleWrapperClick($event)"
    @dragstart.prevent
    @selectstart.prevent
    @touchstart="handleWrapperTouchStart($event)"
    @touchmove="handleWrapperTouchMove($event)"
    @touchend="handleWrapperTouchEnd()"
    @touchcancel="handleWrapperTouchCancel()"
    @contextmenu.stop.prevent="handleWrapperContextMenu($event)"
  >
    <div 
      v-if="isSwiping" 
      class="swipe-reply-icon"
      :class="{ 
          'sent-side': isSent, 
          'received-side': !isSent,
          'visible': swipeVisualProgress > 0.08,
          'armed': isSwipeReplyArmed
      }"
    >
      <div class="reply-icon-wrapper" :style="getIconStyle()">
          <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <polyline points="9 14 4 9 9 4"></polyline>
              <path d="M20 20v-7a4 4 0 0 0-4-4H4"></path>
          </svg>
      </div>
    </div>
    
    <div 
      :id="'msg-' + msg.id"
      ref="messageBubbleRef"
      class="message-bubble"
      :class="[
        messageTypeClass,
        {
          'sent': isSent,
          'received': !isSent,
          'sending': isSending,
          'error': isError,
          'selected-message': isSelected,
          'album-bubble': props.isAlbum,
          'full-width-bubble': isFullWidthBubble,
          'management-message': props.isManagementMessage
        }
      ]"
      @touchstart="handleTouchStart($event)"
      @touchmove="handleTouchMove($event)"
      @touchend="handleTouchEnd()"
      @touchcancel="handleTouchCancel()"
      :style="getSwipeStyle()"
    >
      <button
        v-if="shouldShowGroupSender"
        type="button"
        class="group-sender-name"
        :class="{ 'is-clickable': canOpenSenderProfile }"
        :disabled="!canOpenSenderProfile"
        @click.stop="handleSenderProfileClick"
      >
        {{ groupSenderDisplayName }}
      </button>

      <ForwardedHeader
        v-if="msg.forwarded_from_name"
        :name="msg.forwarded_from_name"
        :canOpenProfile="canOpenForwardedProfile"
        :isSent="isSent"
        @open-profile="handleForwardedProfileClick"
      />
      
      <ReplyPreview
        v-if="msg.reply_to_message"
        :reply="msg.reply_to_message"
        :currentUserId="currentUserId"
        :selectedUserName="selectedUserName"
        :isSent="isSent"
        @scroll-to="$emit('scroll-to', $event)"
      />
      
      <template v-if="msg.message_type === 'text'">
        <TextMessageBubble :html="highlightedContent" @content-click="handleContentClick" />
      </template>
      
      <!-- Album -->
      <template v-if="props.isAlbum">
        <ChatAlbumLayout
          :items="albumLayoutItems"
          :currentUserId="currentUserId"
          :isDownloadSelectionMode="props.isAlbumDownloadMode"
          :selectedDownloadMessageIds="props.selectedAlbumDownloadMessageIds"
          @media-click="$emit('media-click', $event)"
          @download="$emit('download', $event)"
          @cancel-send="$emit('cancel-send', $event)"
          @cancel-download="$emit('cancel-download', $event)"
          @reply-item="$emit('reply-album-item', $event)"
          @forward-item="$emit('forward-album-item', $event)"
          @delete-item="$emit('delete-album-item', $event)"
          @toggle-download-item="$emit('toggle-album-download-item', $event)"
        />
        <p v-if="mediaCaption" class="media-caption" v-html="highlightedMediaCaption" @click="handleContentClick($event)"></p>
      </template>

      <!-- Media (Image/Video) -->
      <template v-else-if="msg.message_type === 'image' || msg.message_type === 'video'">
        <div class="msg-media-link" :style="mediaStyle">
          <button
            v-if="mediaRenderUrl && !mediaTransferState.isSendingBusy"
            type="button"
            class="media-open-surface"
            :aria-label="msg.message_type === 'video' ? 'نمایش ویدئو' : 'نمایش تصویر'"
            @click.stop="$emit('media-click', msg)"
          ></button>
          <button
            v-if="showMediaShare"
            type="button"
            class="media-share-btn"
            title="اشتراک‌گذاری"
            @click.stop="handleMediaShareClick($event)"
          >
            <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <circle cx="18" cy="5" r="3"></circle>
              <circle cx="6" cy="12" r="3"></circle>
              <circle cx="18" cy="19" r="3"></circle>
              <line x1="8.59" y1="13.51" x2="15.42" y2="17.49"></line>
              <line x1="15.41" y1="6.51" x2="8.59" y2="10.49"></line>
            </svg>
          </button>
          
          <!-- 1. Downloaded, Uploading, or Local Render -->
          <template v-if="mediaRenderUrl">
            <div class="absolute inset-0 w-full h-full flex items-center justify-center">
              <img v-if="msg.message_type === 'image'"
                    v-show="!mediaTransferState.isSendingBusy || thumbnail"
                    :data-media-msg-id="msg.id"
                   :src="mediaRenderUrl"
                  alt="تصویر" draggable="false" class="msg-media-content w-full h-full object-cover absolute inset-0 block" />
                   
              <div v-else-if="msg.message_type === 'video'" class="absolute inset-0 w-full h-full">
                  <video v-show="!mediaTransferState.isSendingBusy" :src="mediaRenderUrl" draggable="false"
                       class="w-full h-full object-cover absolute inset-0 block" autoplay muted loop playsinline></video>
                <div v-if="!mediaTransferState.isSendingBusy" class="video-play-indicator">
                  <svg viewBox="0 0 24 24" width="24" height="24" fill="white"><path d="M8 5v14l11-7z"/></svg>
                </div>
              </div>
              
              <!-- Overlay for uploading state -->
              <button v-if="mediaTransferState.isSendingBusy" type="button" aria-label="لغو ارسال رسانه" class="msg-media-overlay cancelable-overlay is-clickable" @click.stop="$emit('cancel-send', msg)">
                <div v-if="mediaUploadStatusText" class="telegram-size-badge" :style="{ direction: mediaTransferState.isProcessing ? 'rtl' : 'ltr' }">
                  <span>{{ mediaUploadStatusText }}</span>
                </div>
                <div class="progress-container cancelable media-upload-progress">
                  <svg class="progress-ring" viewBox="0 0 36 36">
                    <circle class="ring-bg" cx="18" cy="18" r="16"></circle>
                    <circle class="ring-fg" cx="18" cy="18" r="16" :stroke-dasharray="`${mediaTransferState.progress}, 100`"></circle>
                  </svg>
                  <div class="progress-cancel-icon">✕</div>
                </div>
              </button>
            </div>
          </template>
          
          <!-- 2. Needs Download State -->
          <template v-else>
            <div class="w-full h-full absolute inset-0 msg-media-overlay z-10" @click.stop>
              <button v-if="mediaTransferState.isDownloadingBusy" type="button" aria-label="لغو دریافت رسانه" class="progress-container cancelable progress-cancel-button" @click.stop="$emit('cancel-download', msg)">
                <svg class="progress-ring" viewBox="0 0 36 36">
                  <circle class="ring-bg" cx="18" cy="18" r="16"></circle>
                  <circle class="ring-fg" cx="18" cy="18" r="16" :stroke-dasharray="`${mediaTransferState.progress}, 100`"></circle>
                </svg>
                <div class="progress-cancel-icon">✕</div>
              </button>
              <button v-else type="button" class="download-btn" aria-label="دریافت رسانه" @click.stop="$emit('download', msg)">
                <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>
                  <polyline points="7 10 12 15 17 10"></polyline>
                  <line x1="12" y1="15" x2="12" y2="3"></line>
                </svg>
              </button>
              <span v-if="msg.message_type === 'video'" class="media-type-badge">
                <svg viewBox="0 0 24 24" width="12" height="12" fill="white" style="vertical-align: middle;"><path d="M8 5v14l11-7z"/></svg> 
                ویدئو
              </span>
            </div>
          </template>
        </div>
            <p v-if="mediaCaption" class="media-caption" v-html="highlightedMediaCaption" @click="handleContentClick($event)"></p>
      </template>
      
      <!-- Voice Message -->
      <template v-else-if="msg.message_type === 'voice'">
        <div class="msg-voice" :class="{ 'is-sent': isSent, 'is-loading': isVoiceLoading, 'is-error': isVoiceErrored }">
          <button
            type="button"
            class="voice-play-btn"
            :class="{ 'is-active': isPlaying }"
            :aria-label="isPlaying ? 'توقف پیام صوتی' : 'پخش پیام صوتی'"
            @click.stop="toggleVoice"
          >
            <svg v-if="!isPlaying" viewBox="0 0 24 24" width="24" height="24" fill="currentColor">
              <path d="M8 5v14l11-7z"/>
            </svg>
            <svg v-else viewBox="0 0 24 24" width="24" height="24" fill="currentColor">
              <path d="M6 19h4V5H6v14zm8-14v14h4V5h-4z"/>
            </svg>
          </button>
          
          <div class="voice-body">
            <div
              ref="waveformRef"
              class="voice-waveform"
              :class="{ 'is-interactive': Boolean(audioUrl) }"
              role="slider"
              tabindex="0"
              aria-label="موقعیت پخش پیام صوتی"
              aria-valuemin="0"
              aria-valuemax="100"
              :aria-valuenow="Math.round(voiceProgress * 100)"
              @click.stop="handleVoiceWaveformClick"
              @keydown.left.stop.prevent="seekVoiceBy(-0.05)"
              @keydown.right.stop.prevent="seekVoiceBy(0.05)"
            >
              <div class="voice-wave-bars" aria-hidden="true">
                <span
                  v-for="(barHeight, index) in voiceWaveBars"
                  :key="`${msg.id}-${index}`"
                  class="voice-wave-bar"
                  :class="{ 'is-played': index < playedVoiceBarCount }"
                  :style="{ height: `${barHeight}%` }"
                />
              </div>
            </div>
            <div class="voice-meta-row">
              <div class="voice-time">{{ formattedVoiceTime }}</div>
              <div v-if="isVoiceLoading" class="voice-state-dot is-loading" aria-hidden="true"></div>
              <div v-else-if="isVoiceErrored" class="voice-state-dot is-error" aria-hidden="true"></div>
            </div>
          </div>
          
          <button v-if="mediaTransferState.isSendingBusy" type="button" aria-label="لغو ارسال پیام صوتی" class="msg-voice-uploading" @click.stop="$emit('cancel-send', msg)">
            <span
              v-if="voiceUploadStatusText"
              class="voice-upload-status"
            >
              {{ voiceUploadStatusText }}
            </span>
            <svg class="progress-ring-small" viewBox="0 0 36 36">
              <circle class="ring-bg" cx="18" cy="18" r="16"></circle>
              <circle class="ring-fg" cx="18" cy="18" r="16" :stroke-dasharray="`${mediaTransferState.progress}, 100`"></circle>
            </svg>
            <div class="voice-cancel-icon">✕</div>
          </button>
          <button
            v-if="showMediaShare && !mediaTransferState.isSendingBusy"
            type="button"
            class="voice-share-btn"
            title="اشتراک‌گذاری"
            @click.stop="handleMediaShareClick($event)"
          >
            <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <circle cx="18" cy="5" r="3"></circle>
              <circle cx="6" cy="12" r="3"></circle>
              <circle cx="18" cy="19" r="3"></circle>
              <line x1="8.59" y1="13.51" x2="15.42" y2="17.49"></line>
              <line x1="15.41" y1="6.51" x2="8.59" y2="10.49"></line>
            </svg>
          </button>
        </div>
      </template>
      
      <!-- Sticker -->
      <template v-else-if="msg.message_type === 'sticker'">
        <div class="msg-sticker">{{ msg.content }}</div>
      </template>

      <!-- Location -->
      <template v-else-if="msg.message_type === 'location'">
        <button type="button" class="msg-location" aria-label="نمایش موقعیت مکانی" @click="$emit('location-click', msg)">
          <div v-if="mapSnapshotUrl" class="location-snapshot" :style="{ backgroundImage: `url(${mapSnapshotUrl})` }">
            <div class="location-pin">
              <svg viewBox="0 0 24 24" width="32" height="32" fill="var(--md-sys-color-error)">
                <path d="M12 2C8.13 2 5 5.13 5 9c0 5.25 7 13 7 13s7-7.75 7-13c0-3.87-3.13-7-7-7zm0 9.5c-1.38 0-2.5-1.12-2.5-2.5s1.12-2.5 2.5-2.5 2.5 1.12 2.5 2.5-1.12 2.5-2.5 2.5z"/>
              </svg>
            </div>
            <div class="location-label-overlay">📍 موقعیت مکانی</div>
          </div>
          <div v-else class="location-preview fallback">
            <svg viewBox="0 0 24 24" width="32" height="32" fill="var(--md-sys-color-error)">
              <path d="M12 2C8.13 2 5 5.13 5 9c0 5.25 7 13 7 13s7-7.75 7-13c0-3.87-3.13-7-7-7zm0 9.5c-1.38 0-2.5-1.12-2.5-2.5s1.12-2.5 2.5-2.5 2.5 1.12 2.5 2.5-1.12 2.5-2.5 2.5z"/>
            </svg>
            <span class="location-label">📍 موقعیت مکانی</span>
          </div>
        </button>
      </template>

      <!-- Document/File Message -->
      <template v-else-if="msg.message_type === 'document'">
        <div
          class="msg-document"
          :class="{ 'is-busy': isDocumentBusy }"
          @pointerdown.capture="handleDocumentPointerDown"
          @click.stop="handleDocumentOpenClick"
        >
          <button v-if="isDocumentBusy" type="button" aria-label="لغو انتقال فایل" class="doc-icon doc-uploading" @click.stop="handleDocumentBusyClick">
            <svg class="progress-ring-small" viewBox="0 0 36 36" style="width:36px;height:36px;">
              <circle class="ring-bg" cx="18" cy="18" r="16" stroke="color-mix(in srgb, var(--messenger-overlay-text, rgb(255 255 255)) 30%, transparent)" stroke-width="3" fill="none"></circle>
              <circle class="ring-fg" cx="18" cy="18" r="16" stroke="var(--messenger-overlay-text, rgb(255 255 255))" stroke-width="3" fill="none" :stroke-dasharray="`${docTransferProgress}, 100`" transform="rotate(-90 18 18)"></circle>
            </svg>
            <div class="doc-cancel-icon">✕</div>
          </button>
          <button
            v-else
            type="button"
            class="doc-open-surface"
            :aria-label="isDocumentCached ? 'باز کردن فایل' : 'دریافت فایل'"
            @click.stop="handleDocumentOpenClick"
          ></button>
          <div v-if="!isDocumentBusy" class="doc-icon" :class="docIconClass">
            <svg v-if="docExt === 'pdf'" viewBox="0 0 24 24" width="28" height="28" fill="currentColor"><path d="M20 2H8c-1.1 0-2 .9-2 2v12c0 1.1.9 2 2 2h12c1.1 0 2-.9 2-2V4c0-1.1-.9-2-2-2zm-8.5 7.5c0 .83-.67 1.5-1.5 1.5H9v2H7.5V7H10c.83 0 1.5.67 1.5 1.5v1zm5 2c0 .83-.67 1.5-1.5 1.5h-2.5V7H15c.83 0 1.5.67 1.5 1.5v3zm4-3H19v1h1.5V11H19v2h-1.5V7h3v1.5zM9 9.5h1v-1H9v1zM4 6H2v14c0 1.1.9 2 2 2h14v-2H4V6zm10 5.5h1v-3h-1v3z"/></svg>
            <svg v-else-if="docExt === 'zip' || docExt === 'rar'" viewBox="0 0 24 24" width="28" height="28" fill="currentColor"><path d="M20 6h-8l-2-2H4c-1.1 0-1.99.9-1.99 2L2 18c0 1.1.9 2 2 2h16c1.1 0 2-.9 2-2V8c0-1.1-.9-2-2-2zm-6 10h-4v-1h4v1zm0-2h-4v-1h4v1zm0-2h-4V9h4v3z"/></svg>
            <svg v-else viewBox="0 0 24 24" width="28" height="28" fill="currentColor"><path d="M14 2H6c-1.1 0-1.99.9-1.99 2L4 20c0 1.1.89 2 1.99 2H18c1.1 0 2-.9 2-2V8l-6-6zm2 16H8v-2h8v2zm0-4H8v-2h8v2zm-3-5V3.5L18.5 9H13z"/></svg>
            <span v-if="docExtensionLabel" class="doc-extension-badge">{{ docExtensionLabel }}</span>
          </div>
          <div class="doc-info">
            <div class="doc-name">{{ docDisplayName }}</div>
            <div class="doc-size">{{ docStatusText }}</div>
          </div>
          <div v-if="!isDocumentBusy && !isDocumentCached" class="doc-download-icon">
            <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>
              <polyline points="7 10 12 15 17 10"></polyline>
              <line x1="12" y1="15" x2="12" y2="3"></line>
            </svg>
          </div>
          <button
            v-if="showDocumentShare"
            type="button"
            class="doc-share-btn"
            title="اشتراک‌گذاری"
            @click.stop="handleDocumentShareClick($event)"
          >
            <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <circle cx="18" cy="5" r="3"></circle>
              <circle cx="6" cy="12" r="3"></circle>
              <circle cx="18" cy="19" r="3"></circle>
              <line x1="8.59" y1="13.51" x2="15.42" y2="17.49"></line>
              <line x1="15.41" y1="6.51" x2="8.59" y2="10.49"></line>
            </svg>
          </button>
        </div>
      </template>

      <div class="msg-meta">
        <span class="msg-time">
          {{ formattedTime }}
          <span v-if="msg.updated_at" class="edited-label">(ویرایش شده)</span>
        </span>
        <span v-if="isSent" class="msg-status">
          <!-- Sending -->
          <div v-if="isSending" class="sending-status-wrapper">
             <button v-if="!props.isAlbum" type="button" class="cancel-text-btn" aria-label="لغو ارسال" @click.stop="$emit('cancel-send', msg)">✕</button>
             <svg viewBox="0 0 24 24" class="icon-clock" width="16" height="16">
                 <path d="M12 2C6.5 2 2 6.5 2 12s4.5 10 10 10 10-4.5 10-10S17.5 2 12 2zm4.2 14.2L11 13V7h1.5v5.2l4.5 2.7-.8 1.3z" fill="currentColor"/>
             </svg>
          </div>
          <!-- Read -->
          <svg v-else-if="shouldShowReadReceipt" viewBox="0 0 24 24" class="icon-read" width="16" height="16">
            <path d="M18 7l-1.41-1.41-6.34 6.34 1.41 1.41L18 7zm4.24-1.41L11.66 16.17 7.48 12l-1.41 1.41L11.66 19l12-12-1.42-1.41zM.41 13.41L6 19l1.41-1.41L1.83 12 .41 13.41z"/>
          </svg>
          <!-- Unread -->
          <svg v-else viewBox="0 0 24 24" class="icon-unread" width="16" height="16">
            <path d="M9 16.17L4.83 12l-1.42 1.41L9 19 21 7l-1.41-1.41z"/>
          </svg>
        </span>
      </div>

      <div
        v-if="recoveryAction"
        class="mt-3 flex flex-wrap gap-2"
        :class="isSent ? 'justify-start' : 'justify-end'"
        data-context-ignore
        data-swipe-ignore
        @click.stop
      >
        <button
          v-if="recoveryAction.can_request_identity"
          type="button"
          class="px-3 py-1.5 rounded-full text-xs font-bold border border-amber-200 text-amber-700 bg-amber-50 hover:bg-amber-100 transition-colors"
          data-context-ignore
          data-swipe-ignore
          @click.stop="handleRecoveryActionClick('request_identity')"
        >
          درخواست مدرک
        </button>
        <button
          v-if="recoveryAction.can_reject"
          type="button"
          class="px-3 py-1.5 rounded-full text-xs font-bold border border-red-200 text-red-600 bg-red-50 hover:bg-red-100 transition-colors"
          data-context-ignore
          data-swipe-ignore
          @click.stop="handleRecoveryActionClick('reject')"
        >
          رد درخواست
        </button>
        <button
          v-if="recoveryAction.can_approve"
          type="button"
          class="px-3 py-1.5 rounded-full text-xs font-bold border border-emerald-200 text-emerald-700 bg-emerald-50 hover:bg-emerald-100 transition-colors"
          data-context-ignore
          data-swipe-ignore
          @click.stop="handleRecoveryActionClick('approve')"
        >
          تایید درخواست
        </button>
      </div>
    </div>

    <TransitionGroup
      v-if="groupedReactions.length > 0"
      tag="div"
      class="message-reactions"
      :class="{ sent: isSent, received: !isSent }"
      name="reaction-badge"
    >
      <button
        v-for="reaction in groupedReactions"
        :key="reaction.emoji"
        type="button"
        class="reaction-chip"
        :class="{ 'is-own': reaction.reactedByCurrentUser, 'has-count': reaction.count > 1 }"
        :aria-pressed="reaction.reactedByCurrentUser"
        data-context-ignore
        data-swipe-ignore
        @click.stop="handleReactionChipClick(reaction.emoji)"
      >
        <span class="reaction-emoji">{{ reaction.emoji }}</span>
        <span v-if="reaction.count > 1" class="reaction-count">{{ reaction.count }}</span>
      </button>
    </TransitionGroup>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted, watch, nextTick } from 'vue'
import { useAudioStore } from '../../stores/audio'
import type { Message, MessageReaction, RecoveryAction, UserMentionDetail } from '../../types/chat'
import ChatAlbumLayout from './ChatAlbumLayout.vue'
import ForwardedHeader from './messages/ForwardedHeader.vue'
import ReplyPreview from './messages/ReplyPreview.vue'
import TextMessageBubble from './messages/TextMessageBubble.vue'
import { resolveForwardedProfileTarget } from '../../utils/accountantChatIdentity'
import { getChatMessageTransferState } from '../../utils/chatMessageTransferState'
import { observeVisibility } from '../../utils/sharedVisibilityObserver'
import { MESSAGE_REACTION_ORDER } from '../../utils/messageReactions'
import {
  getMediaCaptionText,
  parseStructuredMessageContent as parseMessageContent,
} from '../../utils/chatMessagePreview'
import { resolveMessageMediaDimensions } from '../../utils/chatMediaDimensions'
import {
  handleFileClick as cachedFileClick,
  shareFile as cachedShareFile,
  ensureFileCached,
  canShareFiles,
  useChatFileHandler,
  prewarmFileCache,
  isFileCached,
  useFileCacheRegistry,
} from '../../composables/chat/useChatFileHandler'
import { formatIranTime } from '../../utils/iranTime'

const { downloadingFiles: cachedDownloadingFiles } = useChatFileHandler()
// Subscribe to the reactive cached-file registry so `isDocumentCached`
// re-evaluates whenever a file id is added to or removed from the cache.
const cachedFileRegistry = useFileCacheRegistry()
const supportsFileShare = canShareFiles()

const formatBytes = (bytes: number, decimals = 2) => {
  if (!+bytes) return "0 Bytes"
  const k = 1024
  const dm = decimals < 0 ? 0 : decimals
  const sizes = ["Bytes", "KB", "MB", "GB", "TB", "PB", "EB", "ZB", "YB"]
  const i = Math.floor(Math.log(bytes) / Math.log(k))
  return `${parseFloat((bytes / Math.pow(k, i)).toFixed(dm))} ${sizes[i]}`
}

const props = defineProps<{
  msg: any
  currentUserId: number | null
  selectedUserName: string
  selectedMessages: number[]
  imageCache: Record<string, string>
  isSelectionMode: boolean
  searchQuery?: string
  isManagementMessage?: boolean
  onLoad?: () => void
  isAlbum?: boolean
  albumItems?: any[]
  isAlbumDownloadMode?: boolean
  selectedAlbumDownloadMessageIds?: number[]
  roomKind?: 'direct' | 'group' | 'channel'
}>()

const emit = defineEmits<{
  (e: 'swipe-reply', msg: any): void
  (e: 'select', msg: any): void
  (e: 'context-menu', event: TouchEvent | MouseEvent, msg: any): void
  (e: 'click-message', event: Event, msg: any): void
  (e: 'scroll-to', msgId: number): void
  (e: 'media-click', msg: any): void
  (e: 'location-click', msg: any): void
  (e: 'download', msg: any): void
  (e: 'cancel-send', msg: any): void
  (e: 'cancel-download', msg: any): void
  (e: 'reply-album-item', msg: any): void
  (e: 'forward-album-item', msg: any): void
  (e: 'delete-album-item', msg: any): void
  (e: 'toggle-album-download-item', msg: any): void
  (e: 'toggle-reaction', payload: { msg: any, emoji: string }): void
  (e: 'recovery-action', payload: { action: 'approve' | 'reject' | 'request_identity'; recoveryId: string; msg: any; userId?: number | null }): void
  (e: 'open-public-profile', payload: { id: number; account_name: string; highlight_accountant_user_id?: number | null; highlight_accountant_relation_display_name?: string | null }): void
}>()

const audioStore = useAudioStore()

// --- Computed State ---
const isSent = computed(() => props.msg.sender_id === props.currentUserId)
const shouldShowReadReceipt = computed(() => props.roomKind !== 'group' && props.roomKind !== 'channel' && props.msg?.is_read === true)
const groupSenderDisplayName = computed(() => {
  const value = typeof props.msg.sender_name === 'string' ? props.msg.sender_name.trim() : ''
  if (value) return value
  const senderId = Number(props.msg.sender_id)
  return Number.isFinite(senderId) ? `کاربر ${senderId}` : 'کاربر'
})
const shouldShowGroupSender = computed(() => (
  props.roomKind === 'group'
  && !isSent.value
  && !props.isManagementMessage
  && Boolean(groupSenderDisplayName.value)
))
const canOpenSenderProfile = computed(() => (
  Number.isFinite(Number(props.msg.sender_profile_user_id))
  && Boolean(props.msg.sender_profile_account_name || props.msg.sender_name)
))
const isSending = computed(() => {
  if (props.msg.is_sending) return true
  if (props.msg.id >= 0 || props.msg.is_error) return false
  return props.msg.upload_handoff_pending !== true
})
const isError = computed(() => props.msg.is_error)
const isSelected = computed(() => props.selectedMessages.includes(props.msg.id))
const canOpenForwardedProfile = computed(() => {
  return resolveForwardedProfileTarget(props.msg) !== null
})
const recoveryAction = computed<RecoveryAction | null>(() => props.msg?.recovery_action || null)
const groupedReactions = computed(() => {
  if (props.msg.is_deleted || !Array.isArray(props.msg.reactions) || props.msg.reactions.length === 0) {
    return [] as Array<{ emoji: string, count: number, reactedByCurrentUser: boolean, sortOrder: number }>
  }

  const grouped = new Map<string, { emoji: string, count: number, reactedByCurrentUser: boolean, sortOrder: number }>()

  props.msg.reactions.forEach((reaction: MessageReaction) => {
    if (!reaction?.emoji || !Number.isFinite(Number(reaction?.user_id))) {
      return
    }

    const existing = grouped.get(reaction.emoji)
    const reactedByCurrentUser = Number(reaction.user_id) === Number(props.currentUserId)

    if (existing) {
      existing.count += 1
      existing.reactedByCurrentUser = existing.reactedByCurrentUser || reactedByCurrentUser
      return
    }

    grouped.set(reaction.emoji, {
      emoji: reaction.emoji,
      count: 1,
      reactedByCurrentUser,
      sortOrder: MESSAGE_REACTION_ORDER.get(reaction.emoji) ?? Number.MAX_SAFE_INTEGER,
    })
  })

  return Array.from(grouped.values()).sort((left, right) => {
    if (left.reactedByCurrentUser !== right.reactedByCurrentUser) {
      return left.reactedByCurrentUser ? -1 : 1
    }

    if (left.count !== right.count) {
      return right.count - left.count
    }

    return left.sortOrder - right.sortOrder
  })
})
const parsedContent = computed(() => parseMessageContent(props.msg.content))
const mediaFileId = computed(() => getFileId(props.msg.content, parsedContent.value))
const mediaCaption = computed(() => getMediaCaptionText(props.msg.message_type, props.msg.content, parsedContent.value))

const cachedUrl = computed(() => props.imageCache[mediaFileId.value] || '')
const mediaRenderUrl = computed(() => cachedUrl.value || props.msg.local_blob_url || '')
const thumbnail = computed(() => getImageThumbnail(props.msg.content, parsedContent.value))
const formattedTime = computed(() => formatTime(props.msg.created_at))
const SINGLE_MEDIA_MAX_WIDTH = 320
const SINGLE_MEDIA_MAX_HEIGHT = 420

function getBoundedSingleMediaBox(width: number, height: number) {
  if (!Number.isFinite(width) || !Number.isFinite(height) || width <= 0 || height <= 0) {
    return null
  }

  const scale = Math.min(
    SINGLE_MEDIA_MAX_WIDTH / width,
    SINGLE_MEDIA_MAX_HEIGHT / height,
    1,
  )

  return {
    width: Math.max(1, Math.round(width * scale)),
    height: Math.max(1, Math.round(height * scale)),
  }
}

const audioUrl = computed(() => {
  if (cachedUrl.value) return cachedUrl.value
  if (props.msg.local_blob_url) return props.msg.local_blob_url

  if (props.msg.message_type !== 'voice' || !mediaFileId.value) {
    return ''
  }

  const baseUrl = import.meta.env.VITE_API_BASE_URL || ''
  const token = localStorage.getItem('auth_token') || ''
  return token ? `${baseUrl}/api/chat/files/${mediaFileId.value}?token=${token}` : ''
})

const mediaStyle = computed(() => {
  const style: any = {
    cursor: 'pointer',
    position: 'relative',
    maxWidth: '100%',
    backgroundSize: 'contain',
    backgroundPosition: 'center',
    backgroundRepeat: 'no-repeat',
    // M3 inverse surface keeps media placeholders theme-agnostic.
    backgroundColor: 'var(--messenger-message-media-bg, var(--md-sys-color-inverse-surface))',
  }
  if (thumbnail.value) {
    style.backgroundImage = `url(${thumbnail.value})`
  }
  if (props.msg.message_type === 'image' || props.msg.message_type === 'video') {
    if (isSending.value) {
      style.aspectRatio = '1'
      style.minHeight = '200px'
      return style
    }

    const dimensions = resolveMessageMediaDimensions(props.msg, parsedContent.value)
    style.aspectRatio = dimensions.aspectRatioCss

    if (dimensions.width && dimensions.height) {
      const boundedBox = getBoundedSingleMediaBox(dimensions.width, dimensions.height)
      if (boundedBox) {
        style.width = `${boundedBox.width}px`
      } else {
        style.minHeight = '200px'
      }
    } else {
      style.width = '280px'
      style.minHeight = '200px'
    }
  }
  return style
})

// Location parsing
const locationData = computed(() => {
  return props.msg.message_type === 'location' ? parsedContent.value : null
})

const mapSnapshotUrl = computed(() => {
  if (locationData.value && locationData.value.snapshot_id) {
    const baseUrl = import.meta.env.VITE_API_BASE_URL || ''
    const token = localStorage.getItem('auth_token') || ''
    return `${baseUrl}/api/chat/files/${locationData.value.snapshot_id}?token=${token}`
  }
  return null
})

// Document computed properties
const docParsed = computed(() => {
  return props.msg.message_type === 'document' ? parsedContent.value : null
})
const docFileName = computed(() => docParsed.value?.file_name || 'فایل')
const docDisplayName = computed(() => docFileName.value || 'فایل')
const docFileSize = computed(() => {
  const size = docParsed.value?.size
  return size ? formatBytes(size) : ''
})
const docMimeType = computed(() => {
  return typeof docParsed.value?.mime_type === 'string' ? docParsed.value.mime_type : ''
})
const docExt = computed(() => {
  const name = docFileName.value
  const parts = name.split('.')
  return parts.length > 1 ? parts.pop()?.toLowerCase() || '' : ''
})
const docExtensionLabel = computed(() => {
  if (docExt.value) return docExt.value.slice(0, 4).toUpperCase()
  const mimeSubtype = docMimeType.value.split('/')[1] || ''
  return mimeSubtype ? mimeSubtype.slice(0, 4).toUpperCase() : ''
})
const docIconClass = computed(() => {
  const ext = docExt.value
  if (ext === 'pdf') return 'doc-pdf'
  if (ext === 'zip' || ext === 'rar' || ext === '7z') return 'doc-archive'
  if (ext === 'xls' || ext === 'xlsx' || ext === 'csv') return 'doc-excel'
  if (ext === 'doc' || ext === 'docx') return 'doc-word'
  return 'doc-generic'
})
const docFileId = computed(() => {
  const value = docParsed.value?.file_id
  return typeof value === 'string' && value ? value : null
})
const docFileUrl = computed(() => {
  const fileId = docFileId.value
  if (!fileId) return ''
  const baseUrl = import.meta.env.VITE_API_BASE_URL || ''
  const token = localStorage.getItem('auth_token') || ''
  return `${baseUrl}/api/chat/files/${fileId}?token=${token}`
})
const documentIntentBusy = ref(false)
let documentIntentBusyTimer: number | null = null
const isCachedDownloading = computed(() => Boolean(
  documentIntentBusy.value
  || (docFileId.value && cachedDownloadingFiles[docFileId.value!]),
))
const documentTransferState = computed(() => getChatMessageTransferState({
  isSending: props.msg.is_sending,
  isDownloading: props.msg.is_downloading,
  uploadProgress: props.msg.upload_progress,
  downloadProgress: props.msg.download_progress,
  cachedDownloadBusy: isCachedDownloading.value,
}))
const isDocumentBusy = computed(() => documentTransferState.value.isBusy)
const docTransferProgress = computed(() => documentTransferState.value.progress)
const showDocumentShare = computed(() => supportsFileShare && !isDocumentBusy.value)
const hasDocumentLocalBlobUrl = computed(() => {
  return typeof props.msg.local_blob_url === 'string' && props.msg.local_blob_url.length > 0
})
const isDocumentCached = computed(() => {
  const id = docFileId.value
  if (hasDocumentLocalBlobUrl.value) return true
  if (!id) return false
  // Touch the reactive registry so this computed re-runs on cache changes.
  void cachedFileRegistry[id]
  return isFileCached(id)
})

function clearDocumentIntentBusy() {
  if (documentIntentBusyTimer !== null) {
    window.clearTimeout(documentIntentBusyTimer)
    documentIntentBusyTimer = null
  }
  documentIntentBusy.value = false
}

function beginDocumentIntentBusy() {
  if (documentIntentBusyTimer !== null) {
    window.clearTimeout(documentIntentBusyTimer)
  }
  documentIntentBusy.value = true
  documentIntentBusyTimer = window.setTimeout(() => {
    documentIntentBusy.value = false
    documentIntentBusyTimer = null
  }, 1200) as unknown as number
}

function canPrimeDocumentIntentBusy() {
  if (documentTransferState.value.cancelAction !== null) return false
  if (!docFileId.value || !docFileUrl.value) return false
  if (hasDocumentLocalBlobUrl.value || isDocumentCached.value) return false
  return true
}

function handleDocumentPointerDown(event: PointerEvent) {
  if (event.button !== 0) return
  if (!canPrimeDocumentIntentBusy()) return
  if (event.currentTarget instanceof HTMLElement) {
    event.currentTarget.classList.add('is-busy')
  }
  beginDocumentIntentBusy()
}

function emitDocumentDownloadSoon() {
  window.setTimeout(() => {
    emit('download', props.msg)
  }, 0)
}

function handleDocumentBusyClick() {
  if (documentTransferState.value.cancelAction === 'send') {
    emit('cancel-send', props.msg)
    return
  }

  if (documentTransferState.value.cancelAction === 'download') {
    emit('cancel-download', props.msg)
  }
  // Cached fetches are short-lived and intentionally non-cancellable.
}

async function handleDocumentOpenClick() {
  if (documentTransferState.value.cancelAction !== null) return
  const fileId = docFileId.value
  const url = docFileUrl.value
  if (!fileId || !url) {
    // Fallback to legacy emit-based download flow when file_id is missing.
    emit('download', props.msg)
    return
  }
  if (hasDocumentLocalBlobUrl.value) {
    emit('download', props.msg)
    return
  }
  if (!isDocumentCached.value) {
    if (!documentIntentBusy.value) {
      beginDocumentIntentBusy()
    }
    emitDocumentDownloadSoon()
    return
  }
  beginDocumentIntentBusy()
  await nextTick()
  try {
    await cachedFileClick(fileId, url, docFileName.value)
  } catch {
    // Fallback to legacy download path on any failure (network, quota, etc.).
    emit('download', props.msg)
  } finally {
    clearDocumentIntentBusy()
  }
}

async function handleDocumentShareClick(event: Event) {
  event.stopPropagation()
  const fileId = docFileId.value
  if (!fileId) return
  // Share button MUST only ever open the OS share sheet, never trigger a
  // device download. If the platform's share API rejects (e.g. Samsung
  // Chrome PWA NotAllowedError on xlsx/heic) we surface a brief toast so
  // the user gets feedback instead of a silent no-op.
  const shared = await cachedShareFile(fileId, docFileName.value, docMimeType.value, docFileUrl.value)
  if (shared) return
  showShareUnavailableToast()
}

function showShareUnavailableToast() {
  // Lightweight inline toast — avoids pulling in a global toast library.
  const existing = document.getElementById('chat-file-share-toast')
  if (existing) { try { existing.remove() } catch { /* noop */ } }
  const toast = document.createElement('div')
  toast.id = 'chat-file-share-toast'
  toast.textContent = 'اشتراک‌گذاری این فایل در این مرورگر پشتیبانی نمی‌شود'
  toast.style.cssText = [
    'position:fixed', 'left:50%', 'bottom:90px', 'transform:translateX(-50%)',
    'background:var(--md-sys-color-inverse-surface)',
    'color:var(--md-sys-color-inverse-on-surface)',
    'padding:10px 16px',
    'border-radius:10px', 'font-size:13px', 'z-index:2147483600',
    'max-width:88vw', 'text-align:center', 'box-shadow:var(--md-sys-elevation-level3)',
    'direction:rtl', 'font-family:inherit', 'pointer-events:none',
    'transition:opacity .25s ease', 'opacity:1',
  ].join(';')
  document.body.appendChild(toast)
  setTimeout(() => { toast.style.opacity = '0' }, 2200)
  setTimeout(() => { try { toast.remove() } catch { /* noop */ } }, 2600)
}

// --- Media (image/video/voice) share + cache integration ---
//
// Media bubbles may already expose a resolved local blob URL while the
// canonical file still lives behind the authenticated download URL. Route
// both sources through the shared file-handler authority so components do not
// maintain their own cache/fallback logic.

function getMediaMimeFallback(): string {
  const t = props.msg.message_type
  if (t === 'image') {
    const ext = (parsedContent.value?.file_name as string || '').split('.').pop()?.toLowerCase() || ''
    if (ext === 'png') return 'image/png'
    if (ext === 'gif') return 'image/gif'
    if (ext === 'webp') return 'image/webp'
    if (ext === 'heic' || ext === 'heif') return 'image/' + ext
    return 'image/jpeg'
  }
  if (t === 'video') return 'video/mp4'
  if (t === 'voice') return 'audio/webm'
  return 'application/octet-stream'
}

function getMediaFileNameFallback(): string {
  const provided = parsedContent.value?.file_name
  if (typeof provided === 'string' && provided.trim()) return provided
  const id = mediaFileId.value || `media-${props.msg.id}`
  const t = props.msg.message_type
  if (t === 'image') return `image-${id}.jpg`
  if (t === 'video') return `video-${id}.mp4`
  if (t === 'voice') return `voice-${id}.webm`
  return `file-${id}`
}

function getMediaApiUrl(): string {
  if (!mediaFileId.value) return ''
  const baseUrl = import.meta.env.VITE_API_BASE_URL || ''
  const token = localStorage.getItem('auth_token') || ''
  if (!token) return ''
  return `${baseUrl}/api/chat/files/${mediaFileId.value}?token=${token}`
}

async function ensureMediaInFileCache(): Promise<boolean> {
  const fileId = mediaFileId.value
  if (!fileId) return false
  if (isFileCached(fileId)) return true
  try {
    return Boolean(await ensureFileCached(fileId, getMediaFileNameFallback(), {
      mimeType: getMediaMimeFallback(),
      localUrl: props.imageCache[fileId] || props.msg.local_blob_url || undefined,
      fileUrl: getMediaApiUrl() || undefined,
    }))
  } catch {
    return false
  }
}

const isMediaMessage = computed(() =>
  props.msg.message_type === 'image' ||
  props.msg.message_type === 'video' ||
  props.msg.message_type === 'voice',
)

const mediaTransferState = computed(() => getChatMessageTransferState({
  isSending: props.msg.is_sending,
  isDownloading: props.msg.is_downloading,
  uploadProgress: props.msg.upload_progress,
  downloadProgress: props.msg.download_progress,
}))

const mediaUploadStatusText = computed(() => {
  if (!mediaTransferState.value.isSendingBusy) return ''
  if (mediaTransferState.value.isProcessing) return 'در حال پردازش...'

  const uploadTotal = Number(props.msg.upload_total || 0)
  if (uploadTotal > 0) {
    return `${formatBytes(props.msg.upload_loaded || 0)} / ${formatBytes(uploadTotal)}`
  }

  return ''
})

const voiceUploadStatusText = computed(() => {
  if (props.msg.message_type !== 'voice') return ''
  return mediaUploadStatusText.value
})

const messageTypeClass = computed(() => `type-${String(props.msg.message_type || 'unknown').replace(/[^a-z0-9_-]/gi, '-')}`)

const isFullWidthBubble = computed(() => (
  !props.isAlbum
  && props.msg.message_type === 'system'
))

const showMediaShare = computed(() => (
  supportsFileShare &&
  isMediaMessage.value &&
  !mediaTransferState.value.isSendingBusy &&
  !props.msg.is_error &&
  Boolean(mediaFileId.value)
))

async function handleMediaShareClick(event: Event) {
  event.stopPropagation()
  const fileId = mediaFileId.value
  if (!fileId) return
  // Make sure the unified file cache has the blob (no double download).
  const ok = await ensureMediaInFileCache()
  if (!ok) {
    showShareUnavailableToast()
    return
  }
  const shared = await cachedShareFile(
    fileId,
    getMediaFileNameFallback(),
    getMediaMimeFallback(),
    getMediaApiUrl(),
  )
  if (!shared) showShareUnavailableToast()
}

const docStatusText = computed(() => {
  if (documentTransferState.value.isProcessing) {
    return 'در حال پردازش...'
  }
  if (documentTransferState.value.kind === 'uploading') {
    return `${formatBytes(props.msg.upload_loaded || 0)} / ${formatBytes(props.msg.upload_total || docParsed.value?.size || 0)}`
  }
  if (documentTransferState.value.kind === 'downloading') {
    return `در حال دانلود... ${documentTransferState.value.progress}%`
  }
  if (documentTransferState.value.kind === 'cached-download') {
    return 'در حال آماده‌سازی...'
  }

  const parts = [] as string[]
  if (docFileSize.value) parts.push(docFileSize.value)
  if (docMimeType.value && !docExt.value) parts.push(docMimeType.value)
  return parts.join(' • ') || 'فایل'
})

// Voice State
const messageBubbleRef = ref<HTMLElement | null>(null)
const waveformRef = ref<HTMLElement | null>(null)
let voiceAudioElement: HTMLAudioElement | null = null
let unobserveVisibility: (() => void) | null = null
const hasTriggeredDeferredLoad = ref(false)
const isPlaying = ref(false)
const isVoiceLoading = ref(false)
const isVoiceErrored = ref(false)
const voiceDuration = ref(0)
const voiceCurrentTime = ref(0)

function clampNumber(value: number, min: number, max: number) {
  return Math.min(max, Math.max(min, value))
}

function buildVoiceWaveBars(seedSource: string, count = 40) {
  let seed = 0
  for (let index = 0; index < seedSource.length; index += 1) {
    seed = ((seed * 31) + seedSource.charCodeAt(index)) >>> 0
  }
  if (!seed) seed = 0x9e3779b9

  const bars: number[] = []
  let previous = 0.45

  for (let index = 0; index < count; index += 1) {
    seed = (seed * 1664525 + 1013904223) >>> 0
    const random = seed / 0xffffffff
    const envelope = 0.42 + Math.sin((index / Math.max(1, count - 1)) * Math.PI) * 0.26
    const jitter = (random - 0.5) * 0.35
    const next = clampNumber((previous * 0.42) + ((envelope + jitter) * 0.58), 0.15, 1)
    bars.push(Math.round((0.22 + next * 0.78) * 100))
    previous = next
  }

  return bars
}

function normalizeComparableUrl(url: string) {
  try {
    return new URL(url, window.location.href).href
  } catch {
    return url
  }
}

function teardownVoiceAudio() {
  if (!voiceAudioElement) return

  voiceAudioElement.pause()
  voiceAudioElement.removeEventListener('loadedmetadata', handleVoiceLoadedMetadata)
  voiceAudioElement.removeEventListener('timeupdate', handleVoiceTimeUpdate)
  voiceAudioElement.removeEventListener('waiting', handleVoiceWaiting)
  voiceAudioElement.removeEventListener('canplay', handleVoiceCanPlay)
  voiceAudioElement.removeEventListener('play', handleVoicePlay)
  voiceAudioElement.removeEventListener('pause', handleVoicePause)
  voiceAudioElement.removeEventListener('ended', handleVoiceEnded)
  voiceAudioElement.removeEventListener('error', handleVoiceError)
  voiceAudioElement.src = ''
  voiceAudioElement.load()
  voiceAudioElement = null
}

function handleVoiceLoadedMetadata() {
  if (!voiceAudioElement) return
  if (Number.isFinite(voiceAudioElement.duration) && voiceAudioElement.duration > 0) {
    voiceDuration.value = voiceAudioElement.duration
  }
  isVoiceLoading.value = false
  isVoiceErrored.value = false
}

function handleVoiceTimeUpdate() {
  if (!voiceAudioElement) return
  voiceCurrentTime.value = voiceAudioElement.currentTime || 0
  if (Number.isFinite(voiceAudioElement.duration) && voiceAudioElement.duration > 0) {
    voiceDuration.value = voiceAudioElement.duration
  }
}

function handleVoiceWaiting() {
  if (isPlaying.value) {
    isVoiceLoading.value = true
  }
}

function handleVoiceCanPlay() {
  isVoiceLoading.value = false
}

function handleVoicePlay() {
  isPlaying.value = true
  isVoiceLoading.value = false
  isVoiceErrored.value = false
}

function handleVoicePause() {
  isPlaying.value = false
  isVoiceLoading.value = false
}

function handleVoiceEnded() {
  isPlaying.value = false
  isVoiceLoading.value = false
  voiceCurrentTime.value = 0
  if (voiceAudioElement) {
    voiceAudioElement.currentTime = 0
  }
  if (audioStore.currentPlayingId === props.msg.id) {
    audioStore.setCurrentPlaying(null)
  }
}

function handleVoiceError() {
  isPlaying.value = false
  isVoiceLoading.value = false
  isVoiceErrored.value = true
  if (audioStore.currentPlayingId === props.msg.id) {
    audioStore.setCurrentPlaying(null)
  }
}

function ensureVoiceAudio() {
  if (props.msg.message_type !== 'voice' || !audioUrl.value) {
    return null
  }

  const nextUrl = normalizeComparableUrl(audioUrl.value)
  if (voiceAudioElement && normalizeComparableUrl(voiceAudioElement.src) === nextUrl) {
    return voiceAudioElement
  }

  teardownVoiceAudio()

  const audio = new Audio(audioUrl.value)
  audio.preload = 'metadata'
  audio.addEventListener('loadedmetadata', handleVoiceLoadedMetadata)
  audio.addEventListener('timeupdate', handleVoiceTimeUpdate)
  audio.addEventListener('waiting', handleVoiceWaiting)
  audio.addEventListener('canplay', handleVoiceCanPlay)
  audio.addEventListener('play', handleVoicePlay)
  audio.addEventListener('pause', handleVoicePause)
  audio.addEventListener('ended', handleVoiceEnded)
  audio.addEventListener('error', handleVoiceError)
  voiceAudioElement = audio
  return audio
}

const shouldDeferMediaHydration = computed(() => {
  return Boolean(props.onLoad) && (
    props.isAlbum ||
    props.msg.message_type === 'image' ||
    props.msg.message_type === 'video'
  )
})

function cleanupVisibilityObserver() {
  if (unobserveVisibility) {
    unobserveVisibility()
    unobserveVisibility = null
  }
}

function triggerDeferredLoad() {
  if (hasTriggeredDeferredLoad.value || !props.onLoad) return
  hasTriggeredDeferredLoad.value = true
  props.onLoad()
  cleanupVisibilityObserver()
}

function setupDeferredMediaHydration() {
  if (!shouldDeferMediaHydration.value) return

  const target = messageBubbleRef.value
  if (!target) {
    triggerDeferredLoad()
    return
  }

  // Shared singleton observer (see utils/sharedVisibilityObserver.ts).
  // Replaces the previous per-component IntersectionObserver so a chat
  // with many media messages only maintains one intersection pipeline
  // instead of N.
  unobserveVisibility = observeVisibility(target, () => {
    triggerDeferredLoad()
  })
}

onMounted(() => {
  setupDeferredMediaHydration()

  if (props.msg.message_type === 'voice' && parsedContent.value?.durationMs) {
    voiceDuration.value = parsedContent.value.durationMs / 1000
  }

  // Pre-warm the synchronous file cache for document messages so the user's
  // first tap can call navigator.share() inside the click handler without
  // first awaiting an IndexedDB read (which would consume the transient
  // user-activation token on Android Chrome HTTPS).
  if (props.msg.message_type === 'document' && docFileId.value) {
    prewarmFileCache(docFileId.value)
  }
  // Media share/open already routes through ensureMediaInFileCache(), which
  // remains async by design. Pre-warming every mounted media bubble would add
  // eager IndexedDB work for off-screen rows without preserving a synchronous
  // first-tap share path the way document bubbles need.
})

watch(audioUrl, (newUrl, oldUrl) => {
  if (props.msg.message_type !== 'voice' || newUrl === oldUrl) return

  teardownVoiceAudio()
  isPlaying.value = false
  isVoiceLoading.value = false
  isVoiceErrored.value = false
  voiceCurrentTime.value = 0
})

onUnmounted(() => {
  cleanupVisibilityObserver()
  teardownVoiceAudio()
  clearDocumentIntentBusy()
})

const voiceWaveBars = computed(() => {
  if (props.msg.message_type !== 'voice') return []
  return buildVoiceWaveBars(`${mediaFileId.value}:${Math.round(voiceDuration.value || 0)}:${props.msg.id}`)
})

const voiceProgress = computed(() => {
  if (!voiceDuration.value) return 0
  return clampNumber(voiceCurrentTime.value / voiceDuration.value, 0, 1)
})

const playedVoiceBarCount = computed(() => {
  return Math.round(voiceWaveBars.value.length * voiceProgress.value)
})

const formattedVoiceTime = computed(() => {
  const hasPlaybackPosition = voiceCurrentTime.value > 0 && voiceCurrentTime.value < (voiceDuration.value || Infinity)
  const time = hasPlaybackPosition ? voiceCurrentTime.value : (voiceDuration.value || 0)
  const mins = Math.floor(time / 60)
  const secs = Math.floor(time % 60)
  return `${mins}:${secs.toString().padStart(2, '0')}`
})

// Stop playing if global state changes to another message
watch(() => audioStore.currentPlayingId, (newId) => {
  if (newId !== props.msg.id && isPlaying.value && voiceAudioElement) {
    voiceAudioElement.pause()
  }
})

const toggleVoice = async () => {
  if (isPlaying.value) {
    voiceAudioElement?.pause()
    audioStore.setCurrentPlaying(null)
  } else {
    const audio = ensureVoiceAudio()
    if (!audio) return

    if (voiceDuration.value > 0 && voiceCurrentTime.value >= voiceDuration.value - 0.05) {
      audio.currentTime = 0
      voiceCurrentTime.value = 0
    }

    isVoiceLoading.value = true
    isVoiceErrored.value = false
    audioStore.setCurrentPlaying(props.msg.id)
    try {
      await audio.play()
    } catch (error) {
      isVoiceLoading.value = false
      isVoiceErrored.value = true
      isPlaying.value = false
      audioStore.setCurrentPlaying(null)
      console.warn('Voice playback failed:', error)
    }
  }
}

function handleVoiceWaveformClick(event: MouseEvent) {
  if (!waveformRef.value || !audioUrl.value) {
    void toggleVoice()
    return
  }

  const rect = waveformRef.value.getBoundingClientRect()
  if (!rect.width) return

  const nextRatio = clampNumber((event.clientX - rect.left) / rect.width, 0, 1)
  const audio = ensureVoiceAudio()
  if (!audio || !voiceDuration.value) {
    void toggleVoice()
    return
  }

  const nextTime = nextRatio * voiceDuration.value
  if (audio.readyState >= 1) {
    audio.currentTime = nextTime
  } else {
    audio.addEventListener('loadedmetadata', () => {
      if (voiceAudioElement) {
        voiceAudioElement.currentTime = nextTime
      }
    }, { once: true })
  }
  voiceCurrentTime.value = nextTime

  if (!isPlaying.value) {
    void toggleVoice()
  }
}

function seekVoiceBy(deltaRatio: number) {
  const audio = ensureVoiceAudio()
  if (!audio || !voiceDuration.value) {
    void toggleVoice()
    return
  }
  const nextTime = clampNumber(
    voiceCurrentTime.value + voiceDuration.value * deltaRatio,
    0,
    voiceDuration.value,
  )
  audio.currentTime = nextTime
  voiceCurrentTime.value = nextTime
}

function escapeHtml(unsafe: string) {
  return (unsafe || '').replace(/[&<"'>]/g, function (m) {
    switch (m) {
      case '&': return '&amp;';
      case '<': return '&lt;';
      case '>': return '&gt;';
      case '"': return '&quot;';
      case "'": return '&#039;';
      default: return m;
    }
  });
}

function highlightText(content: string) {
  let escaped = escapeHtml(content)

  if (props.searchQuery) {
    const escapedQuery = props.searchQuery.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
    const regex = new RegExp(`(${escapedQuery})`, 'gi')
    escaped = escaped.replace(regex, '<mark class="in-bubble-highlight">$1</mark>')
  }

  const mentionDetails = Array.isArray(props.msg.mention_details)
    ? props.msg.mention_details
    : []
  
  const mentionMap = new Map<string, number>()
  mentionDetails.forEach((detail: UserMentionDetail) => {
    if (detail.account_name) {
      mentionMap.set(detail.account_name.trim().toLowerCase(), detail.user_id)
    }
  })

  const ownMentionAccountNames = new Set(
    mentionDetails
      .filter((detail: UserMentionDetail) => Number(detail.user_id) === props.currentUserId)
      .map((detail: UserMentionDetail) => detail.account_name?.trim().toLowerCase())
      .filter((accountName: string | undefined): accountName is string => Boolean(accountName))
  )

  // Parse and highlight recognized mentions only
  escaped = escaped.replace(/@([a-zA-Z0-9_\u0600-\u06FF]+)/g, (match, username) => {
    const lowerUser = username.toLowerCase()
    if (lowerUser === 'all') {
      if (!props.msg.mention_all) return match
      return `<span class="message-mention own-mention">${match}</span>`
    }

    const userId = mentionMap.get(lowerUser)
    if (userId === undefined) {
      return match
    }

    const isOwnMention = ownMentionAccountNames.has(lowerUser)
    const attr = `data-mention-user-id="${userId}"`

    if (isOwnMention) {
      return `<span class="message-mention own-mention clickable" ${attr}>${match}</span>`
    } else {
      return `<span class="message-mention clickable" ${attr}>${match}</span>`
    }
  })

  return escaped
}

const highlightedContent = computed(() => {
  return highlightText(props.msg.content || '')
})

const highlightedMediaCaption = computed(() => highlightText(mediaCaption.value))

const albumLayoutItems = computed(() => {
  return (props.albumItems || []).map((message: any) => {
    const parsedItemContent = parseMessageContent(message.content)
    const dimensions = resolveMessageMediaDimensions(message, parsedItemContent)
    const fileId = getFileId(message.content, parsedItemContent)
    const cachedMediaUrl = fileId ? props.imageCache[fileId] : ''
    const resolvedMediaUrl = cachedMediaUrl || message.local_blob_url || ''
    const previewUrl = parsedItemContent?.thumbnail || ''

    return {
      msg: message,
      url: resolvedMediaUrl || previewUrl,
      previewUrl,
      hasResolvedMedia: Boolean(resolvedMediaUrl),
      type: message.message_type,
      width: dimensions.width ?? undefined,
      height: dimensions.height ?? undefined,
      aspectRatio: dimensions.aspectRatio,
    }
  })
})

// --- Touch & Swipe State ---
const SWIPE_AXIS_LOCK_DISTANCE = 14
const SWIPE_ACTIVATION_DISTANCE = 12
const SWIPE_DIRECTION_BIAS = 1.35
const SWIPE_TRIGGER_DISTANCE = 72
const SWIPE_MAX_TRANSLATE = 72
const SWIPE_RESISTANCE = 0.52
const touchStartX = ref(0)
const touchStartY = ref(0)
const touchCurrentX = ref(0)
const touchCurrentY = ref(0)
const isTouchTracking = ref(false)
const swipeAxis = ref<'horizontal' | 'vertical' | null>(null)
const swipeOffsetX = ref(0)
const longPressTimer = ref<number | null>(null)
const contextTouchStart = ref<{ x: number; y: number } | null>(null)
const suppressContextClickUntil = ref(0)

const isSwiping = computed(() => Math.abs(swipeOffsetX.value) > 0)
const swipeDistance = computed(() => Math.abs(swipeOffsetX.value))
const swipeVisualProgress = computed(() => Math.min(swipeDistance.value / SWIPE_TRIGGER_DISTANCE, 1))
const isSwipeReplyArmed = computed(() => swipeAxis.value === 'horizontal' && swipeDistance.value >= SWIPE_TRIGGER_DISTANCE)

const CLICK_CONTEXT_IGNORE_TARGET_SELECTOR = [
  '[data-context-ignore]',
  '.message-reactions',
  '.reaction-chip',
  '.msg-media-link',
  '.msg-location',
  '.msg-document',
  '.reply-context',
  '.voice-play-btn',
  '.voice-waveform',
  '.download-btn',
  '.cancel-text-btn',
  '.cancelable-overlay',
  '.msg-voice-uploading',
  '.doc-icon',
  '.doc-download-icon',
  '.album-layout',
  '.album-item',
  'button',
  'a',
  'input',
  'textarea',
  'select',
  'label',
  'video',
  'img'
].join(', ')

const LONG_PRESS_CONTEXT_IGNORE_TARGET_SELECTOR = [
  '[data-context-ignore]',
  '.download-btn',
  '.cancel-text-btn',
  '.cancelable-overlay',
  '.msg-voice-uploading',
  '.doc-download-icon',
  'button',
  'input',
  'textarea',
  'select',
  'label'
].join(', ')

const SWIPE_IGNORE_TARGET_SELECTOR = [
  '[data-swipe-ignore]',
  '[data-context-ignore]',
  '.reply-context',
  '.cancel-text-btn',
  '.cancelable-overlay',
  '.msg-voice-uploading',
  'input',
  'textarea',
  'select',
  'label',
  'a'
].join(', ')

function clearLongPressTimer() {
  if (longPressTimer.value) {
    clearTimeout(longPressTimer.value)
    longPressTimer.value = null
  }
}

function shouldIgnoreContextMenuClickTarget(target: EventTarget | null) {
  const element = target instanceof Element ? target : null
  if (!element) return false
  return Boolean(element.closest(CLICK_CONTEXT_IGNORE_TARGET_SELECTOR))
}

function shouldIgnoreLongPressContextTarget(target: EventTarget | null) {
  const element = target instanceof Element ? target : null
  if (!element) return false
  return Boolean(element.closest(LONG_PRESS_CONTEXT_IGNORE_TARGET_SELECTOR))
}

function shouldIgnoreSwipeTarget(target: EventTarget | null) {
  const element = target instanceof Element ? target : null
  if (!element) return false
  return Boolean(element.closest(SWIPE_IGNORE_TARGET_SELECTOR))
}

function handleReactionChipClick(emoji: string) {
  if (props.isSelectionMode) {
    emit('select', props.msg)
    return
  }

  emit('toggle-reaction', { msg: props.msg, emoji })
}

function handleForwardedProfileClick() {
  if (props.isSelectionMode) {
    emit('select', props.msg)
    return
  }

  const target = resolveForwardedProfileTarget(props.msg)
  if (!target) {
    return
  }

  emit('open-public-profile', target)
}

function handleSenderProfileClick() {
  if (!canOpenSenderProfile.value) {
    return
  }

  if (props.isSelectionMode) {
    emit('select', props.msg)
    return
  }

  emit('open-public-profile', {
    id: Number(props.msg.sender_profile_user_id),
    account_name: props.msg.sender_profile_account_name || props.msg.sender_name || '',
    highlight_accountant_user_id: props.msg.sender_highlight_accountant_user_id ?? null,
    highlight_accountant_relation_display_name: props.msg.sender_highlight_accountant_relation_display_name ?? null,
  })
}

function handleContentClick(event: MouseEvent) {
  const targetElement = event.target instanceof Element ? event.target : null
  if (!targetElement) {
    return
  }

  const mentionSpan = targetElement.closest('.message-mention.clickable') as HTMLElement | null
  if (!mentionSpan) {
    return
  }

  const userId = mentionSpan.getAttribute('data-mention-user-id')
  if (!userId) {
    return
  }

  event.stopPropagation()

  if (props.isSelectionMode) {
    emit('select', props.msg)
    return
  }

  const normalizedUserId = Number(userId)
  const mentionDetails: UserMentionDetail[] = Array.isArray(props.msg.mention_details)
    ? props.msg.mention_details
    : []
  const detail = mentionDetails.find((detail: UserMentionDetail) => Number(detail.user_id) === normalizedUserId)

  emit('open-public-profile', {
    id: normalizedUserId,
    account_name: detail?.account_name || ''
  })
}

function handleRecoveryActionClick(action: 'approve' | 'reject' | 'request_identity') {
  if (!recoveryAction.value?.recovery_id) {
    return
  }

  emit('recovery-action', {
    action,
    recoveryId: recoveryAction.value.recovery_id,
    msg: props.msg,
    userId: recoveryAction.value.user_id ?? null,
  })
}

const handleWrapperClick = (e: MouseEvent) => {
  if (Date.now() < suppressContextClickUntil.value) {
    return
  }

  if (props.isSelectionMode) {
    emit('select', props.msg)
    return
  }

  if (shouldIgnoreContextMenuClickTarget(e.target)) {
    return
  }

  emit('click-message', e, props.msg)
}

const handleWrapperTouchStart = (e: TouchEvent) => {
  if (props.isSelectionMode || shouldIgnoreLongPressContextTarget(e.target)) return

  const touch = e.touches[0]
  if (!touch) return

  contextTouchStart.value = { x: touch.clientX, y: touch.clientY }
  clearLongPressTimer()

  longPressTimer.value = window.setTimeout(() => {
    if (navigator.vibrate) {
      navigator.vibrate(50)
    }
    suppressContextClickUntil.value = Date.now() + 650
    emit('select', props.msg)
    clearLongPressTimer()
  }, 500)
}

const handleWrapperTouchMove = (e: TouchEvent) => {
  const startPoint = contextTouchStart.value
  const touch = e.touches[0]
  if (!startPoint || !touch) return

  if (Math.abs(touch.clientX - startPoint.x) > 8 || Math.abs(touch.clientY - startPoint.y) > 8) {
    clearLongPressTimer()
  }
}

const handleWrapperTouchEnd = () => {
  contextTouchStart.value = null
  clearLongPressTimer()
}

const handleWrapperTouchCancel = () => {
  contextTouchStart.value = null
  clearLongPressTimer()
}

const handleWrapperContextMenu = (e: MouseEvent) => {
  e.preventDefault()
  e.stopPropagation()

  if (Date.now() < suppressContextClickUntil.value) {
    return
  }

  if (shouldIgnoreLongPressContextTarget(e.target)) {
    return
  }

  emit('context-menu', e, props.msg)
}

function resetSwipeState() {
  isTouchTracking.value = false
  swipeAxis.value = null
  touchStartX.value = 0
  touchStartY.value = 0
  touchCurrentX.value = 0
  touchCurrentY.value = 0
  swipeOffsetX.value = 0
}

function getSwipeOffset(rawDeltaX: number) {
  if (isSent.value) {
    if (rawDeltaX >= 0) return 0
    return -Math.min(SWIPE_MAX_TRANSLATE, Math.abs(rawDeltaX) * SWIPE_RESISTANCE)
  }

  if (rawDeltaX <= 0) return 0
  return Math.min(SWIPE_MAX_TRANSLATE, rawDeltaX * SWIPE_RESISTANCE)
}

const handleTouchStart = (e: TouchEvent) => {
  if (props.isSelectionMode || shouldIgnoreSwipeTarget(e.target) || e.touches.length !== 1) return

  const touch = e.touches[0]
  if (!touch) return

  touchStartX.value = touch.clientX
  touchStartY.value = touch.clientY
  touchCurrentX.value = touch.clientX
  touchCurrentY.value = touch.clientY
  isTouchTracking.value = true
  swipeAxis.value = null
  swipeOffsetX.value = 0
}

const handleTouchMove = (e: TouchEvent) => {
  if (!isTouchTracking.value || e.touches.length !== 1) return

  const touch = e.touches[0]
  if (!touch) return

  touchCurrentX.value = touch.clientX
  touchCurrentY.value = touch.clientY

  const deltaX = touchCurrentX.value - touchStartX.value
  const deltaY = touchCurrentY.value - touchStartY.value
  const absDeltaX = Math.abs(deltaX)
  const absDeltaY = Math.abs(deltaY)

  if (!swipeAxis.value) {
    if (absDeltaX < SWIPE_AXIS_LOCK_DISTANCE && absDeltaY < SWIPE_AXIS_LOCK_DISTANCE) {
      return
    }

    swipeAxis.value = absDeltaX > absDeltaY * SWIPE_DIRECTION_BIAS ? 'horizontal' : 'vertical'
  }

  if (swipeAxis.value !== 'horizontal') {
    swipeOffsetX.value = 0
    return
  }

  clearLongPressTimer()

  const nextOffset = getSwipeOffset(deltaX)
  if (Math.abs(nextOffset) < SWIPE_ACTIVATION_DISTANCE) {
    swipeOffsetX.value = 0
    return
  }

  swipeOffsetX.value = nextOffset
}

const handleTouchEnd = () => {
  if (!isTouchTracking.value) return

  const rawDeltaX = touchCurrentX.value - touchStartX.value
  const isValidSwipe = swipeAxis.value === 'horizontal' && (isSent.value
    ? rawDeltaX <= -SWIPE_TRIGGER_DISTANCE
    : rawDeltaX >= SWIPE_TRIGGER_DISTANCE)

  if (isValidSwipe) {
    emit('swipe-reply', props.msg)
  }

  resetSwipeState()
}

const handleTouchCancel = () => {
  if (!isTouchTracking.value) return
  resetSwipeState()
}

function getSwipeStyle() {
  if (!swipeOffsetX.value && !isTouchTracking.value) {
    return {}
  }

  return {
    transform: `translate3d(${swipeOffsetX.value}px, 0, 0)`,
    transition: isTouchTracking.value && swipeAxis.value === 'horizontal'
      ? 'none'
      : 'transform var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-emphasized-decelerate)'
  }
}

function getIconStyle() {
  if (!isSwiping.value) {
    return { opacity: 0, transform: 'scale(0.7)' }
  }

  const progress = swipeVisualProgress.value
  if (progress <= 0) {
    return { opacity: 0, transform: 'scale(0.7)' }
  }

  return {
      opacity: Math.min(1, 0.2 + progress * 0.8),
      transform: `scale(${0.78 + (0.22 * progress)})`,
      transition: isTouchTracking.value
        ? 'none'
        : 'opacity var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-emphasized-decelerate), transform var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-emphasized-decelerate)'
  }
}

// --- Formatting Helpers ---
function formatTime(dateString: string) {
  if (!dateString) return ''
  return formatIranTime(dateString)
}

function getFileId(content: string, parsedContent?: Record<string, any> | null) {
  if (!content) return ''
  if (typeof parsedContent?.file_id === 'string') {
    return parsedContent.file_id
  }
  return content.split('::')[0] || ''
}

function getImageThumbnail(content: string, parsedContent?: Record<string, any> | null) {
  if (!content) return ''
  if (typeof parsedContent?.thumbnail === 'string') {
    return parsedContent.thumbnail
  }
  const parts = content.split('::')
  const base64Data = parts[1]
  if (base64Data) {
    if (base64Data.startsWith('data:image')) return base64Data
    return `data:image/jpeg;base64,${base64Data}`
  }
  return ''
}
</script>

<style scoped>
.message-wrapper {
  position: relative; display: flex; flex-direction: column; width: 100%;
  -webkit-touch-callout: none;
  -webkit-user-select: none;
  user-select: none;
  touch-action: pan-y;
}
.message-wrapper img,
.message-wrapper video,
.message-wrapper a {
  -webkit-touch-callout: none;
  -webkit-user-drag: none;
  user-select: none;
}
.swipe-reply-icon {
  position: absolute; top: 50%; transform: translateY(-50%); display: flex; align-items: center; justify-content: center;
  width: 40px; height: 40px; border-radius: 50%;
  background: var(--md-sys-color-surface-container-high);
  color: var(--md-sys-color-on-surface-variant);
  z-index: 1;
  opacity: 0;
  transition:
    opacity var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-emphasized-decelerate),
    transform var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-emphasized-decelerate);
  box-shadow: var(--md-sys-elevation-level1);
  backdrop-filter: blur(12px);
  pointer-events: none;
}
.swipe-reply-icon.visible { opacity: 1; }
.swipe-reply-icon.armed {
  color: var(--md-sys-color-primary);
  box-shadow: var(--md-sys-elevation-level2);
}
.reply-icon-wrapper { display: flex; align-items: center; justify-content: center; width: 100%; height: 100%; }
.swipe-reply-icon.sent-side { right: 12px; }
.swipe-reply-icon.received-side { left: 16px; }

.message-bubble {
  width: fit-content;
  max-width: min(78vw, var(--messenger-message-bubble-max-width, 328px));
  padding: var(--messenger-message-padding-block, 8px) var(--messenger-message-padding-inline, 12px);
  border-radius: var(--messenger-radius-bubble, 12px);
  position: relative;
  font-size: 15px;
  line-height: 1.5;
  white-space: pre-wrap;
  word-wrap: break-word;
  box-shadow: var(--messenger-message-surface-shadow, none);
  -webkit-touch-callout: none; -webkit-user-select: none; user-select: none;
  touch-action: pan-y;
}
.message-bubble.album-bubble {
  padding: var(--messenger-message-media-padding, 4px) var(--messenger-message-media-padding, 4px) 6px;
  width: fit-content;
  max-width: min(78vw, calc(var(--messenger-message-media-width, 320px) + 8px));
}
.message-bubble.type-image,
.message-bubble.type-video {
  padding: var(--messenger-message-media-padding, 4px) var(--messenger-message-media-padding, 4px) 6px;
  max-width: min(78vw, calc(var(--messenger-message-media-width, 320px) + 8px));
}
.message-bubble.type-voice {
  padding: 6px 8px;
  max-width: min(78vw, calc(var(--messenger-message-compact-width, 252px) + 18px));
}
.message-bubble.type-text {
  min-width: var(--messenger-message-min-width, 58px);
}
.message-bubble.sent { align-self: flex-start; background: var(--messenger-bubble-sent, var(--md-sys-color-primary)); color: var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary)); border-radius: var(--messenger-radius-bubble, 18px) var(--messenger-radius-bubble, 18px) var(--messenger-radius-bubble-tail, 5px) var(--messenger-radius-bubble, 18px); box-shadow: none; }
.message-bubble.received { align-self: flex-end; background: var(--messenger-bubble-received, var(--md-sys-color-surface-container-high)); color: var(--messenger-bubble-received-text, var(--md-sys-color-on-surface)); border-radius: var(--messenger-radius-bubble, 18px) var(--messenger-radius-bubble, 18px) var(--messenger-radius-bubble, 18px) var(--messenger-radius-bubble-tail, 5px); box-shadow: none; }
.message-bubble.full-width-bubble { width: 100%; max-width: 100%; }
.message-bubble.full-width-bubble.sent,
.message-bubble.full-width-bubble.received { align-self: stretch; }
.message-bubble.management-message {
  width: 100%;
  max-width: 100%;
  align-self: stretch;
  background: var(--md-sys-color-surface-container-low);
  border: 1px solid var(--md-sys-color-outline-variant);
  color: var(--messenger-text-strong, var(--md-sys-color-on-surface));
  box-shadow: var(--md-sys-elevation-level1);
}

.message-bubble.management-message::before {
  content: 'پیام مدیریت';
  display: block;
  margin-bottom: 6px;
  color: var(--md-sys-color-primary);
  font-size: 0.76rem;
  font-weight: 950;
}
.message-bubble p { margin: 0; }
.group-sender-name {
  display: block;
  max-width: 100%;
  margin: 0 0 4px;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--md-sys-color-primary);
  font: inherit;
  font-size: 12px;
  font-weight: 800;
  line-height: 1.25;
  text-align: right;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  cursor: default;
}
.group-sender-name.is-clickable {
  cursor: pointer;
}
.message-bubble.sent .group-sender-name { color: var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary)); }
.msg-media-link {
  position: relative;
  overflow: hidden;
  width: min(var(--messenger-message-media-width, 320px), calc(100vw - 88px)) !important;
  max-width: 100%;
  border-radius: var(--messenger-radius-media, 10px);
}

.media-open-surface,
.doc-open-surface {
  position: absolute;
  inset: 0;
  z-index: 2;
  width: 100%;
  border: 0;
  padding: 0;
  background: transparent;
  cursor: pointer;
}

.media-open-surface:focus-visible,
.doc-open-surface:focus-visible {
  outline: 3px solid color-mix(in srgb, var(--md-sys-color-primary) 84%, transparent);
  outline-offset: -3px;
}
.media-caption {
  margin-top: 8px;
  font-size: 14px;
  line-height: 1.45;
  white-space: pre-wrap;
  word-break: break-word;
}
.message-bubble.album-bubble .media-caption {
  padding: 0 4px;
}

.message-reactions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 4px;
  max-width: 100%;
}

.message-reactions.sent {
  align-self: flex-start;
}

.message-reactions.received {
  align-self: flex-end;
}

.reaction-chip {
  border: 1px solid var(--md-sys-color-outline-variant);
  border-radius: 999px;
  padding: 4px 10px;
  min-height: 28px;
  background: var(--md-sys-color-surface-container-low);
  color: var(--messenger-text-strong, var(--md-sys-color-on-surface));
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  box-shadow: var(--md-sys-elevation-level1);
  font-size: 13px;
  line-height: 1;
  cursor: pointer;
  transition: transform 0.12s ease, box-shadow 0.12s ease, background 0.12s ease, border-color 0.12s ease;
}

.reaction-chip.has-count {
  min-width: 48px;
}

.reaction-chip.is-own {
  background: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  border-color: color-mix(in srgb, var(--md-sys-color-primary) 26%, transparent);
  box-shadow: var(--md-sys-elevation-level1);
  transform: translateY(-1px);
}

.message-reactions.sent .reaction-chip.is-own {
  background: var(--md-ext-color-success-container);
  color: var(--md-ext-color-on-success-container);
  border-color: color-mix(in srgb, var(--md-ext-color-success) 26%, transparent);
  box-shadow: var(--md-sys-elevation-level1);
}

.reaction-chip:active {
  transform: scale(0.96);
}

.reaction-chip:hover {
  box-shadow: var(--md-sys-elevation-level2);
}

.reaction-emoji {
  font-size: 15px;
}

.reaction-count {
  font-weight: 600;
  font-size: 11px;
  min-width: 10px;
  text-align: center;
  color: var(--md-sys-color-on-surface-variant);
  font-variant-numeric: tabular-nums;
}

.reaction-badge-enter-active,
.reaction-badge-leave-active,
.reaction-badge-move {
  transition: transform 0.16s ease, opacity 0.16s ease;
}

.reaction-badge-enter-from,
.reaction-badge-leave-to {
  opacity: 0;
  transform: translateY(4px) scale(0.9);
}

.msg-time { font-size: 11px; color: var(--md-sys-color-on-surface-variant); }
.message-bubble.sent .msg-time { color: color-mix(in srgb, var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary)) 82%, transparent); }
.message-bubble.received .msg-time { color: var(--messenger-text-muted, var(--md-sys-color-on-surface-variant)); }
.message-bubble.sent .icon-unread { fill: color-mix(in srgb, var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary)) 70%, transparent); }
.msg-meta { display: flex; align-items: center; justify-content: flex-end; gap: 4px; margin-top: 4px; min-width: 50px; }
.message-bubble.type-voice .msg-meta,
.message-bubble.type-image .msg-meta,
.message-bubble.type-video .msg-meta { margin-top: 5px; padding: 0 2px; }
.message-bubble.album-bubble .msg-meta { padding: 0 4px 0 2px; margin-top: 5px; }
.msg-status { display: flex; align-items: center; }
.icon-read { fill: var(--messenger-chat-success, var(--md-ext-color-success)); }
.icon-unread { fill: var(--md-sys-color-on-surface-variant); }
.icon-clock { color: var(--md-sys-color-on-surface-variant); }
.message-bubble.sent .icon-clock { color: color-mix(in srgb, var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary)) 78%, transparent); }
.message-bubble.sent .icon-read { fill: var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary)); }
.message-bubble.sent .cancel-text-btn { color: var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary)); }

.msg-sticker { font-size: 48px; }
.msg-location {
  cursor: pointer;
  padding: 2px;
  width: min(var(--messenger-message-media-width, 320px), calc(100vw - 88px));
  max-width: 100%;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: inherit;
}
.location-snapshot {
  position: relative;
  width: 100%;
  aspect-ratio: 16 / 9;
  background-size: cover;
  background-position: center;
  border-radius: var(--messenger-radius-media, 10px);
  overflow: hidden;
  box-shadow: var(--md-sys-elevation-level1);
  display: flex;
  align-items: center;
  justify-content: center;
}
.location-pin {
  filter: drop-shadow(0 2px 4px var(--md-sys-color-scrim));
  transform: translateY(-8px); /* Adjust to make pin point to center */
}
.location-label-overlay {
  position: absolute;
  bottom: 0;
  left: 0;
  right: 0;
  background: var(--messenger-overlay-strong, var(--md-sys-color-scrim));
  color: var(--messenger-overlay-text, rgb(255 255 255));
  text-align: center;
  font-size: 12px;
  padding: 4px 0;
  font-weight: 500;
  backdrop-filter: blur(2px);
}
.location-preview.fallback {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px 16px;
  background: var(--md-sys-color-error-container);
  border-radius: var(--messenger-radius-media, var(--md-sys-shape-corner-medium));
  border: 1px solid color-mix(in srgb, var(--md-sys-color-error) 28%, transparent);
  min-height: 72px;
}
.location-label {
  font-size: 14px;
  color: var(--messenger-text-strong, var(--md-sys-color-on-surface));
  font-weight: 500;
}

/* Document Message */
.msg-document {
  position: relative;
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 8px 12px;
  cursor: pointer;
  width: min(var(--messenger-message-media-width, 320px), calc(100vw - 88px));
  min-width: min(220px, calc(100vw - 88px));
  max-width: 100%;
  border-radius: var(--messenger-radius-media, 10px);
  background: var(--messenger-message-control-bg, color-mix(in srgb, var(--md-sys-color-surface) 46%, transparent));
}
.msg-document.is-busy {
  cursor: default;
}
.doc-icon {
  width: 44px;
  height: 44px;
  min-width: 44px;
  border-radius: var(--messenger-radius-control, 8px);
  display: flex;
  align-items: center;
  justify-content: center;
  color: white;
  position: relative;
  overflow: hidden;
}
.doc-icon.doc-pdf { background: var(--md-sys-color-error); color: var(--md-sys-color-on-error); }
.doc-icon.doc-archive { background: var(--md-ext-color-warning); color: var(--md-ext-color-on-warning); }
.doc-icon.doc-excel { background: var(--md-ext-color-success); color: var(--md-ext-color-on-success); }
.doc-icon.doc-word { background: var(--md-ext-color-info); color: var(--md-ext-color-on-info); }
.doc-icon.doc-generic { background: var(--md-sys-color-outline); color: var(--md-sys-color-surface-container-lowest); }
.doc-icon.doc-uploading {
  background: var(--messenger-chat-link, var(--md-sys-color-primary));
  color: var(--md-sys-color-on-primary);
  position: relative;
}
.doc-cancel-icon {
  position: absolute;
  top: 50%;
  left: 50%;
  transform: translate(-50%, -50%);
  font-size: 14px;
  font-weight: bold;
}
.doc-extension-badge {
  position: absolute;
  left: 50%;
  bottom: 4px;
  transform: translateX(-50%);
  max-width: calc(100% - 8px);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 9px;
  line-height: 1;
  font-weight: 800;
  letter-spacing: 0.4px;
  padding: 2px 4px;
  border-radius: 999px;
  background: color-mix(in srgb, currentColor 18%, transparent);
  backdrop-filter: blur(6px);
}
.doc-info {
  flex: 1;
  min-width: 0;
}
.doc-name {
  font-size: 14px;
  font-weight: 500;
  color: var(--messenger-text-strong, var(--md-sys-color-on-surface));
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.doc-size {
  font-size: 12px;
  color: var(--messenger-text-muted, var(--md-sys-color-on-surface-variant));
  margin-top: 2px;
}
.doc-download-icon {
  color: var(--messenger-chat-link, var(--md-sys-color-primary));
  flex-shrink: 0;
}
.doc-share-btn {
  position: relative;
  z-index: 3;
  flex-shrink: 0;
  background: transparent;
  border: none;
  color: var(--messenger-chat-link, var(--md-sys-color-primary));
  width: 32px;
  height: 32px;
  border-radius: var(--messenger-radius-control, 8px);
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: background-color 0.15s ease;
  margin-inline-start: 4px;
}
.doc-share-btn:hover { background-color: color-mix(in srgb, var(--md-sys-color-primary) 12%, transparent); }
.doc-share-btn:active { background-color: color-mix(in srgb, var(--md-sys-color-primary) 22%, transparent); }
.message-bubble.sent .msg-document {
  background: color-mix(in srgb, var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary)) 14%, transparent);
}
.message-bubble.sent .doc-name,
.message-bubble.sent .doc-download-icon,
.message-bubble.sent .doc-share-btn {
  color: var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary));
}
.message-bubble.sent .doc-size {
  color: color-mix(in srgb, var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary)) 82%, transparent);
}

/* Inline share button overlay for image/video bubbles */
.media-share-btn {
  position: absolute;
  top: 8px;
  inset-inline-end: 8px;
  width: 32px;
  height: 32px;
  border-radius: var(--messenger-radius-control, 8px);
  border: none;
  background: color-mix(in srgb, var(--messenger-overlay-strong, var(--md-sys-color-scrim)) 92%, transparent);
  color: var(--messenger-overlay-text, rgb(255 255 255));
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  z-index: 5;
  backdrop-filter: blur(4px);
  -webkit-backdrop-filter: blur(4px);
  transition: background-color 0.15s ease, transform 0.1s ease;
}
.media-share-btn:hover { background: var(--md-sys-color-scrim); }
.media-share-btn:active { transform: scale(0.92); }

/* Inline share button for voice bubbles */
.voice-share-btn {
  flex-shrink: 0;
  width: 30px;
  height: 30px;
  border-radius: var(--messenger-radius-control, 8px);
  border: none;
  background: transparent;
  color: inherit;
  opacity: 0.75;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: opacity 0.15s ease, background-color 0.15s ease;
  margin-inline-start: 4px;
}
.voice-share-btn:hover { opacity: 1; background-color: color-mix(in srgb, var(--md-sys-color-on-surface) 8%, transparent); }
.voice-share-btn:active { opacity: 1; background-color: color-mix(in srgb, var(--md-sys-color-on-surface) 16%, transparent); }

.edited-label { font-size: 10px; font-style: italic; opacity: 0.7; margin-right: 4px; }

/* Selection */
.selected-message { position: relative; z-index: 10; }
.selected-message::before {
  content: ''; position: absolute; top: -4px; right: -16px; bottom: -4px; left: -16px;
  background-color: color-mix(in srgb, var(--md-sys-color-primary) 15%, transparent); pointer-events: none; z-index: -1; border-radius: var(--messenger-radius-control, var(--md-sys-shape-corner-medium));
}

/* Base Media Styles */
.msg-video-wrapper { position: relative; width: 100%; height: 100%; }
.video-play-indicator { position: absolute; top: 50%; left: 50%; transform: translate(-50%, -50%); background: color-mix(in srgb, var(--messenger-overlay-strong, var(--md-sys-color-scrim)) 84%, transparent); border-radius: var(--messenger-radius-control, var(--md-sys-shape-corner-medium)); padding: 12px; pointer-events: none; }
.msg-media-overlay {
  position: absolute; top: 0; left: 0; width: 100%; height: 100%; background: color-mix(in srgb, var(--messenger-overlay-strong, var(--md-sys-color-scrim)) 67%, transparent); backdrop-filter: blur(5px);
  display: flex; align-items: center; justify-content: center;
}
.msg-media-overlay:is(button),
.progress-cancel-button,
.msg-voice-uploading:is(button),
.doc-uploading:is(button) {
  border: 0;
  padding: 0;
  color: inherit;
  font: inherit;
}

.progress-cancel-button {
  background: transparent;
}
.progress-container { position: relative; width: 48px; height: 48px; display: flex; align-items: center; justify-content: center; }
.media-upload-progress {
  width: var(--messenger-touch-target, 48px);
  height: var(--messenger-touch-target, 48px);
  padding: 8px;
  border-radius: 50%;
  background: color-mix(in srgb, var(--messenger-overlay-strong, var(--md-sys-color-scrim)) 84%, transparent);
}
.progress-ring { position: absolute; width: 100%; height: 100%; transform: rotate(-90deg); }
.ring-bg { fill: none; stroke: color-mix(in srgb, var(--messenger-overlay-text, rgb(255 255 255)) 20%, transparent); stroke-width: 3; }
.ring-fg { fill: none; stroke: var(--messenger-overlay-text, rgb(255 255 255)); stroke-width: 3; stroke-linecap: round; transition: stroke-dasharray 0.3s ease; }
.progress-text { color: var(--messenger-overlay-text, rgb(255 255 255)); font-size: 11px; font-weight: bold; }
.download-btn {
  background: color-mix(in srgb, var(--messenger-overlay-strong, var(--md-sys-color-scrim)) 84%, transparent); border: none; border-radius: var(--messenger-radius-control, var(--md-sys-shape-corner-medium)); color: var(--messenger-overlay-text, rgb(255 255 255)); width: 48px; height: 48px; display: flex;
  align-items: center; justify-content: center; cursor: pointer; transition: background 0.2s;
}
.download-btn:hover { background: var(--md-sys-color-scrim); }
.progress-cancel-icon {
  color: var(--messenger-overlay-text, rgb(255 255 255));
  font-size: 18px;
  line-height: 1;
  z-index: 2;
}
.cancelable-overlay.is-clickable {
  cursor: pointer;
}
.media-type-badge { position: absolute; bottom: 8px; left: 8px; background: var(--messenger-overlay-strong, var(--md-sys-color-scrim)); color: var(--messenger-overlay-text, rgb(255 255 255)); font-size: 10px; padding: 2px 6px; border-radius: var(--messenger-radius-control, var(--md-sys-shape-corner-medium)); display: flex; align-items: center; gap: 4px; }

/* Highlight */
.highlight-message::after {
  content: '';
  position: absolute;
  top: 0;
  right: 0;
  bottom: 0;
  left: 0;
  border-radius: inherit;
  pointer-events: none;
  animation: highlight 2.5s ease-in-out forwards;
}

@keyframes highlight {
  0% { box-shadow: none; background-color: transparent; }
  15% { box-shadow: 0 0 0 3px color-mix(in srgb, var(--md-sys-color-primary) 60%, transparent), 0 0 15px 5px color-mix(in srgb, var(--md-sys-color-primary) 20%, transparent); background-color: color-mix(in srgb, var(--md-sys-color-primary) 10%, transparent); }
  100% { box-shadow: none; background-color: transparent; }
}

:deep(.in-bubble-highlight) {
  background-color: var(--md-sys-color-primary-container);
  color: var(--md-sys-color-on-primary-container);
  border-radius: 2px;
  padding: 0 2px;
}

:deep(.message-mention) {
  color: var(--messenger-chat-link, var(--md-sys-color-primary));
  font-weight: 700;
  text-decoration: none;
  cursor: pointer;
}

.message-bubble.sent :deep(.message-mention) {
  color: var(--messenger-bubble-sent-text, var(--md-sys-color-on-primary));
  text-decoration: underline;
  text-underline-offset: 2px;
}

:deep(.message-mention.clickable:hover) {
  text-decoration: underline;
}

:deep(.message-mention.own-mention) {
  background-color: var(--md-sys-color-tertiary-container);
  color: var(--md-sys-color-on-tertiary-container);
  padding: 0 4px;
  border-radius: var(--md-sys-shape-corner-extra-small);
  border: 1px solid color-mix(in srgb, var(--md-sys-color-tertiary) 28%, transparent);
}

.progress-cancel {
  position: absolute;
  top: 50%;
  left: 50%;
  transform: translate(-50%, -50%);
  color: var(--messenger-overlay-text, rgb(255 255 255));
  font-size: 16px;
  cursor: pointer;
  background: var(--messenger-overlay-strong, var(--md-sys-color-scrim));
  border-radius: 50%;
  width: 24px;
  height: 24px;
  display: flex;
  align-items: center;
  justify-content: center;
}
.voice-cancel-icon {
  position: absolute;
  top: 50%;
  left: 50%;
  transform: translate(-50%, -50%);
  background: var(--messenger-overlay-strong, var(--md-sys-color-scrim));
  border-radius: 50%;
  width: 16px;
  height: 16px;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  color: var(--messenger-overlay-text, rgb(255 255 255));
  font-size: 12px;
  line-height: 1;
}
.sending-status-wrapper {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.cancel-text-btn {
  color: var(--md-sys-color-error);
  cursor: pointer;
  font-size: 11px;
  font-weight: bold;
  padding: 0 2px;
}

.telegram-size-badge {
  position: absolute;
  top: 8px;
  left: 8px;
  background: var(--messenger-overlay-strong, var(--md-sys-color-scrim));
  color: var(--messenger-overlay-text, rgb(255 255 255));
  padding: 4px 8px;
  border-radius: 12px;
  font-size: 11px;
  backdrop-filter: blur(4px);
  direction: ltr; /* English text formatting */
}
.cancelable-overlay {
  transition: background 0.2s;
}
.cancelable-overlay:hover {
  background: color-mix(in srgb, var(--md-sys-color-scrim) 80%, transparent);
}
</style>



<style scoped>
.msg-voice {
  --voice-accent: var(--md-ext-color-info);
  --voice-on-accent: var(--md-ext-color-on-info);
  --voice-accent-top: color-mix(in srgb, var(--md-ext-color-info) 60%, var(--md-sys-color-surface));
  --voice-track-bottom: color-mix(in srgb, var(--md-sys-color-on-surface) 15%, transparent);
  --voice-track-top: color-mix(in srgb, var(--md-sys-color-surface) 76%, transparent);
  display: flex;
  align-items: center;
  gap: 10px;
  background: var(--md-sys-color-surface-container-high);
  border: 1px solid var(--md-sys-color-outline-variant);
  box-shadow: none;
  border-radius: var(--messenger-radius-media, var(--md-sys-shape-corner-medium));
  padding: 8px 10px;
  width: min(var(--messenger-message-compact-width, 252px), calc(100vw - 116px));
  direction: ltr; /* Force LTR for audio player */
}
.msg-voice.is-sent {
  --voice-accent: var(--md-sys-color-primary);
  --voice-on-accent: var(--md-sys-color-on-primary);
  --voice-accent-top: color-mix(in srgb, var(--md-sys-color-primary) 70%, var(--md-sys-color-surface));
  --voice-track-bottom: color-mix(in srgb, var(--md-sys-color-primary) 20%, transparent);
  --voice-track-top: color-mix(in srgb, var(--md-sys-color-surface) 62%, transparent);
}
.voice-play-btn {
  width: 38px;
  height: 38px;
  border-radius: 50%;
  border: none;
  background: linear-gradient(180deg, var(--voice-accent-top), var(--voice-accent));
  color: var(--voice-on-accent);
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  flex-shrink: 0;
  box-shadow: var(--md-sys-elevation-level1);
  transition:
    transform var(--md-sys-motion-duration-short3) var(--md-sys-motion-easing-emphasized-decelerate),
    box-shadow var(--md-sys-motion-duration-short3) var(--md-sys-motion-easing-emphasized-decelerate),
    filter var(--md-sys-motion-duration-short3) var(--md-sys-motion-easing-emphasized-decelerate);
}
.voice-play-btn:hover {
  transform: translateY(-1px);
}
.voice-play-btn.is-active {
  box-shadow: var(--md-sys-elevation-level2);
}
.msg-voice.is-loading .voice-play-btn {
  filter: saturate(0.92);
}
.msg-voice.is-error .voice-play-btn {
  background: var(--md-sys-color-error);
  color: var(--md-sys-color-on-error);
}
.voice-play-btn svg {
  width: 22px;
  height: 22px;
  fill: currentColor;
}

.voice-body {
  display: flex;
  flex-direction: column;
  flex-grow: 1;
  gap: 5px;
  justify-content: center;
  min-width: 0;
}
.voice-waveform {
  width: 100%;
  max-width: 100%;
  min-height: 26px;
  border-radius: 10px;
  cursor: default;
  position: relative;
  padding: 4px 0;
  overflow: hidden;
}
.voice-waveform.is-interactive {
  cursor: pointer;
}

.voice-wave-bars {
  display: flex;
  align-items: flex-end;
  gap: 2px;
  width: 100%;
  max-width: 100%;
  height: 20px;
  min-width: 0;
  overflow: hidden;
}

.voice-wave-bar {
  flex: 1 1 0;
  min-width: 0;
  border-radius: 999px;
  background: linear-gradient(180deg, var(--voice-track-top), var(--voice-track-bottom));
  opacity: 0.96;
  transition: background 0.16s ease, opacity 0.16s ease, transform 0.16s ease;
}

.voice-wave-bar.is-played {
  background: linear-gradient(180deg, var(--voice-accent-top), var(--voice-accent));
  opacity: 1;
}

.msg-voice.is-loading .voice-wave-bar {
  animation: voice-bar-pulse 1.4s ease-in-out infinite;
}

.voice-meta-row {
  display: flex;
  align-items: center;
  gap: 6px;
}

.voice-state-dot {
  width: 8px;
  height: 8px;
  border-radius: 999px;
  flex-shrink: 0;
}

.voice-state-dot.is-loading {
  background: var(--voice-accent);
  box-shadow: 0 0 0 0 color-mix(in srgb, var(--md-ext-color-info) 35%, transparent);
  animation: voice-dot-pulse 1.3s ease-in-out infinite;
}

.voice-state-dot.is-error {
  background: var(--md-sys-color-error);
  box-shadow: 0 0 0 4px color-mix(in srgb, var(--md-sys-color-error) 16%, transparent);
}

.voice-time {
  font-size: 0.75rem;
  color: var(--messenger-text-muted, var(--md-sys-color-on-surface-variant));
  line-height: 1;
}

.msg-voice-uploading {
  position: relative;
  width: 36px;
  height: 36px;
  flex-shrink: 0;
}

.voice-upload-status {
  position: absolute;
  inset-block-end: calc(100% + 6px);
  inset-inline-start: 50%;
  transform: translateX(-50%);
  background: color-mix(in srgb, var(--messenger-overlay-strong, var(--md-sys-color-scrim)) 92%, transparent);
  color: var(--messenger-overlay-text, rgb(255 255 255));
  border-radius: 999px;
  padding: 2px 6px;
  font-size: 10px;
  white-space: nowrap;
  line-height: 1.2;
}

@keyframes voice-bar-pulse {
  0%, 100% {
    opacity: 0.76;
    transform: scaleY(0.92);
  }
  50% {
    opacity: 1;
    transform: scaleY(1.04);
  }
}

@keyframes voice-dot-pulse {
  0% {
    box-shadow: 0 0 0 0 color-mix(in srgb, var(--md-ext-color-info) 35%, transparent);
  }
  70% {
    box-shadow: 0 0 0 6px color-mix(in srgb, var(--md-ext-color-info) 0%, transparent);
  }
  100% {
    box-shadow: 0 0 0 0 color-mix(in srgb, var(--md-ext-color-info) 0%, transparent);
  }
}

@media (prefers-reduced-motion: reduce) {
  .msg-voice.is-loading .voice-wave-bar,
  .voice-state-dot.is-loading {
    animation: none;
  }

  .voice-play-btn,
  .voice-wave-bar,
  .msg-voice {
    transition: none;
  }
}
</style>
