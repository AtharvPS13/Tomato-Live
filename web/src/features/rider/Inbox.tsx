import { useEffect, useRef, useState } from 'react'
import { Inbox as Tray, PackageOpen, Check } from 'lucide-react'
import { RequestError, failure, type Client, type Schema } from '../../api/client'
import { ref, Notice, Busy } from '../../shared/ui'

export function Inbox({
  client,
  waiting,
  stop,
  busy,
  add,
  count,
}: {
  client: Client
  waiting: boolean
  stop: (online: boolean) => void
  busy: boolean
  add: (id: string) => void
  count: number
}) {
  const [offers, set] = useState<Schema['Offer'][]>([]),
    [error, show] = useState('')
  const [accepting, start] = useState(''),
    [update, bump] = useState(0)
  const [retry, save] = useState<Schema['Offer']>()
  const acceptingRef = useRef(false)
  useEffect(() => {
    if (!waiting) {
      set([])
      save(undefined)
      show('')
      return
    }
    if (accepting || busy) return
    let empty = 0,
      failures = 0,
      timer: number | undefined,
      observation: AbortController | undefined
    const check = async () => {
      if (document.hidden || !navigator.onLine || acceptingRef.current || observation) return
      const c = new AbortController()
      observation = c
      let delay = 1000
      try {
        const { offers } = await client.offers(c.signal)
        if (c.signal.aborted) return
        if (failures) show('')
        set(offers)
        failures = 0
        empty = offers.length ? 0 : empty + 1
        if (empty >= 60) delay = 5000
      } catch (e) {
        if (c.signal.aborted) return
        set([])
        if (e instanceof RequestError && e.status === 403) {
          stop(false)
          show(failure(e))
          return
        }
        delay = Math.max(
          e instanceof RequestError ? e.retryAt - Date.now() : 0,
          Math.min(15000, 1000 * 2 ** ++failures),
        )
        show('Could not refresh offers. Checking again shortly.')
      } finally {
        if (!c.signal.aborted) {
          observation = undefined
          timer = window.setTimeout(check, delay)
        }
      }
    }
    function suspend() {
      clearTimeout(timer)
      observation?.abort()
      observation = undefined
    }
    function resume() {
      suspend()
      set([])
      void check()
    }
    document.addEventListener('visibilitychange', resume)
    window.addEventListener('online', resume)
    window.addEventListener('offline', resume)
    void check()
    return () => {
      suspend()
      document.removeEventListener('visibilitychange', resume)
      window.removeEventListener('online', resume)
      window.removeEventListener('offline', resume)
    }
  }, [client, waiting, accepting, busy, update, count, stop])
  async function accept(offer: Schema['Offer']) {
    if (acceptingRef.current || busy) return
    acceptingRef.current = true
    start(offer.offer_id)
    show('')
    try {
      const result = await client.accept(offer.offer_id)
      save(undefined)
      add(result.order_id)
    } catch (e) {
      const rejected = e instanceof RequestError && [403, 404, 409].includes(e.status)
      save(rejected ? undefined : offer)
      show(
        rejected
          ? 'This offer is no longer available. Check the refreshed inbox.'
          : 'Check assigned deliveries before retrying.',
      )
    } finally {
      set([])
      start('')
      acceptingRef.current = false
      bump((i) => i + 1)
    }
  }
  return (
    <section className="paper stack inbox">
      <div className="row">
        <h2>
          <Tray />
          Offers
        </h2>
      </div>
      <Notice message={error} />
      {retry && (
        <button className="secondary" disabled={!!accepting || busy} onClick={() => accept(retry)}>
          Retry {ref(retry.order_id)}
        </button>
      )}
      {!waiting ? (
        <p>Go online to see offers here.</p>
      ) : !offers.length ? (
        <p role="status">Looking for offers while this tab is visible.</p>
      ) : (
        offers.map((o) => (
          <div key={o.offer_id} className="offer stack">
            <h3>
              <PackageOpen /> Incoming offer <code>{ref(o.order_id)}</code>
            </h3>
            <p>Offers can expire before you accept.</p>
            <button className="primary" disabled={busy || !!accepting} onClick={() => accept(o)}>
              {accepting === o.offer_id ? (
                <Busy busy label="Accepting…" />
              ) : (
                <>
                  <Check />
                  Accept offer
                </>
              )}
            </button>
          </div>
        ))
      )}
    </section>
  )
}
