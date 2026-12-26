"""PID 1 for the single-instance web service. No migrations or network probes here."""

import os
import signal
import subprocess
import sys
import tempfile
import time
from collections import deque
from pathlib import Path

COMMANDS = {
    "worker": ["python", "-m", "tomato.worker"],
    "api": [
        "uvicorn",
        "tomato.api:create_app",
        "--factory",
        "--host",
        "127.0.0.1",
        "--port",
        "8000",
        "--no-proxy-headers",
        "--no-access-log",
        "--timeout-keep-alive",
        "15",
        "--timeout-graceful-shutdown",
        "6",
    ],
    "proxy": ["caddy", "run", "--config", "/app/Caddyfile", "--adapter", "caddyfile"],
}


def environment(directory: str) -> dict[str, dict[str, str]]:
    def select(names: str) -> dict[str, str]:
        return {key: os.environ[key] for key in names.split() if key in os.environ}

    port = int(os.environ.get("PORT", "10000"))
    if not 1024 <= port <= 65535 or port == 8000:
        raise SystemExit("Invalid PORT")
    if (
        os.environ.get("PGSSLMODE") != "verify-full"
        or not Path(os.environ["PGSSLROOTCERT"]).is_file()
    ):
        raise SystemExit("Verified database TLS is mandatory")
    if os.environ.get("POSTGRES_PORT", "5432") != "5432":
        raise SystemExit("Use a direct or session endpoint on 5432")
    if os.environ["POSTGRES_USER"].split(".")[0] != "tomato":
        raise SystemExit("Use the restricted database role")
    if (
        not os.environ.get("WEBHOOK_SECRET")
        or os.environ["WEBHOOK_SECRET"] == os.environ["JWT_SECRET"]
    ):
        raise SystemExit("Use a separate webhook secret")
    common = select("PATH PYTHONDONTWRITEBYTECODE PYTHONUNBUFFERED") | {"HOME": directory}
    backend = (
        common
        | select(
            "POSTGRES_HOST POSTGRES_USER POSTGRES_PASSWORD POSTGRES_DB POSTGRES_PORT "
            "PGSSLMODE PGSSLROOTCERT ENABLE_EVAL ENABLE_JUDGING ENABLE_FLEET_TRAFFIC"
        )
        | {"WORKER_HEARTBEAT": f"{directory}/progress"}
    )
    return {
        "api": backend
        | select(
            "JWT_SECRET WEBHOOK_SECRET WEBHOOK_TOLERANCE_SECONDS GEMINI_API_KEY GEMINI_MODEL "
            "ENABLE_ROUTE_BATCHING ENABLE_RATE_LIMITS ENABLE_DEMO_STORE WEB_ORIGINS "
            "ENABLE_HANDOFF_CODE EVAL_WEBHOOK_SECRET"
        )
        | {"LOGIN_PROXY": "127.0.0.1", "WEB_CONCURRENCY": "1"},
        "worker": backend | select("ENABLE_SURGE_WAKEUPS ENABLE_IDLE_WAKEUPS ENABLE_PICKUP_ETA"),
        "proxy": common
        | {
            "PORT": str(port),
            "GOMAXPROCS": "1",
            "GOMEMLIMIT": "64MiB",
            "XDG_CONFIG_HOME": directory,
            "XDG_DATA_HOME": directory,
        },
    }


def supervise(directory: str) -> int:
    env = environment(directory)
    children: dict[str, subprocess.Popen[bytes]] = {}
    failures: deque[float] = deque()
    stopping = False

    def stop(*_: object) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        while not stopping:
            for name, command in COMMANDS.items():
                if name in children:
                    code = children[name].poll()
                    if code is None:
                        continue
                    now = time.monotonic()
                    while failures and now - failures[0] > 60:
                        failures.popleft()
                    failures.append(now)
                    print(f"{name} exited code={code} failures_60s={len(failures)}", flush=True)
                    if len(failures) >= 3:
                        return 1
                if stopping:
                    break
                if name == "worker":
                    Path(env[name]["WORKER_HEARTBEAT"]).unlink(missing_ok=True)
                children[name] = subprocess.Popen(command, env=env[name])
            time.sleep(0.25)
        return 0
    finally:
        for child in reversed(children.values()):
            if child.poll() is None:
                child.terminate()
        deadline = time.monotonic() + 10
        for child in children.values():
            try:
                child.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="tomato-") as private:
        sys.exit(supervise(private))
