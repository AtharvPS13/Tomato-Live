import { useCallback, useEffect, useReducer, useRef, useState } from 'react'
import { ArrowLeft, ArrowRight, MapPin, Check, ShoppingBag, ChevronDown } from 'lucide-react'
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
import { Busy, Cancel, Notice, money } from '../../shared/ui'
import { Connection, Heading, Help, Plot, TicketPanel } from './Tracking'
import { initial, present, reducer, terminal } from './state'
import { Parcel } from '../../shared/Parcel'
import Orders from '../../shared/Orders'
import { Menu, Storefront } from './Storefront'

type Selection = { order: Order; drop?: Point }
function Create({
  shop,
  client,
  open,
  back,
}: {
  client: Client
  shop?: Schema['Restaurant']
  open: (s: Selection) => void
  back: () => void
}) {
  const [total, set] = useState('12900')
  const [attempt, save] = useState<{
    key: string
    body: Schema['CreateOrder'] | Schema['MenuOrder']
    confirmed?: Order
  }>()
  const [busy, start] = useState(false),
    [message, show] = useState('')
  // Lock synchronously, even for two submissions before React commits the disabled button.
  const submitting = useRef(false)
  const [quantities, setQuantities] = useState<Record<string, number>>({})
  const lines =
    shop?.dishes
      .filter((d) => quantities[d.id] > 0)
      .map((d) => ({ ...d, quantity: quantities[d.id] })) ?? []
  const count = lines.reduce((sum, item) => sum + item.quantity, 0)
  const amount = shop
    ? lines.reduce((sum, item) => sum + item.quantity * item.price, 0)
    : Number(total)
  const safe = (shop || /^\d+$/.test(total)) && Number.isSafeInteger(amount) && amount > 0
  const update = (id: string, delta: number) => {
    if (submitting.current || attempt) return
    setQuantities((q) => ({ ...q, [id]: Math.max(0, Math.min(20, (q[id] ?? 0) + delta)) }))
  }
  return (
    <main id="main" className={shop ? 'checkout' : 'narrow'}>
      {shop && (
        <button className="plain back" disabled={!!attempt || busy} onClick={back}>
          <ArrowLeft /> All restaurants
        </button>
      )}
      <form
        className={shop ? 'layout selected' : 'manual'}
        onSubmit={async (e) => {
          e.preventDefault()
          if (submitting.current) return
          const form = new FormData(e.currentTarget)
          const restaurant_id = shop?.id ?? String(form.get('restaurant')).trim()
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
              shop
                ? 'Add a dish and check the delivery pin.'
                : 'Enter a full restaurant UUID, valid coordinates and a positive whole amount in paise.',
            )
            return
          }
          const pending = attempt ?? {
            body: shop
              ? {
                  restaurant_id,
                  delivery: { lat, lng },
                  menu_key: shop.key,
                  quoted_total: amount,
                  items: lines.map((l) => ({ dish_id: l.id, quantity: l.quantity })),
                }
              : { restaurant_id, delivery: { lat, lng }, total: amount },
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
                shop && [404, 409, 422].includes(e.status)
                  ? 'This menu or price has changed. Return to restaurants and choose again.'
                  : e.status === 404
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
        {shop && (
          <Menu shop={shop} quantities={quantities} update={update} locked={!!attempt || busy} />
        )}
        <aside className="paper stack cart">
          {shop ? (
            <>
              <h2>
                <ShoppingBag />
                Your cart
              </h2>
              {!count ? (
                <p>Add dishes from the menu to get started.</p>
              ) : (
                <div className="bill cart-lines">
                  {lines.map((l) => (
                    <div className="row" key={l.id}>
                      <span>
                        {l.quantity} × {l.name}
                      </span>
                      <strong>{money(l.price * l.quantity)}</strong>
                    </div>
                  ))}
                </div>
              )}
            </>
          ) : (
            <>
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
            </>
          )}
          <details open={!shop} className="delivery-pin">
            <summary>
              <span>
                <MapPin />
                Delivery pin
              </span>
              <ChevronDown />
            </summary>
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
          </details>
          <small>
            Your parcel carries a label instead of your name. Only the assigned rider can
            open this fixed delivery pin after pickup. Your phone location stays private.
          </small>
          <div className="row cart-total" aria-live="polite">
            <span>{shop ? count + ' item' + (count === 1 ? '' : 's') : 'Test amount in INR'}</span>
            <strong>{safe || shop ? money(amount) : '—'}</strong>
          </div>
          <Notice message={message} />
          <button className="primary" disabled={busy || (!!shop && !count) || !navigator.onLine}>
            {busy ? (
              <Busy busy label="Checking order…" />
            ) : attempt ? (
              'Retry same order'
            ) : (
              <>
                {shop ? 'Place order' : 'Place test order'}
                <ArrowRight />
              </>
            )}
          </button>
          {!busy && (!shop || attempt) && (
            <button type="button" className="plain" onClick={back}>
              {attempt ? 'Discard retry and return' : 'Back to orders'}
            </button>
          )}
        </aside>
      </form>
    </main>
  )
}
function Handoff({ client, id }: { client: Client; id: string }) {
  const [code, showCode] = useState('')
  const [error, showError] = useState('')
  const [busy, setBusy] = useState(false)
  const active = useRef<AbortController | null>(null)
  useEffect(() => () => active.current?.abort(), [])
  async function reveal() {
    if (active.current) return
    const scope = new AbortController()
    active.current = scope
    setBusy(true)
    showError('')
    try {
      const result = await client.handoff(id, scope.signal)
      if (!scope.signal.aborted) showCode(result.code)
    } catch (e) {
      if (!scope.signal.aborted)
        showError(
          e instanceof RequestError && e.status === 404
            ? 'This delivery does not require a confirmation code.'
            : failure(e),
        )
    } finally {
      if (!scope.signal.aborted) {
        active.current = null
        setBusy(false)
      }
    }
  }
  return (
    <section className="stack">
      <h2>Delivery confirmation</h2>
      <p>Share the code only with your assigned rider when the parcel reaches you.</p>
      {code ? (
        <strong className="pin" role="status">{code}</strong>
      ) : (
        <button className="secondary" disabled={busy} onClick={() => void reveal()}>
          {busy ? 'Checking…' : 'Show delivery code'}
        </button>
      )}
      <Notice message={error} />
    </section>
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
  const [paying, setPaying] = useState(false)
  const [payError, showPayError] = useState('')
  const payment = useRef(false)
  async function pay() {
    if (payment.current) return
    payment.current = true
    setPaying(true)
    showPayError('')
    try {
      apply({ type: 'read', order: await client.payDemo(order.id) })
    } catch {
      // A lost response or a second tab may have completed this payment already.
      const latest = await client.read(order.id).catch(() => null)
      if (latest) apply({ type: 'read', order: latest })
      if (!latest || (latest.status === 'PLACED' && latest.payment_status === 'PENDING'))
        showPayError('Could not confirm payment. Check the order and retry.')
    } finally {
      payment.current = false
      setPaying(false)
    }
  }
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
        My orders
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
                  order.demo && order.basket ? (
                    <section className="pay-panel">
                      <p>Simulated payment only. No money will be charged.</p>
                      <Notice message={payError} />
                      <button
                        className="primary"
                        disabled={paying || !navigator.onLine}
                        onClick={() => void pay()}
                      >
                        {paying ? (
                          <Busy busy label="Confirming payment…" />
                        ) : (
                          <>
                            <Check />
                            Payment done · {money(order.total)}
                          </>
                        )}
                      </button>
                    </section>
                  ) : (
                    <p>
                      Copy the order ID for your test payment. This page will update when payment
                      arrives.
                    </p>
                  )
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
          {!terminal(order.status) && <Parcel id={order.id} />}
          {order.status === 'PICKED_UP' && <Handoff key={order.id} client={client} id={order.id} />}
          <Help
            sample={false}
            revision={key}
            ask={(question, signal) => client.ask({ order_id: order.id, question }, signal)}
            onForbidden={forbidden}
          />
          {order.status === 'PLACED' && (
            <Cancel order={order} disabled={paying} onConfirm={cancel} />
          )}
        </TicketPanel>
      </div>
    </main>
  )
}
export default function Customer({ client }: { client: Client }) {
  const [selected, select] = useState<Selection>()
  const [page, change] = useState<'browse' | 'history' | 'manual' | Schema['Restaurant']>('browse')
  const [error, show] = useState('')
  useEffect(() => {
    window.scrollTo(0, 0)
  }, [page, selected?.order.id])
  const forbidden = useCallback(() => {
    select(undefined)
    change('history')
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
        leave={() => {
          select(undefined)
          change('history')
        }}
        forbidden={forbidden}
      />
    )
  const back = () => {
    change('browse')
    show('')
  }
  if (page === 'browse')
    return (
      <Storefront
        client={client}
        message={error}
        browse={change}
        history={() => change('history')}
        manual={() => change('manual')}
      />
    )
  if (page === 'history')
    return (
      <Orders
        client={client}
        message={error}
        back={back}
        open={(order) => {
          show('')
          select({ order })
        }}
      />
    )
  return (
    <Create
      client={client}
      shop={page === 'manual' ? undefined : page}
      back={back}
      open={(s) => {
        select(s)
        show('')
        change('history')
      }}
    />
  )
}
