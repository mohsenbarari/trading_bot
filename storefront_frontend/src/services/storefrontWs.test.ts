import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  buildStorefrontWsUrl,
  StorefrontWsClient,
  type StorefrontWsEvent,
} from './storefrontWs'

class FakeSocket {
  static instances: FakeSocket[] = []

  url: string
  readyState = 0
  sent: string[] = []
  onopen: (() => void) | null = null
  onmessage: ((event: MessageEvent) => void) | null = null
  onclose: ((event: CloseEvent) => void) | null = null
  onerror: (() => void) | null = null

  constructor(url: string) {
    this.url = url
    FakeSocket.instances.push(this)
  }

  send(data: string): void {
    this.sent.push(data)
  }

  close(code = 1000, reason = ''): void {
    this.serverClose(code, reason)
  }

  open(): void {
    this.readyState = 1
    this.onopen?.()
  }

  message(data: string): void {
    this.onmessage?.({ data } as MessageEvent)
  }

  serverClose(code: number, reason = ''): void {
    this.readyState = 3
    this.onclose?.({ code, reason } as CloseEvent)
  }
}

interface Harness {
  client: StorefrontWsClient
  events: StorefrontWsEvent[]
  states: string[]
  readonly authFailures: number
  readonly unavailable: number
  refreshes: () => number
}

function createHarness(
  overrides: {
    token?: () => string
    refresh?: () => Promise<string | null>
    hasSession?: () => boolean
    pingIntervalMs?: number
    reconnectBaseMs?: number
  } = {},
): Harness {
  const events: StorefrontWsEvent[] = []
  const states: string[] = []
  let authFailures = 0
  let unavailable = 0
  let refreshCount = 0
  let token = overrides.token ?? (() => 'token-1')
  const client = new StorefrontWsClient({
    getToken: () => token(),
    refreshToken: async () => {
      refreshCount += 1
      const next = overrides.refresh ? await overrides.refresh() : 'token-refreshed'
      if (next) token = () => next
      return next
    },
    hasSession: overrides.hasSession,
    onEvent: (event) => events.push(event),
    onAuthFailure: () => (authFailures += 1),
    onStorefrontUnavailable: () => (unavailable += 1),
    onStateChange: (state) => states.push(state),
    WebSocketImpl: FakeSocket as unknown as typeof WebSocket,
    urlBuilder: (value) => `wss://tenant.example/ws?token=${value}`,
    pingIntervalMs: overrides.pingIntervalMs ?? 25_000,
    reconnectBaseMs: overrides.reconnectBaseMs ?? 1_000,
    random: () => 0.5,
  })
  return {
    client,
    events,
    states,
    get authFailures() {
      return authFailures
    },
    get unavailable() {
      return unavailable
    },
    refreshes: () => refreshCount,
  }
}

async function flushMicrotasks(): Promise<void> {
  await Promise.resolve()
  await Promise.resolve()
  await Promise.resolve()
}

beforeEach(() => {
  FakeSocket.instances = []
  vi.useFakeTimers()
})

afterEach(() => {
  vi.useRealTimers()
})

describe('buildStorefrontWsUrl', () => {
  it('derives ws/wss and host from the current window location', () => {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    expect(buildStorefrontWsUrl('a b')).toBe(
      `${protocol}//${window.location.host}/api/storefront/realtime/ws?token=a%20b`,
    )
  })
})

describe('StorefrontWsClient', () => {
  it('opens with the current token and keeps the connection alive with ping/pong', async () => {
    const harness = createHarness()
    harness.client.connect()
    expect(FakeSocket.instances).toHaveLength(1)
    const socket = FakeSocket.instances[0]
    expect(socket.url).toBe('wss://tenant.example/ws?token=token-1')

    socket.open()
    expect(harness.states).toContain('open')

    await vi.advanceTimersByTimeAsync(25_000)
    expect(socket.sent).toEqual(['ping'])

    socket.message('pong')
    await vi.advanceTimersByTimeAsync(25_000)
    expect(socket.sent).toEqual(['ping', 'ping'])
  })

  it('dispatches typed event frames and ignores heartbeats and malformed frames', () => {
    const harness = createHarness()
    harness.client.connect()
    const socket = FakeSocket.instances[0]
    socket.open()

    socket.message(JSON.stringify({ type: 'heartbeat' }))
    socket.message('pong')
    socket.message('not-json{')
    socket.message(JSON.stringify({ data: { event: 'ignored' } }))
    socket.message(
      JSON.stringify({ event: 'broker_storefront:board_updated', data: { ok: true } }),
    )

    expect(harness.events).toEqual([
      { event: 'broker_storefront:board_updated', data: { ok: true } },
    ])
  })

  it('refreshes once and reconnects on 4003 auth closures', async () => {
    const harness = createHarness()
    harness.client.connect()
    FakeSocket.instances[0].open()
    FakeSocket.instances[0].serverClose(4003)

    await flushMicrotasks()

    expect(harness.refreshes()).toBe(1)
    expect(FakeSocket.instances).toHaveLength(2)
    expect(FakeSocket.instances[1].url).toBe(
      'wss://tenant.example/ws?token=token-refreshed',
    )
    expect(harness.authFailures).toBe(0)
  })

  it('fires onAuthFailure and stops reconnecting when refresh fails', async () => {
    const harness = createHarness({ refresh: async () => null })
    harness.client.connect()
    FakeSocket.instances[0].open()
    FakeSocket.instances[0].serverClose(4001)

    await flushMicrotasks()
    await vi.advanceTimersByTimeAsync(60_000)

    expect(harness.refreshes()).toBe(1)
    expect(harness.authFailures).toBe(1)
    expect(FakeSocket.instances).toHaveLength(1)
  })

  it('stops permanently on 4004 storefront-unavailable closures', async () => {
    const harness = createHarness()
    harness.client.connect()
    FakeSocket.instances[0].open()
    FakeSocket.instances[0].serverClose(4004)

    await vi.advanceTimersByTimeAsync(60_000)

    expect(harness.unavailable).toBe(1)
    expect(FakeSocket.instances).toHaveLength(1)
  })

  it('reconnects transient closes with capped backoff', async () => {
    const harness = createHarness({ reconnectBaseMs: 1_000 })
    harness.client.connect()
    FakeSocket.instances[0].open()
    FakeSocket.instances[0].serverClose(1006)

    await vi.advanceTimersByTimeAsync(999)
    expect(FakeSocket.instances).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(FakeSocket.instances).toHaveLength(2)

    FakeSocket.instances[1].serverClose(1006)
    await vi.advanceTimersByTimeAsync(1_999)
    expect(FakeSocket.instances).toHaveLength(2)
    await vi.advanceTimersByTimeAsync(1)
    expect(FakeSocket.instances).toHaveLength(3)
  })

  it('disconnect closes the socket and prevents stale reconnects', async () => {
    const harness = createHarness()
    harness.client.connect()
    const socket = FakeSocket.instances[0]
    socket.open()

    harness.client.disconnect()
    expect(socket.readyState).toBe(3)
    await vi.advanceTimersByTimeAsync(120_000)
    expect(FakeSocket.instances).toHaveLength(1)

    socket.message(JSON.stringify({ event: 'broker_storefront:board_updated', data: {} }))
    expect(harness.events).toEqual([])
  })

  it('does not call onAuthFailure if disconnect runs while a 4003 refresh is in flight', async () => {
    let resolveRefresh!: (token: string | null) => void
    const harness = createHarness({
      refresh: () =>
        new Promise<string | null>((resolve) => {
          resolveRefresh = resolve
        }),
    })
    harness.client.connect()
    FakeSocket.instances[0].open()
    FakeSocket.instances[0].serverClose(4003)

    harness.client.disconnect()
    resolveRefresh(null)
    await flushMicrotasks()

    expect(harness.authFailures).toBe(0)
    expect(FakeSocket.instances).toHaveLength(1)
  })

  it('caps consecutive 4003 auth closes to avoid infinite loops', async () => {
    const harness = createHarness({ refresh: async () => 'token-next' })
    harness.client.connect()
    FakeSocket.instances[0].open()
    FakeSocket.instances[0].serverClose(4003)
    await flushMicrotasks()
    FakeSocket.instances[1].serverClose(4003)
    await flushMicrotasks()
    FakeSocket.instances[2].serverClose(4003)
    await flushMicrotasks()

    expect(harness.refreshes()).toBe(2)
    expect(harness.authFailures).toBe(1)
    expect(FakeSocket.instances).toHaveLength(3)
  })
})

