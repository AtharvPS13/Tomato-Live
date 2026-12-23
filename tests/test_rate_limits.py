from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from tomato.rate_limits import Buckets, login_ip


def test_monotonic_refill_rounds_wait_and_caps_credit() -> None:
    now = 3.0
    limits = Buckets(5, clock=lambda: now)
    assert [limits.retry_after("a") for _ in range(6)] == [0] * 5 + [6]
    assert limits.retry_after("b") == 0
    now += 1.9
    assert limits.retry_after("a") == 5
    now = 8.999
    assert limits.retry_after("a") == 1
    now = 9
    assert limits.retry_after("a") == 0
    assert limits.retry_after("a") == 6
    now += 100
    assert [limits.retry_after("a") for _ in range(6)] == [0] * 5 + [6]


def test_full_table_keeps_existing_budgets_and_expires_idle_keys() -> None:
    now = 0.0
    limits = Buckets(2, max_keys=2, clock=lambda: now)
    assert limits.retry_after("a") == limits.retry_after("b") == 0
    now = 1.75
    assert limits.retry_after("a") == 0
    for i in range(1000):
        assert limits.retry_after(str(i)) == 11
    assert limits.retry_after("a") == 5
    now = 12
    assert limits.retry_after("new") == 0
    assert limits.retry_after("b") == 2
    assert limits.retry_after("a") == 0


def test_atomic_debit() -> None:
    limits = Buckets(10, clock=lambda: 0)
    with ThreadPoolExecutor(12) as pool:
        waits = list(pool.map(limits.retry_after, ["same"] * 100))
    assert sorted(waits) == [0] * 10 + [6] * 90


@pytest.mark.anyio
async def test_only_configured_peer_can_forward_one_ip() -> None:
    app = FastAPI()
    app.state.login_proxy = "127.0.0.1"

    @app.get("/")
    async def address(request: Request) -> str:
        return await login_ip(request)

    for peer in ("127.0.0.1", "127.0.0.2"):
        transport = ASGITransport(app=app, client=(peer, 5432))
        async with AsyncClient(transport=transport, base_url="http://api") as client:
            for value in ("", "garbage", "10.0.0.1, 10.0.0.2", "2001:db8::1"):
                headers = {"X-Tomato-Client-IP": value, "X-Forwarded-For": "1.2.3.4"}
                expected = value if peer == "127.0.0.1" and value == "2001:db8::1" else peer
                assert (await client.get("/", headers=headers)).json() == expected
