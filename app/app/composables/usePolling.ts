import { onBeforeUnmount, ref, shallowRef, type Ref } from 'vue'

/**
 * Polling + SSE helpers for live tabs (Flow, Brain, Overview). Both auto-clean
 * up on component unmount. Feature pages call `start()` / `connect()` from
 * `onMounted` so these only ever run in the browser (SSR-safe by convention).
 */

export interface PollOptions {
  /** Run once immediately on start() (default true). */
  immediate?: boolean
  /** Called on each failed poll (network or validation error). */
  onError?: (error: unknown) => void
}

export interface PollController<T> {
  data: Ref<T | null>
  error: Ref<unknown>
  isPolling: Ref<boolean>
  lastRunAt: Ref<number | null>
  start: () => void
  stop: () => void
  refresh: () => Promise<void>
}

export function usePolling<T>(
  fn: () => Promise<T>,
  intervalMs: number,
  options: PollOptions = {}
): PollController<T> {
  // shallowRef keeps the declared `Ref<T | null>` type (no deep UnwrapRef) and
  // is the right reactivity choice here: polling replaces the whole object.
  const data = shallowRef<T | null>(null)
  const error = ref<unknown>(null)
  const isPolling = ref(false)
  const lastRunAt = ref<number | null>(null)

  let timer: ReturnType<typeof setInterval> | null = null

  async function refresh(): Promise<void> {
    try {
      const value = await fn()
      data.value = value
      error.value = null
      lastRunAt.value = Date.now()
    } catch (err: unknown) {
      error.value = err
      options.onError?.(err)
    }
  }

  function start(): void {
    if (timer !== null) return
    isPolling.value = true
    if (options.immediate !== false) {
      void refresh()
    }
    timer = setInterval(() => {
      void refresh()
    }, intervalMs)
  }

  function stop(): void {
    if (timer !== null) {
      clearInterval(timer)
      timer = null
    }
    isPolling.value = false
  }

  onBeforeUnmount(stop)

  return { data, error, isPolling, lastRunAt, start, stop, refresh }
}

export type EventSourceStatus = 'idle' | 'connecting' | 'open' | 'error' | 'closed'

export interface EventSourceController {
  status: Ref<EventSourceStatus>
  lastEvent: Ref<MessageEvent | null>
  connect: () => void
  close: () => void
}

export interface EventSourceOptions {
  apiBase?: string
  onMessage?: (event: MessageEvent) => void
  onError?: (event: Event) => void
}

/**
 * Open an SSE stream to `${apiBase}${path}` (default apiBase `/api`). The raw
 * `MessageEvent` is forwarded untouched; the consuming page is responsible for
 * parsing `event.data` through a Zod schema (typically `parseOrThrow`).
 */
export function useEventSource(
  path: string,
  options: EventSourceOptions = {}
): EventSourceController {
  const status = ref<EventSourceStatus>('idle')
  const lastEvent = shallowRef<MessageEvent | null>(null)
  let source: EventSource | null = null

  function connect(): void {
    if (source !== null) return
    const base = options.apiBase ?? '/api'
    status.value = 'connecting'
    const es = new EventSource(`${base}${path}`)
    source = es
    es.onopen = () => {
      status.value = 'open'
    }
    es.onmessage = (event: MessageEvent) => {
      lastEvent.value = event
      options.onMessage?.(event)
    }
    es.onerror = (event: Event) => {
      status.value = 'error'
      options.onError?.(event)
    }
  }

  function close(): void {
    if (source !== null) {
      source.close()
      source = null
    }
    status.value = 'closed'
  }

  onBeforeUnmount(close)

  return { status, lastEvent, connect, close }
}
