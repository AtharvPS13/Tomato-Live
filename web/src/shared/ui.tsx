import { useEffect, useRef, useState } from 'react'
import {
  AlertCircle,
  Check,
  Copy,
  LoaderCircle,
  ReceiptText,
  X,
  ArrowRight,
  Search,
} from 'lucide-react'
import type { Order } from '../api/client'
import { uuid, RequestError, failure } from '../api/client'
import { terminal } from '../features/customer/state'
export const money = (total: number) =>
  new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR' }).format(total / 100)
export const ref = (id: string) => '#' + id.slice(0, 8).toUpperCase()
export const stage = {
  PLACED: 'Order placed',
  ACCEPTED: 'Preparing order',
  READY: 'Ready for pickup',
  PICKED_UP: 'On the way',
  DELIVERED: 'Delivered',
  CANCELLED: 'Cancelled',
}
export const clock = (s: string) =>
  new Date(s).toLocaleTimeString('en-IN', { hour: 'numeric', minute: '2-digit' })
export function Busy({ busy = false, label = 'Working' }: { busy?: boolean; label?: string }) {
  const [slow, set] = useState(false)
  useEffect(() => {
    if (busy) {
      const t = setTimeout(() => set(true), 3000)
      return () => clearTimeout(t)
    }
    set(false)
  }, [busy])
  return busy ? (
    <span className="busy" role="status">
      <LoaderCircle className="spin" />
      {slow ? 'Still connecting…' : label}
    </span>
  ) : null
}
export function useWait() {
  const [until, set] = useState(0)
  const [now, tick] = useState(Date.now)
  useEffect(() => {
    if (until > Date.now()) {
      const timer = setInterval(() => {
        tick(Date.now())
        if (Date.now() >= until) clearInterval(timer)
      }, 500)
      return () => clearInterval(timer)
    }
  }, [until])
  const wait = Math.max(0, Math.ceil((until - now) / 1000))
  return {
    wait,
    cooledDown: until > 0 && wait === 0,
    record: (e: unknown) => {
      tick(Date.now())
      set(e instanceof RequestError ? e.retryAt : 0)
    },
  }
}
export function Notice({ message, wait = 0 }: { message: string; wait?: number }) {
  return message ? (
    <div className="notice" role="alert">
      <AlertCircle />
      <span>
        {message} {wait > 0 && <span aria-live="off">Try again in {wait}s.</span>}
      </span>
    </div>
  ) : null
}
export function CopyRef({ id, sample = false }: { id: string; sample?: boolean }) {
  const [copy, set] = useState('')
  useEffect(() => {
    if (copy === 'Copied') {
      const t = setTimeout(() => set(''), 2000)
      return () => clearTimeout(t)
    }
  }, [copy])
  return (
    <div className="copy">
      <code translate="no">{ref(id)}</code>
      {!sample && (
        <button
          className="plain"
          aria-label="Copy order ID"
          title="Copy order ID"
          onClick={async () => {
            try {
              await navigator.clipboard.writeText(id)
              set('Copied')
            } catch {
              set(id)
            }
          }}
        >
          {copy === 'Copied' ? <Check /> : <Copy />}
        </button>
      )}
      <span role="status">{copy}</span>
    </div>
  )
}
export function Receipt({ order, sample = false }: { order: Order; sample?: boolean }) {
  return (
    <>
      <div className="row">
        <h2>
          <ReceiptText />
          Order details
        </h2>
        <CopyRef id={order.id} sample={sample} />
      </div>
      {order.basket && (
        <section className="bill">
          <h3>{order.basket.restaurant}</h3>
          {order.basket.items.map((item) => (
            <div key={item.id} className="row">
              <span>
                {item.quantity} × {item.name}
              </span>
              <span>{money(item.quantity * item.price)}</span>
            </div>
          ))}
        </section>
      )}
      <div className="row price">
        <span>Order total</span>
        <strong>{money(order.total)}</strong>
      </div>
      <div className="row">
        <span>{order.demo ? 'Demo payment' : 'Payment'}</span>
        {order.payment_status === 'PAID' ? (
          <strong className="good">
            <Check />
            Paid
          </strong>
        ) : (
          <strong>Pending</strong>
        )}
      </div>
    </>
  )
}
export function Lookup({
  onOpen,
  label = 'Open an order',
  disabled = false,
}: {
  onOpen: (id: string) => Promise<void>
  label?: string
  disabled?: boolean
}) {
  const submitting = useRef(false)
  const [id, set] = useState(''),
    [busy, start] = useState(false),
    [error, show] = useState('')
  const input = useRef<HTMLInputElement>(null)
  return (
    <form
      className="stack"
      onSubmit={async (e) => {
        e.preventDefault()
        if (submitting.current || disabled) return
        if (!uuid.test(id.trim())) {
          show('Enter a full order ID, including the dashes.')
          input.current?.focus()
          return
        }
        submitting.current = true
        start(true)
        show('')
        try {
          await onOpen(id.trim().toLowerCase())
          set('')
        } catch (e) {
          show(failure(e))
        } finally {
          submitting.current = false
          start(false)
        }
      }}
    >
      <h2>
        <Search />
        {label}
      </h2>
      <label>
        Order ID
        <input
          name="order"
          ref={input}
          required
          autoComplete="off"
          spellCheck={false}
          placeholder="Paste the full order ID"
          value={id}
          onChange={(e) => {
            set(e.target.value)
            show('')
          }}
          readOnly={busy}
        />
      </label>
      <Notice message={error} />
      <button className="primary" disabled={busy || disabled}>
        {busy ? (
          <Busy busy label="Opening…" />
        ) : (
          <>
            Open order
            <ArrowRight />
          </>
        )}
      </button>
    </form>
  )
}
export function Cancel({
  order,
  disabled,
  onConfirm,
}: {
  order: Order
  disabled?: boolean
  onConfirm: (reason: string) => Promise<void>
}) {
  const submitting = useRef(false)
  const dialog = useRef<HTMLDialogElement>(null),
    opener = useRef<HTMLButtonElement>(null)
  const [reason, set] = useState(''),
    [busy, start] = useState(false),
    [error, show] = useState('')
  if (terminal(order.status)) return null
  return (
    <>
      <button
        ref={opener}
        className="plain danger"
        disabled={disabled}
        onClick={() => dialog.current?.showModal()}
      >
        Cancel order
      </button>
      <dialog
        ref={dialog}
        aria-labelledby="cancel-title"
        onCancel={(e) => {
          if (busy) e.preventDefault()
        }}
        onClose={() => opener.current?.focus()}
      >
        <form
          className="stack"
          onSubmit={async (e) => {
            e.preventDefault()
            if (submitting.current || !reason.trim()) return
            submitting.current = true
            start(true)
            show('')
            try {
              await onConfirm(reason.trim())
              dialog.current?.close()
            } catch (e) {
              show(failure(e))
            } finally {
              submitting.current = false
              start(false)
            }
          }}
        >
          <div className="row">
            <h2 id="cancel-title">Cancel {ref(order.id)}?</h2>
            <button
              type="button"
              className="plain"
              disabled={busy}
              aria-label="Close"
              onClick={() => dialog.current?.close()}
            >
              <X />
            </button>
          </div>
          <p>This will stop the order. You can’t undo it.</p>
          <label>
            Reason for cancellation
            <textarea
              name="reason"
              autoComplete="off"
              value={reason}
              required
              maxLength={500}
              onChange={(e) => set(e.target.value)}
              readOnly={busy}
            />
          </label>
          <Notice message={error} />
          <button className="primary" disabled={!reason.trim() || busy}>
            {busy ? <Busy busy label="Cancelling…" /> : 'Confirm cancellation'}
          </button>
          <button
            className="secondary"
            type="button"
            disabled={busy}
            onClick={() => dialog.current?.close()}
          >
            Keep order
          </button>
        </form>
      </dialog>
    </>
  )
}
