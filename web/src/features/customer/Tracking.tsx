import { useEffect, useState, useRef, type ReactNode } from 'react'
import {
  Check,
  ChevronRight,
  CircleHelp,
  MapPin,
  Navigation,
  Signal,
  WifiOff,
  MapPinOff,
  PackageCheck,
  CircleX,
  Clock3,
  Headphones,
} from 'lucide-react'
import type { Point, Schema } from '../../api/client'
import { failure } from '../../api/client'
import { Busy, Notice, Receipt, useWait, clock, stage } from '../../shared/ui'
import { terminal, present, type Ticket } from './state'
const steps = ['PLACED', 'ACCEPTED', 'READY', 'PICKED_UP', 'DELIVERED'] as const
function History({ ticket, sample }: { ticket: Ticket; sample: boolean }) {
  const { order, history } = ticket
  const idx = steps.findIndex((s) => s === order.status)
  if (idx < 0) return null
  return (
    <div className="history">
      <h2>Order progress</h2>
      <ol>
        {steps.map((s, i) => {
          const event = history.find((m) => m.kind === s)
          const active = i === idx
          const done = i < idx || (s === 'DELIVERED' && active)
          return (
            <li
              key={s}
              className={done ? 'done' : active ? 'current' : ''}
              aria-current={active ? 'step' : undefined}
            >
              <span className="node">{done ? <Check /> : null}</span>
              <span>
                {stage[s]}
                {active && !done ? <small>Current</small> : null}
              </span>
              {event ? (
                <time dateTime={event.occurred_at}>
                  {sample
                    ? '+' + Date.parse(event.occurred_at) / 1000 + 's'
                    : clock(event.occurred_at)}
                </time>
              ) : null}
            </li>
          )
        })}
      </ol>
    </div>
  )
}
const questions = ['Where is my order?', 'Why is it late?']
export type Ask = (question: string, signal: AbortSignal) => Promise<Schema['Answer']>
export function Help({
  ask,
  sample,
  revision,
  onForbidden,
}: {
  ask: Ask
  sample: boolean
  revision: string
  onForbidden?: () => void
}) {
  const [answer, set] = useState<{ reply: Schema['Answer']; revision: string }>()
  const [busy, start] = useState(''),
    [error, show] = useState(''),
    [last, select] = useState('')
  const { wait, record, cooledDown } = useWait()
  const active = useRef<AbortController | null>(null)
  useEffect(() => {
    set(undefined)
    start('')
    return () => {
      active.current?.abort()
      active.current = null
    }
  }, [revision])
  async function send(q: string) {
    if (active.current || wait) return
    const scope = new AbortController()
    active.current = scope
    select(q)
    start(q)
    show('')
    set(undefined)
    try {
      const reply = await ask(q, scope.signal)
      if (!scope.signal.aborted) set({ reply, revision })
    } catch (e) {
      if (scope.signal.aborted) return
      if (e instanceof Error && 'status' in e && e.status === 403) onForbidden?.()
      show(failure(e))
      record(e)
    } finally {
      if (active.current === scope) {
        active.current = null
        start('')
      }
    }
  }
  const reply = answer?.revision === revision ? answer.reply : null
  return (
    <section className="help">
      <h2>
        <Headphones />
        {sample ? 'Sample help' : 'Order help'}
      </h2>
      {questions.map((q, i) => (
        <button key={q} className="question" disabled={!!busy || !!wait} onClick={() => send(q)}>
          {i ? <Clock3 /> : <CircleHelp />}
          {busy === q ? <Busy busy label="Checking…" /> : q}
          <ChevronRight />
        </button>
      ))}
      <Notice message={cooledDown ? '' : error} wait={wait} />
      {error && !cooledDown && (
        <button disabled={!!wait || !!busy} className="plain" onClick={() => send(last)}>
          Retry
        </button>
      )}
      <div role="status">
        {reply && (
          <div className="answer">
            <strong>
              {reply.delay_confirmed
                ? 'Delay confirmed'
                : reply.at_risk
                  ? 'At risk of delay'
                  : reply.delay_confirmed === false
                    ? 'No confirmed delay'
                    : 'Timing uncertain'}
            </strong>
            <p>{reply.answer}</p>
          </div>
        )}
      </div>
    </section>
  )
}
export function TicketPanel({
  ticket,
  sample = false,
  children,
}: {
  ticket: Ticket
  sample?: boolean
  children?: ReactNode
}) {
  return (
    <aside className="paper ticket">
      <Receipt order={ticket.order} sample={sample} />
      <hr className="perforation" />
      <History ticket={ticket} sample={sample} />
      {children}
    </aside>
  )
}
export function Heading({
  ticket,
  now,
  sample = false,
}: {
  ticket: Ticket
  now: number
  sample?: boolean
}) {
  const { order, health } = ticket
  const { title, age, fresh, waiting, note, estimate } = present(ticket, now)
  const end = terminal(order.status)
  const disconnected = !['closed', 'connected'].includes(health)
  return (
    <div className={'heading' + (end ? ' terminal' : '') + (waiting ? ' warning' : '')}>
      <div>
        <h1 aria-live="polite" aria-atomic="true">
          {end && (order.status === 'DELIVERED' ? <PackageCheck /> : <CircleX />)}
          <span key={title}>{title}</span>
        </h1>
        {fresh ? (
          <p className="fresh">
            <Navigation />
            Location updated{' '}
            {age === 0 ? 'just now' : age + ' second' + (age === 1 ? '' : 's') + ' ago'}
          </p>
        ) : waiting ? (
          <div className="stale">
            <strong role="status">
              <MapPinOff />
              Waiting for a fresh location
            </strong>
            {age !== null && (
              <p>
                Last trusted fix{' '}
                {sample ? age + ' seconds ago' : clock(ticket.snapshot!.location_received_at!)}
              </p>
            )}
          </div>
        ) : (
          <p>{note}</p>
        )}
      </div>
      {!disconnected && fresh && (
        <div className={estimate === null || estimate >= 100 ? 'arrival long' : 'arrival'}>
          {estimate === null ? (
            <span>Estimate unavailable</span>
          ) : (
            <>
              <strong key={estimate}>
                {estimate} <span>min</span>
              </strong>
              <span>
                {ticket.snapshot?.traffic_adjusted ? 'Slower nearby traffic' : 'Estimated arrival'}
              </span>
            </>
          )}
        </div>
      )}
    </div>
  )
}
export function Connection({ health, retry }: { health: Ticket['health']; retry: () => void }) {
  if (health === 'closed') return null
  const text = {
    connecting: 'Connecting',
    connected: 'Connected',
    reconnecting: 'Reconnecting',
    offline: 'Offline',
    paused: 'Tracking paused',
    stopped: 'Tracking stopped',
  }[health]
  return (
    <div className="row connection">
      <span role="status" className={health === 'connected' ? 'good' : 'muted'}>
        {health === 'connected' ? <Signal /> : <WifiOff />}
        {text}
      </span>
      {health === 'stopped' && (
        <button className="secondary" onClick={retry}>
          Reconnect
        </button>
      )}
    </div>
  )
}
export function Plot({ fix, drop }: { fix: Point; drop: Point }) {
  const dx = (fix.lng - drop.lng) * Math.cos((drop.lat * Math.PI) / 180)
  const dy = drop.lat - fix.lat
  const scale = 78 / Math.max(Math.abs(dx), Math.abs(dy), 0.022)
  return (
    <figure className="plot">
      <svg
        viewBox="0 0 360 210"
        role="img"
        aria-label="Rider position relative to your delivery pin, north up"
      >
        <defs>
          <pattern id="grid" width="24" height="24" patternUnits="userSpaceOnUse">
            <path d="M0 24V0H24" stroke="#d2dcd1" fill="none" />
          </pattern>
        </defs>
        <rect width="360" height="210" fill="url(#grid)" />
        <MapPin x={164} y={75} width="32" height="32" color="#176344" />
        <circle
          cx={180 + dx * scale}
          cy={105 + dy * scale}
          r="9"
          stroke="white"
          strokeWidth="3"
          fill="#B52920"
        />
        <text x="16" y="26">
          ↑ N
        </text>
      </svg>
      <figcaption>
        <span>
          <i className="rider-dot" />
          Rider
        </span>
        <span>
          <MapPin />
          Delivery pin
        </span>
      </figcaption>
    </figure>
  )
}
