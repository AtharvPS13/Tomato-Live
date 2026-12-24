import { useCallback, useEffect, useReducer, useRef, useState } from 'react'
import { ArrowLeft, ArrowRight, MapPin, PackagePlus, ShoppingBag } from 'lucide-react'
import {
  denied,
  failure,
  RequestError,
  uuid,
  type Client,
  type Order,
  type Schema,
  type Point,
} from '../../api/client'
import { track } from '../../api/stream'
import { Busy, Cancel, Lookup, Notice, money } from '../../shared/ui'
import { Connection, Heading, Help, Plot, TicketPanel } from './Tracking'
import { initial, present, reducer, terminal } from './state'
type Selection = { order: Order; drop?: Point }
function Create({
  client,
  open,
  back,
}: {
  client: Client
  open: (s: Selection) => void
  back: () => void
}) {
  const [total, set] = useState('12900')
  const [attempt, save] = useState<{
    key: string
    body: Schema['CreateOrder']
    confirmed?: Order
  }>()
  const [busy, start] = useState(false),
    [message, show] = useState('')
  // Lock synchronously, even for two submissions before React commits the disabled button.
  const submitting = useRef(false)
  const amount = Number(total)
  const safe = /^\d+$/.test(total) && Number.isSafeInteger(amount) && amount > 0
  return (
    <form
      className="stack paper"
      onSubmit={async (e) => {
        e.preventDefault()
        if (submitting.current) return
        const form = new FormData(e.currentTarget)
        const restaurant_id = String(form.get('restaurant')).trim()
        const lat = Number(form.get('lat')),
          lng = Number(form.get('lng'))
        if (
          !attempt &&
          (!uuid.test(restaurant_id) ||
            !safe ||
            !Number.isFinite(lat) ||
            Math.abs(lat) > 90 ||
            !Number.isFinite(lng) ||
            Math.abs(lng) > 180)
        ) {
          show(
            'Enter a full restaurant UUID, valid coordinates and a positive whole amount in paise.',
          )
          return
        }
        const pending = attempt ?? {
          body: { restaurant_id, delivery: { lat, lng }, total: amount },
          key: crypto.randomUUID(),
        }
        submitting.current = true
        start(true)
        show('')
        save(pending)
        let placed = attempt?.confirmed
        try {
          placed = placed ?? (await client.create(pending.body, pending.key))
          save({ ...pending, confirmed: placed })
          const order = await client.read(placed.id)
          open({ order, drop: terminal(order.status) ? undefined : pending.body.delivery })
        } catch (e) {
          if (!placed && e instanceof RequestError && [403, 404, 409, 422].includes(e.status)) {
            save(undefined)
            show(
              e.status === 404
                ? 'Restaurant or pickup unavailable. Check the restaurant ID.'
                : failure(e),
            )
          } else
            show(
              placed
                ? 'Order placed. Retry to load its current status.'
                : 'The result is uncertain. Retry this same order to avoid a duplicate.',
            )
        } finally {
          submitting.current = false
          start(false)
        }
      }}
    >
      <h1>Create test order</h1>
      <label>
        Restaurant ID
        <input
          name="restaurant"
          spellCheck={false}
          required
          placeholder="Restaurant UUID"
          autoComplete="off"
          readOnly={!!attempt}
        />
      </label>
      <div className="coords">
        <label>
          Delivery latitude
          <input
            name="lat"
            autoComplete="off"
            required
            type="number"
            step="any"
            min="-90"
            max="90"
            defaultValue="18.538"
            readOnly={!!attempt}
          />
        </label>
        <label>
          Delivery longitude
          <input
            name="lng"
            autoComplete="off"
            required
            type="number"
            step="any"
            min="-180"
            max="180"
            defaultValue="73.86"
            readOnly={!!attempt}
          />
        </label>
      </div>
      <label>
        Total in paise
        <input
          name="amount"
          autoComplete="off"
          required
          inputMode="numeric"
          pattern="[0-9]+"
          value={total}
          onChange={(e) => set(e.target.value)}
          readOnly={!!attempt}
        />
      </label>
      <div className="row">
        <span>Test amount in INR</span>
        <strong>{safe ? money(amount) : '—'}</strong>
      </div>
      <Notice message={message} />
      <button className="primary" disabled={busy}>
        {busy ? (
          <Busy busy label="Checking order…" />
        ) : attempt ? (
          'Retry same order'
        ) : (
          <>
            Place test order
            <ArrowRight />
          </>
        )}
      </button>
      {!busy && (
        <button type="button" className="plain" onClick={back}>
          {attempt ? 'Discard retry and return' : 'Back to orders'}
        </button>
      )}
    </form>
  )
}
function Delivery({
  selection,
  client,
  leave,
  forbidden,
  onEnd,
}: {
  selection: Selection
  client: Client
  leave: () => void
  forbidden: () => void
  onEnd: () => void
}) {
  const [ticket, apply] = useReducer(reducer, selection.order, initial)
  const { order, health } = ticket
  const done = terminal(order.status)
  const owner = useRef<ReturnType<typeof track>>(null)
  const [now, tick] = useState(Date.now)
  useEffect(() => {
    if (done) return
    const stream = track(client, order.id, apply, forbidden)
    owner.current = stream
    const timer = setInterval(() => tick(Date.now()), 1000)
    return () => {
      stream.close()
      clearInterval(timer)
    }
  }, [client, order.id, done, forbidden])
  const time = now + ticket.offset
  const facts = present(ticket, time)
  const key = [order.version, health, facts.fresh, facts.estimate, facts.assigned].join('/')
  useEffect(() => {
    if (done) onEnd()
  }, [done, onEnd])
  async function cancel(reason: string) {
    try {
      apply({ type: 'read', order: await client.move(order.id, 'CANCELLED', reason) })
    } catch (e) {
      if (denied(e)) {
        forbidden()
        return
      }
      const latest = await client.read(order.id).catch(() => null)
      if (latest) apply({ type: 'read', order: latest })
      if (latest?.status !== 'CANCELLED') throw e
    }
  }
  return (
    <main id="main">
      <button className="plain back" onClick={leave}>
        <ArrowLeft />
        Another order
      </button>
      <div className="layout selected">
        <article className="paper tracker">
          <Heading ticket={ticket} now={time} />
          {!done && (
            <>
              {facts.location && selection.drop && (
                <Plot fix={facts.location} drop={selection.drop} />
              )}
              <div className="tracking-footer">
                <Connection health={health} retry={() => owner.current?.retry()} />
                {order.status === 'PLACED' && order.payment_status === 'PENDING' ? (
                  <p>
                    Copy the order ID for your test payment. This page will update when payment
                    arrives.
                  </p>
                ) : !selection.drop && facts.fresh ? (
                  <p>
                    <MapPin /> This session has no delivery pin. Only the latest timing is shown.
                  </p>
                ) : null}
              </div>
            </>
          )}
        </article>
        <TicketPanel ticket={ticket}>
          <Help
            sample={false}
            revision={key}
            ask={(question, signal) => client.ask({ order_id: order.id, question }, signal)}
            onForbidden={forbidden}
          />
          {order.status === 'PLACED' && <Cancel order={order} onConfirm={cancel} />}
        </TicketPanel>
      </div>
    </main>
  )
}
export default function Customer({ client }: { client: Client }) {
  const [selected, select] = useState<Selection>()
  const [opening, setOpening] = useState(false)
  const [create, change] = useState(false),
    [error, show] = useState('')
  const forbidden = useCallback(() => {
    select(undefined)
    show('This order is no longer available to your account.')
  }, [])
  const onEnd = useCallback(
    () => select((previous) => (previous?.drop ? { order: previous.order } : previous)),
    [],
  )
  if (selected)
    return (
      <Delivery
        onEnd={onEnd}
        selection={selected}
        client={client}
        leave={() => select(undefined)}
        forbidden={forbidden}
      />
    )
  return (
    <main id="main" className="narrow">
      {create ? (
        <Create
          client={client}
          back={() => change(false)}
          open={(s) => {
            select(s)
            change(false)
          }}
        />
      ) : (
        <section className="paper stack">
          <div className="emblem">
            <ShoppingBag />
          </div>
          <div>
            <h1>Your delivery</h1>
            <p>Track an existing order with the ID from your receipt.</p>
          </div>
          <Notice message={error} />
          <Lookup
            onOpen={async (id) => {
              show('')
              setOpening(true)
              try {
                select({ order: await client.read(id) })
              } finally {
                setOpening(false)
              }
            }}
          />
          <hr className="perforation" />
          <button
            className="secondary"
            disabled={opening}
            onClick={() => {
              change(true)
              show('')
            }}
          >
            <PackagePlus />
            Create test order
          </button>
        </section>
      )}
    </main>
  )
}
