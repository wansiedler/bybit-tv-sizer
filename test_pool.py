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


BYBIT = "https://example.test"
GOOGLE = "https://sheets.example"
TELEGRAM = "https://api.telegram.org/bot1/getUpdates"


def built(*clients):
    """A factory that hands out the given clients in order."""
    made = list(clients)

    def make():
        return made.pop(0)

    return make


def wedged(renewing, times: int, clock: Clock, apart: float, url=BYBIT) -> None:
    """Let the pool refuse `times` times, `apart` seconds between each."""
    for _ in range(times):
        with pytest.raises(httpx.PoolTimeout):
            asyncio.run(renewing.get(url))
        clock.tick(apart)


def test_a_call_reaches_the_client_and_brings_back_its_answer():
    client = FakeClient()
    renewing = pool.Renewing(make=built(client))

    assert asyncio.run(renewing.get(BYBIT, timeout=5)) == "get ok"
    assert asyncio.run(renewing.post(BYBIT, json={"a": 1})) == "post ok"

    verbs = [(verb, args) for verb, args, _ in client.calls]
    assert verbs == [("get", (BYBIT,)), ("post", (BYBIT,))]
    assert client.calls[1][2] == {"json": {"a": 1}}


def test_one_refusal_is_raised_and_the_client_is_kept():
    """A single PoolTimeout is traffic, not a wedge. The caller handles it."""
    client, spare = FakeClient(httpx.PoolTimeout("busy")), FakeClient()
    renewing = pool.Renewing(make=built(client, spare))

    with pytest.raises(httpx.PoolTimeout):
        asyncio.run(renewing.get(BYBIT))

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
    assert asyncio.run(renewing.get(BYBIT)) == "get ok"
    assert fresh.calls


def test_a_success_in_between_clears_the_count():
    """The window measures an unbroken refusal, never a busy afternoon."""
    clock = Clock()
    flaky, spare = FakeClient(httpx.PoolTimeout("busy")), FakeClient()
    renewing = pool.Renewing(make=built(flaky, spare), now=clock)

    wedged(renewing, 1, clock, pool.WEDGE_SEC * 2)
    flaky.fail = None
    assert asyncio.run(renewing.get(BYBIT)) == "get ok"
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
        tripped = [renewing.get(BYBIT) for _ in range(10)]
        return await asyncio.gather(*tripped, return_exceptions=True)

    with pytest.raises(httpx.PoolTimeout):
        asyncio.run(renewing.get(BYBIT))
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
                await renewing.get(BYBIT)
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
                await renewing.get(BYBIT)
            except httpx.PoolTimeout:
                pass
            clock.tick(pool.WEDGE_SEC)
        await renewing.drain()
        return await renewing.get(BYBIT)

    assert asyncio.run(wedge_and_settle()) == "get ok"


def test_closing_the_holder_closes_the_client_it_holds():
    client = FakeClient()
    renewing = pool.Renewing(make=built(client))

    async def use_and_close():
        async with renewing as http:
            await http.get(BYBIT)

    asyncio.run(use_and_close())
    assert client.closed


def test_a_success_on_another_host_leaves_the_wedge_standing(caplog):
    """26.12.2026: Bybit refused for 22 hours and the holder never swapped.

    The window was one number for every host, and the Telegram long poll —
    excluded from the proxy, so always answering — cleared it every 25
    seconds. The window never reached its 60. A host that keeps refusing
    is now judged on its own refusals.
    """
    clock = Clock()
    stuck, fresh = FakeClient(httpx.PoolTimeout("busy")), FakeClient()
    renewing = pool.Renewing(make=built(stuck, fresh), now=clock)

    async def refuse_bybit_while_sheets_answers():
        for _ in range(3):
            with pytest.raises(httpx.PoolTimeout):
                await renewing.get(BYBIT)
            stuck.fail = None
            await renewing.get(GOOGLE)
            stuck.fail = httpx.PoolTimeout("busy")
            clock.tick(pool.WEDGE_SEC / 2)

    with caplog.at_level(logging.ERROR, logger="relay.pool"):
        asyncio.run(refuse_bybit_while_sheets_answers())

    assert "pool wedged" in caplog.text


def test_telegram_answers_on_a_client_of_its_own():
    """The error channel must not share the pool the trading path starves."""
    trading, telegram = FakeClient(), FakeClient()
    renewing = pool.Renewing(make=built(trading, telegram))

    assert asyncio.run(renewing.get(BYBIT)) == "get ok"
    assert asyncio.run(renewing.get(TELEGRAM)) == "get ok"

    assert [args for _, args, _ in trading.calls] == [(BYBIT,)]
    assert [args for _, args, _ in telegram.calls] == [(TELEGRAM,)]


def test_a_wedged_trading_pool_leaves_the_telegram_client_alone(caplog):
    """Swapping one lane must not take the client the reports go out on."""
    clock = Clock()
    stuck, telegram, fresh = (
        FakeClient(httpx.PoolTimeout("busy")),
        FakeClient(),
        FakeClient(),
    )
    renewing = pool.Renewing(make=built(stuck, telegram, fresh), now=clock)

    assert asyncio.run(renewing.get(TELEGRAM)) == "get ok"
    with caplog.at_level(logging.ERROR, logger="relay.pool"):
        wedged(renewing, 3, clock, pool.WEDGE_SEC / 2)

    assert "pool wedged" in caplog.text
    assert asyncio.run(renewing.get(TELEGRAM)) == "get ok"
    assert len(telegram.calls) == 2
    assert not telegram.closed


def test_a_plain_timeout_keeps_its_seconds_but_not_for_slot_or_handshake():
    """A number means every phase: 15 seconds for a slot, 15 to connect.

    Under a stalled proxy that is 15 seconds of a watcher doing nothing,
    and 15 seconds of a slot held by one handshake. The seconds the caller
    asked for stay on the phases they were meant for; the wait for a free
    slot and the wait for a connection keep their own shorter limits.
    """
    client = FakeClient()
    renewing = pool.Renewing(make=built(client))

    asyncio.run(renewing.get(BYBIT, timeout=15))

    timeout = client.calls[0][2]["timeout"]
    assert timeout.read == 15
    assert timeout.connect == pool.CONNECT_SEC
    assert timeout.pool == pool.WAIT_SEC


def test_a_timeout_the_caller_shaped_is_left_as_it_is():
    client = FakeClient()
    renewing = pool.Renewing(make=built(client))
    given = httpx.Timeout(5, pool=1)

    asyncio.run(renewing.get(BYBIT, timeout=given))

    assert client.calls[0][2]["timeout"] is given


def test_the_default_client_bounds_its_pool_and_its_wait():
    """A pool of a hundred is a hundred slots a stalled proxy can hold."""
    client = pool.build()
    try:
        assert client.timeout.pool == pool.WAIT_SEC
        assert client.timeout.connect == pool.CONNECT_SEC
        assert client._transport._pool._max_connections == pool.MAX_CONNECTIONS
    finally:
        asyncio.run(client.aclose())


def test_closing_the_holder_closes_every_client_it_built():
    trading, telegram = FakeClient(), FakeClient()
    renewing = pool.Renewing(make=built(trading, telegram))

    async def use_both_and_close():
        async with renewing as http:
            await http.get(BYBIT)
            await http.get(TELEGRAM)

    asyncio.run(use_both_and_close())
    assert trading.closed
    assert telegram.closed


def test_a_url_the_holder_cannot_parse_still_reaches_the_client():
    """Routing must never turn a caller's bad URL into the holder's error."""
    client = FakeClient()
    renewing = pool.Renewing(make=built(client))

    assert asyncio.run(renewing.get("http://:::")) == "get ok"
    assert [args for _, args, _ in client.calls] == [("http://:::",)]


class Flaky(FakeClient):
    """A client that times out for a while, then answers."""

    def __init__(self, failures: int, fail: Exception) -> None:
        super().__init__()
        self.left, self.first = failures, fail

    async def _answer(self, verb, args, kw):
        self.calls.append((verb, args, kw))
        if self.left:
            self.left -= 1
            raise self.first
        return f"{verb} ok"


def test_a_timed_out_get_is_tried_again_and_the_second_try_answers():
    """27.12.2026: the stalls lasted a second or two, so the retry lands."""
    client = Flaky(1, httpx.ConnectTimeout("handshake"))
    renewing = pool.Renewing(make=built(client))

    assert asyncio.run(renewing.get(BYBIT)) == "get ok"
    assert len(client.calls) == 2


def test_a_get_that_keeps_timing_out_still_reaches_the_caller():
    client = Flaky(5, httpx.ReadTimeout("nothing came back"))
    renewing = pool.Renewing(make=built(client))

    with pytest.raises(httpx.ReadTimeout):
        asyncio.run(renewing.get(BYBIT))

    assert len(client.calls) == 2


def test_a_timed_out_post_is_not_tried_again():
    """A write is not safe to repeat: the first one may have landed."""
    client = Flaky(1, httpx.ConnectTimeout("handshake"))
    renewing = pool.Renewing(make=built(client))

    with pytest.raises(httpx.ConnectTimeout):
        asyncio.run(renewing.post(BYBIT, json={"amend": 1}))

    assert len(client.calls) == 1


def test_a_refused_slot_is_not_tried_again():
    """The pool is already full; asking again only lengthens the queue."""
    client = Flaky(1, httpx.PoolTimeout("busy"))
    renewing = pool.Renewing(make=built(client))

    with pytest.raises(httpx.PoolTimeout):
        asyncio.run(renewing.get(BYBIT))

    assert len(client.calls) == 1


def test_the_retry_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(pool, "RETRY_GET", False)
    client = Flaky(1, httpx.ConnectTimeout("handshake"))
    renewing = pool.Renewing(make=built(client))

    with pytest.raises(httpx.ConnectTimeout):
        asyncio.run(renewing.get(BYBIT))

    assert len(client.calls) == 1


def test_a_get_the_proxy_refused_is_tried_again():
    """28.12.2026: one DNS lookup on the proxy failed and one pass died."""
    client = Flaky(1, httpx.ProxyError("500 Unable to connect"))
    renewing = pool.Renewing(make=built(client))

    assert asyncio.run(renewing.get(BYBIT)) == "get ok"
    assert len(client.calls) == 2


def test_a_get_whose_name_did_not_resolve_is_tried_again():
    client = Flaky(1, httpx.ConnectError("Name or service not known"))
    renewing = pool.Renewing(make=built(client))

    assert asyncio.run(renewing.get(BYBIT)) == "get ok"
    assert len(client.calls) == 2


def test_a_get_the_proxy_keeps_refusing_still_reaches_the_caller():
    client = Flaky(5, httpx.ProxyError("500 Unable to connect"))
    renewing = pool.Renewing(make=built(client))

    with pytest.raises(httpx.ProxyError):
        asyncio.run(renewing.get(BYBIT))

    assert len(client.calls) == 2


def test_a_post_the_proxy_refused_is_not_tried_again():
    client = Flaky(1, httpx.ProxyError("500 Unable to connect"))
    renewing = pool.Renewing(make=built(client))

    with pytest.raises(httpx.ProxyError):
        asyncio.run(renewing.post(BYBIT, json={"amend": 1}))

    assert len(client.calls) == 1


def test_a_refusal_from_the_proxy_does_not_replace_the_client():
    """The pool is healthy: the name upstream is what failed."""
    clock = Clock()
    first = FakeClient(httpx.ProxyError("500 Unable to connect"))
    renewing = pool.Renewing(make=built(first, FakeClient()), now=clock)

    for _ in range(4):
        with pytest.raises(httpx.ProxyError):
            asyncio.run(renewing.get(BYBIT))
        clock.tick(pool.WEDGE_SEC)

    assert renewing.client is first
    assert not first.closed


def test_a_refused_call_names_the_host_and_the_reason(caplog):
    client = FakeClient(httpx.ProxyError("500 Unable to connect"))
    renewing = pool.Renewing(make=built(client))

    with caplog.at_level(logging.WARNING, logger="relay.pool"):
        with pytest.raises(httpx.ProxyError):
            asyncio.run(renewing.get(BYBIT))

    assert "ProxyError" in caplog.text
    assert "example.test" in caplog.text


def test_a_stalled_call_names_the_host_and_the_phase(caplog):
    """The log has to answer which host stalled, and in which phase."""
    client = FakeClient(httpx.ConnectTimeout("handshake"))
    renewing = pool.Renewing(make=built(client))

    with caplog.at_level(logging.WARNING, logger="relay.pool"):
        with pytest.raises(httpx.ConnectTimeout):
            asyncio.run(renewing.get(BYBIT))

    said = caplog.text
    assert "ConnectTimeout" in said
    assert "example.test" in said
    assert "get" in said


def test_a_refused_slot_is_traced_as_well(caplog):
    client = FakeClient(httpx.PoolTimeout("busy"))
    renewing = pool.Renewing(make=built(client))

    with caplog.at_level(logging.WARNING, logger="relay.pool"):
        with pytest.raises(httpx.PoolTimeout):
            asyncio.run(renewing.get(BYBIT))

    assert "PoolTimeout" in caplog.text


class Dawdling(FakeClient):
    """A client whose answer costs the clock some seconds."""

    def __init__(self, clock: Clock, takes: float) -> None:
        super().__init__()
        self.clock, self.takes = clock, takes

    async def _answer(self, verb, args, kw):
        self.clock.tick(self.takes)
        return await super()._answer(verb, args, kw)


def test_a_call_that_answers_slowly_is_traced_too(caplog):
    """A slow answer is the same fault one notch earlier."""
    clock = Clock()
    renewing = pool.Renewing(make=built(Dawdling(clock, pool.SLOW_SEC)), now=clock)

    with caplog.at_level(logging.WARNING, logger="relay.pool"):
        assert asyncio.run(renewing.get(BYBIT)) == "get ok"

    assert "slow" in caplog.text


def test_a_call_that_was_meant_to_wait_is_not_called_slow(caplog):
    """A long poll holds the line its full term, which is not a stall."""
    clock = Clock()
    renewing = pool.Renewing(make=built(Dawdling(clock, pool.SLOW_SEC * 25)), now=clock)

    with caplog.at_level(logging.WARNING, logger="relay.pool"):
        assert asyncio.run(renewing.get(BYBIT, expect_wait=True)) == "get ok"

    assert caplog.text == ""


def test_the_waiting_flag_never_reaches_the_client(caplog):
    """httpx knows nothing of it, so it has to be gone before the call."""
    client = FakeClient()
    renewing = pool.Renewing(make=built(client), now=Clock())

    asyncio.run(renewing.get(BYBIT, expect_wait=True))

    assert "expect_wait" not in client.calls[0][2]


def test_a_waiting_call_that_times_out_is_still_traced(caplog):
    """The wait is expected. Failing to come back at all is not."""
    client = FakeClient(httpx.ReadTimeout("nothing came"))
    renewing = pool.Renewing(make=built(client))

    with caplog.at_level(logging.WARNING, logger="relay.pool"):
        with pytest.raises(httpx.ReadTimeout):
            asyncio.run(renewing.get(BYBIT, expect_wait=True))

    assert "ReadTimeout" in caplog.text


def test_a_call_that_answers_at_once_says_nothing(caplog):
    client = FakeClient()
    renewing = pool.Renewing(make=built(client), now=Clock())

    with caplog.at_level(logging.WARNING, logger="relay.pool"):
        asyncio.run(renewing.get(BYBIT))

    assert caplog.text == ""


def test_a_stalled_call_without_a_host_is_still_traced(caplog):
    """An unparsable URL leaves no host, and the line still has to read."""
    client = FakeClient(httpx.ConnectTimeout("handshake"))
    renewing = pool.Renewing(make=built(client))

    with caplog.at_level(logging.WARNING, logger="relay.pool"):
        with pytest.raises(httpx.ConnectTimeout):
            asyncio.run(renewing.get("http://:::"))

    assert "get ? ConnectTimeout" in caplog.text
