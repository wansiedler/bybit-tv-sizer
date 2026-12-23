"""One HTTP client for the whole relay, replaced when its pool wedges.

Every watcher shares a single `httpx.AsyncClient`, so they share its
connection pool. On 21.12.2026 the tunnel degraded for hours, calls died
mid-flight, and the pool's bookkeeping stopped matching reality: it
believed every slot was taken while the kernel held one socket, in
TIME_WAIT. From 20:06 that day until the restart on 23.12 not one call
reached Bybit. The daily summary failed twice, the risk guard saw nothing,
and a fresh client built by hand answered in half a second.

A pool in that state never recovers, so this holder takes a new client.
The watchers keep the holder and never see the swap; `get` and `post` are
all they ever used.

    POOL_WEDGE_SEC=60   # unbroken refusal after which the client is replaced
    POOL_CLOSE_SEC=10   # how long the replaced client may take to close
"""

import asyncio
import logging
import os
import time

import httpx
from dotenv import load_dotenv

log = logging.getLogger("relay.pool")

# relay.py imports this module before its own load_dotenv, same as speaker.
load_dotenv("bipboop")

WEDGE_SEC = float(os.getenv("POOL_WEDGE_SEC", "60"))
CLOSE_SEC = float(os.getenv("POOL_CLOSE_SEC", "10"))


class Renewing:
    """An httpx client that replaces itself when its pool stops giving slots."""

    def __init__(
        self,
        make=None,
        now=time.monotonic,
        close_sec: float = CLOSE_SEC,
    ) -> None:
        # Looked up on each build, not bound here: the tests replace
        # httpx.AsyncClient on the module, and a default bound at import
        # time would hand them the real one anyway.
        self._make = make if make is not None else (lambda: httpx.AsyncClient())
        self._now, self._close_sec = now, close_sec
        self.client = self._make()
        self._refusing_since = 0.0
        self._closing: set[asyncio.Future] = set()

    async def get(self, *args, **kw):
        return await self._send("get", *args, **kw)

    async def post(self, *args, **kw):
        return await self._send("post", *args, **kw)

    async def _send(self, verb: str, *args, **kw):
        """Hand the call to the client of the moment, and judge the answer."""
        client = self.client
        try:
            answer = await getattr(client, verb)(*args, **kw)
        except httpx.PoolTimeout:
            self._refused(client)
            raise
        self._refusing_since = 0.0
        return answer

    def _refused(self, client) -> None:
        """Count one refusal, and replace the pool that keeps refusing.

        The window measures refusal without a pause: any answer at all
        clears it, so a busy afternoon never looks like a wedge. Tasks
        still holding the old client say nothing — the one that swapped it
        already did.
        """
        if client is not self.client:
            return
        now = self._now()
        if not self._refusing_since:
            self._refusing_since = now
            return
        wedged_for = now - self._refusing_since
        if wedged_for < WEDGE_SEC:
            return
        log.error("pool wedged for %.0fs, taking a new client", wedged_for)
        self.client = self._make()
        self._refusing_since = 0.0
        self._retire(client)

    def _retire(self, client) -> None:
        """Close the replaced client without waiting for it here."""
        closing = asyncio.ensure_future(self._close(client))
        self._closing.add(closing)
        closing.add_done_callback(self._closing.discard)

    async def _close(self, client) -> None:
        try:
            await asyncio.wait_for(client.aclose(), self._close_sec)
        # Deliberately broad: a wedged pool may refuse to close at all, and
        # the relay is already running on its replacement.
        except Exception:  # noqa: BLE001
            log.exception("the replaced client would not close")

    async def drain(self) -> None:
        """Wait for every replaced client to finish closing."""
        if self._closing:
            await asyncio.gather(*tuple(self._closing), return_exceptions=True)

    async def aclose(self) -> None:
        await self.drain()
        await self.client.aclose()

    async def __aenter__(self) -> "Renewing":
        return self

    async def __aexit__(self, *_) -> None:
        await self.aclose()
