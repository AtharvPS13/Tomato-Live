"""Trusted runner only. See deploy/README.md. Requires pg_dump 17 and GnuPG."""

import argparse
import os
import re
import subprocess
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from psycopg import sql
from sqlalchemy import Connection, create_engine, pool, text

from tomato.config import Settings


def require(condition: object, message: str) -> None:
    if not condition:
        raise SystemExit(message)


def backup(settings: Settings, path: Path) -> None:
    """Stream a public-schema archive directly to an approved encryption key."""
    recipient = os.environ["BACKUP_FINGERPRINT"]
    require(re.fullmatch("[A-Fa-f0-9]{40,64}", recipient), "Use a full backup fingerprint")
    env = {
        "PATH": os.environ["PATH"],
        "PGHOST": settings.postgres_host,
        "PGPORT": str(settings.postgres_port),
        "PGDATABASE": settings.postgres_db,
        "PGUSER": settings.postgres_user,
        "PGPASSWORD": settings.postgres_password.get_secret_value(),
        "PGSSLMODE": "verify-full",
        "PGSSLROOTCERT": os.environ["PGSSLROOTCERT"],
        "PGCONNECT_TIMEOUT": "5",
    }
    with (
        path.open("xb") as output,
        subprocess.Popen(
            ["pg_dump", "-Fc", "--schema=public", "--lock-wait-timeout=5s", "--no-password"],
            stdout=subprocess.PIPE,
            env=env,
        ) as dump,
    ):
        try:
            subprocess.run(
                ["gpg", "--batch", "--trust-model", "always", "--encrypt", "-r", recipient],
                stdin=dump.stdout,
                stdout=output,
                check=True,
            )
        finally:
            if dump.stdout:
                dump.stdout.close()
        require(dump.wait() == 0 and output.tell() > 0, "Backup failed, discard partial file")
        os.fsync(output.fileno())


def bootstrap(conn: Connection) -> None:
    # Dedicated project only. No extension objects in the exposed application schema.
    conn.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS extensions")
    conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS postgis WITH SCHEMA extensions")
    require(
        conn.scalar(
            text("""
        SELECT extnamespace='extensions'::regnamespace FROM pg_extension WHERE extname='postgis'
    """)
        ),
        "Expected PostGIS in extensions",
    )
    conn.exec_driver_sql("REVOKE CREATE ON SCHEMA public, extensions FROM PUBLIC")
    conn.exec_driver_sql("REVOKE USAGE ON SCHEMA public FROM PUBLIC")
    for role in ("anon", "authenticated", "service_role"):
        if conn.scalar(text("SELECT to_regrole(:role)"), {"role": role}):
            conn.exec_driver_sql(f"REVOKE ALL ON SCHEMA public FROM {role}")
            conn.exec_driver_sql(f"REVOKE CREATE ON SCHEMA extensions FROM {role}")
            conn.exec_driver_sql(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {role}")
            conn.exec_driver_sql(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {role}")
            conn.exec_driver_sql(f"REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM {role}")
            for kind in ("TABLES", "SEQUENCES", "FUNCTIONS"):
                conn.exec_driver_sql(
                    f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON {kind} FROM {role}"
                )
            require(
                not conn.scalar(
                    text(
                        "SELECT has_schema_privilege(:role,'public','USAGE') "
                        "OR has_schema_privilege(:role,'extensions','CREATE')"
                    ),
                    {"role": role},
                ),
                "Disable Data API and fix inherited privileges",
            )
    if not conn.scalar(text("SELECT to_regrole('tomato')")):
        password = os.environ["APP_PASSWORD"]
        require(
            len(password) >= 24 and password != os.environ["POSTGRES_PASSWORD"],
            "Use an independent random application password",
        )
        raw = conn.connection.driver_connection
        assert raw is not None
        verifier = raw.pgconn.encrypt_password(password.encode(), b"tomato", b"scram-sha-256")
        raw.execute(
            sql.SQL("CREATE ROLE tomato LOGIN PASSWORD {}").format(sql.Literal(verifier.decode()))
        )
    require(
        conn.scalar(
            text("""
        SELECT rolcanlogin AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication
            OR rolbypassrls OR has_schema_privilege('tomato','public','CREATE')
            OR has_schema_privilege('tomato','extensions','CREATE')
            OR EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid))
        FROM pg_roles r WHERE rolname='tomato'
    """)
        ),
        "Refusing a privileged runtime role",
    )
    conn.exec_driver_sql("GRANT USAGE ON SCHEMA public, extensions TO tomato")
    database = conn.scalar(text("SELECT current_database()"))
    assert database
    identifier = conn.dialect.identifier_preparer.quote_identifier(database)
    conn.exec_driver_sql(
        f"ALTER ROLE tomato IN DATABASE {identifier} SET search_path = public, extensions, pg_temp"
    )
    # Apply before 0003 and 0009. Never re-grant all tables after their narrow revokes.
    conn.exec_driver_sql("""
        ALTER DEFAULT PRIVILEGES IN SCHEMA public
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO tomato
    """)
    conn.exec_driver_sql("""
        ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE ON SEQUENCES TO tomato
    """)


def migrate(
    target: str,
    archive: Path,
    *,
    backup_only: bool = False,
    expect_current: str | None = None,
    expect_head: str | None = None,
) -> None:
    os.umask(0o077)
    settings = Settings(_env_file=None)
    endpoint = f"{settings.postgres_host}:{settings.postgres_port}"
    expected = f"{settings.postgres_user}@{endpoint}/{settings.postgres_db}"
    require(
        target == expected
        and (
            settings.postgres_port == 5432
            or (settings.postgres_host == "127.0.0.1" and settings.postgres_port >= 10240)
        ),
        "Wrong target or session port",
    )
    require(
        os.environ.get("PGSSLMODE") == "verify-full"
        and Path(os.environ["PGSSLROOTCERT"]).is_file(),
        "Require verified database TLS",
    )
    require(
        all(
            os.environ.get(k)
            for k in ("POSTGRES_HOST", "POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD")
        ),
        "Explicit owner settings required",
    )
    require(
        not any(os.environ.get(k) for k in ("PGSERVICE", "PGHOSTADDR", "PGOPTIONS")),
        "Unset libpq connection overrides",
    )
    cfg = Config("alembic.ini")
    scripts = ScriptDirectory.from_config(cfg)
    (head,) = scripts.get_heads()
    require(expect_head is None or head == expect_head, "Unexpected migration head in checkout")
    engine = create_engine(
        settings.database_url,
        poolclass=pool.NullPool,
        hide_parameters=True,
        connect_args={"connect_timeout": 5},
    )
    with engine.begin() as conn:
        if backup_only:
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        db, owner, version = conn.exec_driver_sql(
            "SELECT current_database(), current_user, current_setting('server_version_num')::int"
        ).one()
        require(
            db == settings.postgres_db
            and owner == settings.postgres_user.split(".")[0]
            and owner != "tomato"
            and isinstance(version, int)
            and 170000 <= version < 180000,
            "Wrong owner, DB or major",
        )
        require(
            conn.scalar(text("SELECT pg_try_advisory_xact_lock(104924, 17)")),
            "Migration already running",
        )
        conn.exec_driver_sql("SET LOCAL lock_timeout='5s'")
        conn.exec_driver_sql("SET LOCAL search_path=public, extensions, pg_temp")
        context = MigrationContext.configure(conn)
        current = context.get_current_revision()
        require(
            expect_current is None or current == expect_current,
            f"Expected database revision {expect_current}, found {current}",
        )
        if current:
            require(current in {r.revision for r in scripts.walk_revisions()}, "Unknown revision")
        # Revision numbers such as 0001 are not unique to this application.
        # Never apply schema-wide grants to an unrelated or shared database.
        relations: set[str] = set(
            conn.exec_driver_sql("""
                SELECT relname FROM pg_class
                WHERE relnamespace='public'::regnamespace AND relkind IN ('r','v','p','m','S','f')
            """).scalars()
        )
        functions: set[str] = set(
            conn.exec_driver_sql("""
                SELECT proname FROM pg_proc WHERE pronamespace='public'::regnamespace
            """).scalars()
        )
        if current:
            require(
                {"alembic_version", "dispatch_jobs"}
                <= relations
                <= {
                    "alembic_version",
                    "dispatch_jobs",
                    "dispatch_jobs_id_seq",
                    "actors",
                    "rider_slots",
                    "orders",
                    "order_requests",
                    "order_events",
                    "offers",
                    "payment_events",
                    "rider_locations",
                    "dispatch_wakeups",
                    "order_tracking",
                }
                and functions
                <= {
                    "provision_rider_slots",
                    "signal_rider_supply",
                    "nearest_free_slot",
                    "baseline_free_slot",
                    "fleet_cells",
                    "fleet_seconds",
                    "reserve_dispatch",
                    "sample_rider_speed",
                    "travel_minutes",
                    "signal_tracking",
                    "screen_rider_fix",
                    "signal_dispatch",
                    "transition_order",
                    "resolve_offer",
                }
                and conn.scalar(
                    text("""
                    SELECT NOT EXISTS (SELECT FROM pg_class
                        WHERE relnamespace='public'::regnamespace
                        AND relowner<>current_user::regrole)
                    AND NOT EXISTS (SELECT FROM pg_proc WHERE pronamespace='public'::regnamespace
                        AND proowner<>current_user::regrole)
                    AND to_regrole('tomato') IS NOT NULL
                """)
                ),
                "Expected only Tomato objects owned by the migration user and an existing login",
            )
        else:
            require(
                not relations
                and not functions
                and not conn.scalar(text("SELECT to_regrole('tomato')")),
                "Expected an empty public schema and an unused runtime role",
            )
        backup(settings, archive)
        if backup_only:
            print(f"PostgreSQL {version}, revision {current}, backup encrypted")
            return
        bootstrap(conn)
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "head")
        conn.exec_driver_sql("REVOKE ALL ON public.alembic_version FROM tomato")
        conn.exec_driver_sql("REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC")
        # Older installs may rely on PUBLIC for execution. Keep only the runtime functions.
        conn.exec_driver_sql("REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM tomato")
        conn.exec_driver_sql("""
            GRANT EXECUTE ON FUNCTION
                public.nearest_free_slot(uuid,integer,uuid[],boolean,timestamptz),
                public.baseline_free_slot(uuid,integer,uuid[],boolean,timestamptz),
                public.fleet_cells(geography,integer,uuid,timestamptz),
                public.fleet_seconds(float8,float8,float8),
                public.reserve_dispatch(bigint,integer),
                public.resolve_offer(uuid,uuid),
                public.transition_order(uuid,uuid,text,boolean,text,text),
                public.travel_minutes(geography,geography,geography,boolean,float8)
            TO tomato
        """)
        require(context.get_current_revision() == head, "Migration head mismatch")
        require(
            conn.scalar(
                text("""
            SELECT NOT has_table_privilege('tomato','rider_slots','INSERT')
              AND NOT has_table_privilege('tomato','payment_events','DELETE')
              AND has_column_privilege('tomato','orders','initial_eta_at','UPDATE')
              AND has_function_privilege('tomato','resolve_offer(uuid,uuid)','EXECUTE')
              AND has_function_privilege('tomato','reserve_dispatch(bigint,integer)','EXECUTE')
              AND has_function_privilege('tomato',
                  'transition_order(uuid,uuid,text,boolean,text,text)','EXECUTE')
        """)
            ),
            "Runtime grants are inconsistent",
        )
        spatial = conn.scalar(text("SELECT postgis_version()"))
    print(
        f"PostgreSQL {version}, PostGIS {spatial}, revision {current} -> {head}, backup encrypted"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm", required=True, help="owner@host:5432/database")
    parser.add_argument("--backup", type=Path, required=True, help="New encrypted archive path")
    parser.add_argument("--backup-only", action="store_true", help="Back up without applying DDL")
    parser.add_argument("--expect-current", help="Fail unless the database is at this revision")
    parser.add_argument("--expect-head", help="Fail unless the checkout has this migration head")
    args = parser.parse_args()
    migrate(
        args.confirm,
        args.backup,
        backup_only=args.backup_only,
        expect_current=args.expect_current,
        expect_head=args.expect_head,
    )
