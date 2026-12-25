import { useEffect, useRef, useState } from 'react'
import {
  Bike,
  Navigation,
  MapPin,
  PackageCheck,
  Route as RouteIcon,
  Radio,
  ChevronDown,
  Check,
  HandPlatter,
  RefreshCw,
} from 'lucide-react'
import {
  denied,
  failure,
  RequestError,
  type Client,
  type Order,
  type Point,
  type RoutePlan,
  type Schema,
} from '../../api/client'
import { Busy, CopyRef, Notice, clock, ref } from '../../shared/ui'
import { Parcel } from '../../shared/Parcel'
import { DeliveryPin } from './DeliveryPin'
import { Inbox } from './Inbox'
import { useSimulator } from './useSimulator'
function GPS({ gps }: { gps: ReturnType<typeof useSimulator> }) {
  const stale = gps.age !== null && gps.age >= 60
  return (
    <section className="paper stack gps">
      <h2>
        <Radio />
        {gps.sharing ? 'Online' : 'Offline'}
      </h2>
      <p>Go online to receive nearby offers. Keep this tab visible. Only simulated GPS is used.</p>
      <button
        className={gps.sharing ? 'secondary' : 'primary'}
        disabled={!navigator.onLine && !gps.sharing}
        onClick={() => gps.start(!gps.sharing)}
      >
        <Navigation />
        {gps.sharing ? 'Go offline' : 'Go online'}
      </button>
      {gps.sharing && (
        <small role="status">
          {gps.confirming
            ? 'Confirming location'
            : gps.fix
              ? 'Last trusted fix at ' + clock(gps.fix.received_at) + ' · ' + gps.age + 's ago'
              : 'Connecting…'}
        </small>
      )}
      <Notice
        message={
          gps.error || (gps.sharing && stale ? 'Location expired. Waiting for a fresh update.' : '')
        }
      />
      {!gps.sharing && (
        <details>
          <summary>
            Simulation settings
            <ChevronDown />
          </summary>
          <label>
            Exercise path
            <select
              name="path"
              value={gps.moving ? 'move' : 'hold'}
              onChange={(e) => gps.move(e.target.value === 'move')}
            >
              <option value="hold">Hold position</option>
              <option value="move">Move north toward delivery</option>
            </select>
          </label>
        </details>
      )}
    </section>
  )
}
type Job = Schema['Assignment']
function pin(p: Point) {
  return p.lat.toFixed(5) + ', ' + p.lng.toFixed(5)
}
export default function Rider({ client }: { client: Client }) {
  const gps = useSimulator(client)
  const [sync, resync] = useState(0)
  const [syncError, warnSync] = useState('')
  const submitting = useRef(false)
  const [codes, setCodes] = useState<Record<string, string>>({})
  const [jobs, set] = useState<Job[]>([]),
    [busy, start] = useState(''),
    [error, show] = useState(''),
    [success, report] = useState('')
  const [route, plan] = useState<RoutePlan>(),
    [refresh, again] = useState(0),
    [routeError, warn] = useState('')
  useEffect(() => {
    if (busy) return
    let pending: AbortController | undefined
    async function load() {
      if (document.hidden || !navigator.onLine || pending || submitting.current) return
      const c = new AbortController()
      pending = c
      try {
        const next = await client.assignments(c.signal)
        if (c.signal.aborted || submitting.current) return
        set((previous) =>
          previous.length === next.length &&
          previous.every(
            (job, i) =>
              job.id === next[i].id &&
              job.status === next[i].status &&
              job.restaurant === next[i].restaurant,
          )
            ? previous
            : next,
        )
        warnSync('')
      } catch (e) {
        if (c.signal.aborted) return
        if (denied(e)) set([])
        warnSync('Could not refresh assignments. Try again.')
      } finally {
        pending = undefined
      }
    }
    void load()
    const timer = window.setInterval(load, 15000)
    document.addEventListener('visibilitychange', load)
    window.addEventListener('online', load)
    return () => {
      pending?.abort()
      clearInterval(timer)
      document.removeEventListener('visibilitychange', load)
      window.removeEventListener('online', load)
    }
  }, [client, busy, sync])
  useEffect(() => {
    const scope = new AbortController()
    warn('')
    plan(undefined)
    if (jobs.length === 2)
      client
        .route(scope.signal)
        .then((result) => {
          if (
            !scope.signal.aborted &&
            result.stops.length === 2 &&
            jobs.every((j) => result.stops.some((s) => s.order_id === j.id))
          )
            plan(result)
        })
        .catch((e) => {
          if (scope.signal.aborted) return
          if (e instanceof RequestError && e.status === 403) {
            set([])
            show('This account can no longer access these assignments.')
            return
          }
          if (!(e instanceof RequestError && e.status === 404))
            warn('Could not load the paired route. You can still complete each order.')
        })
    return () => scope.abort()
  }, [client, jobs, refresh])
  function remove(id: string) {
    setCodes((current) => Object.fromEntries(Object.entries(current).filter(([key]) => key !== id)))
    plan(undefined)
    set((current) => current.filter((job) => job.id !== id))
  }
  function add(id: string, status: Job['status'] = 'READY') {
    plan(undefined)
    report('')
    show('')
    set((prev) => [
      ...prev.filter((j) => j.id !== id),
      { id, status, restaurant: prev.find((j) => j.id === id)?.restaurant ?? null },
    ])
    resync((i) => i + 1)
  }
  function reconcile(order: Order) {
    if (order.status === 'READY' || order.status === 'PICKED_UP') add(order.id, order.status)
    else remove(order.id)
  }
  async function change(job: Job) {
    if (submitting.current) return
    submitting.current = true
    const next = job.status === 'READY' ? 'PICKED_UP' : 'DELIVERED'
    start(job.id)
    show('')
    report('')
    try {
      const result = await client.move(
        job.id,
        next,
        undefined,
        next === 'DELIVERED' ? codes[job.id]?.trim() || undefined : undefined,
      )
      reconcile(result)
      if (result.status === 'DELIVERED') report('Delivered ' + ref(job.id))
    } catch (e) {
      if (denied(e)) {
        remove(job.id)
        show(failure(e))
        return
      }
      try {
        reconcile(await client.read(job.id))
      } catch (err) {
        if (denied(err)) {
          remove(job.id)
          show('Assignment released. You no longer have access.')
          return
        }
      }
      show(failure(e))
    } finally {
      submitting.current = false
      start('')
    }
  }
  const currentRoute =
    route && jobs.length === 2 && route.stops.every((s) => jobs.some((j) => j.id === s.order_id))
      ? route
      : undefined
  const sorted = currentRoute
    ? currentRoute.stops.map((s) => jobs.find((j) => j.id === s.order_id)!)
    : jobs
  const nextIndex = currentRoute?.pickup ? sorted.findIndex((job) => job.status === 'READY') : 0
  return (
    <main id="main" className="rider">
      <h1>Rider workspace</h1>
      <div className="layout">
        <div className="stack tools">
          <GPS gps={gps} />
        </div>
        <div className="stack jobs">
          <Inbox
            waiting={gps.sharing}
            stop={gps.start}
            client={client}
            count={jobs.length}
            busy={!!busy}
            add={add}
          />
          <Notice message={error} />
          {success && (
            <p className="good toast" role="status">
              <Check />
              {success}
            </p>
          )}
          <section className={'paper stack assignments' + (jobs.length ? ' active' : '')}>
            <div className="row">
              <h2>
                {currentRoute ? (
                  <>
                    <RouteIcon />
                    Two-stop route
                  </>
                ) : (
                  <>
                    <Bike />
                    Assigned deliveries
                  </>
                )}
              </h2>
              {jobs.length === 2 && (
                <button
                  className="plain"
                  onClick={() => again((i) => i + 1)}
                  aria-label="Refresh route"
                >
                  <RefreshCw />
                </button>
              )}
            </div>
            <Notice message={syncError} />
            {syncError && (
              <button className="secondary" onClick={() => resync((i) => i + 1)}>
                Retry assignments
              </button>
            )}
            {!jobs.length && <p>Accepted deliveries will appear here automatically.</p>}
            {routeError && <Notice message={routeError} />}
            {jobs.length === 2 && !currentRoute && !routeError && (
              <p>Follow each order independently.</p>
            )}
            {currentRoute && (
              <div className="routeinfo">
                {currentRoute.pickup && (
                  <strong>
                    <MapPin />
                    <span>
                      Shared pickup <span className="pin">{pin(currentRoute.pickup)}</span>
                    </span>
                  </strong>
                )}
                <p>
                  {Math.round(currentRoute.outbound_metres).toLocaleString('en-IN')} m outbound ·{' '}
                  {Math.round(currentRoute.saved_metres)} m saved
                </p>
              </div>
            )}
            {sorted.map((job, i) => {
              const stop = currentRoute?.stops[i]
              const pickup = job.status === 'READY'
              return (
                <article className="job stack" key={job.id}>
                  <div className="row">
                    <h3>
                      {stop && <b>{i + 1}</b>}
                      {pickup
                        ? 'Collect order'
                        : stop
                          ? i === nextIndex
                            ? 'Next delivery'
                            : 'Delivery stop'
                          : 'Ready to deliver'}
                    </h3>
                    <CopyRef id={job.id} />
                  </div>
                  {job.restaurant && <strong>{job.restaurant}</strong>}
                  <Parcel id={job.id} />
                  {pickup ? (
                    <small>The delivery pin unlocks once you confirm pickup.</small>
                  ) : (
                    <DeliveryPin client={client} id={job.id} />
                  )}
                  {stop && (
                    <p>
                      {stop.added_minutes
                        ? stop.added_minutes.toFixed(1) + ' extra min'
                        : 'No detour'}
                    </p>
                  )}
                  {!pickup && (
                    <label>
                      Delivery code (if required)
                      <input
                        autoComplete="off"
                        value={codes[job.id] ?? ''}
                        maxLength={10}
                        onChange={(e) =>
                          setCodes((previous) => ({ ...previous, [job.id]: e.target.value }))
                        }
                        disabled={!!busy}
                      />
                    </label>
                  )}
                  <button
                    className={i === nextIndex ? 'primary' : 'secondary'}
                    disabled={!!busy}
                    onClick={() => change(job)}
                  >
                    {busy === job.id ? (
                      <Busy busy label="Updating…" />
                    ) : pickup ? (
                      <>
                        <HandPlatter />
                        Confirm pickup
                      </>
                    ) : (
                      <>
                        <PackageCheck />
                        Mark delivered
                      </>
                    )}
                  </button>
                </article>
              )
            })}
          </section>
        </div>
      </div>
    </main>
  )
}
