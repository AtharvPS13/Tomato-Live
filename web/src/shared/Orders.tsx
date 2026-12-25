import { useEffect, useState } from 'react'
import {
  ArrowLeft,
  ArrowRight,
  ChefHat,
  ChevronDown,
  ChevronRight,
  ListOrdered,
  RefreshCw,
} from 'lucide-react'
import { failure, type Client, type Order, type Schema } from '../api/client'
import { Busy, Lookup, Notice, money, ref, stage } from './ui'

const date = new Intl.DateTimeFormat('en-IN', {
  day: 'numeric',
  month: 'short',
  hour: 'numeric',
  minute: '2-digit',
})

export default function Orders({
  client,
  open,
  message,
  back,
}: {
  client: Client
  open: (order: Order) => void
  message: string
  back?: () => void
}) {
  const kitchen = client.actor.role === 'restaurant'
  const [page, setPage] = useState<Schema['OrderPage']>()
  const [active, filter] = useState(false)
  const [cursors, navigate] = useState<string[]>([])
  const [revision, reload] = useState(0)
  const [pending, loading] = useState(true)
  const [error, show] = useState('')
  const [opening, lock] = useState('')
  const before = cursors.at(-1)
  useEffect(() => {
    let controller: AbortController | undefined
    let timer: number | undefined
    async function check() {
      if (document.hidden || !navigator.onLine || controller) return
      const c = new AbortController()
      controller = c
      loading(true)
      try {
        const tickets = await client.orders(before, active, c.signal)
        if (!c.signal.aborted) {
          setPage(tickets)
          show('')
        }
      } catch (e) {
        if (!c.signal.aborted) show(failure(e))
      } finally {
        if (!c.signal.aborted) {
          loading(false)
          controller = undefined
          if (kitchen && !before) timer = window.setTimeout(check, 10000)
        }
      }
    }
    function pause() {
      clearTimeout(timer)
      controller?.abort()
      controller = undefined
    }
    function resume() {
      pause()
      if (!navigator.onLine) loading(false)
      else void check()
    }
    document.addEventListener('visibilitychange', resume)
    window.addEventListener('online', resume)
    window.addEventListener('offline', resume)
    resume()
    return () => {
      pause()
      document.removeEventListener('visibilitychange', resume)
      window.removeEventListener('online', resume)
      window.removeEventListener('offline', resume)
    }
  }, [client, active, before, revision, kitchen])

  function changePage(next: string[]) {
    navigate(next)
    setPage(undefined)
    loading(true)
    show('')
    window.scrollTo(0, 0)
  }
  async function select(id: string) {
    if (opening) return
    lock(id)
    try {
      open(await client.read(id))
    } finally {
      lock('')
    }
  }
  return (
    <main id="main" className="orders stack">
      {back && (
        <button className="plain" onClick={back}>
          <ArrowLeft />
          Restaurants
        </button>
      )}
      <div className="row section-title">
        <div>
          <span className="kicker">
            {kitchen ? <ChefHat /> : <ListOrdered />}
            {kitchen ? (page?.restaurant ?? 'Restaurant') : 'Delivery history'}
          </span>
          <h1>{kitchen ? 'Kitchen orders' : 'My orders'}</h1>
        </div>
        <button
          className="secondary"
          disabled={pending || !navigator.onLine}
          onClick={() => reload((r) => r + 1)}
        >
          <RefreshCw className={pending ? 'spin' : ''} />
          Refresh
        </button>
      </div>
      <div className="row section-title">
        <div className="filters" aria-label="Filter orders" role="group">
          {['All orders', 'Active'].map((name, i) => (
            <button
              key={name}
              aria-pressed={active === !!i}
              onClick={() => {
                if (active !== !!i) {
                  filter(!!i)
                  changePage([])
                }
              }}
            >
              {name}
            </button>
          ))}
        </div>
        {kitchen && !before && <small>Checks every 10 seconds while visible</small>}
      </div>
      <Notice message={message} />
      <Notice message={error} />
      <div className="paper orderlist">
        {!page && <Busy busy={pending} label="Loading orders…" />}
        {page && !page.orders.length && (
          <div className="empty">
            <ListOrdered />
            <h2>{before ? 'No older orders' : active ? 'No active orders' : 'No orders yet'}</h2>
            <p>
              {kitchen
                ? 'New orders appear here when customers check out.'
                : 'Your orders will appear here after checkout.'}
            </p>
          </div>
        )}
        {page?.orders.map((o) => {
          const items = o.basket?.items
          const awaiting = o.status === 'PLACED' && o.payment_status === 'PENDING'
          return (
            <button
              className="order-row"
              key={o.id}
              disabled={!!opening}
              onClick={() => void select(o.id).catch((e) => show(failure(e)))}
            >
              <span className="order-title">
                <strong>{kitchen ? ref(o.id) : (o.basket?.restaurant ?? ref(o.id))}</strong>
                <time dateTime={o.placed_at}>{date.format(new Date(o.placed_at))}</time>
              </span>
              <span className="order-summary">
                {items?.map((l) => l.quantity + ' × ' + l.name).join(' · ') ?? 'Test order'}
              </span>
              <span
                className={
                  'order-state ' +
                  (awaiting ? 'pending' : o.status === 'CANCELLED' ? 'cancelled' : '')
                }
              >
                {awaiting ? 'Awaiting payment' : stage[o.status]}
              </span>
              <span className="order-total">
                {money(o.total)}
                <small>{o.payment_status === 'PAID' ? 'Paid' : 'Unpaid'}</small>
              </span>
              {opening === o.id ? <RefreshCw className="spin" /> : <ChevronRight />}
            </button>
          )
        })}
      </div>
      {(before || page?.next_before) && (
        <div className="row">
          <button
            className="secondary"
            disabled={!before}
            onClick={() => changePage(cursors.slice(0, -1))}
          >
            <ArrowLeft />
            Newer
          </button>
          <button
            className="secondary"
            disabled={!page?.next_before}
            onClick={() => page?.next_before && changePage([...cursors, page.next_before])}
          >
            Older
            <ArrowRight />
          </button>
        </div>
      )}
      <details className="paper">
        <summary>
          Find by order ID
          <ChevronDown />
        </summary>
        <Lookup disabled={!!opening} onOpen={select} />
      </details>
    </main>
  )
}
