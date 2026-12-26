# Evaluation deployment

The default Compose workflow remains in the [project guide](../README.md).
The [Blueprint](../render.yaml) describes one manually promoted Singapore
web service. PostgreSQL, migration tooling, load generation and the static
website stay outside it. Use isolated synthetic identities and test payments.

## Local qualification

Use Linux with Docker Compose v2, delegated cgroup v2 CPU and memory
controllers, Python 3.12, uv, Bash, GNU timeout, OpenSSL, GnuPG and PostgreSQL 17 client
tools on PATH. Run from the repository root.

```bash
uv sync --locked --group load
docker build -f deploy/render/Dockerfile -t tomato-release:local .
export ENABLE_IDLE_WAKEUPS=true ENABLE_ROUTE_BATCHING=true ENABLE_SURGE_WAKEUPS=true
export ENABLE_RATE_LIMITS=false
bash deploy/rehearse.sh smoke
for run in 1 2 3; do bash deploy/rehearse.sh load || break; done
ENABLE_RATE_LIMITS=true bash deploy/rehearse.sh smoke
ENABLE_RATE_LIMITS=true bash deploy/rehearse.sh load --mixed --support-burst
bash deploy/rehearse.sh load --burst
```

Each invocation creates a random project, ephemeral key, TLS database,
one read-only release container, an external client and a read-only audit
login. The smoke profile also restores a populated encrypted archive.
No local Compose queue or cloud account is used. Rebuild after code changes.
Run separate control, individual and combined bonus profiles. Compare
medians on identical hardware. Check submission span, supply, rider HTTP
receipt, GPS writes, streams, expiry and reservation audit alongside p95.
Synchronize clocks before interpreting receipt measurements. A GPS batch
that misses the next five-second deadline fails the paced gate. Recovered
tracking failures, lost listeners or child restarts fail the release run.
Review any surge fallback and any median p95 regression above 10% before
promotion. Saturation waits are reported separately.

Cold startup has a 90-second deadline. Each readiness attempt has a
seven-second timeout. The rehearsal requires the exact ready response from
the proxy, then checks the worker before starting the workload. The startup
allowance does not change the two-second dispatch or five-second GPS limits.

The harness fails if the kernel cannot enforce 0.1 CPU and 512 MiB.
`LIMIT_MODE=diagnostics` permits functional diagnosis only. Record the image
digest, SHA, flags, effective limits, CPU throttling, peak memory, restarts,
database size and both network counters. Count outbound bytes separately.

### CPU budget

The API groups concurrent GPS submissions for up to 32 distinct riders into
one transaction after a three-millisecond collection delay. Each request
still authenticates independently and receives its own database result.
A repeated rider starts a new batch. PostgreSQL checks the account, sequence
and movement guard for each row. A failed commit fails the batch. At most
two batches write concurrently and a new batch beyond 32 outstanding
batches returns HTTP 503. The clients should retry transient failures with
the same device sequence.

The idle listener looks at the next two jobs. A single due job wakes one
matcher. A backlog wakes both. An earlier expiry still wakes the sweep
before its regular half-second interval. When no delayed supply jobs are
waiting, the surge worker clears up to 20 due hints without ranking routes.
The ordinary polling fallback remains available.

## Manual GitHub Actions rehearsal

The [rehearsal workflow](../.github/workflows/rehearsal.yml) is manual only.
GitHub requires the workflow file on the default branch for manual dispatch.
After authorization, check included Linux runner minutes and block paid
overages in billing before choosing **Actions → Release rehearsal → Run
workflow**. Use a reviewed ref. This job needs no provider keys, writes no
artifacts and cannot deploy. It uses one standard Ubuntu runner. Only the
release container is limited. PostgreSQL and the test driver use the runner.

Start with smoke. The job checks the effective CPU and memory controls and
fails closed. Each longer profile is a separate manual choice. The timeout
is an upper bound for one invocation, not a usage estimate.

| Choice | Maximum minutes | Test |
| --- | ---: | --- |
| smoke | 15 | Proxy, signed orders, TLS, all bonuses and encrypted restore |
| paced | 45 | Three independent timed runs with idle, route and surge enabled |
| mixed | 105 | Three control and combined pairs plus each bonus alone |
| saturation | 30 | Hold and drain, with bonuses off and on |
| quiet-idle | 80 | One hour of monitored idle traffic and first delivery |
| quiet-polling | 80 | Repeat with the original polling schedule |

Run the same sequence locally with `bash deploy/qualify.sh PROFILE`. The
driver forces strict limits even if diagnostics was set in the shell.
Workloads stop at the first failure. Inspect the job log for the image,
commit, timing, audit, cgroup and transfer counters. Compare controls on
the same runner. These jobs do not test actual provider quotas, ingress,
India latency, external alerts or a hosted 24-hour run.

## Trusted database runner

Only operate on a dedicated, approved Supabase Free project in Singapore.
Disable the Data API. Verify the region and the database owner, PostgreSQL 17,
an empty public schema with no tomato login or a dedicated existing Tomato
schema with its original login, and no other clients
with CREATE in public or extensions. The runner changes grants across the
application schema. It refuses PostGIS outside `extensions`. Don't move a live
extension. Rehearse on a clean target instead.

Use a direct endpoint or the session pooler on 5432. Use the dashboard's
qualified login for the pooler. Never use transaction pooling for LISTEN.
Require verify-full, the CA for this endpoint and a hostname match.
Reserve 10 API sessions (4 general and 6 for single-statement commands),
2 tracking readers, 1 tracking listener, 4 worker
sessions and optionally 1 dispatch listener. Allow 36 for two overlapping
versions plus probe, migration, monitoring and private audit headroom.
Check per-role pool limits as well as total database capacity. A 15-session
limit fails this configuration. Avoid overlapping versions when capacity
is unverified.

Inject the following variables into a trusted runner from a secret store.
Keep credentials out of command lines, shell history, Docker builds and logs.

| Runner variable | Source |
| --- | --- |
| POSTGRES_HOST, POSTGRES_PORT, POSTGRES_DB | Confirmed endpoint, 5432 and database |
| POSTGRES_USER, POSTGRES_PASSWORD | Actual migration owner and its password |
| PGSSLMODE, PGSSLROOTCERT | verify-full and an absolute path to the CA |
| APP_PASSWORD | New, independent random password for first creation of tomato |
| BACKUP_FINGERPRINT | Verified full fingerprint of an imported encryption public key |

Use a private runner with the reviewed repository revision. Independently
type the reviewed target, including the pooler suffix when applicable.
The local harness alone uses dynamically mapped high loopback ports.

```bash
uv sync --locked
uv run --locked alembic heads
uv run --locked python -m deploy.migrate \
  --confirm 'OWNER@HOST:5432/DATABASE' \
  --backup /secure/backups/tomato-UNIQUE-UTC-STAMP.dump.gpg
uv run --locked alembic current
```

The guard checks the connected user, database and major, serializes releases,
streams a public-schema archive to GPG, sets owner-specific defaults and
creates the restricted login before applying migrations in one transaction.
The allowlist in deploy/migrate.py must include every application relation
and function when adding future migrations. It rejects shared schemas.
The runtime search path is specific to the database.
Apply revision `0016` before enabling fleet traffic on the API and worker. Readiness checks
the storefront columns, pickup speed column and runtime functions. Keep the default
`ENABLE_DEMO_STORE=false` on regular services. On a dedicated synthetic demo,
opt in with `ENABLE_DEMO_STORE=true` in the Render API environment. For demo-only use keep
`ENABLE_EVAL=false`. See [judging release](#judging-release) for dual use. Startup creates missing demo accounts and their rider slots.
Treat the demo as public and shared. Follow the [demo guide](../web/README.md#try-the-complete-ordering-demo).
Disable the flag and restart before a binary rollback. Keep revision 0016 in place
to preserve receipts and rider isolation. Rerun with a new backup name to verify no pending
revision. Existing role passwords are never rotated by this command.
Verify login as tomato, `SHOW search_path`, `SELECT postgis_version()`, denial
of public schema usage to web roles, grants, reservation, LISTEN from another
session and recovery from a forced disconnect. Test pooler session affinity
before enabling the worker. A table read alone cannot establish this.

Keep the private decryption key off the host. For periodic backups use the
same PG17 schema archive and encryption on the runner with a fresh filename.
The archive covers application data, functions and ACLs. Preserve roles,
credentials and extension setup separately. Restore into a new empty
database with matching roles and PostGIS installed in extensions. Grant
tomato usage on extensions and set its search path for that database to
`public, extensions, pg_temp`. Then on the verified isolated target use

```bash
set -o pipefail
gpg --decrypt /secure/backups/CHOSEN.dump.gpg |
  pg_restore --single-transaction --no-owner --schema=public \
    --dbname=ISOLATED_RESTORE_DATABASE
```

Verify migration revision, ownership, counts, payments, slot history and
private tracking before considering any data recovery. Do not overwrite
a submitted database.

### Apply revision 0016 in GitHub Actions

Use this workflow for the already-initialized Tomato Live database at `0015`.
In the private repository, open **Settings → Secrets and variables → Actions →
New repository secret**. Add the following five secrets.

| Repository secret | Value and source |
| --- | --- |
| `TOMATO_DB_TARGET` | In Supabase **Connect → Session pooler**, use the Parameters view to copy the owner username and host. Enter `postgres.<project-ref>@<session-pooler-host>:5432/postgres` with your actual values. Use just the target shown in this format. |
| `TOMATO_DB_OWNER_PASSWORD` | The existing Supabase database owner password from the initial migration. Supabase does not display it again. Enter the raw password from your password manager. |
| `TOMATO_DB_CA_PEM` | The full CA certificate from Supabase **Database → Settings → SSL Configuration**, including the `BEGIN CERTIFICATE` and `END CERTIFICATE` lines. You can reuse the `database-ca.crt` from the initial migration. |
| `TOMATO_BACKUP_GPG_PUBLIC_KEY` | The ASCII-armored public key used for your first backup. In Kleopatra, select your certificate and choose **Export**, or run `gpg --armor --export FULL_FINGERPRINT`. Paste the whole `PGP PUBLIC KEY BLOCK`. Keep the private key on your trusted machine. |
| `TOMATO_BACKUP_GPG_FINGERPRINT` | The same full primary fingerprint used for the first backup. Copy it from your certificate details or `gpg --list-secret-keys --fingerprint`. |

Once the workflow is on `main`, open **Actions → Migrate Tomato Live to 0016 →
Run workflow**. Choose `main`, then type the same owner target from Supabase.
The workflow requires `0015`, verifies the connection and recipient, and uploads
an encrypted pre-migration dump before applying `0016`. Download the
`tomato-before-0016` artifact from the run summary. GitHub retains it for seven
days. Keep the downloaded encrypted dump and your recovery key. Look for
`0016 (head)` in the last step. Remove the temporary owner password secret after
the run and proceed to the Render API release separately.

This job uses a standard Linux runner with a 12-minute timeout. Use your
included GitHub Actions minutes and keep paid overages disabled. The existing
release rehearsal workflows use disposable databases.

## Manual promotion

1. Check no payment method, paid plan, automatic overage, extra instance
   or preview is enabled. Confirm workspace hours, build minutes, both
   providers' bandwidth, storage, project slots and current usage. Stop
   if any signup requires billing or the workload cannot qualify.
2. After owner authorization, validate the reviewed commit with
   `render blueprints validate render.yaml`. Check the proposed resource
   diff for exactly one new free Docker web service. Confirm the service
   name is unused. Disable Blueprint auto-sync in the Dashboard as well
   as automatic code deploys. Reject replacements or other resources.
   The initial apply can deploy immediately. Finish the migration first.
3. Enter all `sync: false` inputs through the provider. Set the CA as a
   secret file named `database-ca.crt` readable by group 1000. Configure it
   before the first successful start. The launcher refuses missing trust.
   Later Blueprint updates ignore unsynced inputs. Recheck them manually.
4. Promote the approved SHA, confirm the effective revision and check
   `/health/live`, `/health/ready`, `/docs` and `/openapi.json` over HTTPS.
   Repeat the local gates on disposable hosted fixtures from India, then
   observe 24 hours with the intended flags. Keep judging data separate.

| Web-service setting | Value or action |
| --- | --- |
| POSTGRES_HOST, POSTGRES_DB, POSTGRES_USER, POSTGRES_PASSWORD | Restricted tomato session login, never owner or audit |
| POSTGRES_PORT, PGSSLMODE, PGSSLROOTCERT | 5432, verify-full, /etc/secrets/database-ca.crt |
| JWT_SECRET, WEBHOOK_SECRET | Private distinct secrets, at least 32 random bytes for JWT |
| WEBHOOK_TOLERANCE_SECONDS | 300 |
| PORT, LOGIN_PROXY | Render provides the public port. Launcher fixes API trust to 127.0.0.1 |
| WEB_ORIGINS | Exact stable HTTPS web origin, no path or trailing slash |
| ENABLE_EVAL | Default false. Set true for isolated synthetic judging on both processes |
| ENABLE_JUDGING, EVAL_WEBHOOK_SECRET | Default off. Use the separate test key only in the API for a judging release |
| ENABLE_IDLE_WAKEUPS | True in Blueprint after 0012. Default false in local Compose |
| ENABLE_RATE_LIMITS | Use the socket peer login limit on this synthetic service. Demo aliases use separate buckets. Support is limited by verified customer ID |
| ENABLE_HANDOFF_CODE | API only. Default false. Enable for the synthetic demo after deploying the matching web client. Judging mode exempts only assigned evaluation riders. |
| ENABLE_PICKUP_ETA | Worker only. Default false. Enables individual pickup estimates. Disable both traffic and pickup estimates to restore distance matching. |
| ENABLE_FLEET_TRAFFIC | API and worker. Default false. Apply 0016 first. This includes pickup estimates. Run the traffic rehearsal before enabling. Disable and restart both processes to restore the previous policy. |
| ENABLE_ROUTE_BATCHING, ENABLE_SURGE_WAKEUPS | Initially false. Test separately and together before enabling |
| GEMINI_API_KEY, GEMINI_MODEL | Omit key for tests. Optional API-only secret after free eligibility is verified. Default gemini-3.1-flash-lite |

The evaluation endpoint can create actors without authentication.
Keep real identities, paid model access and real transactions out.
Keep all secrets out of the website. The launcher passes separate environment
allowlists to each child. Processes share a container and are one trust domain.

## Judging release

Use only a dedicated test database on schema 0016. This release requires no new migration. Confirm **Backend** and **Release rehearsal** pass on the intended revision before promoting it.

1. Keep the private JWT and ordinary webhook keys. Add the contest test value as `EVAL_WEBHOOK_SECRET` in the service environment. Do not put any key in the client or repository.
2. Set `ENABLE_EVAL=true`, `ENABLE_JUDGING=true` and `ENABLE_DEMO_STORE=true`. The launcher passes the two policy flags to the API and worker. The worker never receives payment keys.
3. Set `ENABLE_IDLE_WAKEUPS`, `ENABLE_ROUTE_BATCHING`, `ENABLE_SURGE_WAKEUPS` and `ENABLE_RATE_LIMITS` to true. Keep `ENABLE_HANDOFF_CODE`, `ENABLE_PICKUP_ETA` and `ENABLE_FLEET_TRAFFIC` on for the interactive demo. Login buckets can still be shared by people using the same demo alias behind a proxy.
4. Deploy the merged revision with the environment changes together. Check `/`, `/health/ready`, `/docs` and the actor endpoint in `/openapi.json`. Caddy can wait up to 45 seconds for the API socket. A sleeping provider can take longer to start, before the container receives a request.
5. Run [Verify hosted delivery](../.github/workflows/verify-hosted.yml) manually on main. It uses the repository secret `TOMATO_EVAL_WEBHOOK_SECRET` containing only the public contest test signer. It makes one synthetic order at a separate location on the fixed Render origin and checks the demo login, idempotent creation, signed payment, replay rejection, dispatch, pickup, tracking, both support questions and delivery. It requires no database credentials. Keep bulk workloads on disposable databases.

For rollback, turn off **both** judging and evaluation and remove the test key before rolling back the binary. Never run the previous release with the evaluator enabled alongside the demo. Keep the service available throughout judging. The free plan cannot guarantee continuous availability.

## Website contract

Publish only the static build on a separate HTTPS origin. Its sole public
setting is `VITE_API_BASE_URL=https://<service>.onrender.com`. Set the
resulting exact `https://<site>.<account>.workers.dev` origin on the API.
Use `http://localhost:5173` only during development. Use GET or POST with
Authorization bearer, Content-Type, Accept, Idempotency-Key and Last-Event-ID
as needed. Unauthenticated OPTIONS preflight is supported. Read Date and
Retry-After. Use fetch streaming with a bearer header, reconnect with the last
numeric event ID, replace state on reset and erase rider coordinates on a
terminal event. Never send tokens in URLs or sign payments in the browser.

## Monitoring and rollback

After approval configure an UptimeRobot Free keyword GET every five minutes
for the direct API `/health/ready`, matching `"status":"ready"`. Verify a
controlled failure, recovery and owner email receipt. Monitor the site title
separately when published. Render checks the cheap `/health/live`.
A missing, invalid or eight-second-old worker heartbeat returns 503 from
readiness. Allow startup retries until every loop has checked in. The private
`python -m tomato.worker --check` inserts a probe. Public health never does.
Render Free has no shell, so run private checks on a trusted session runner.

Readiness logs report state changes and cumulative support fallback counts
at most once per four minutes during steady operation. A restart resets the
counters. Count worker surge fallbacks separately from the worker warnings.
Check restart and fallback logs, pool use, backlog, p95, storage, outbound
traffic, pause notices and free hours daily. Recheck costs after restarts
or idle listener failures. January alone consumes 744 of 750 workspace hours.
Allow for December, rehearsals and the 1 February UTC buffer independently.

Disable a regressing flag, restart the same service and verify a paid synthetic
delivery with replay and slot release. Turning off idle wakeups restores
frequent polling. Watch transfer immediately. If needed roll back to the last
compatible image at the same URL, checking saved settings and secrets.
Migrations 0012 through 0016 are additive. Leave them in place on binary rollback. Never
downgrade a live database blindly. Keep the website rollback independent.
