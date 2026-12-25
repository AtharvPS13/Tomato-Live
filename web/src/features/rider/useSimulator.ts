import { useEffect, useRef, useState } from 'react'
import { failure, RequestError, type Client, type Schema } from '../../api/client'

export function useSimulator(client: Client) {
  const [sharing, start] = useState(false),
    [moving, move] = useState(false),
    [confirming, confirm] = useState(false)
  const [error, show] = useState(''),
    [fix, trust] = useState<{ receipt: Schema['Receipt']; offset: number }>()
  const [now, tick] = useState(Date.now)
  const step = useRef(0)
  const running = useRef(false)
  useEffect(() => {
    if (!fix) return
    const t = setInterval(() => tick(Date.now()), 1000)
    return () => clearInterval(t)
  }, [fix])
  const age = fix
    ? Math.max(0, Math.floor((now + fix.offset - Date.parse(fix.receipt.received_at)) / 1000))
    : null
  useEffect(() => {
    if (!sharing) return
    const scope = new AbortController()
    function stop() {
      scope.abort()
      start(false)
      show('Sharing paused. Start simulated GPS again when you’re ready.')
    }
    const hide = () => {
      if (document.hidden) stop()
    }
    async function post() {
      if (running.current || scope.signal.aborted) return
      if (document.hidden || !navigator.onLine) {
        stop()
        return
      }
      running.current = true
      try {
        const point = { lat: 18.52 + step.current * 0.00025, lng: 73.86 }
        const result = await client.locate(point, scope.signal)
        if (scope.signal.aborted) return
        show('')
        confirm(result.confirming)
        if (!result.confirming) {
          tick(Date.now())
          trust({ receipt: result.fix, offset: result.offset })
          if (moving) step.current = Math.min(step.current + 1, 72)
        }
      } catch (e) {
        if (scope.signal.aborted) return
        if (e instanceof RequestError && e.status === 409)
          show('That fix was out of date. Waiting for the next one.')
        else {
          show(failure(e))
          if (e instanceof RequestError && e.status === 403) {
            trust(undefined)
            start(false)
          }
        }
      } finally {
        running.current = false
      }
    }
    document.addEventListener('visibilitychange', hide)
    window.addEventListener('offline', stop)
    void post()
    const timer = setInterval(post, 5000)
    return () => {
      scope.abort()
      clearInterval(timer)
      document.removeEventListener('visibilitychange', hide)
      window.removeEventListener('offline', stop)
    }
  }, [client, sharing, moving])
  return { sharing, start, moving, move, confirming, age, error, fix: fix?.receipt }
}
