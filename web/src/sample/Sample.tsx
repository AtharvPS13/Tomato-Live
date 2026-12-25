import { useEffect, useState } from 'react'
import { StepBack, StepForward, RotateCcw, Play, Pause, MapPinOff, Signal } from 'lucide-react'
import { Heading, Help, TicketPanel } from '../features/customer/Tracking'
import { initial, reducer, present, type Snapshot } from '../features/customer/state'
import trace from './trace.json'
import { Neighborhood } from './Neighborhood'
const order = {
  id: 'TL-48219',
  status: 'PLACED',
  payment_status: 'PENDING',
  total: 12900,
  version: 1,
} as const
// Seconds on the synthetic timeline. The long interval has no location samples.
const marks = [0, 3, 6, 9, 12, 15, 84, 88, 95]
const labels = [
  'Order placed',
  'Payment received',
  'Preparing order',
  'Finding a rider',
  'Heading to pickup',
  'On the way',
  'Signal lost',
  'Signal restored',
  'Delivered',
]
const stamp = (s: number) => new Date(s * 1000).toISOString()
export function replay(time: number) {
  let ticket = initial(order)
  for (const frame of trace) {
    if (frame.at > time) break
    if (frame.kind)
      ticket = reducer(ticket, {
        type: 'milestone',
        data: { version: frame.version, kind: frame.kind, occurred_at: stamp(frame.at) },
      })
    else
      ticket = reducer(ticket, {
        type: 'snapshot',
        data: {
          ...frame,
          order_id: order.id,
          location_received_at:
            frame.location_received_at != null ? stamp(frame.location_received_at) : null,
        } as Snapshot,
      })
  }
  return ticket
}
export function Sample() {
  const [time, set] = useState(30),
    [running, play] = useState(false)
  const step = marks.filter((s) => time >= s).length - 1
  const end = step === marks.length - 1
  useEffect(() => {
    if (!running || end) return
    // Skip uneventful simulated time between recorded fixes. The view uses one clock.
    const timer = setInterval(() => set((t) => (t === 34 ? 84 : t + 1)), 1000)
    return () => clearInterval(timer)
  }, [running, end])
  function seek(t: number) {
    play(false)
    set(t)
  }
  const ticket = replay(time)
  const now = time * 1000
  const facts = present(ticket, now)
  return (
    <main className="layout" id="main">
      <article className="paper tracker">
        <Heading ticket={ticket} now={now} sample />
        {!end && (
          <Neighborhood
            revision={facts.fresh ? ticket.snapshot?.location_revision : null}
            stale={facts.waiting}
          />
        )}
        <section className="transport" aria-label="Sample replay controls">
          <div className="row">
            <strong>
              Step {step + 1} of {marks.length}
              <span className="stepname"> · {labels[step]}</span>
            </strong>
            <button className="plain shortcut" onClick={() => seek(facts.waiting ? 88 : 84)}>
              {facts.waiting ? (
                <>
                  <Signal />
                  Restore signal
                </>
              ) : (
                <>
                  <MapPinOff />
                  Show signal loss
                </>
              )}
            </button>
          </div>
          <div className="rail" role="toolbar" aria-label="Replay steps">
            {marks.map((m, i) => (
              <button
                key={m}
                className={i <= step ? 'played' : ''}
                aria-label={'Jump to ' + labels[i]}
                aria-current={step === i ? 'step' : undefined}
                tabIndex={step === i ? 0 : -1}
                onKeyDown={(event) => {
                  const index = new Map([
                    ['ArrowLeft', Math.max(0, i - 1)],
                    ['ArrowRight', Math.min(marks.length - 1, i + 1)],
                    ['Home', 0],
                    ['End', marks.length - 1],
                  ]).get(event.key)
                  if (index === undefined) return
                  event.preventDefault()
                  seek(marks[index])
                  event.currentTarget.parentElement?.querySelectorAll('button')[index].focus()
                }}
                onClick={() => seek(m)}
              />
            ))}
          </div>
          <div className="controls">
            <button
              className="primary"
              onClick={() => {
                if (end) {
                  set(0)
                  play(true)
                } else play(!running)
              }}
            >
              {running && !end ? (
                <>
                  <Pause fill="currentColor" />
                  Pause
                </>
              ) : (
                <>
                  <Play fill="currentColor" />
                  {end ? 'Replay' : 'Play'}
                </>
              )}
            </button>
            <button
              className="secondary"
              disabled={!step}
              aria-label="Previous step"
              title="Previous step"
              onClick={() => seek(marks[step - 1])}
            >
              <StepBack />
            </button>
            <button
              className="secondary"
              disabled={end}
              aria-label="Next step"
              title="Next step"
              onClick={() => seek(marks[step + 1])}
            >
              <StepForward />
            </button>
            <button
              className="plain restart"
              aria-label="Restart"
              title="Restart"
              onClick={() => seek(0)}
            >
              <RotateCcw />
              <span>Restart</span>
            </button>
          </div>
        </section>
      </article>
      <TicketPanel ticket={ticket} sample>
        <Help
          sample
          revision={[step, facts.estimate, facts.waiting].join('/')}
          ask={async (q) => ({
            status: ticket.order.status,
            answer: q.startsWith('Where')
              ? facts.waiting
                ? 'The last confirmed pickup still stands. The rider’s location is out of date.'
                : facts.fresh
                  ? facts.title + '. Estimated arrival in ' + facts.estimate + ' minutes.'
                  : facts.note
              : facts.waiting
                ? 'A missing location makes the estimate uncertain. It doesn’t confirm a delay.'
                : 'This replay has no confirmed delay.',
            delay_code: 'UNKNOWN',
            delay_confirmed: facts.waiting ? null : false,
            at_risk: false,
            eta_minutes: facts.estimate,
            gps_stale: facts.waiting,
          })}
        />
      </TicketPanel>
    </main>
  )
}
