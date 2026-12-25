import type { components } from './schema'
export type Schema = components['schemas']
export type Order = Schema['Order'] &
  Partial<Pick<Schema['Ticket'], 'basket' | 'demo' | 'placed_at'>>
export type RoutePlan = Omit<Schema['Route'], 'stops'> & {
  stops: Pick<Schema['Stop'], 'order_id' | 'added_minutes'>[]
}
export type Actor = Schema['Actor']
export type Point = Schema['Point']
export const origin = import.meta.env.VITE_API_BASE_URL ?? 'http://localhost:8080'
export const uuid = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i

export class RequestError extends Error {
  constructor(
    readonly status: number,
    message: string,
    readonly retryAt = 0,
    readonly code = '',
    readonly requestId = '',
  ) {
    super(message)
  }
}
export const failure = (e: unknown) =>
  e instanceof RequestError
    ? e.message
    : 'Could not reach Tomato Live. Check your connection and try again.'
export const denied = (e: unknown) => e instanceof RequestError && [403, 404].includes(e.status)
export async function check(res: Response) {
  if (res.ok) return
  const { error } = (await res.json().catch(() => ({}))) ?? {}
  const retry = res.headers.get('Retry-After') || '6'
  const wait = /^\d+$/.test(retry) ? Date.now() + Number(retry) * 1000 : Date.parse(retry)
  const messages: Record<number, string> = {
    401: 'Your sign-in has expired.',
    403: 'This account cannot access that order.',
    404: 'Order unavailable. Check the reference.',
    409: 'The order changed. Check its latest status.',
    422: typeof error?.message === 'string' ? error.message : 'Check the highlighted information.',
    429: 'Too many requests. Please wait.',
    503: 'Service temporarily unavailable. Please try again.',
  }
  throw new RequestError(
    res.status,
    messages[res.status] || 'Request failed. Check the latest status before retrying.',
    res.status === 429 ? wait || Date.now() + 6000 : 0,
    error?.code,
    error?.request_id,
  )
}
export function request(path: string, token: string, signal: AbortSignal, init: RequestInit = {}) {
  const headers = new Headers(init.headers)
  if (token) headers.set('Authorization', 'Bearer ' + token)
  return fetch(origin + '/api/' + path, {
    ...init,
    signal,
    headers,
    cache: 'no-store',
    redirect: 'error',
    credentials: 'omit',
    referrerPolicy: 'no-referrer',
  })
}
async function send<T>(
  path: string,
  token: string,
  signal: AbortSignal,
  body?: unknown,
  key?: string,
): Promise<T> {
  const headers = new Headers()
  if (body !== undefined) headers.set('Content-Type', 'application/json')
  if (key) headers.set('Idempotency-Key', key)
  const timed = AbortSignal.any([signal, AbortSignal.timeout(12000)])
  const res = await request(path, token, timed, {
    headers,
    method: body !== undefined || path.endsWith('/accept') ? 'POST' : 'GET',
    body: JSON.stringify(body),
  })
  await check(res)
  if (!res.headers.get('content-type')?.includes('application/json'))
    throw new RequestError(503, 'The API is still starting. Try again shortly.')
  const data = await res.json()
  signal.throwIfAborted()
  return data
}
export function demoProfiles(signal: AbortSignal) {
  return send<Record<string, string>>('auth/demo', '', signal)
}
export async function login(credentials: Schema['Credentials'], signal: AbortSignal) {
  const result = await send<Schema['AccessToken']>('auth/login', '', signal, credentials)
  const token = result.access_token
  if (!token) throw new Error()
  const actor = await send<Actor>('auth/me', token, signal)
  if (!uuid.test(actor.id) || !['customer', 'restaurant', 'rider', 'admin'].includes(actor.role))
    throw new Error()
  let duration = 3600000
  try {
    const { exp, iat } = JSON.parse(
      atob(token.split('.')[1].replaceAll('-', '+').replaceAll('_', '/')),
    )
    if (Number.isFinite(exp) && Number.isFinite(iat))
      duration = Math.min(duration, (exp - iat) * 1000)
  } catch {
    /* The API remains authoritative for an opaque token. */
  }
  return { actor, token, duration }
}
export class Client {
  private session = new AbortController()
  get signal() {
    return this.session.signal
  }
  close() {
    this.session.abort()
  }
  constructor(
    readonly actor: Actor,
    readonly token: string,
    readonly expire: () => void,
  ) {}
  private async call<T>(path: string, body?: unknown, signal?: AbortSignal, key?: string) {
    const scope = signal ? AbortSignal.any([this.signal, signal]) : this.signal
    try {
      return await send<T>(path, this.token, scope, body, key)
    } catch (e) {
      if (e instanceof RequestError && e.status === 401 && !scope.aborted) this.expire()
      throw e
    }
  }
  read(id: string, signal?: AbortSignal) {
    return this.call<Order>('orders/' + id, undefined, signal)
  }
  restaurants(signal: AbortSignal) {
    return this.call<Schema['Restaurant'][]>('restaurants', undefined, signal)
  }
  orders(before: string | undefined, active: boolean, signal: AbortSignal) {
    const params = new URLSearchParams()
    if (before) params.set('before', before)
    if (active) params.set('active', 'true')
    return this.call<Schema['OrderPage']>(
      'orders' + (params.size ? '?' + params : ''),
      undefined,
      signal,
    )
  }
  payDemo(id: string) {
    return this.call<Order>('orders/' + id + '/demo-payment', {})
  }
  create(data: Schema['CreateOrder'] | Schema['MenuOrder'], key: string) {
    return this.call<Order>('orders', data, undefined, key)
  }
  handoff(id: string, signal?: AbortSignal) {
    return this.call<{ code: string }>('orders/' + id + '/handoff', undefined, signal)
  }
  move(id: string, status: Schema['StatusChange']['status'], reason?: string, handoffCode?: string) {
    return this.call<Order>('orders/' + id + '/status', { status, reason, handoff_code: handoffCode })
  }
  ask(data: Schema['Question'], signal: AbortSignal) {
    return this.call<Schema['Answer']>('support/ask', data, signal)
  }
  private get rider() {
    return 'riders/' + this.actor.id
  }
  assignments(signal: AbortSignal) {
    return this.call<Schema['Assignment'][]>(this.rider + '/assignments', undefined, signal)
  }
  offers(signal: AbortSignal) {
    return this.call<Schema['Pending']>(this.rider + '/offers', undefined, signal)
  }
  accept(id: string) {
    return this.call<Schema['Offer']>(this.rider + '/offers/' + id + '/accept')
  }
  deliveryPin(id: string, signal: AbortSignal) {
    return this.call<Point>(this.rider + '/assignments/' + id + '/pin', undefined, signal)
  }
  route(signal: AbortSignal) {
    return this.call<RoutePlan>(this.rider + '/route', undefined, signal)
  }
  async locate(point: Point, signal: AbortSignal) {
    const scope = AbortSignal.any([this.signal, signal, AbortSignal.timeout(10000)])
    const res = await request(this.rider + '/location', this.token, scope, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(point),
    })
    if (res.status === 401 && !scope.aborted) this.expire()
    await check(res)
    const fix: Schema['Receipt'] = await res.json()
    scope.throwIfAborted()
    if (![200, 202].includes(res.status) || !Number.isFinite(Date.parse(fix.received_at)))
      throw new Error()
    return { fix, confirming: res.status === 202, offset: clockOffset(res) }
  }
}
export function clockOffset(res: Response) {
  const stamp = Date.parse(res.headers.get('date') || '')
  return Number.isFinite(stamp) ? stamp - Date.now() : 0
}
