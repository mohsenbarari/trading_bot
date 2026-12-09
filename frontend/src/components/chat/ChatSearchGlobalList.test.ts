import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import ChatSearchGlobalList from './ChatSearchGlobalList.vue'
import type { Conversation } from '../../types/chat'

function makeConversation(overrides: Partial<Conversation> = {}): Conversation {
  return {
    id: 10,
    other_user_id: 91,
    other_user_name: 'مشتری بازار تهران',
    last_message_content: 'سلام',
    last_message_type: 'text',
    last_message_at: '2026-06-24T09:00:00Z',
    unread_count: 0,
    room_kind: 'direct',
    chat_role_kind: 'customer',
    chat_role_label: null,
    ...overrides,
  }
}

describe('ChatSearchGlobalList.vue', () => {
  it('tags customer names in global search results resolved from conversations', () => {
    const wrapper = mount(ChatSearchGlobalList, {
      props: {
        searchResults: [
          {
            id: 501,
            sender_id: 91,
            receiver_id: 7,
            content: 'needle',
            created_at: '2026-06-24T09:00:00Z',
          },
        ],
        searchQuery: 'needle',
        conversations: [makeConversation()],
        currentUserId: 7,
      },
      global: {
        directives: {
          ripple: {},
        },
      },
    })

    expect(wrapper.get('.customer-name-with-badge__name').text()).toBe('مشتری بازار تهران')
    expect(wrapper.get('.customer-name-with-badge__badge').text()).toBe('مشتری')
  })

  it('renders XSS payloads as inert text and highlights matches without v-html', () => {
    const payload = '<img src=x onerror=alert(1)> <script>window.__xss=1</script>سلام'
    const wrapper = mount(ChatSearchGlobalList, {
      props: {
        searchResults: [
          {
            id: 777,
            sender_id: 91,
            receiver_id: 7,
            content: payload,
            created_at: '2026-06-24T09:00:00Z',
          },
        ],
        searchQuery: 'سلام',
        conversations: [makeConversation()],
        currentUserId: 7,
      },
      global: {
        directives: {
          ripple: {},
        },
      },
    })

    // No markup from the payload may ever reach the DOM as elements.
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.find('script').exists()).toBe(false)
    expect((window as any).__xss).toBeUndefined()

    const preview = wrapper.get('.conv-preview')
    expect(preview.text()).toBe(payload)

    // The query match is highlighted through a text-only <mark> element.
    const highlight = wrapper.get('.conv-preview mark.s-highlight')
    expect(highlight.text()).toBe('سلام')
    expect(wrapper.findAll('.conv-preview mark.s-highlight')).toHaveLength(1)
  })

  it('splits highlighted parts for repeated and regex-special queries', () => {
    const wrapper = mount(ChatSearchGlobalList, {
      props: {
        searchResults: [
          {
            id: 778,
            sender_id: 91,
            receiver_id: 7,
            content: 'سلام سلام (تست)',
            created_at: '2026-06-24T09:00:00Z',
          },
        ],
        searchQuery: '(تست)',
        conversations: [makeConversation()],
        currentUserId: 7,
      },
      global: {
        directives: {
          ripple: {},
        },
      },
    })

    const marks = wrapper.findAll('.conv-preview mark.s-highlight')
    expect(marks).toHaveLength(1)
    expect(marks[0]?.text()).toBe('(تست)')
    expect(wrapper.get('.conv-preview').text()).toBe('سلام سلام (تست)')
  })
})
