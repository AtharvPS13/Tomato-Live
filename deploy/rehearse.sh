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
scratch=$(mktemp -d)
GNUPGHOME="$scratch/keys"
PGSSLROOTCERT="$scratch/db.crt"
mkdir "$GNUPGHOME"
cleanup() {
    if (( $? != 0 )); then docker compose logs --tail 20 release; fi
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
docker compose up --no-build -d release
export API_BASE
API_BASE="http://$(docker compose port release 10000)"
curl --noproxy '*' -fsS --retry 30 --retry-delay 1 --retry-all-errors "$API_BASE/health/ready"
echo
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
docker compose exec -T release python -m tomato.worker --check
# Issue a private read-only login only on this disposable database.
export AUDIT_PASSWORD
AUDIT_PASSWORD=$(openssl rand -hex 24)
docker compose exec -T -e AUDIT_PASSWORD db psql -X -v ON_ERROR_STOP=1 -U postgres -d tomato <<'SQL'
\getenv pwd AUDIT_PASSWORD
CREATE ROLE audit_test LOGIN PASSWORD :'pwd';
GRANT USAGE ON SCHEMA public TO audit_test;
GRANT SELECT ON offers, orders, order_events, dispatch_jobs TO audit_test;
GRANT SELECT(id, rider_capacity) ON actors TO audit_test;
ALTER ROLE audit_test SET default_transaction_read_only=on;
SQL
owner_password=$POSTGRES_PASSWORD
export POSTGRES_USER=audit_test POSTGRES_PASSWORD="$AUDIT_PASSWORD"

case "${1:-smoke}" in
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

    load) shift; python -m tests.dispatch_load --url "$API_BASE" "$@" ;;
    *) echo "Unknown profile" >&2; exit 1 ;;
esac
