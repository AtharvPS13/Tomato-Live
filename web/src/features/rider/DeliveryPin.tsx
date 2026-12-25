import { useEffect, useRef, useState } from 'react'
import { MapPin } from 'lucide-react'
import { denied, failure, type Client, type Point } from '../../api/client'
import { Notice } from '../../shared/ui'

export function DeliveryPin({ client, id }: { client: Client; id: string }) {
  const pending = useRef<AbortController | null>(null)
  const [point, set] = useState<Point>()
  const [busy, start] = useState(false)
  const [error, show] = useState('')

  useEffect(() => {
    function clear() {
      pending.current?.abort()
      pending.current = null
      set(undefined)
      start(false)
    }
    const timer = point ? window.setTimeout(clear, 60000) : undefined
    document.addEventListener('visibilitychange', clear)
    window.addEventListener('offline', clear)
    window.addEventListener('pagehide', clear)
    return () => {
      pending.current?.abort()
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', clear)
      window.removeEventListener('offline', clear)
      window.removeEventListener('pagehide', clear)
    }
  }, [point])

  async function reveal() {
    if (pending.current || document.hidden) return
    const c = new AbortController()
    pending.current = c
    start(true)
    show('')
    try {
      const location = await client.deliveryPin(id, c.signal)
      if (!c.signal.aborted) set(location)
    } catch (e) {
      if (!c.signal.aborted)
        show(denied(e) ? 'Delivery pin unavailable. Refresh your assignments.' : failure(e))
    } finally {
      if (pending.current === c) {
        pending.current = null
        start(false)
      }
    }
  }
  return (
    <div className="stack">
      {point && (
        <div role="status">
          <strong className="pin">{point.lat.toFixed(5)}, {point.lng.toFixed(5)}</strong>
          <p>Fixed delivery point. Hides automatically after one minute.</p>
        </div>
      )}
      <button className="secondary" disabled={busy} onClick={() => point ? set(undefined) : void reveal()}>
        <MapPin />
        {point ? 'Hide delivery pin' : busy ? 'Checking assignment…' : 'Show delivery pin'}
      </button>
      <Notice message={error} />
    </div>
  )
}
