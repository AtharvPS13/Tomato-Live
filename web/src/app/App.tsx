import { lazy, Suspense, useEffect, useRef, useState } from 'react'
import {
  ArrowLeft,
  ArrowRight,
  ArrowUpRight,
  BookOpen,
  Clapperboard,
  Eye,
  EyeOff,
  LogOut,
  LockKeyhole,
  WifiOff,
} from 'lucide-react'
import { Client, origin, login, failure, RequestError, demoProfiles } from '../api/client'
import { Sample } from '../sample/Sample'
import { Busy, Notice, useWait } from '../shared/ui'
const Live = lazy(() => import('./Live'))
function SignIn({
  enter,
  expired,
}: {
  enter: (client: Client, duration: number) => void
  expired: boolean
}) {
  const [profiles, setProfiles] = useState<Record<string, string>>({})
  const [username, setUsername] = useState('')
  const [busy, start] = useState(false),
    [shown, reveal] = useState(false),
    [error, show] = useState(''),
    [password, set] = useState('')
  const { wait, record, cooledDown } = useWait()
  const submitting = useRef(false)
  const [scope] = useState(() => new AbortController())
  useEffect(() => {
    demoProfiles(scope.signal)
      .then(setProfiles)
      .catch(() => {})
    return () => scope.abort()
  }, [scope])
  return (
    <main className="narrow" id="main">
      <a className="plain back" href="#sample">
        <ArrowLeft />
        Back to sample
      </a>
      <form
        className="paper stack"
        onSubmit={async (e) => {
          e.preventDefault()
          if (submitting.current || wait) return
          submitting.current = true

          const sentAt = Date.now()
          set('')
          start(true)
          show('')
          reveal(false)
          try {
            const { actor, token, duration } = await login(
              { username: username.trim(), password },
              scope.signal,
            )
            if (!scope.signal.aborted)
              enter(
                new Client(actor, token, () => window.dispatchEvent(new Event('session-expired'))),
                duration - (Date.now() - sentAt),
              )
          } catch (e) {
            if (!scope.signal.aborted) {
              show(
                e instanceof RequestError && e.status === 401
                  ? 'Check your username and password.'
                  : failure(e),
              )
              record(e)
            }
          } finally {
            submitting.current = false
            start(false)
          }
        }}
      >
        <div>
          <h1>Sign in</h1>
          <p>
            {expired
              ? 'Your session expired. Sign in again to continue.'
              : 'Use your Tomato Live test account.'}
          </p>
        </div>
        {Object.keys(profiles).length > 0 && (
          <label>
            Demo account
            <select
              value={Object.hasOwn(profiles, username) ? username : ''}
              disabled={busy}
              onChange={(e) => {
                setUsername(e.target.value)
                set('')
                show('')
              }}
            >
              <option value="">Choose a customer, kitchen or rider</option>
              {Object.entries(profiles).map(([alias, label]) => (
                <option key={alias} value={alias}>
                  {label} · {alias}
                </option>
              ))}
            </select>
          </label>
        )}
        <label>
          Username
          <input
            name="username"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            autoComplete="username"
            required
            maxLength={64}
            autoCapitalize="none"
            spellCheck={false}
            pattern="[a-zA-Z0-9_.\-]+"
            readOnly={busy}
          />
        </label>
        <label>
          Password
          <span className="pass">
            <input
              name="password"
              value={password}
              onChange={(e) => set(e.target.value)}
              type={shown ? 'text' : 'password'}
              required
              autoComplete="current-password"
              maxLength={256}
              readOnly={busy}
            />
            <button
              type="button"
              className="plain"
              aria-label={shown ? 'Hide password' : 'Show password'}
              onClick={() => reveal(!shown)}
            >
              {shown ? <EyeOff /> : <Eye />}
            </button>
          </span>
        </label>
        <Notice message={cooledDown ? '' : error} wait={wait} />
        <button type="submit" className="primary" disabled={busy || !!wait}>
          {busy ? (
            <Busy busy label="Signing in…" />
          ) : (
            <>
              Sign in
              <ArrowRight />
            </>
          )}
        </button>
        <small>
          <LockKeyhole />
          This tab only. Reloading signs you out.
        </small>
      </form>
    </main>
  )
}
export function App() {
  const [client, choose] = useState<Client>(),
    [expired, mark] = useState(false)
  const [signin, open] = useState(location.hash === '#sign-in')
  const [offline, disconnect] = useState(!navigator.onLine)
  const timer = useRef<number>(undefined)
  function enter(api: Client, duration: number) {
    choose(api)
    mark(false)
    timer.current = window.setTimeout(() => api.expire(), Math.max(0, duration))
  }
  function exit(expire = false) {
    clearTimeout(timer.current)
    client?.close()
    choose(undefined)
    mark(expire)
    location.hash = 'sign-in'
    open(true)
  }
  useEffect(() => {
    function navigate() {
      open(location.hash === '#sign-in')
      if (client && location.hash !== '#sign-in') {
        clearTimeout(timer.current)
        client.close()
        choose(undefined)
      }
      mark(false)
    }
    const network = () => disconnect(!navigator.onLine)
    function expire() {
      clearTimeout(timer.current)
      client?.close()
      choose(undefined)
      mark(true)
      open(true)
    }
    window.addEventListener('hashchange', navigate)
    window.addEventListener('online', network)
    window.addEventListener('offline', network)
    window.addEventListener('session-expired', expire)
    return () => {
      window.removeEventListener('hashchange', navigate)
      window.removeEventListener('online', network)
      window.removeEventListener('offline', network)
      window.removeEventListener('session-expired', expire)
      if (client) {
        client.close()
        clearTimeout(timer.current)
      }
    }
  }, [client])
  useEffect(() => {
    window.scrollTo(0, 0)
    document.title =
      'Tomato Live · ' + (client ? client.actor.role : signin ? 'Sign in' : 'Order tracking')
  }, [client, signin])
  return (
    <>
      <a
        href="#main"
        className="skip"
        onClick={(e) => {
          e.preventDefault()
          const m = document.querySelector('main')
          if (m) {
            m.tabIndex = -1
            m.focus()
          }
        }}
      >
        Skip to content
      </a>
      <header>
        <div className="shell bar">
          <div className="brand" translate="no">
            <img src="/tomato.svg" width="38" height="38" alt="" />
            Tomato Live
          </div>
          {!client && !signin ? (
            <span className="badge">
              <Clapperboard />
              Sample replay
            </span>
          ) : client ? (
            <span className="badge role">{client.actor.role}</span>
          ) : null}
          <div className="nav">
            <a
              className="plain docs"
              href={origin + '/docs'}
              target="_blank"
              rel="noopener noreferrer"
              aria-label="API docs"
            >
              <BookOpen />
              <span>API docs</span>
              <ArrowUpRight />
            </a>
            {client ? (
              <button className="secondary sign" onClick={() => exit()}>
                Sign out
                <LogOut />
              </button>
            ) : !signin ? (
              <a className="primary sign" href="#sign-in">
                Sign in
                <ArrowRight />
              </a>
            ) : null}
          </div>
        </div>
      </header>
      <div className="shell">
        {offline && (client || signin) && (
          <div className="notice" role="status">
            <WifiOff />
            Offline. Check your connection.
          </div>
        )}
        {client ? (
          <Suspense fallback={<Busy busy label="Opening workspace…" />}>
            <Live client={client} />
          </Suspense>
        ) : signin ? (
          <SignIn enter={enter} expired={expired} />
        ) : (
          <Sample />
        )}
      </div>
    </>
  )
}
