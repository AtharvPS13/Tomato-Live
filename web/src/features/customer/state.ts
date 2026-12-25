import type { Order, Point } from '../../api/client'

export const terminal = (s: Order['status']) => s === 'CANCELLED' || s === 'DELIVERED'
export type Snapshot = Omit<Order, 'total' | 'id'> & {
  order_id: string
  assigned: boolean
  location: Point | null
  location_revision: number | null
  location_received_at: string | null
  gps_stale: boolean
  eta_minutes: number | null
  traffic_adjusted?: boolean
  eta_reason: string | null
}
export type Milestone = { version: number; kind: string; occurred_at: string }
export type Frame =
  { type: 'milestone'; data: Milestone } | { type: 'snapshot' | 'update' | 'reset'; data: Snapshot }
export type Health =
  'connecting' | 'connected' | 'offline' | 'reconnecting' | 'paused' | 'stopped' | 'closed'
export type Ticket = {
  order: Order
  history: Milestone[]
  snapshot?: Snapshot
  health: Health
  offset: number
}
export type Action =
  Frame | { type: 'connection'; health: Health; offset?: number } | { type: 'read'; order: Order }
export function initial(order: Order): Ticket {
  return { order, history: [], health: terminal(order.status) ? 'closed' : 'connecting', offset: 0 }
}
export function reducer(state: Ticket, action: Action): Ticket {
  if (terminal(state.order.status)) return state
  switch (action.type) {
    case 'connection':
      return {
        ...state,
        health: action.health,
        offset: action.offset ?? state.offset,
        snapshot: action.health === 'connected' ? state.snapshot : withoutFix(state.snapshot),
      }
    case 'read': {
      if (action.order.id !== state.order.id || action.order.version < state.order.version)
        return state
      return {
        ...state,
        order: { ...state.order, ...action.order },
        snapshot: undefined,
        health: terminal(action.order.status) ? 'closed' : state.health,
      }
    }
    case 'milestone': {
      const m = action.data
      if (state.history.some((item) => item.version === m.version)) return state
      return {
        ...state,
        history: [...state.history, m].sort((a, b) => a.version - b.version).slice(-64),
      }
    }
    default: {
      const s = action.data
      if (
        s.order_id !== state.order.id ||
        (action.type !== 'reset' && s.version < state.order.version)
      )
        return state
      if (
        action.type !== 'reset' &&
        state.snapshot?.version === s.version &&
        s.assigned &&
        s.location_revision != null &&
        state.snapshot.location_revision != null &&
        s.location_revision < state.snapshot.location_revision
      )
        return state
      const order = {
        ...state.order,
        status: s.status,
        payment_status: s.payment_status,
        version: s.version,
      }
      return {
        ...state,
        order,
        history: action.type === 'reset' ? [] : state.history,
        health: terminal(s.status) ? 'closed' : 'connected',
        snapshot: terminal(s.status)
          ? undefined
          : !s.assigned || s.gps_stale || s.eta_reason === 'STALE_GPS' || !s.location
            ? withoutFix(s)
            : s,
      }
    }
  }
}
function withoutFix(s?: Snapshot) {
  return s && { ...s, location: null, eta_minutes: null }
}
export function present(ticket: Ticket, now: number) {
  const { order: o, snapshot: s, health } = ticket
  const assigned = !!s?.assigned && (o.status === 'PICKED_UP' || o.status === 'READY')
  const stamp = s?.location_received_at ? Date.parse(s.location_received_at) : NaN
  const age = Number.isFinite(stamp) ? Math.max(0, Math.floor((now - stamp) / 1000)) : null
  const fresh =
    assigned && health === 'connected' && !s?.gps_stale && !!s?.location && age !== null && age < 60
  const title = {
    PLACED: o.payment_status === 'PENDING' ? 'Waiting for payment' : 'Waiting for restaurant',
    ACCEPTED: 'Preparing order',
    READY: assigned ? 'Rider heading to pickup' : 'Finding a rider',
    PICKED_UP: 'On the way',
    DELIVERED: 'Delivered',
    CANCELLED: 'Order cancelled',
  }[o.status]
  const waiting = health === 'connected' && !fresh && (assigned || o.status === 'PICKED_UP')
  const note = {
    PLACED:
      o.payment_status === 'PENDING'
        ? o.demo
          ? 'Confirm the simulated payment below.'
          : 'Awaiting signed payment'
        : 'The restaurant will confirm your order.',
    ACCEPTED: 'The kitchen is preparing your order.',
    READY: 'Your order is ready for pickup.',
    PICKED_UP: 'Your rider has collected the order.',
    DELIVERED: 'Your delivery is complete.',
    CANCELLED: 'Tracking has ended for this order.',
  }[o.status]
  return {
    title,
    assigned,
    age,
    fresh,
    waiting,
    note,
    estimate: fresh ? (s?.eta_minutes ?? null) : null,
    location: fresh ? s?.location : null,
  }
}
