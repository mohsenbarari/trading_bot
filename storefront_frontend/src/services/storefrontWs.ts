/**
 * Authenticated storefront realtime client.
 *
 * URL is derived from the current window origin so no deployment host is ever
 * embedded in source. Handles ping/pong heartbeats, single-flight token refresh
 * on `4001`/`4003`, terminal `4004` suspension, and capped backoff reconnects.
 */

export interface StorefrontWsEvent {
  event: string
  data: unknown
}

export type StorefrontWsState = 'idle' | 'connecting' | 'open' | 'closed'

export interface StorefrontWsHandlers {
  onEvent: (event: StorefrontWsEvent) => void
  onAuthFailure: () => void
  onStorefrontUnavailable: () => void
  onStateChange?: (state: StorefrontWsState) => void
}

export interface StorefrontWsOptions extends StorefrontWsHandlers {
  getToken: () => string | null
  refreshToken: () => Promise<string | null>
  hasSession?: () => boolean
  urlBuilder?: (token: string) => string
  WebSocketImpl?: typeof WebSocket
  pingIntervalMs?: number
  reconnectBaseMs?: number
  reconnectMaxMs?: number
  random?: () => number
}

const DEFAULT_PING_INTERVAL_MS = 25_000
const DEFAULT_RECONNECT_BASE_MS = 1_000
const DEFAULT_RECONNECT_MAX_MS = 20_000

export function buildStorefrontWsUrl(token: string): string {
  const location = window.location
  const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${protocol}//${location.host}/api/storefront/realtime/ws?token=${encodeURIComponent(token)}`
}

export class StorefrontWsClient {
  private readonly options: StorefrontWsOptions
  private socket: WebSocket | null = null
  private pingTimer: ReturnType<typeof setTimeout> | null = null
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null
  private refreshPromise: Promise<void> | null = null
  private attempts = 0
  private consecutiveAuthCloses = 0
  private shouldReconnect = false
  private disposed = false

  constructor(options: StorefrontWsOptions) {
    this.options = options
  }

  connect(): void {
    if (this.disposed) return
    this.shouldReconnect = true
    this.consecutiveAuthCloses = 0
    this.openSocket()
  }

  disconnect(): void {
    this.disposed = true
    this.shouldReconnect = false
    this.clearTimers()
    const socket = this.socket
    this.socket = null
    if (socket) {
      try {
        socket.close(1000, 'client_disconnect')
      } catch {
        // Ignore already-closed sockets.
      }
    }
    this.emitState('closed')
  }

  private emitState(state: StorefrontWsState): void {
    this.options.onStateChange?.(state)
  }

  private clearTimers(): void {
    if (this.pingTimer !== null) {
      clearTimeout(this.pingTimer)
      this.pingTimer = null
    }
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer)
      this.reconnectTimer = null
    }
  }

  private openSocket(): void {
    if (this.disposed || !this.shouldReconnect) return
    const token = this.options.getToken()
    if (!token) return
    const urlBuilder = this.options.urlBuilder ?? buildStorefrontWsUrl
    const WebSocketImpl = this.options.WebSocketImpl ?? WebSocket
    this.emitState('connecting')
    let socket: WebSocket
    try {
      socket = new WebSocketImpl(urlBuilder(token))
    } catch {
      this.scheduleReconnect()
      return
    }
    this.socket = socket
    socket.onopen = () => {
      if (this.socket !== socket) return
      this.attempts = 0
      this.consecutiveAuthCloses = 0
      this.emitState('open')
      this.schedulePing()
    }
    socket.onmessage = (message: MessageEvent) => {
      if (this.socket !== socket) return
      this.handleMessage(message.data)
    }
    socket.onerror = () => {
      // The browser follows with a close event; reconnect logic lives there.
    }
    socket.onclose = (event: CloseEvent) => {
      this.handleClose(socket, event.code)
    }
  }

  private schedulePing(): void {
    if (this.pingTimer !== null) clearTimeout(this.pingTimer)
    const interval = this.options.pingIntervalMs ?? DEFAULT_PING_INTERVAL_MS
    this.pingTimer = setTimeout(() => {
      this.pingTimer = null
      if (this.socket && this.socket.readyState === 1) {
        try {
          this.socket.send('ping')
        } catch {
          // A failed send surfaces through the close handler instead.
        }
        this.schedulePing()
      }
    }, interval)
  }

  private handleMessage(raw: unknown): void {
    if (typeof raw !== 'string') return
    if (raw === 'pong') {
      this.schedulePing()
      return
    }
    let parsed: unknown
    try {
      parsed = JSON.parse(raw)
    } catch {
      return
    }
    if (typeof parsed !== 'object' || parsed === null) return
    const record = parsed as Record<string, unknown>
    if (record.type === 'heartbeat') {
      this.schedulePing()
      return
    }
    if (typeof record.event !== 'string' || record.event.length === 0) return
    this.options.onEvent({ event: record.event, data: record.data })
  }

  private handleClose(socket: WebSocket, code: number): void {
    if (this.socket !== socket) return
    this.socket = null
    this.clearTimers()
    this.emitState('closed')
    if (this.disposed || !this.shouldReconnect) return
    if (code === 4004) {
      this.shouldReconnect = false
      this.options.onStorefrontUnavailable()
      return
    }
    if (code === 4001 || code === 4003) {
      void this.handleAuthClose()
      return
    }
    this.scheduleReconnect()
  }

  private async handleAuthClose(): Promise<void> {
    if (this.disposed || !this.shouldReconnect) return
    this.consecutiveAuthCloses += 1
    if (this.consecutiveAuthCloses > 2) {
      this.shouldReconnect = false
      this.options.onAuthFailure()
      return
    }
    if (this.refreshPromise) return
    this.refreshPromise = (async () => {
      try {
        const refreshed = await this.options.refreshToken()
        if (this.disposed || !this.shouldReconnect) return
        if (refreshed) {
          this.openSocket()
        } else if (this.options.hasSession?.()) {
          this.scheduleReconnect()
        } else {
          this.shouldReconnect = false
          this.options.onAuthFailure()
        }
      } finally {
        this.refreshPromise = null
      }
    })()
    await this.refreshPromise
  }

  private scheduleReconnect(): void {
    if (this.disposed || !this.shouldReconnect) return
    if (this.reconnectTimer !== null) return
    const base = this.options.reconnectBaseMs ?? DEFAULT_RECONNECT_BASE_MS
    const max = this.options.reconnectMaxMs ?? DEFAULT_RECONNECT_MAX_MS
    const random = this.options.random ?? Math.random
    this.attempts += 1
    const exponential = Math.min(max, base * Math.pow(2, this.attempts - 1))
    const jitter = 0.8 + random() * 0.4
    const delay = Math.min(max, Math.max(base, Math.round(exponential * jitter)))
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null
      this.openSocket()
    }, delay)
  }
}
