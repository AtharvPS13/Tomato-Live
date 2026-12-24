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
  type Schema,
} from '../../api/client'
import { Busy, CopyRef, Lookup, Notice, clock, ref } from '../../shared/ui'
import { Inbox } from './Inbox'
import { useSimulator } from './useSimulator'
function GPS({ client }: { client: Client }) {
  const gps = useSimulator(client)
  const stale = gps.age !== null && gps.age >= 60
  return (
    <section className="paper stack gps">
      <h2>
        <Radio />
        Simulated GPS
      </h2>
      <div>
        <strong className={gps.sharing && !gps.confirming && !stale ? 'good' : ''} role="status">
          {gps.confirming && gps.sharing
            ? 'Confirming location'
            : gps.sharing
              ? 'Sharing simulated fixes'
              : 'Sharing off'}
        </strong>
        <p>
          {gps.fix
            ? 'Last trusted fix at ' + clock(gps.fix.received_at) + ' · ' + gps.age + 's ago'
            : 'No trusted fix yet'}
        </p>
      </div>
      <Notice
        message={gps.error || (stale ? 'Location expired. Share a new fix to receive offers.' : '')}
      />
      {!gps.sharing && (
        <>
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
          <small>
            Starts at 18.52, 73.86. Updates every 5 seconds in this tab. Stop to pause or change
            path.
          </small>
        </>
      )}
      {gps.sharing && (
        <small>{gps.moving ? 'Moving north' : 'Holding position'} · every 5 seconds</small>
      )}
      <button
        className={gps.sharing ? 'secondary' : 'primary'}
        disabled={!navigator.onLine}
        onClick={() => gps.start(!gps.sharing)}
      >
        <Navigation />
        {gps.sharing ? 'Stop sharing' : 'Start simulated GPS'}
      </button>
    </section>
  )
}
type Job = { id: string; status: 'READY' | 'PICKED_UP' }
function pin(p: Point) {
  return p.lat.toFixed(5) + ', ' + p.lng.toFixed(5)
}
export default function Rider({ client }: { client: Client }) {
  const submitting = useRef(false)
  const [jobs, set] = useState<Job[]>([]),
    [busy, start] = useState(''),
    [error, show] = useState(''),
    [success, report] = useState('')
  const [route, plan] = useState<Schema['Route']>(),
    [refresh, again] = useState(0),
    [routeError, warn] = useState('')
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
    plan(undefined)
    set((current) => current.filter((job) => job.id !== id))
  }
  function add(id: string, status: Job['status'] = 'READY') {
    plan(undefined)
    report('')
    show('')
    set((prev) => [...prev.filter((j) => j.id !== id), { id, status }])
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
      const result = await client.move(job.id, next)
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
  const sorted = route ? route.stops.map((s) => jobs.find((j) => j.id === s.order_id)!) : jobs
  const nextIndex = route?.pickup ? sorted.findIndex((job) => job.status === 'READY') : 0
  return (
    <main id="main" className="rider">
      <h1>Rider workspace</h1>
      <div className="layout">
        <div className="stack tools">
          <GPS client={client} />
          <details className="paper">
            <summary>
              Reopen an assignment
              <ChevronDown />
            </summary>
            <Lookup
              label="Find an assigned order"
              disabled={!!busy}
              onOpen={async (id) => {
                const result = await client.read(id).catch((e) => {
                  if (denied(e)) remove(id)
                  throw e
                })
                if (result.status !== 'READY' && result.status !== 'PICKED_UP') {
                  remove(id)
                  throw new RequestError(409, 'This order is no longer assigned.')
                }
                reconcile(result)
              }}
            />
          </details>
        </div>
        <div className="stack jobs">
          <Inbox client={client} count={jobs.length} busy={!!busy} add={add} />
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
                {route ? (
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
            {!jobs.length && <p>Accept an offer or reopen an assignment to see your next stop.</p>}
            {routeError && <Notice message={routeError} />}
            {jobs.length === 2 && !route && !routeError && <p>Follow each order independently.</p>}
            {route && (
              <div className="routeinfo">
                {route.pickup && (
                  <strong>
                    <MapPin />
                    <span>
                      Shared pickup <span className="pin">{pin(route.pickup)}</span>
                    </span>
                  </strong>
                )}
                <p>
                  {Math.round(route.outbound_metres).toLocaleString('en-IN')} m outbound ·{' '}
                  {Math.round(route.saved_metres)} m saved
                </p>
              </div>
            )}
            {sorted.map((job, i) => {
              const stop = route?.stops[i]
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
                  {stop && (
                    <p>
                      <span className="pin">{pin(stop.delivery)}</span> ·{' '}
                      {stop.added_minutes
                        ? stop.added_minutes.toFixed(1) + ' extra min'
                        : 'No detour'}
                    </p>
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
