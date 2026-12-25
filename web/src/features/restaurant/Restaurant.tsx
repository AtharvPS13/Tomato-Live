import { useCallback, useEffect, useRef, useState } from 'react'
import { Check, ChefHat, CookingPot, HandPlatter, RefreshCw, ArrowLeft } from 'lucide-react'
import { Busy, Cancel, Lookup, Notice, Receipt, stage } from '../../shared/ui'
import { denied, failure, RequestError, type Client, type Order } from '../../api/client'
const notes = {
  PLACED: 'Check the payment and accept when the kitchen can start.',
  ACCEPTED: 'Mark the order ready once it is packed for pickup.',
  READY: 'Handoff pending. The rider will confirm pickup.',
  PICKED_UP: 'The rider has collected the order.',
  DELIVERED: 'The delivery is complete.',
  CANCELLED: 'This ticket is closed.',
}
function Kitchen({
  client,
  initial,
  close,
}: {
  client: Client
  initial: Order
  close: (reason?: string) => void
}) {
  const [order, set] = useState(initial),
    [busy, start] = useState(''),
    [error, show] = useState(''),
    [expired, mark] = useState(false)
  const request = useRef<AbortController | null>(null)
  const unpaid = order.payment_status === 'PENDING' && order.status === 'PLACED'
  const next =
    order.status === 'PLACED' && !unpaid ? 'ACCEPTED' : order.status === 'ACCEPTED' ? 'READY' : null
  const refresh = useCallback(async () => {
    if (request.current || document.hidden || !navigator.onLine) return
    const c = new AbortController()
    request.current = c
    start('refresh')
    try {
      const row = await client.read(initial.id, c.signal)
      if (!c.signal.aborted) {
        set(row)
        show('')
      }
    } catch (e) {
      if (!c.signal.aborted) {
        if (denied(e)) close(failure(e))
        else show(failure(e))
      }
    } finally {
      if (request.current === c) {
        request.current = null
        start('')
      }
    }
  }, [initial.id, client, close])
  useEffect(() => {
    const returned = () => {
      if (!document.hidden) void refresh()
    }
    document.addEventListener('visibilitychange', returned)
    window.addEventListener('online', returned)
    return () => {
      document.removeEventListener('visibilitychange', returned)
      window.removeEventListener('online', returned)
      request.current?.abort()
    }
  }, [refresh])
  useEffect(() => {
    if (!unpaid) return
    let count = 0
    const id = window.setInterval(() => {
      if (document.hidden || !navigator.onLine) return
      void refresh()
      if (++count === 12) {
        clearInterval(id)
        mark(true)
      }
    }, 5000)
    return () => clearInterval(id)
  }, [unpaid, refresh])
  async function transition(target: Order['status'], reason?: string) {
    if (request.current) return
    const c = new AbortController()
    request.current = c
    start(target)
    show('')
    try {
      set(await client.move(order.id, target, reason))
    } catch (e) {
      if (denied(e)) {
        close(failure(e))
        return
      }
      try {
        const latest = await client.read(order.id, c.signal)
        set(latest)
        if (latest.status === target) return
      } catch (err) {
        if (denied(err)) {
          close(failure(err))
          return
        }
      }
      const message =
        e instanceof RequestError && e.status === 409
          ? 'The order changed. Review the latest ticket.'
          : failure(e)
      show(message)
      if (reason) throw e
    } finally {
      request.current = null
      start('')
    }
  }
  return (
    <main id="main">
      <button className="plain back" disabled={!!busy} onClick={() => close()}>
        <ArrowLeft />
        Another ticket
      </button>
      <div className="layout selected">
        <article className="paper ticket kitchen">
          <Receipt order={order} />
          <hr className="perforation" />
          <div className="stack">
            <div className="statusline">
              <div className="emblem">
                {order.status === 'ACCEPTED' ? (
                  <CookingPot />
                ) : order.status === 'READY' ? (
                  <HandPlatter />
                ) : (
                  <ChefHat />
                )}
              </div>
              <div>
                <h1 aria-live="polite">{unpaid ? 'Waiting for payment' : stage[order.status]}</h1>
                <p>
                  {unpaid ? 'You can accept once the signed payment arrives.' : notes[order.status]}
                </p>
              </div>
            </div>
            <Notice message={error} />
            {next && (
              <button
                className="primary next"
                disabled={!!busy || !navigator.onLine}
                onClick={() => void transition(next)}
              >
                {busy === next ? (
                  <Busy busy label="Updating…" />
                ) : next === 'ACCEPTED' ? (
                  <>
                    <Check />
                    Accept order
                  </>
                ) : (
                  <>
                    <HandPlatter />
                    Mark ready
                  </>
                )}
              </button>
            )}
            {unpaid && (
              <button className="primary" disabled>
                Accept order
              </button>
            )}
          </div>
        </article>
        <aside className="paper stack">
          <h2>
            <ChefHat />
            Kitchen ticket
          </h2>
          <p>
            {unpaid && !expired
              ? 'Checking payment every five seconds for up to a minute.'
              : 'Refresh to check the latest order status.'}
          </p>
          <button
            className="secondary"
            disabled={!!busy || !navigator.onLine}
            onClick={() => void refresh()}
          >
            {busy === 'refresh' ? (
              <Busy busy label="Refreshing…" />
            ) : (
              <>
                <RefreshCw />
                Refresh ticket
              </>
            )}
          </button>
          {['PLACED', 'ACCEPTED', 'READY'].includes(order.status) && (
            <Cancel
              disabled={!!busy}
              order={order}
              onConfirm={(reason) => transition('CANCELLED', reason)}
            />
          )}
        </aside>
      </div>
    </main>
  )
}
export default function Restaurant({ client }: { client: Client }) {
  const [order, set] = useState<Order>(),
    [error, show] = useState('')
  const close = useCallback((msg = '') => {
    set(undefined)
    show(msg)
  }, [])
  return order ? (
    <Kitchen client={client} initial={order} close={close} />
  ) : (
    <main id="main" className="narrow stack paper">
      <div className="emblem">
        <ChefHat />
      </div>
      <div>
        <h1>Kitchen ticket</h1>
        <p>Check payment and prepare one order at a time.</p>
      </div>
      <Notice message={error} />
      <Lookup
        label="Open a ticket"
        onOpen={async (id) => {
          show('')
          set(await client.read(id))
        }}
      />
    </main>
  )
}
