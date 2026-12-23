"""What the self-renewing client must do when a pool stops handing out slots."""

import asyncio
import logging

import httpx
import pytest

import pool


class FakeClient:
    """One httpx client: answers, or refuses with whatever it was given."""

    def __init__(self, fail: Exception | None = None) -> None:
        self.fail = fail
        self.calls: list[tuple[str, tuple, dict]] = []
        self.closed = False
        self.close_hangs = False
        self.waits = False

    async def get(self, *args, **kw):
        return await self._answer("get", args, kw)

    async def post(self, *args, **kw):
        return await self._answer("post", args, kw)

    async def _answer(self, verb, args, kw):
        self.calls.append((verb, args, kw))
        if self.waits:
            # A real call hands the loop over before it fails, so every task
            # in flight has already taken this client.
            await asyncio.sleep(0)
        if self.fail is not None:
            raise self.fail
        return f"{verb} ok"

    async def aclose(self) -> None:
        if self.close_hangs:
            await asyncio.sleep(3600)
        self.closed = True


class Clock:
    """A hand-wound monotonic clock, so a wedge can age without waiting."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def tick(self, seconds: float) -> None:
        self.now += seconds


def built(*clients):
    """A factory that hands out the given clients in order."""
    made = list(clients)

    def make():
        return made.pop(0)

    return make


def wedged(renewing, times: int, clock: Clock, apart: float) -> None:
    """Let the pool refuse `times` times, `apart` seconds between each."""
    for _ in range(times):
        with pytest.raises(httpx.PoolTimeout):
            asyncio.run(renewing.get("https://example.test"))
        clock.tick(apart)


def test_a_call_reaches_the_client_and_brings_back_its_answer():
    client = FakeClient()
    renewing = pool.Renewing(make=built(client))

    assert asyncio.run(renewing.get("https://example.test", timeout=5)) == "get ok"
    assert asyncio.run(renewing.post("https://example.test", json={"a": 1})) == "post ok"
    assert client.calls == [
        ("get", ("https://example.test",), {"timeout": 5}),
        ("post", ("https://example.test",), {"json": {"a": 1}}),
    ]


def test_one_refusal_is_raised_and_the_client_is_kept():
    """A single PoolTimeout is traffic, not a wedge. The caller handles it."""
    client, spare = FakeClient(httpx.PoolTimeout("busy")), FakeClient()
    renewing = pool.Renewing(make=built(client, spare))

    with pytest.raises(httpx.PoolTimeout):
        asyncio.run(renewing.get("https://example.test"))

    assert not client.closed
    assert spare.calls == []


def test_a_pool_that_refuses_for_longer_than_the_window_is_replaced(caplog):
    """21.12.2026: the pool wedged at 20:06 and never freed a slot again.

    Every call waited its 15 seconds and failed, for two days, while the
    kernel held a single socket in TIME_WAIT. A fresh client worked at
    once. So a pool that has refused without pause for longer than the
    window has stopped being a pool, and gets replaced.
    """
    clock = Clock()
    stuck, fresh = FakeClient(httpx.PoolTimeout("busy")), FakeClient()
    renewing = pool.Renewing(make=built(stuck, fresh), now=clock)

    with caplog.at_level(logging.ERROR, logger="relay.pool"):
        wedged(renewing, 3, clock, pool.WEDGE_SEC / 2)

    assert "pool wedged" in caplog.text
    assert asyncio.run(renewing.get("https://example.test")) == "get ok"
    assert fresh.calls


def test_a_success_in_between_clears_the_count():
    """The window measures an unbroken refusal, never a busy afternoon."""
    clock = Clock()
    flaky, spare = FakeClient(httpx.PoolTimeout("busy")), FakeClient()
    renewing = pool.Renewing(make=built(flaky, spare), now=clock)

    wedged(renewing, 1, clock, pool.WEDGE_SEC * 2)
    flaky.fail = None
    assert asyncio.run(renewing.get("https://example.test")) == "get ok"
    flaky.fail = httpx.PoolTimeout("busy")
    wedged(renewing, 1, clock, pool.WEDGE_SEC * 2)

    assert spare.calls == []


def test_several_tasks_that_trip_at_once_replace_the_client_once(caplog):
    """Every watcher is in flight on the wedged pool when it gives way.

    All ten took the same client before the first of them failed, so nine
    report a client that is already retired. One replacement, one line in
    the log — not ten of each.
    """
    clock = Clock()
    stuck = FakeClient(httpx.PoolTimeout("busy"))
    stuck.waits = True
    spares = [FakeClient() for _ in range(3)]
    renewing = pool.Renewing(make=built(stuck, *spares), now=clock)

    async def storm():
        clock.tick(pool.WEDGE_SEC * 2)
        tripped = [renewing.get("https://example.test") for _ in range(10)]
        return await asyncio.gather(*tripped, return_exceptions=True)

    with pytest.raises(httpx.PoolTimeout):
        asyncio.run(renewing.get("https://example.test"))
    with caplog.at_level(logging.ERROR, logger="relay.pool"):
        answers = asyncio.run(storm())

    assert all(isinstance(a, httpx.PoolTimeout) for a in answers)
    assert caplog.text.count("pool wedged") == 1
    assert renewing.client is spares[0]
    assert spares[1].calls == []  # a second swap would have taken this one


def test_the_replaced_client_is_closed():
    clock = Clock()
    stuck, fresh = FakeClient(httpx.PoolTimeout("busy")), FakeClient()
    renewing = pool.Renewing(make=built(stuck, fresh), now=clock)

    async def wedge_and_settle():
        for _ in range(3):
            try:
                await renewing.get("https://example.test")
            except httpx.PoolTimeout:
                pass
            clock.tick(pool.WEDGE_SEC)
        await renewing.drain()

    asyncio.run(wedge_and_settle())
    assert stuck.closed


def test_a_close_that_hangs_does_not_hold_the_relay():
    """The wedged client may never close; the new one must serve regardless."""
    clock = Clock()
    stuck, fresh = FakeClient(httpx.PoolTimeout("busy")), FakeClient()
    stuck.close_hangs = True
    renewing = pool.Renewing(make=built(stuck, fresh), now=clock, close_sec=0.01)

    async def wedge_and_settle():
        for _ in range(3):
            try:
                await renewing.get("https://example.test")
            except httpx.PoolTimeout:
                pass
            clock.tick(pool.WEDGE_SEC)
        await renewing.drain()
        return await renewing.get("https://example.test")

    assert asyncio.run(wedge_and_settle()) == "get ok"


def test_closing_the_holder_closes_the_client_it_holds():
    client = FakeClient()
    renewing = pool.Renewing(make=built(client))

    async def use_and_close():
        async with renewing as http:
            await http.get("https://example.test")

    asyncio.run(use_and_close())
    assert client.closed
