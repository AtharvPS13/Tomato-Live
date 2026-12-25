// @vitest-environment node
import { beforeEach, afterEach, describe, it, expect, vi } from 'vitest'
import { Client } from '../src/api/client'
import { apiOrigin, releaseApiOrigin } from '../config'
import { consume, track, decode, retryDelay } from '../src/api/stream'
import { reducer, present, type Frame, type Action } from '../src/features/customer/state'
import { replay } from '../src/sample/Sample'

const fresh = replay(30)
const snapshot = fresh.snapshot!
const id = fresh.order.id
const event = (data: object, event = 'snapshot', version?: number) =>
  (version !== undefined ? 'id: ' + version + '\r\n' : '') +
  'event: ' +
  event +
  '\r\ndata: ' +
  JSON.stringify(data) +
  '\r\n\r\n'
const end = { ...snapshot, status: 'DELIVERED', version: 8 }
const stream = (body: string, split = false) =>
  new ReadableStream<Uint8Array>({
    start(c) {
      const bytes = new TextEncoder().encode(body)
      if (split) for (const value of bytes) c.enqueue(Uint8Array.of(value))
      else c.enqueue(bytes)
      c.close()
    },
  })
describe('durable events and volatile fixes', () => {
  it('decodes arbitrary UTF-8/CRLF splits, comments, multiline data and id-less updates', async () => {
    const frames: [Frame, string | undefined][] = []
    const body =
      ': heartbeat\r\n\r\n' +
      event({ ...snapshot, eta_reason: 'हैलो' }, 'snapshot', 7).replace(
        ',"location":',
        ',\r\ndata: "location":',
      ) +
      event({ ...snapshot, eta_minutes: 4 }, 'update') +
      event(end, 'update', 8) +
      event(snapshot)
    const beat = vi.fn()
    await consume(
      stream(body, true),
      id,
      new AbortController().signal,
      (f, cursor) => frames.push([f, cursor]),
      beat,
    )
    expect(frames.map((f) => f[1])).toEqual(['7', undefined, '8'])
    expect(frames[0][0].data).toMatchObject({ eta_reason: 'हैलो' })
    expect(beat).toHaveBeenCalledTimes(4)
  })
  it('replays history once without advancing state until the snapshot', () => {
    const milestone = decode(
      {
        event: 'milestone',
        data: JSON.stringify({
          kind: 'DELIVERED',
          occurred_at: new Date().toISOString(),
          version: 8,
        }),
        id: '8',
      },
      id,
    )
    const logged = reducer(fresh, milestone)
    expect(reducer(logged, milestone)).toBe(logged)
    expect(logged.order.status).toBe('PICKED_UP')
    const reset = reducer(logged, {
      type: 'reset',
      data: { ...snapshot, version: 5, assigned: false, status: 'READY' },
    })
    expect(reset.history).toEqual([])
    expect(present(reset, 30000)).toMatchObject({
      location: null,
      estimate: null,
      title: 'Finding a rider',
    })
  })
  it('accepts ETA-only updates, including zero, and expires at 60s even in silence', () => {
    for (const eta of [4, 0, null]) {
      const next = reducer(fresh, { type: 'update', data: { ...snapshot, eta_minutes: eta } })
      expect(present(next, 83999).estimate).toBe(eta)
      expect(present(next, 84000)).toMatchObject({ waiting: true, location: null, estimate: null })
    }
    expect(present(replay(88), 88000).fresh).toBe(true)
  })
  it('never reuses location on disconnect, assignment loss or terminal state', () => {
    const stale = reducer(fresh, {
      type: 'update',
      data: { ...snapshot, eta_reason: 'STALE_GPS' },
    })
    expect(present(stale, 30000)).toMatchObject({ location: null, estimate: null, waiting: true })
    for (const status of ['CANCELLED', 'DELIVERED'] as const) {
      const finished = reducer(fresh, { type: 'update', data: { ...snapshot, status, version: 8 } })
      expect(finished.snapshot).toBeUndefined()
      expect(reducer(finished, { type: 'snapshot', data: snapshot })).toBe(finished)
    }
    const down = reducer(fresh, { type: 'connection', health: 'offline' })
    expect(down.snapshot?.location).toBeNull()
    expect(present(down, 31000)).toMatchObject({ estimate: null, waiting: false })
    expect(
      reducer(fresh, { type: 'snapshot', data: { ...snapshot, assigned: false } }).snapshot
        ?.location,
    ).toBeNull()
    expect(reducer(fresh, { type: 'snapshot', data: { ...snapshot, order_id: 'wrong' } })).toBe(
      fresh,
    )
  })
  it.each([
    { order_id: 'wrong' },
    { status: 'PAID' },
    { location: { lat: 100, lng: 0 } },
    { eta_minutes: -2 },
    { location_received_at: 'yesterday' },
    { version: 3.5 },
    { assigned: 1 },
  ])('rejects malformed facts %j', (patch) => {
    expect(() =>
      decode({ event: 'update', data: JSON.stringify({ ...snapshot, ...patch }) }, id),
    ).toThrow()
  })
  it('rejects unfinished and oversized frames', async () => {
    for (const body of ['data: {}', 'data: ' + 'a'.repeat(70000)]) {
      const cb = vi.fn()
      await expect(
        consume(stream(body), id, new AbortController().signal, cb, vi.fn()),
      ).rejects.toThrow()
      expect(cb).not.toHaveBeenCalled()
    }
  })
})
describe('connection ownership', () => {
  const expire = vi.fn(),
    denied = vi.fn()
  let client: Client
  const actions: Action[] = []
  beforeEach(() => {
    vi.useFakeTimers()
    vi.clearAllMocks()
    actions.length = 0
    client = new Client({ id: 'customer', role: 'customer' }, 'test', expire)
    vi.stubGlobal('document', Object.assign(new EventTarget(), { hidden: false }))
    vi.stubGlobal('window', Object.assign(new EventTarget(), { setTimeout: globalThis.setTimeout }))
    vi.stubGlobal('navigator', { onLine: true })
  })
  afterEach(() => {
    client.close()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })
  const connect = () => track(client, id, (action) => actions.push(action), denied)
  it.each([401, 403, 404])('does not retry HTTP %i', async (status) => {
    const get = vi.fn(async () => new Response('{}', { status }))
    vi.stubGlobal('fetch', get)
    connect()
    await vi.advanceTimersByTimeAsync(100000)
    expect(get).toHaveBeenCalledTimes(1)
    expect(status === 401 ? expire : denied).toHaveBeenCalledOnce()
  })
  it('bounds 503 and HTML retries and permits a deliberate new attempt', async () => {
    const get = vi
      .fn(async () => new Response('<html/>', { headers: { 'Content-Type': 'text/html' } }))
      .mockResolvedValueOnce(new Response('{}', { status: 503 }))
    vi.stubGlobal('fetch', get)
    const stream = connect()
    await vi.advanceTimersByTimeAsync(90000)
    expect(get).toHaveBeenCalledTimes(5)
    expect(actions.at(-1)).toMatchObject({ health: 'stopped' })
    expect(retryDelay(10)).toBe(15000)
    stream.retry()
    expect(get).toHaveBeenCalledTimes(6)
    stream.close()
  })
  it('resumes at a processed cursor, reads server time and cancels permanently on terminal', async () => {
    const reply = (body: string) =>
      new Response(stream(body), {
        headers: {
          'content-type': 'text/event-stream',
          date: new Date(Date.now() + 20000).toUTCString(),
        },
      })
    const get = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(reply(event(snapshot, 'snapshot', 7)))
      .mockResolvedValueOnce(reply(event(end, 'update')))
    vi.stubGlobal('fetch', get)
    connect()
    await vi.advanceTimersByTimeAsync(65000)
    expect(get).toHaveBeenCalledTimes(2)
    const opts = get.mock.calls[1][1]!
    expect(opts).toMatchObject({ credentials: 'omit', cache: 'no-store', redirect: 'error' })
    expect(new Headers(opts.headers).get('Last-Event-ID')).toBe('7')
    expect(new Headers(opts.headers).get('Authorization')).toBe('Bearer test')
    expect(actions.some((a) => a.type === 'connection' && (a.offset ?? 0) > 18000)).toBe(true)
    expect(actions.at(-1)).toMatchObject({ type: 'update', data: { status: 'DELIVERED' } })
  })
  it('closes a silent connection at 45s and cancels its pending retry on logout', async () => {
    const cancel = vi.fn()
    const get = vi.fn(
      async () =>
        new Response(new ReadableStream({ cancel }), {
          headers: { 'content-type': 'text/event-stream' },
        }),
    )
    vi.stubGlobal('fetch', get)
    connect()
    await vi.advanceTimersByTimeAsync(45000)
    expect(cancel).toHaveBeenCalledOnce()
    expect(actions.at(-1)).toMatchObject({ health: 'reconnecting' })
    client.close()
    await vi.advanceTimersByTimeAsync(30000)
    expect(get).toHaveBeenCalledOnce()
  })
  it('ignores a delayed response after switching orders', async () => {
    let resolve!: (r: Response) => void
    vi.stubGlobal(
      'fetch',
      () =>
        new Promise<Response>((r) => {
          resolve = r
        }),
    )
    const s = connect()
    s.close()
    resolve(
      new Response(stream(event(snapshot)), { headers: { 'Content-Type': 'text/event-stream' } }),
    )
    await vi.advanceTimersByTimeAsync(10)
    expect(actions).toHaveLength(1)
  })
})
it('uses only a configured exact origin', () => {
  expect(apiOrigin()).toBe('http://localhost:8080')
  expect(apiOrigin('https://api.example.org')).toBe('https://api.example.org')
  for (const url of [
    'http://example.org',
    'file:///tmp',
    'https://user@api.com',
    'https://example.org/api',
    'https://example.org?arg',
    'https://example.org#next',
    'https://*.example.org',
    'http://localhost:9000',
  ])
    expect(() => apiOrigin(url)).toThrow()
})

it('requires an explicit hosted HTTPS API for a release', () => {
  expect(releaseApiOrigin('https://api.example.org')).toBe('https://api.example.org')
  for (const url of [
    undefined,
    '',
    'http://localhost:8080',
    'https://localhost:8443',
    'https://api.localhost',
    'https://localhost.',
    'https://api..example.org',
    'https://-api.example.org',
    'https://127.0.0.2',
    'https://[::1]',
    'https://0.0.0.0',
    'https://api.example.org/api',
  ])
    expect(() => releaseApiOrigin(url)).toThrow()
})
