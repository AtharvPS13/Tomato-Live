#!/usr/bin/env bash
# Runs only in a new project. Requires uv sync --locked --group load and PG17 tools.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
export PATH="$PWD/.venv/bin:$PATH"
export RELEASE_IMAGE="${RELEASE_IMAGE:-tomato-release:local}"
export COMPOSE_FILE="$PWD/deploy/render/compose.yaml"
export COMPOSE_PROJECT_NAME="tomato-test-$(openssl rand -hex 8)"
export COMPOSE_ENV_FILES=/dev/null
export ENABLE_EVAL=true GEMINI_API_KEY="" PGSSLMODE=verify-full
export POSTGRES_HOST=127.0.0.1 POSTGRES_DB=tomato POSTGRES_USER=postgres
export POSTGRES_PASSWORD APP_PASSWORD JWT_SECRET WEBHOOK_SECRET PGSSLROOTCERT GNUPGHOME
POSTGRES_PASSWORD=$(openssl rand -hex 24)
APP_PASSWORD=$(openssl rand -hex 24)
JWT_SECRET=$(openssl rand -hex 32)
WEBHOOK_SECRET=$(openssl rand -hex 32)
export EVAL_WEBHOOK_SECRET=""
if [[ "${ENABLE_JUDGING:-false}" == true ]]; then
    EVAL_WEBHOOK_SECRET=$(openssl rand -hex 32)
fi
scratch=$(mktemp -d)
GNUPGHOME="$scratch/keys"
PGSSLROOTCERT="$scratch/db.crt"
mkdir "$GNUPGHOME"
resources() {
    echo "$1"
    for unit in release db; do
        echo "$unit RX/TX bytes"
        docker compose exec -T "$unit" awk '/eth0:/ {print $2,$10}' /proc/net/dev
    done
    docker compose exec -T db psql -XAt -U postgres -d tomato \
        -c "SELECT pg_database_size(current_database()),count(*) FROM pg_stat_activity WHERE usename='tomato'"
    if [[ "${LIMIT_MODE:-strict}" == strict ]]; then
        docker compose exec -T release cat /sys/fs/cgroup/{cpu.stat,memory.peak,memory.events}
    fi
    docker inspect --format 'restarts={{.RestartCount}} OOM={{.State.OOMKilled}}' \
        "$(docker compose ps -q release)"
}
cleanup() {
    if (( $? != 0 )); then
        docker compose ps -a
        if docker compose ps --services | grep -qx release; then
            resources failure || true
        fi
        docker compose logs --tail 80 release | grep -E 'exited code=|listener|Worker started|Tracking batch' || true
    fi
    docker compose down --timeout 15 -v
    gpgconf --kill gpg-agent
    rm -rf -- "$scratch"
}
trap cleanup EXIT
echo "project=$COMPOSE_PROJECT_NAME commit=$(git rev-parse HEAD)"
docker image inspect "$RELEASE_IMAGE" --format 'image={{.Id}} user={{.Config.User}}'
docker compose up --no-build -d --wait db
docker compose cp db:/tmp/db.crt "$PGSSLROOTCERT"
chmod 644 "$PGSSLROOTCERT"
export POSTGRES_PORT
POSTGRES_PORT=$(docker compose port db 5432 | cut -d: -f2)
gpg --batch --pinentry-mode loopback --passphrase '' --quick-gen-key \
    test@tomato.invalid default default 1d 2>/dev/null
export BACKUP_FINGERPRINT
BACKUP_FINGERPRINT=$(gpg --list-keys --with-colons 2>/dev/null | awk -F: '/^fpr/ && !seen++ {print $10}')
target="postgres@127.0.0.1:$POSTGRES_PORT/tomato"
docker compose exec -T db psql -v ON_ERROR_STOP=1 -U postgres -d tomato <<'SQL'
CREATE ROLE anon;
CREATE ROLE authenticated;
CREATE ROLE service_role;
GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO anon,authenticated;
SQL
alembic heads
if python -m deploy.migrate --confirm wrong --backup "$scratch/wrong.gpg"; then exit 1; fi
test ! -e "$scratch/wrong.gpg"
if PGSSLROOTCERT="$scratch/missing.crt" python -m deploy.migrate --confirm "$target" \
    --backup "$scratch/insecure.gpg"; then exit 1; fi
test ! -e "$scratch/insecure.gpg"
python -m deploy.migrate --confirm "$target" --backup "$scratch/before.gpg"
python -m deploy.migrate --confirm "$target" --backup "$scratch/second.gpg"
alembic current
# Fail on a real certificate mismatch for the sync owner client, raw listeners and API.
if [[ "${1:-smoke}" == smoke ]]; then
    # A familiar revision in a shared schema must still be rejected before backup or DDL.
    docker compose exec -T db psql -v ON_ERROR_STOP=1 -U postgres -d tomato \
        -c 'CREATE TABLE unrelated_data (id int)'
    if python -m deploy.migrate --confirm "$target" --backup "$scratch/shared.gpg" \
        2>"$scratch/shared.log"; then exit 1; fi
    grep -q 'Expected only Tomato objects' "$scratch/shared.log"
    test ! -e "$scratch/shared.gpg"
    docker compose exec -T db psql -v ON_ERROR_STOP=1 -U postgres -d tomato \
        -c 'DROP TABLE unrelated_data'
    echo "PASS shared schema refused"
    openssl req -new -x509 -nodes -days 1 -newkey rsa:2048 -keyout "$scratch/untrusted.key" \
        -out "$scratch/untrusted.crt" -subj /CN=untrusted 2>/dev/null
    if PGSSLROOTCERT="$scratch/untrusted.crt" python -m deploy.migrate --confirm "$target" \
        --backup "$scratch/untrusted.gpg" 2>"$scratch/untrusted.log"; then exit 1; fi
    grep -qi "certificate verify failed" "$scratch/untrusted.log"
    test ! -e "$scratch/untrusted.gpg"
    PGHOSTADDR=127.0.0.1 POSTGRES_HOST=wrong.invalid POSTGRES_USER=tomato \
        POSTGRES_PASSWORD="$APP_PASSWORD" python - <<'PYCODE'
import asyncio
import psycopg
from sqlalchemy.exc import OperationalError
from tomato.config import Settings
from tomato.db import check_database, create_engine

async def mismatch():
    s = Settings()
    engine = create_engine(s)
    try:
        await check_database(engine)
    except OperationalError as exc:
        assert "does not match host name" in str(exc)
    else:
        raise AssertionError("SQLAlchemy accepted wrong host")
    finally:
        await engine.dispose()
    try:
        await psycopg.AsyncConnection.connect(host=s.postgres_host, port=s.postgres_port,
            dbname=s.postgres_db, user=s.postgres_user, password=s.postgres_password.get_secret_value())
    except psycopg.OperationalError as exc:
        assert "does not match host name" in str(exc)
    else:
        raise AssertionError("Listener accepted wrong host")
asyncio.run(mismatch())
print("PASS wrong hostname and untrusted migration CA")
PYCODE
fi
docker compose up --no-build -d release
export API_BASE
API_BASE="http://$(docker compose port release 10000)"
# Cold imports compete for the same 10 ms CPU slice as Caddy. Bound the
# startup phase independently of all delivery deadlines and require real readiness.
start=$SECONDS
timeout 90s curl --noproxy '*' -fsS --max-time 7 --retry 89 --retry-delay 1 \
    --retry-all-errors "$API_BASE/health/ready" | grep -Fx '{"status":"ready"}'
echo "Release ready in $((SECONDS-start))s"
curl --noproxy '*' -fsS --max-time 10 "$API_BASE/" | grep -q 'href="/docs"'
if [[ "${ENABLE_JUDGING:-false}" == true ]]; then
    curl --noproxy '*' -fsS --max-time 30 "$API_BASE/openapi.json" |
        python -c 'import json,sys; assert "/api/eval/actors" in json.load(sys.stdin)["paths"]'
    curl --noproxy '*' -fsS --max-time 10 "$API_BASE/api/auth/demo" |
        python -c 'import json,sys; assert "customer" in json.load(sys.stdin)'
    echo "PASS judging API and demo store on one host"
fi
docker compose exec -T release sh -ec '
    test "$(id -u)" = 10001
    test ! -e /app/.env && test ! -e /app/tests && test ! -e /app/.git
    test -f /app/Caddyfile && test -f /app/launch.py
    cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/memory.max
    if [ "$(cat /sys/fs/cgroup/cpu.max)" != "10000 100000" ] ||
       [ "$(cat /sys/fs/cgroup/memory.max)" != "536870912" ]; then
        echo "Resource limits NOT enforced, results cannot qualify the host." >&2
        test "$1" = diagnostics
    fi
' sh "${LIMIT_MODE:-strict}"
test "$(docker compose ps --services | sort | xargs)" = "db release"
docker compose exec -T release python - <<'PYCODE'
from pathlib import Path
children = [p.with_name("cmdline").read_bytes().split(b"\0")
            for p in Path("/proc").glob("[0-9]*/stat") if p.read_text().split()[3] == "1"]
assert len(children) == 3
for arg in (b"tomato.worker", b"tomato.api:create_app", b"caddy"):
    assert sum(arg in args for args in children) == 1
PYCODE
docker compose exec -T release python -m tomato.worker --check
# Optional fixture for the authenticated operations endpoint. This is a fresh,
# isolated database; the generated JWT and fixture never reach the hosted service.
if [[ "${FINAL_LOAD_ALL:-false}" == true ]]; then
    export LOAD_TEST_ADMIN_ID
    LOAD_TEST_ADMIN_ID=$(docker compose exec -T db psql -XAtq -v ON_ERROR_STOP=1 \
        -U postgres -d tomato -c "INSERT INTO actors(role,username,password_hash)
          VALUES ('admin','qualification-admin','unused') RETURNING id")
    test -n "$LOAD_TEST_ADMIN_ID"
fi
# Issue a private read-only login only on this disposable database.
export AUDIT_PASSWORD
AUDIT_PASSWORD=$(openssl rand -hex 24)
docker compose exec -T -e AUDIT_PASSWORD db psql -X -v ON_ERROR_STOP=1 -U postgres -d tomato <<'SQL'
\getenv pwd AUDIT_PASSWORD
CREATE ROLE audit_test LOGIN PASSWORD :'pwd';
GRANT USAGE ON SCHEMA public TO audit_test;
GRANT SELECT ON offers, orders, order_events, dispatch_jobs TO audit_test;
GRANT SELECT(id, rider_capacity, is_demo) ON actors TO audit_test;
ALTER ROLE audit_test SET default_transaction_read_only=on;
SQL
owner_password=$POSTGRES_PASSWORD
export POSTGRES_USER=audit_test POSTGRES_PASSWORD="$AUDIT_PASSWORD"

echo "idle=${ENABLE_IDLE_WAKEUPS:-false} rate=${ENABLE_RATE_LIMITS:-false} route=${ENABLE_ROUTE_BATCHING:-false} surge=${ENABLE_SURGE_WAKEUPS:-false} pickup_eta=${ENABLE_PICKUP_ETA:-false} handoff=${ENABLE_HANDOFF_CODE:-false} traffic=${ENABLE_FLEET_TRAFFIC:-false}"
resources before
profile=${1:-smoke}
case "$profile" in
    smoke)
        python -m tests.tracking_proxy --url "$API_BASE"
        python -m tests.release_proxy
        if [[ "${ENABLE_RATE_LIMITS:-false}" == true ]]; then
            # A different TCP peer still gets its own login budget.
            docker compose exec -T release python - <<'PY'
from urllib.request import Request, urlopen
from urllib.error import HTTPError
request = Request("http://127.0.0.1:10000/api/auth/login",
                  data=b'{"username":"absent","password":"x"}',
                  headers={"Content-Type":"application/json"})
try:
    urlopen(request,timeout=5)
except HTTPError as exc:
    assert exc.code==401
else:
    raise AssertionError("Invalid login succeeded")
print("PASS second TCP peer")
PY
        fi
        # Back up real synthetic records, then restore into a new database.
        POSTGRES_USER=postgres POSTGRES_PASSWORD="$owner_password" \
            python -m deploy.migrate --confirm "$target" --backup "$scratch/paid.gpg"
        docker compose exec -T db createdb -U postgres restored
        docker compose exec -T db psql -v ON_ERROR_STOP=1 -U postgres -d restored <<'SQL'
CREATE SCHEMA extensions;
CREATE EXTENSION postgis SCHEMA extensions;
GRANT USAGE ON SCHEMA extensions TO tomato;
ALTER ROLE tomato IN DATABASE restored SET search_path = public, extensions, pg_temp;
SQL
        gpg --batch --decrypt "$scratch/paid.gpg" | docker compose exec -T db \
            pg_restore --single-transaction --no-owner -U postgres -d restored --schema=public
        for db in tomato restored; do
            docker compose exec -T db psql -X -At -v ON_ERROR_STOP=1 -U tomato -d "$db" \
                -c "SELECT o.id, status, payment_status, version, postgis_version()
                    FROM orders o ORDER BY o.id" > "$scratch/$db.rows"
        done
        grep -q 'DELIVERED|PAID' "$scratch/restored.rows"
        cmp "$scratch/tomato.rows" "$scratch/restored.rows"
        echo "PASS encrypted restore with identical order identities and states"
        ;;

    quiet)
        start=$SECONDS
        for minute in {0..60..5}; do
            remaining=$((start + minute * 60 - SECONDS))
            if ((remaining > 0)); then sleep "$remaining"; fi
            printf 'minute=%s ' "$minute"
            date -u +%FT%TZ
            curl --noproxy '*' -fsS --max-time 5 "$API_BASE/health/ready" |
                grep -Fx '{"status":"ready"}'
        done
        resources quiet-end
        python -m tests.tracking_proxy --url "$API_BASE"
        docker compose exec -T db psql -XAt -U audit_test -d tomato -v ON_ERROR_STOP=1 \
            -c "SELECT extract(epoch FROM min(f.offered_at)-o.ready_at)
                FROM orders o JOIN offers f ON f.order_id=o.id
                GROUP BY o.id ORDER BY o.placed_at LIMIT 1" |
            awk 'NF {print "First dispatch seconds", $1; ok=($1>=0 && $1<2)} END {exit !ok}'
        ;;
    load) shift; python -m tests.dispatch_load --url "$API_BASE" "$@" ;;
    *) echo "Unknown profile" >&2; exit 1 ;;
esac
resources after
if [[ "${ENABLE_JUDGING:-false}" == true ]]; then
    # Run the hosted verification client against this disposable instance too.
    python - <<'PYCODE'
import asyncio
import os
from httpx import AsyncClient
from tests.hosted import verify

async def check():
    async with AsyncClient(base_url=os.environ["API_BASE"],timeout=25,trust_env=False) as client:
        await verify(client)
asyncio.run(check())
PYCODE
fi
if [[ "${FINAL_LOAD_ALL:-false}" == true ]]; then
    slow=$(docker compose exec -T db psql -XAtq -v ON_ERROR_STOP=1 -U postgres -d tomato \
        -c 'SELECT count(*) FROM rider_locations WHERE pickup_kmh IS NOT NULL')
    echo "GPS pickup-time qualified riders=$slow"
    test "$slow" -gt 0
    if [[ "${ENABLE_FLEET_TRAFFIC:-false}" == true ]]; then
        cells=$(docker compose exec -T db psql -XAtq -v ON_ERROR_STOP=1 -U postgres -d tomato \
            -c 'SET search_path=public,extensions,pg_temp;
                SELECT count(*) FROM (SELECT pickup,restaurant_id FROM orders LIMIT 1) o
                CROSS JOIN LATERAL fleet_cells(o.pickup,3000,o.restaurant_id,now()) c')
        echo "Fleet traffic cells with active slowdowns at finish=$cells"
    fi
fi
if [[ "$profile" == load || "$profile" == quiet ]]; then
    # The application can recover internally even as rider-visible deadlines slip.
    docker compose logs release | awk '
        /Tracking batch .*failed/ {reads++}
        /Surge wakeup failed/ {fallbacks++}
        /exited code=/ {restarts++}
        /listener (failed|disconnected)/ {losses++}
        END {
            print "tracking failures",reads+0,"surge fallbacks",fallbacks+0,
                  "child restarts",restarts+0,"listener failures",losses+0
            if (reads || restarts || losses) exit 1
        }'
fi
docker compose stop release
test "$(docker inspect --format '{{.State.ExitCode}}' "$(docker compose ps -aq release)")" = 0
