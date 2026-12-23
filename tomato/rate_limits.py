"""Process-local budgets for password verification and customer support."""

import asyncio
import math
import time
from collections import OrderedDict
from collections.abc import Callable
from ipaddress import ip_address
from threading import Lock

from fastapi import HTTPException, Request

# Both policies earn one token every six seconds. Keep credit in seconds to
# avoid losing the fractional part on repeated checks.
TOKEN_SECONDS = 6


class Buckets:
    def __init__(
        self, burst: int, *, max_keys: int = 4096, clock: Callable[[], float] = time.monotonic
    ) -> None:
        if min(burst, max_keys) <= 0:
            raise ValueError("Bucket capacity and key limit must be positive")
        self.capacity = burst * TOKEN_SECONDS
        self.max_keys = max_keys
        self.clock = clock
        self._lock = Lock()
        self._entries: OrderedDict[str, tuple[float, float]] = OrderedDict()

    def retry_after(self, key: str) -> int:
        """Charge one token or return a positive wait without queuing the caller."""
        with self._lock:
            now = self.clock()
            # A bucket idle for a full refill is safe to forget. Never displace
            # an exhausted key with a fresh burst just because the table filled.
            while self._entries:
                oldest, _ = next(iter(self._entries.values()))
                if now - oldest < self.capacity:
                    break
                self._entries.popitem(last=False)
            if key not in self._entries and len(self._entries) >= self.max_keys:
                return max(1, math.ceil(self.capacity - (now - oldest)))

            previous, credit = self._entries.get(key, (now, self.capacity))
            credit = min(self.capacity, credit + (now - previous))
            if credit < TOKEN_SECONDS:
                return math.ceil(TOKEN_SECONDS - credit)
            self._entries[key] = (now, credit - TOKEN_SECONDS)
            self._entries.move_to_end(key)
            return 0

    def charge(self, key: str) -> None:
        if delay := self.retry_after(key):
            raise HTTPException(
                429,
                "Too many requests",
                headers={"Retry-After": str(delay), "Cache-Control": "no-store"},
            )


async def login_ip(request: Request) -> str:
    """Only the configured Caddy peer can supply the original socket address."""
    peer = request.client.host if request.client else "unknown"
    proxy: str | None = request.app.state.login_proxy
    forwarded = request.headers.get("x-tomato-client-ip")
    if not proxy or not forwarded:
        return peer
    try:
        client = ip_address(forwarded)
        # Compose addresses can change when the proxy is recreated.
        async with asyncio.timeout(0.25):
            addresses = await asyncio.get_running_loop().getaddrinfo(proxy, None)
        if any(address[0] == peer for *_, address in addresses):
            return str(client)
    except (OSError, ValueError):
        pass
    return peer
