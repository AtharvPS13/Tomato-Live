import { createParser, type EventSourceMessage } from 'eventsource-parser'
import { check, clockOffset, request, RequestError, type Client } from './client'
import { terminal, type Action, type Frame, type Snapshot } from '../features/customer/state'

function stamp(v: unknown) {
  return typeof v === 'string' && Number.isFinite(Date.parse(v))
}
function positive(v: unknown) {
  return typeof v === 'number' && Number.isSafeInteger(v) && v >= 0
}
function valid(s: Snapshot, id: string) {
  const p = s.location
  return (
    s.order_id === id &&
    positive(s.version) &&
    ['PLACED', 'ACCEPTED', 'READY', 'PICKED_UP', 'DELIVERED', 'CANCELLED'].includes(s.status) &&
    ['PAID', 'PENDING'].includes(s.payment_status) &&
    typeof s.gps_stale === 'boolean' &&
    typeof s.assigned === 'boolean' &&
    (s.location_received_at === null || stamp(s.location_received_at)) &&
    (s.location_revision === null || positive(s.location_revision)) &&
    (s.eta_minutes === null || positive(s.eta_minutes)) &&
    (s.traffic_adjusted === undefined || typeof s.traffic_adjusted === 'boolean') &&
    (s.eta_reason === null || typeof s.eta_reason === 'string') &&
    (p === null ||
      (!!p &&
        Number.isFinite(p.lat) &&
        Math.abs(p.lat) <= 90 &&
        Number.isFinite(p.lng) &&
        Math.abs(p.lng) <= 180 &&
        stamp(s.location_received_at) &&
        positive(s.location_revision)))
  )
}
export function decode(message: EventSourceMessage, id: string): Frame {
  const data = JSON.parse(message.data)
  if (
    !data ||
    !positive(data.version) ||
    (message.id !== undefined &&
      (!/^\d{1,19}$/.test(message.id) || Number(message.id) !== data.version))
  )
    throw Error('Invalid event version')
  if (
    message.event === 'milestone' &&
    message.id &&
    typeof data.kind === 'string' &&
    stamp(data.occurred_at)
  )
    return { type: 'milestone', data }
  if (
    (message.event === 'snapshot' || message.event === 'reset' || message.event === 'update') &&
    valid(data, id)
  )
    return { type: message.event, data }
  throw Error('Invalid tracking event')
}
export async function consume(
  body: ReadableStream<Uint8Array>,
  id: string,
  signal: AbortSignal,
  receive: (frame: Frame, cursor?: string) => void,
  activity: () => void,
) {
  const reader = body.getReader()
  let ended = false
  const decoder = new TextDecoder('utf-8', { fatal: true })
  const parser = createParser({
    maxBufferSize: 65536,
    onError(err) {
      throw err
    },
    onComment() {
      activity()
    },
    onEvent(message) {
      if (ended || signal.aborted) return
      const frame = decode(message, id)
      receive(frame, message.id)
      activity()
      ended = frame.type !== 'milestone' && terminal(frame.data.status)
    },
  })
  const cancel = () => {
    void reader.cancel().catch(() => {})
  }
  signal.addEventListener('abort', cancel, { once: true })
  try {
    while (!ended) {
      signal.throwIfAborted()
      const { done, value } = await reader.read()
      signal.throwIfAborted()
      if (done) throw Error('Tracking interrupted')
      parser.feed(decoder.decode(value, { stream: true }))
    }
  } finally {
    signal.removeEventListener('abort', cancel)
    cancel()
    reader.releaseLock()
  }
}

export const retryDelay = (attempt: number) =>
  Math.min(15000, 1000 * 2 ** (attempt - 1) * (1 + Math.random() * 0.2))
// This owner keeps the durable cursor between connection generations, never across orders.
export function track(
  client: Client,
  id: string,
  apply: (action: Action) => void,
  forbidden: () => void,
) {
  let generation: AbortController | undefined
  let cursor: string | undefined
  let timer: number | undefined
  let failures = 0,
    ended = false,
    stopped = false
  function reset() {
    clearTimeout(timer)
    generation?.abort()
    generation = undefined
  }
  const connection = (health: Extract<Action, { type: 'connection' }>['health'], offset?: number) =>
    apply({ type: 'connection', health, offset })
  async function open() {
    reset()
    if (ended || client.signal.aborted) return
    if (stopped) {
      connection('stopped')
      return
    }
    if (document.hidden || !navigator.onLine) {
      connection(document.hidden ? 'paused' : 'offline')
      return
    }
    const controller = new AbortController()
    generation = controller
    const signal = AbortSignal.any([controller.signal, client.signal])
    const headers = new Headers({ Accept: 'text/event-stream' })
    if (cursor !== undefined) headers.set('Last-Event-ID', cursor)
    connection(failures || cursor ? 'reconnecting' : 'connecting')
    const started = Date.now()
    let silent = false,
      watchdog: number | undefined
    function activity() {
      clearTimeout(watchdog)
      watchdog = window.setTimeout(() => {
        silent = true
        controller.abort()
      }, 45000)
    }
    activity()
    try {
      const res = await request('orders/' + id + '/track', client.token, signal, { headers })
      await check(res)
      if (
        !res.body ||
        res.headers.get('content-type')?.split(';')[0].trim() !== 'text/event-stream'
      ) {
        await res.body?.cancel()
        throw Error('Unexpected response')
      }
      const offset = clockOffset(res)
      await consume(
        res.body,
        id,
        signal,
        (frame, version) => {
          if (signal.aborted || controller !== generation) return
          if (frame.type !== 'milestone') {
            connection('connected', offset)
            if (frame.type === 'reset') cursor = undefined
          }
          apply(frame)
          if (version !== undefined) cursor = version
          if (frame.type !== 'milestone' && terminal(frame.data.status)) ended = true
        },
        activity,
      )
      controller.abort()
    } catch (error) {
      if (
        ended ||
        controller !== generation ||
        client.signal.aborted ||
        (signal.aborted && !silent)
      )
        return
      controller.abort()
      if (error instanceof RequestError) {
        if (error.status === 401) {
          ended = true
          client.expire()
          return
        }
        if (error.status === 403 || error.status === 404) {
          ended = true
          forbidden()
          return
        }
      }
      if (Date.now() - started >= 45000 && !silent) failures = 0
      if (++failures >= 5) {
        stopped = true
        connection('stopped')
        return
      }
      connection('reconnecting')
      const until = error instanceof RequestError ? error.retryAt : 0
      timer = window.setTimeout(open, Math.max(retryDelay(failures), until - Date.now()))
    } finally {
      clearTimeout(watchdog)
    }
  }
  const resume = () => {
    if (!ended) void open()
  }
  const retry = () => {
    stopped = false
    failures = 0
    resume()
  }
  function close() {
    ended = true
    reset()
    document.removeEventListener('visibilitychange', resume)
    window.removeEventListener('offline', resume)
    window.removeEventListener('online', resume)
    client.signal.removeEventListener('abort', close)
  }
  document.addEventListener('visibilitychange', resume)
  window.addEventListener('offline', resume)
  window.addEventListener('online', resume)
  client.signal.addEventListener('abort', close, { once: true })
  void open()
  return { close, retry }
}
