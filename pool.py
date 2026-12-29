"""The HTTP clients the relay shares, replaced when a pool wedges.

Every watcher used to share a single `httpx.AsyncClient`, so they shared
its connection pool. On 21.12.2026 the tunnel degraded for hours, calls
died mid-flight, and the pool's bookkeeping stopped matching reality: it
believed every slot was taken while the kernel held one socket, in
TIME_WAIT. From 20:06 that day until the restart on 23.12 not one call
reached Bybit. A pool in that state never recovers, so this holder takes
a new client when one refuses for long enough.

On 26.12.2026 the same fault ran for 22 hours and the holder swapped
once. Two reasons, both fixed here. The refusal window was one number for
every host, and the Telegram long poll — excluded from the proxy, so
answering whatever Bybit did — cleared it every 25 seconds, which is less
than the 60 the window needs. And every host shared one pool, so slots
held by a stalled proxy starved the reports as well as the trades.

So Telegram now runs on a client of its own, and a host is judged on its
own refusals. The watchers keep the holder and never see the swap; `get`
and `post` are all they ever used.

On 27.12.2026 the calls began timing out in bursts instead: two to four
at a time, a few times a minute, on every host at once. The network was
cleared by measurement — a second client in the same container answered
200 of 200 handshakes while the relay beside it failed — so the stall is
in this process, and this module is where every call of it passes. It now
says which host stalled, in which phase, and for how long, and it caps the
connect phase so one stalled handshake no longer holds a slot for fifteen
seconds. A timed-out GET is tried once more: reading is safe to repeat,
and the retry costs less than a missed poll.

On 28.12.2026 one DNS lookup on the proxy failed, the proxy answered
`500 Unable to connect`, and the sizer lost a pass and paged. That is an
`httpx.ProxyError`, not a timeout, so the retry did not cover it. A GET
the proxy or the resolver refused is now tried again as well.

    POOL_WEDGE_SEC=60   # unbroken refusal after which the client is replaced
    POOL_CLOSE_SEC=10   # how long the replaced client may take to close
    POOL_WAIT_SEC=5     # how long a call waits for a free slot
    POOL_MAX=32         # slots a stalled upstream can hold at once
    POOL_CONNECT_SEC=5  # how long one connection may take to come up
    POOL_SLOW_SEC=1     # a call slower than this is worth a line
    POOL_RETRY_GET=1    # 0 stops a timed-out GET from being tried again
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
WAIT_SEC = float(os.getenv("POOL_WAIT_SEC", "5"))
MAX_CONNECTIONS = int(os.getenv("POOL_MAX", "32"))
KEEPALIVE = int(os.getenv("POOL_KEEPALIVE", "10"))
DEFAULT_SEC = float(os.getenv("POOL_TIMEOUT_SEC", "15"))
CONNECT_SEC = float(os.getenv("POOL_CONNECT_SEC", "5"))
SLOW_SEC = float(os.getenv("POOL_SLOW_SEC", "1"))
RETRY_GET = os.getenv("POOL_RETRY_GET", "1").lower() not in ("0", "false", "no", "")

# The lane a host runs on. Telegram carries the error reports and the
# commands, and it is reached without the proxy the rest goes through:
# sharing a pool with the trading path only lets one starve the other.
TELEGRAM = "telegram"
TRADING = "trading"
TELEGRAM_HOSTS = frozenset({"api.telegram.org"})


def build() -> httpx.AsyncClient:
    """A client whose pool is bounded and whose wait for a slot is short."""
    return httpx.AsyncClient(
        limits=httpx.Limits(max_connections=MAX_CONNECTIONS, max_keepalive_connections=KEEPALIVE),
        timeout=httpx.Timeout(DEFAULT_SEC, connect=CONNECT_SEC, pool=WAIT_SEC),
    )


def host_of(url: object) -> str:
    """The host a call addresses, and never a raise.

    An unparsable URL is the caller's problem: it must reach the client
    and come back as the caller's error, not as ours.
    """
    try:
        return str(httpx.URL(str(url)).host)
    except Exception:  # noqa: BLE001
        return ""


def lane_of(host: str) -> str:
    """Which lane a host runs on."""
    return TELEGRAM if host in TELEGRAM_HOSTS else TRADING


def _timeout(kw: dict) -> dict:
    """Keep the seconds the caller asked for, but not for every phase.

    `timeout=15` means fifteen seconds for each phase, the wait for a free
    connection and the handshake included. Under a stalled upstream that
    is fifteen seconds of a watcher doing nothing at all, so the slot and
    the connection keep their own shorter limits.
    """
    given = kw.get("timeout")
    if not isinstance(given, (int, float)):
        return kw
    return kw | {"timeout": httpx.Timeout(given, connect=CONNECT_SEC, pool=WAIT_SEC)}


class _Lane:
    """One client, and the refusal each host is accumulating on it."""

    def __init__(self, make, now, close_sec: float) -> None:
        self._make, self._now, self._close_sec = make, now, close_sec
        self.client = make()
        self._refusing_since: dict[str, float] = {}
        self._closing: set[asyncio.Future] = set()

    async def send(self, verb: str, host: str, *args, **kw):
        """Hand the call to the client of the moment, and judge the answer.

        A GET that timed out is tried once more. Reading is safe to repeat
        and the stalls come in bursts of a second or two, so the second
        try usually lands. A refused slot is not retried: the pool is
        already full, and asking again only makes the queue longer.

        A GET the proxy refused is tried again too. The proxy answers
        `500 Unable to connect` when it cannot reach the host, and a name
        that did not resolve raises `ConnectError`. Both last seconds.

        Pass `expect_wait=True` for a call meant to sit and wait, like a
        long poll. It still reports a timeout; it no longer reports the
        wait it was asked for as a stall.
        """
        for _ in range(self._retries(verb)):
            try:
                return await self._once(verb, host, *args, **kw)
            except httpx.PoolTimeout:
                raise
            except (httpx.TimeoutException, httpx.ProxyError, httpx.ConnectError):
                continue
        return await self._once(verb, host, *args, **kw)

    @staticmethod
    def _retries(verb: str) -> int:
        """How many tries come before the one whose failure the caller sees."""
        return 1 if RETRY_GET and verb == "get" else 0

    async def _once(self, verb: str, host: str, *args, **kw):
        """One attempt, timed, and recorded when it stalls."""
        expect_wait = kw.pop("expect_wait", False)
        client = self.client
        started = self._now()
        try:
            answer = await getattr(client, verb)(*args, **_timeout(kw))
        except httpx.PoolTimeout:
            self._refused(client, host)
            self._trace(verb, host, "PoolTimeout", started)
            raise
        except httpx.TimeoutException as timeout:
            self._trace(verb, host, type(timeout).__name__, started)
            raise
        except (httpx.ProxyError, httpx.ConnectError) as refusal:
            # The pool is healthy, so this never counts towards a wedge.
            self._trace(verb, host, type(refusal).__name__, started)
            raise
        if not expect_wait and self._now() - started >= SLOW_SEC:
            self._trace(verb, host, "slow", started)
        self._refusing_since.pop(host, None)
        return answer

    def _trace(self, verb: str, host: str, outcome: str, started: float) -> None:
        """One line per call that stalled: the host, the phase, the seconds.

        A warning, not an error: these are the symptom being measured, and
        the error channel already carries what the watchers make of them.
        """
        log.warning("%s %s %s after %.1fs", verb, host or "?", outcome, self._now() - started)

    def _refused(self, client, host: str) -> None:
        """Count one refusal, and replace the pool that keeps refusing.

        The window measures one host refusing without a pause: an answer
        for that host clears it, so a busy afternoon never looks like a
        wedge, and an answer for another host never hides one. Tasks still
        holding the old client say nothing — the one that swapped it
        already did.
        """
        if client is not self.client:
            return
        now = self._now()
        since = self._refusing_since.get(host)
        if since is None:
            self._refusing_since[host] = now
            return
        wedged_for = now - since
        if wedged_for < WEDGE_SEC:
            return
        log.error("pool wedged for %.0fs on %s, taking a new client", wedged_for, host)
        self.client = self._make()
        self._refusing_since.clear()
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
        if self._closing:
            await asyncio.gather(*tuple(self._closing), return_exceptions=True)

    async def aclose(self) -> None:
        await self.drain()
        await self.client.aclose()


class Renewing:
    """httpx clients that replace themselves when a pool stops giving slots."""

    def __init__(
        self,
        make=None,
        now=time.monotonic,
        close_sec: float = CLOSE_SEC,
    ) -> None:
        # Looked up on each build, not bound here: the tests replace the
        # factory on the module, and a default bound at import time would
        # hand them the real one anyway.
        self._make = make if make is not None else build
        self._now, self._close_sec = now, close_sec
        # The Telegram lane is built when something first addresses
        # Telegram: a relay that never does never makes the client.
        self._lanes = {TRADING: _Lane(self._make, now, close_sec)}

    @property
    def client(self) -> httpx.AsyncClient:
        """The client the trading path is on, which is the one that wedges."""
        return self._lanes[TRADING].client

    def _lane(self, name: str) -> _Lane:
        lane = self._lanes.get(name)
        if lane is None:
            lane = self._lanes[name] = _Lane(self._make, self._now, self._close_sec)
        return lane

    async def get(self, *args, **kw):
        return await self._send("get", *args, **kw)

    async def post(self, *args, **kw):
        return await self._send("post", *args, **kw)

    async def _send(self, verb: str, *args, **kw):
        host = host_of(args[0] if args else kw.get("url", ""))
        return await self._lane(lane_of(host)).send(verb, host, *args, **kw)

    async def drain(self) -> None:
        """Wait for every replaced client to finish closing."""
        for lane in tuple(self._lanes.values()):
            await lane.drain()

    async def aclose(self) -> None:
        for lane in tuple(self._lanes.values()):
            await lane.aclose()

    async def __aenter__(self) -> "Renewing":
        return self

    async def __aexit__(self, *_) -> None:
        await self.aclose()
