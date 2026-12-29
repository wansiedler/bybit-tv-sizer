"""Tests for the Bybit position watcher. No network: HTTP is faked wholesale."""

import asyncio
import base64
import time
from dataclasses import replace
from io import BytesIO
from typing import Any

import pytest
from PIL import Image

import bybit_watch
from bybit_watch import Position


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setattr(bybit_watch, "API_KEY", "key")
    monkeypatch.setattr(bybit_watch, "API_SECRET", "secret")


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class FakeHTTP:
    """Answers /v5/position/list and /v5/closed-pnl from scripted payloads."""

    def __init__(self):
        self.position_pages: list[list[dict[str, Any]]] = []
        self.pnl_rows: list[dict[str, Any]] = []
        self.kline_rows: list[list[str]] = []
        self.moex_rows: list[list] = []
        self.exec_rows: list[dict[str, Any]] = []
        self.funding_rows: list[dict[str, Any]] = []
        self.trade_rows: list[dict[str, Any]] = []
        self.equity_rows: list[dict[str, Any]] = []
        self.deposit_rows: list[dict[str, Any]] = []
        self.withdraw_rows: list[dict[str, Any]] = []
        self.transfer_rows: list[dict[str, Any]] = []
        self.order_rows: list[dict[str, Any]] = []
        self.instrument_pages: list[dict[str, Any]] = []
        self.ticker_rows: list[dict[str, Any]] = []
        self.history_rows: list[dict[str, Any]] = []
        self.requests: list[str] = []

    async def get(self, url, headers=None, timeout=None):
        self.requests.append(url)
        if "iss.moex.com" in url:
            return FakeResponse({"marketdata": {"columns": ["LAST"], "data": self.moex_rows}})
        if "/v5/position/list" in url:
            rows = self.position_pages.pop(0) if self.position_pages else []
            return FakeResponse({"retCode": 0, "result": {"list": rows}})
        if "/v5/market/kline" in url:
            return FakeResponse({"retCode": 0, "result": {"list": self.kline_rows}})
        if "/v5/execution/list" in url:
            if "execType=Funding" in url:
                return FakeResponse({"retCode": 0, "result": {"list": self.funding_rows}})
            if "execType=Trade" in url:
                return FakeResponse({"retCode": 0, "result": {"list": self.trade_rows}})
            return FakeResponse({"retCode": 0, "result": {"list": self.exec_rows}})
        if "/v5/account/wallet-balance" in url:
            return FakeResponse({"retCode": 0, "result": {"list": self.equity_rows}})
        if "/v5/order/history" in url:
            return FakeResponse({"retCode": 0, "result": {"list": self.history_rows}})
        if "/v5/market/tickers" in url:
            return FakeResponse({"retCode": 0, "result": {"list": self.ticker_rows}})
        if "/v5/market/instruments-info" in url:
            page = self.instrument_pages.pop(0) if self.instrument_pages else {"list": []}
            return FakeResponse({"retCode": 0, "result": page})
        if "/v5/order/realtime" in url:
            return FakeResponse({"retCode": 0, "result": {"list": self.order_rows}})
        if "/v5/asset/deposit/query-record" in url:
            return FakeResponse({"retCode": 0, "result": {"rows": self.deposit_rows}})
        if "/v5/asset/withdraw/query-record" in url:
            return FakeResponse({"retCode": 0, "result": {"rows": self.withdraw_rows}})
        if "/v5/asset/transfer/query-inter-transfer-list" in url:
            return FakeResponse({"retCode": 0, "result": {"list": self.transfer_rows}})
        return FakeResponse({"retCode": 0, "result": {"list": self.pnl_rows}})


def reachable_ms(hours_ago: float = 2.0) -> int:
    """A createdTime the execution log still answers for.

    Bybit reaches seven days back, so a fixed epoch written into a test
    ages quietly into the past and one day stops being asked about at all.
    """
    return int(time.time() * 1000) - int(hours_ago * 3_600_000)


def row(
    symbol="FARTCOINUSDT",
    side="Buy",
    size="115661.3",
    price="0.1621",
    value="18748.7",
    tp="",
    sl="",
    leverage="",
    position_idx="",
    created="",
):
    return {
        "symbol": symbol,
        "side": side,
        "size": size,
        "avgPrice": price,
        "positionValue": value,
        "takeProfit": tp,
        "stopLoss": sl,
        "leverage": leverage,
        "positionIdx": position_idx,
        "createdTime": created,
    }


# --------------------------------------------------------------------------- #
#  enabled / signature                                                         #
# --------------------------------------------------------------------------- #
def test_enabled_needs_both_keys(keyed, monkeypatch):
    assert bybit_watch.enabled() is True
    monkeypatch.setattr(bybit_watch, "API_SECRET", "")
    assert bybit_watch.enabled() is False


def test_sign_is_hmac_over_the_v5_payload(keyed, monkeypatch):
    # Vector computed independently: HMAC-SHA256("secret", "1700000000000key5000a=1").
    # The recv window is part of what is signed, so it is pinned here rather
    # than left to a default the signature would silently follow.
    monkeypatch.setattr(bybit_watch, "RECV_WINDOW", "5000")
    assert (
        bybit_watch.sign("1700000000000", "a=1")
        == "d026b6d817e30bf57f231da2f2e4c6cbb5b776a49bc545459332eaabf806ca3a"  # pragma: allowlist secret
    )


# --------------------------------------------------------------------------- #
#  positions parsing                                                           #
# --------------------------------------------------------------------------- #
def test_positions_parses_open_longs_and_shorts(keyed):
    http = FakeHTTP()
    http.position_pages = [[row(), row(symbol="OPUSDT", side="Sell", size="10", value="1.2")]]

    got = asyncio.run(bybit_watch.positions(http))

    assert got["FARTCOINUSDT"] == Position("long", 115661.3, 0.1621, 18748.7)
    assert got["OPUSDT"].side == "short"


def test_positions_drops_zero_sizes(keyed):
    http = FakeHTTP()
    http.position_pages = [[row(size="0")]]

    assert asyncio.run(bybit_watch.positions(http)) == {}


def test_positions_parses_leverage_and_position_index(keyed):
    http = FakeHTTP()
    http.position_pages = [[row(leverage="3", position_idx="1")]]

    got = asyncio.run(bybit_watch.positions(http))

    assert got["FARTCOINUSDT"].leverage == 3.0
    assert got["FARTCOINUSDT"].position_idx == 1


def test_price_before_reads_the_previous_minute_close(keyed):
    http = FakeHTTP()
    http.kline_rows = [
        ["1700000060000", "2440", "2450", "2430", "2431", "1", "1"],  # forming
        ["1700000000000", "2500", "2510", "2490", "2500.5", "1", "1"],  # done
    ]

    assert asyncio.run(bybit_watch.price_before(http, "ETHUSDT")) == 2500.5


def test_price_before_is_none_without_history(keyed):
    assert asyncio.run(bybit_watch.price_before(FakeHTTP(), "NOPEUSDT")) is None


def test_price_before_falls_back_to_moex(keyed):
    class NoBybit(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            if "/v5/market/kline" in url:
                return FakeResponse({"retCode": 10001, "retMsg": "unknown symbol"})
            return await super().get(url, headers=headers, timeout=timeout)

    http = NoBybit()
    http.moex_rows = [[98.97]]

    assert asyncio.run(bybit_watch.price_before(http, "GAZP")) == 98.97
    assert any("GAZP.json" in url for url in http.requests)


def test_moex_answers_nothing_for_an_unknown_share(keyed):
    http = FakeHTTP()
    http.moex_rows = [[None]]

    assert asyncio.run(bybit_watch._moex_last(http, "NOPE")) is None
    http.moex_rows = []
    assert asyncio.run(bybit_watch._moex_last(http, "NOPE")) is None


def test_moex_survives_a_refusal(keyed, caplog):
    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("iss down")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        assert asyncio.run(bybit_watch._moex_last(Refusing(), "GAZP")) is None
    assert "no moex price" in caplog.text


def test_get_raises_on_a_bybit_refusal(keyed):
    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            return FakeResponse({"retCode": 10003, "retMsg": "API key is invalid."})

    attempt = bybit_watch.positions(Refusing())
    with pytest.raises(RuntimeError, match="10003"):
        asyncio.run(attempt)


# --------------------------------------------------------------------------- #
#  diff / describe                                                             #
# --------------------------------------------------------------------------- #
LONG = Position("long", 100.0, 0.16, 16.0)
BIGGER = Position("long", 200.0, 0.16, 32.0)
SHORT = Position("short", 100.0, 0.16, 16.0)


def test_diff_sees_every_kind_of_change():
    before = {"AUSDT": LONG, "BUSDT": LONG, "CUSDT": LONG}
    after = {"BUSDT": BIGGER, "CUSDT": SHORT, "DUSDT": LONG}

    kinds = {(kind, symbol) for kind, symbol, _, _ in bybit_watch.diff(before, after)}

    assert kinds == {
        ("closed", "AUSDT"),
        ("changed", "BUSDT"),
        ("flipped", "CUSDT"),
        ("opened", "DUSDT"),
    }


def test_diff_quiet_when_nothing_moved():
    assert bybit_watch.diff({"AUSDT": LONG}, {"AUSDT": LONG}) == []


@pytest.mark.parametrize(
    ("kind", "was", "now", "line", "spoken"),
    [
        (
            "opened",
            None,
            Position("long", 115661.3, 0.1621, 18748.7),
            "💰📈FARTCOIN 18,749$@0.1621",
            "Fartcoin long opened",
        ),
        (
            "opened",
            None,
            Position("short", 100.0, 0.16, 16.0, stop_loss=0.17),
            "💰📉FARTCOIN 16$@0.16",
            "Fartcoin short opened",
        ),
        ("closed", LONG, None, "💸📈FARTCOIN", "Fartcoin long closed"),
        (
            "changed",
            LONG,
            BIGGER,
            "💰📈FARTCOIN 16→32",
            "Fartcoin long increased",
        ),
        (
            "changed",
            BIGGER,
            LONG,
            "💰📈FARTCOIN 32→16",
            "Fartcoin long reduced",
        ),
        (
            "flipped",
            LONG,
            SHORT,
            "💰FARTCOIN → short 16@0.16",
            "Fartcoin flipped to short",
        ),
    ],
)
def test_describe_reads_like_a_human(kind, was, now, line, spoken):
    assert bybit_watch.describe(kind, "FARTCOINUSDT", was, now) == (line, spoken)


# --------------------------------------------------------------------------- #
#  tick                                                                        #
# --------------------------------------------------------------------------- #
class Recorder:
    def __init__(self):
        self.sent: list[str] = []
        self.spoken: list[str] = []
        self.photos: list[str] = []
        self.photo_bytes: list[bytes] = []
        self.keyboards: list[dict | None] = []
        self.photo_ok = True

    async def send(self, text, buttons=None):
        self.sent.append(text)
        self.keyboards.append(buttons)

    async def speak(self, text):
        self.spoken.append(text)
        return True

    async def send_photo(self, caption, png, buttons=None):
        assert png.startswith(b"\x89PNG")
        self.photos.append(caption)
        self.photo_bytes.append(png)
        self.keyboards.append(buttons)
        return self.photo_ok


def test_first_tick_primes_silently(keyed):
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row()]]

    snapshot = asyncio.run(bybit_watch.tick(http, None, out.send, out.speak, out.send_photo))

    assert "FARTCOINUSDT" in snapshot
    assert out.sent == []


def test_tick_announces_an_open(keyed):
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row()]]

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert out.sent == ["💰📈FARTCOIN 18,749$@0.1621\n⚠️ no stop"]
    assert out.spoken == ["Fartcoin long opened"]


KLINES = [
    ["1700000900000", "0.163", "0.170", "0.161", "0.169", "1", "1"],
    ["1700000000000", "0.160", "0.165", "0.158", "0.163", "1", "1"],
]


WITH_STOP = Position("long", 100.0, 0.16, 16.0, take_profit=0.19, stop_loss=0.15)


def test_trade_warnings_flags_a_missing_stop():
    assert bybit_watch.trade_warnings(LONG, 1000.0) == ["⚠️ no stop"]


def test_trade_warnings_quiet_on_a_disciplined_trade(monkeypatch):
    # Risk |0.16-0.15|*100 = 1 USDT on a 200 USDT depo = 0.5%, RR 3.
    assert bybit_watch.trade_warnings(WITH_STOP, 200.0) == []


def test_trade_warnings_flags_risk_drift():
    # 1 USDT of risk on 1000 USDT is 0.1% — far from the 0.5% target.
    assert bybit_watch.trade_warnings(WITH_STOP, 1000.0) == ["⚠️ risk 0.10% depo, target 0.5%"]


def test_trade_warnings_flags_a_thin_rr():
    thin = Position("long", 100.0, 0.16, 16.0, take_profit=0.17, stop_loss=0.15)

    # 1 USDT on 200 is 0.5%; at RR 1 the target is a third of that.
    assert bybit_watch.trade_warnings(thin, 200.0) == [
        "⚠️ risk 0.50% depo, target 0.17%",
        "⚠️ RR 1.00 < 2",
    ]


def test_trade_warnings_expect_the_rr_scaled_risk(monkeypatch):
    """A thin-RR position sized down by the sizer is on target, not adrift."""
    monkeypatch.setattr(bybit_watch, "MIN_RR", 0.0)
    thin = Position("long", 100.0, 0.16, 16.0, take_profit=0.175, stop_loss=0.15)

    # RR 1.5 -> target 0.25%; 1 USDT on 400 USDT is exactly that.
    assert bybit_watch.trade_warnings(thin, 400.0) == []
    assert bybit_watch.trade_warnings(thin, 200.0) == ["⚠️ risk 0.50% depo, target 0.25%"]


def test_trade_warnings_skip_without_depo_target_or_tp(monkeypatch):
    # No equity figure and no TP: nothing measurable, nothing said.
    no_tp = Position("long", 100.0, 0.16, 16.0, stop_loss=0.15)
    assert bybit_watch.trade_warnings(no_tp, None) == []

    # Both checks disabled by configuration.
    monkeypatch.setattr(bybit_watch, "RISK_TARGET", 0.0)
    monkeypatch.setattr(bybit_watch, "MIN_RR", 0.0)
    assert bybit_watch.trade_warnings(WITH_STOP, 1000.0) == []


# --------------------------------------------------------------------------- #
#  /stopall                                                                    #
# --------------------------------------------------------------------------- #
@pytest.fixture
def disarmed(monkeypatch):
    monkeypatch.setattr(bybit_watch, "_stopall_armed", 0.0)


def test_stopall_without_keys(monkeypatch, disarmed):
    monkeypatch.setattr(bybit_watch, "API_KEY", "")

    assert "no API keys" in asyncio.run(bybit_watch.close_everything(FakeHTTP()))


def test_stopall_survives_a_dead_api(keyed, disarmed, caplog):
    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("bybit down")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        assert "did not answer" in asyncio.run(bybit_watch.close_everything(Refusing()))


def test_stopall_with_nothing_open_disarms(keyed, monkeypatch):
    monkeypatch.setattr(bybit_watch, "_stopall_armed", 1e12)  # was armed
    http = FakeHTTP()
    http.position_pages = [[]]

    assert "nothing to close" in asyncio.run(bybit_watch.close_everything(http))
    assert bybit_watch._stopall_armed == 0.0


class ClosingHTTP(FakeHTTP):
    """FakeHTTP that also records order-create posts."""

    def __init__(self):
        super().__init__()
        self.orders: list[dict] = []
        self.refuse_order = False

    async def post(self, url, content=None, headers=None, timeout=None):
        import json as _json

        if self.refuse_order:
            raise OSError("order rejected")
        self.orders.append(_json.loads(content))
        return FakeResponse({"retCode": 0, "result": {}})


# --------------------------------------------------------------------------- #
#  risk guard                                                                  #
# --------------------------------------------------------------------------- #
NAKED = Position("long", 1.4, 91.25, 128.0)
LEVERED = Position("short", 1.0, 90.0, 90.0, stop_loss=92.0, leverage=3.0)
COVERED = Position("long", 1.4, 91.25, 128.0, stop_loss=90.0)


@pytest.fixture
def guarding(keyed, monkeypatch):
    monkeypatch.setattr(bybit_watch, "RISK_GUARD", True)


@pytest.fixture
def no_auto_stop(monkeypatch):
    """The guard's old teeth: a stopless position is closed, not fixed."""
    monkeypatch.setattr(bybit_watch, "GUARD_STOP_PCT", 0.0)


def _budget_http(equity="10000"):
    http = ClosingHTTP()
    http.equity_rows = [{"totalEquity": equity}]
    return http


# --- the stop a hand-made entry never got ---------------------------------
#
# "если я входил маркетом то стоп ставился автоматически с расчетом что
# максимальная длинна стопа 1% от депозита", 17.10.2026. Until then a
# stopless position was closed at market once the grace ran out.


def _loss_at(side, entry, stop, size, entry_fee_per_unit=None):
    """What stopping out really costs: the distance and both fees."""
    paid = entry_fee_per_unit if entry_fee_per_unit is not None else entry * bybit_watch.TAKER_FEE
    return (abs(entry - stop) + paid + stop * bybit_watch.TAKER_FEE) * size


def test_the_auto_stop_spends_the_whole_budget_and_no_more():
    equity, entry, size = 80_000.0, 81_000.0, 1.0

    stop = bybit_watch.auto_stop_price("long", entry, size, equity, mark=entry, tick=0.1)

    assert stop is not None and stop < entry
    budget = equity * bybit_watch.GUARD_STOP_PCT
    loss = _loss_at("long", entry, stop, size)
    assert loss <= budget  # never over
    assert loss > budget * 0.999  # and not needlessly tight


def test_a_short_puts_its_stop_above_and_pays_more_for_it():
    """A short's exit fee grows with the distance, so the room is smaller."""
    equity, entry, size = 80_000.0, 81_000.0, 1.0

    long_stop = bybit_watch.auto_stop_price("long", entry, size, equity, mark=entry)
    short_stop = bybit_watch.auto_stop_price("short", entry, size, equity, mark=entry)

    assert long_stop is not None and short_stop is not None
    assert short_stop > entry > long_stop
    assert _loss_at("short", entry, short_stop, size) <= equity * bybit_watch.GUARD_STOP_PCT
    # The short's distance is the smaller of the two, by the fee on it.
    assert short_stop - entry < entry - long_stop


def test_the_budget_is_the_whole_cost_not_the_price_distance():
    """1% means the same here as in the sizer: fees inside, not beside."""
    equity, entry, size = 80_000.0, 81_000.0, 1.0

    stop = bybit_watch.auto_stop_price("long", entry, size, equity, mark=entry)

    assert stop is not None
    fee_free = entry - equity * bybit_watch.GUARD_STOP_PCT / size
    assert stop > fee_free  # tighter, because the fees are paid out of it


def test_a_measured_entry_fee_is_used_over_the_taker_guess():
    equity, entry, size = 80_000.0, 81_000.0, 1.0

    guessed = bybit_watch.auto_stop_price("long", entry, size, equity, mark=entry)
    cheap = bybit_watch.auto_stop_price(
        "long", entry, size, equity, mark=entry, entry_fee_per_unit=0.0
    )

    # Nothing paid on the way in leaves more room for the distance.
    assert cheap is not None and guessed is not None
    assert cheap < guessed


def test_a_position_too_big_for_the_budget_has_no_stop():
    """The fees alone spend it: there is no distance that fits."""
    equity, entry = 80_000.0, 81_000.0
    huge = equity * bybit_watch.GUARD_STOP_PCT / (entry * bybit_watch.TAKER_FEE * 2)

    assert bybit_watch.auto_stop_price("long", entry, huge, equity, mark=entry) is None


def test_a_market_already_past_the_stop_has_no_stop():
    """The budget is gone before the stop could be placed."""
    equity, entry, size = 80_000.0, 81_000.0, 1.0

    assert bybit_watch.auto_stop_price("long", entry, size, equity, mark=70_000.0) is None
    assert bybit_watch.auto_stop_price("short", entry, size, equity, mark=90_000.0) is None


def test_the_tick_rounds_the_stop_inwards(monkeypatch):
    """Away from the budget, never over it: a tick of slack costs money."""
    equity, entry, size = 80_000.0, 81_000.0, 1.0

    loose = bybit_watch.auto_stop_price("long", entry, size, equity, mark=entry)
    ticked = bybit_watch.auto_stop_price("long", entry, size, equity, mark=entry, tick=10.0)

    assert ticked is not None and loose is not None
    assert ticked >= loose  # a long's stop moves up, towards the entry
    assert _loss_at("long", entry, ticked, size) <= equity * bybit_watch.GUARD_STOP_PCT


def test_nothing_is_placed_when_the_feature_is_off(monkeypatch):
    monkeypatch.setattr(bybit_watch, "GUARD_STOP_PCT", 0.0)

    assert bybit_watch.auto_stop_price("long", 81_000.0, 1.0, 80_000.0, mark=81_000.0) is None


def test_the_mark_is_read_off_the_positions_own_pnl():
    """No ticker call: uPnL is the distance times the size."""
    long = Position("long", 2.0, 100.0, 200.0, unrealised=20.0)
    short = Position("short", 2.0, 100.0, 200.0, unrealised=20.0)

    assert bybit_watch.mark_price(long) == pytest.approx(110.0)
    assert bybit_watch.mark_price(short) == pytest.approx(90.0)


def test_a_sizeless_position_reads_its_mark_as_its_entry():
    """Nothing to divide the PnL by, and no mark to infer."""
    assert bybit_watch.mark_price(Position("long", 0.0, 100.0, 0.0)) == 100.0


def test_the_auto_stop_asks_for_nothing_when_switched_off(guarding, monkeypatch):
    """Not merely skipped upstream: the placement itself refuses."""
    http, out = _budget_http(), Recorder()
    monkeypatch.setattr(bybit_watch, "GUARD_STOP_PCT", 0.0)

    placed = asyncio.run(bybit_watch._auto_stop(http, "CLUSDT", NAKED, out.send))

    assert placed is False
    assert http.requests == []  # no equity call, no instrument call


def test_a_refused_stop_is_logged_and_handed_back_to_the_close(guarding, caplog):
    class Refusing(ClosingHTTP):
        async def post(self, url, content=None, headers=None, timeout=None):
            if "trading-stop" in url:
                raise OSError("stop rejected")
            return await super().post(url, content=content, headers=headers, timeout=timeout)

    http, out = Refusing(), Recorder()
    http.equity_rows = [{"totalEquity": "10000"}]

    with caplog.at_level("ERROR", logger="relay.bybit"):
        placed = asyncio.run(bybit_watch._auto_stop(http, "CLUSDT", NAKED, out.send))

    assert placed is False
    assert "auto stop failed" in caplog.text
    assert out.sent == []  # nothing claimed that was not done


def test_the_auto_stop_needs_a_deposit_to_measure_against(guarding):
    http, out = ClosingHTTP(), Recorder()  # no equity rows at all

    assert asyncio.run(bybit_watch._auto_stop(http, "CLUSDT", NAKED, out.send)) is False


# --- the dead hand ---------------------------------------------------------
#
# 21.10.2026: the relay stopped at 20:14, a 241,002$ position opened at
# 20:17 with no stop, and nineteen hours later it cost 9,800$ — twelve
# times the budget the guard would have given it. Nothing was broken; the
# protection had been switched off and the position opened into the gap.


def test_the_dead_hand_leaves_a_stop_behind(keyed, monkeypatch):
    http = _budget_http()
    http.position_pages = [[row()]]

    said = asyncio.run(bybit_watch.dead_hand(http))

    placed = [o for o in http.orders if "stopLoss" in o]
    assert len(placed) == 1
    stop = float(placed[0]["stopLoss"])
    assert stop < float(row()["avgPrice"])
    assert "🤚 стоп на выходе" in said and "FARTCOIN" in said


def test_the_dead_hand_never_moves_a_stop_you_set(keyed):
    """The same promise the guard makes while it is running."""
    http = _budget_http()
    http.position_pages = [[row(sl="0.15")]]

    said = asyncio.run(bybit_watch.dead_hand(http))

    assert not [o for o in http.orders if "stopLoss" in o]
    assert "уже со стопом: FARTCOIN 0.15" in said


def test_the_dead_hand_shouts_about_what_it_could_not_stop(keyed, monkeypatch):
    """Silence here is the whole failure being repeated."""
    http = _budget_http()
    http.position_pages = [[row()]]
    monkeypatch.setattr(bybit_watch, "auto_stop_price", lambda *a, **k: None)

    said = asyncio.run(bybit_watch.dead_hand(http))

    assert "‼️ БЕЗ СТОПА: FARTCOIN" in said


def test_the_dead_hand_without_a_deposit_admits_it(keyed):
    """No deposit, no budget, no honest stop — so say so rather than guess."""
    http = ClosingHTTP()  # no equity rows at all
    http.position_pages = [[row()]]

    said = asyncio.run(bybit_watch.dead_hand(http))

    assert "‼️ БЕЗ СТОПА: FARTCOIN" in said
    assert not [o for o in http.orders if "stopLoss" in o]


def test_a_refused_stop_does_not_cost_the_others_theirs(keyed, caplog):
    """One symbol failing must not end the loop over the rest."""

    class Picky(ClosingHTTP):
        async def post(self, url, content=None, headers=None, timeout=None):
            import json as _json

            if "trading-stop" in url and "FARTCOIN" in _json.loads(content)["symbol"]:
                raise OSError("stop rejected")
            return await super().post(url, content=content, headers=headers, timeout=timeout)

    http = Picky()
    http.equity_rows = [{"totalEquity": "10000"}]
    http.position_pages = [[row(), row(symbol="SOLUSDT")]]

    with caplog.at_level("ERROR", logger="relay.bybit"):
        said = asyncio.run(bybit_watch.dead_hand(http))

    assert "‼️ БЕЗ СТОПА: FARTCOIN" in said
    assert "стоп на выходе: SOL" in said  # the other one still got one
    assert "could not stop FARTCOINUSDT" in caplog.text


def test_an_exit_order_is_not_something_left_unattended(keyed):
    """A reduce-only or conditional order is the exit, not a pending entry."""
    http = _budget_http()
    http.position_pages = [[]]
    http.order_rows = [
        {"symbol": "XAUUSDT", "price": "4128.96", "reduceOnly": True},
        {"symbol": "BTCUSDT", "price": "80000", "stopOrderType": "StopLoss"},
    ]

    assert asyncio.run(bybit_watch.dead_hand(http)) == ""


def test_the_dead_hand_names_what_is_left_resting(keyed):
    """An entry limit fills while nobody is watching; it did, on 21.10."""
    http = _budget_http()
    http.position_pages = [[]]
    http.order_rows = [{"symbol": "XAUUSDT", "price": "4128.96", "qty": "19.301"}]

    said = asyncio.run(bybit_watch.dead_hand(http))

    assert "⏳ висит без присмотра: XAU @ 4128.96" in said


def test_the_dead_hand_says_nothing_on_an_empty_account(keyed):
    http = _budget_http()
    http.position_pages = [[]]

    assert asyncio.run(bybit_watch.dead_hand(http)) == ""


def test_the_dead_hand_survives_an_exchange_that_will_not_answer(keyed, caplog):
    class Mute(ClosingHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("no answer")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        said = asyncio.run(bybit_watch.dead_hand(Mute()))

    assert "проверьте стопы вручную" in said
    assert "could not read the account" in caplog.text


def test_guard_sets_the_stop_instead_of_closing(guarding, monkeypatch):
    http, out = _budget_http(), Recorder()
    monkeypatch.setattr(bybit_watch, "GUARD_GRACE", 0.0)

    asyncio.run(bybit_watch.guard(http, {"CLUSDT": NAKED}, out.send, out.speak))

    placed = [o for o in http.orders if "stopLoss" in o]
    assert len(placed) == 1
    stop = float(placed[0]["stopLoss"])
    assert stop < NAKED.price
    assert _loss_at("long", NAKED.price, stop, NAKED.size) <= 10_000 * bybit_watch.GUARD_STOP_PCT
    # And the position is still open: nothing was closed.
    assert not [o for o in http.orders if o.get("reduceOnly")]
    assert any("no stop — set at" in line for line in out.sent)


def test_guard_still_closes_when_the_stop_cannot_be_placed(guarding, monkeypatch):
    http, out = _budget_http(), Recorder()
    monkeypatch.setattr(bybit_watch, "GUARD_GRACE", 0.0)
    monkeypatch.setattr(bybit_watch, "auto_stop_price", lambda *a, **k: None)

    asyncio.run(bybit_watch.guard(http, {"CLUSDT": NAKED}, out.send, out.speak))

    assert [o for o in http.orders if o.get("reduceOnly")]
    assert any("closed at market by the risk manager" in line for line in out.sent)


def test_guard_closes_a_stopless_position_when_the_feature_is_off(
    guarding, no_auto_stop, monkeypatch
):
    http, out = _budget_http(), Recorder()
    monkeypatch.setattr(bybit_watch, "GUARD_GRACE", 0.0)

    asyncio.run(bybit_watch.guard(http, {"CLUSDT": NAKED}, out.send, out.speak))

    assert [o for o in http.orders if o.get("reduceOnly")]
    assert not [o for o in http.orders if "stopLoss" in o]


def test_a_leverage_breach_is_still_closed_not_fixed(guarding, monkeypatch):
    """Only a missing stop is something the guard can supply."""
    http, out = _budget_http(), Recorder()
    monkeypatch.setattr(bybit_watch, "GUARD_GRACE", 0.0)

    asyncio.run(bybit_watch.guard(http, {"OPUSDT": LEVERED}, out.send, out.speak))

    assert [o for o in http.orders if o.get("reduceOnly")]
    assert not [o for o in http.orders if "stopLoss" in o]


def test_guard_warns_once_and_waits_out_the_grace_window(guarding):
    http, out = ClosingHTTP(), Recorder()

    asyncio.run(bybit_watch.guard(http, {"CLUSDT": NAKED}, out.send, out.speak))
    asyncio.run(bybit_watch.guard(http, {"CLUSDT": NAKED}, out.send, out.speak))

    assert out.sent == ["🛑 CL: no stop — setting a stop in 45s"]
    assert out.spoken == ["CL risk breach"]
    assert http.orders == []


def test_guard_flags_leverage_above_the_cap(guarding):
    http, out = ClosingHTTP(), Recorder()

    asyncio.run(bybit_watch.guard(http, {"OPUSDT": LEVERED}, out.send, out.speak))

    assert out.sent == ["🛑 OP: leverage 3x > 1x — closing at market in 45s"]


def test_guard_market_closes_instantly_without_a_grace_window(guarding, monkeypatch):
    monkeypatch.setattr(bybit_watch, "GUARD_GRACE", 0.0)
    http, out = ClosingHTTP(), Recorder()

    asyncio.run(bybit_watch.guard(http, {"CLUSDT": NAKED}, out.send, out.speak))

    assert http.orders == [
        {
            "category": "linear",
            "symbol": "CLUSDT",
            "side": "Sell",
            "orderType": "Market",
            "qty": "1.4",
            "reduceOnly": True,
            "positionIdx": 0,
        }
    ]
    assert out.sent[-1] == "🛑 CL closed at market by the risk manager: no stop"


def test_guard_closes_once_the_grace_window_has_passed(guarding):
    http, out = ClosingHTTP(), Recorder()

    asyncio.run(bybit_watch.guard(http, {"CLUSDT": NAKED}, out.send, out.speak))
    bybit_watch._guard_seen["CLUSDT"] -= 60.0  # pretend the window elapsed
    asyncio.run(bybit_watch.guard(http, {"CLUSDT": NAKED}, out.send, out.speak))

    assert len(http.orders) == 1
    assert out.sent[-1] == "🛑 CL closed at market by the risk manager: no stop"
    assert bybit_watch._guard_closed["CLUSDT"] == "no stop"


def test_guard_forgives_a_fixed_position(guarding):
    http, out = ClosingHTTP(), Recorder()

    asyncio.run(bybit_watch.guard(http, {"CLUSDT": NAKED}, out.send, out.speak))
    asyncio.run(bybit_watch.guard(http, {"CLUSDT": COVERED}, out.send, out.speak))
    asyncio.run(bybit_watch.guard(http, {"CLUSDT": NAKED}, out.send, out.speak))

    # Two warnings: the fix in between reset the breach timer.
    assert len(out.sent) == 2
    assert http.orders == []


def test_guard_forgets_a_position_that_closed_itself(guarding):
    http, out = ClosingHTTP(), Recorder()

    asyncio.run(bybit_watch.guard(http, {"CLUSDT": NAKED}, out.send, out.speak))
    asyncio.run(bybit_watch.guard(http, {}, out.send, out.speak))

    assert bybit_watch._guard_seen == {}


def test_guard_reports_a_refused_close_and_backs_off(guarding, monkeypatch):
    monkeypatch.setattr(bybit_watch, "GUARD_GRACE", 0.0)
    http, out = ClosingHTTP(), Recorder()
    http.refuse_order = True

    asyncio.run(bybit_watch.guard(http, {"CLUSDT": NAKED}, out.send, out.speak))
    asyncio.run(bybit_watch.guard(http, {"CLUSDT": NAKED}, out.send, out.speak))

    # One attempt, one complaint: the retry waits out the backoff window.
    assert out.sent == ["❌ CL: the risk manager could not close (order rejected)"]


def test_guard_resets_leverage_after_a_leverage_close(guarding, monkeypatch):
    monkeypatch.setattr(bybit_watch, "GUARD_GRACE", 0.0)
    http, out = ClosingHTTP(), Recorder()

    asyncio.run(bybit_watch.guard(http, {"OPUSDT": LEVERED}, out.send, out.speak))

    assert out.sent == [
        "🛑 OP closed at market by the risk manager: leverage 3x > 1x · leverage reset to 1x"
    ]
    kinds = [(o.get("orderType"), o.get("buyLeverage")) for o in http.orders]
    assert kinds == [("Market", None), (None, "1")]  # the close, then the reset


def test_guard_close_note_absent_when_the_reset_is_refused(guarding, monkeypatch):
    monkeypatch.setattr(bybit_watch, "GUARD_GRACE", 0.0)

    class NoReset(ClosingHTTP):
        async def post(self, url, content=None, headers=None, timeout=None):
            if "set-leverage" in url:
                raise OSError("margin mode conflict")
            return await super().post(url, content=content, headers=headers, timeout=timeout)

    http, out = NoReset(), Recorder()

    asyncio.run(bybit_watch.guard(http, {"OPUSDT": LEVERED}, out.send, out.speak))

    assert out.sent == ["🛑 OP closed at market by the risk manager: leverage 3x > 1x"]


def naked_order(order_id="n1", symbol="CLUSDT", **extra):
    return {"orderId": order_id, "symbol": symbol, "stopLoss": "", **extra}


def test_guard_cancels_a_naked_limit_instantly_without_grace(guarding, monkeypatch):
    monkeypatch.setattr(bybit_watch, "GUARD_GRACE", 0.0)
    http, out = ClosingHTTP(), Recorder()
    http.order_rows = [naked_order()]

    asyncio.run(bybit_watch.guard(http, {}, out.send, out.speak))

    assert http.orders == [{"category": "linear", "symbol": "CLUSDT", "orderId": "n1"}]
    assert out.sent == ["🛑 CL: limit order without a stop cancelled by the risk manager"]


def test_guard_warns_about_a_naked_limit_inside_the_grace(guarding):
    http, out = ClosingHTTP(), Recorder()
    http.order_rows = [naked_order()]

    asyncio.run(bybit_watch.guard(http, {}, out.send, out.speak))

    assert out.sent == ["🛑 CL: limit order without a stop — cancelling in 45s"]
    assert out.spoken == ["CL naked order"]
    assert http.orders == []


def test_guard_cancels_once_the_order_grace_passed(guarding):
    http, out = ClosingHTTP(), Recorder()
    http.order_rows = [naked_order()]

    asyncio.run(bybit_watch.guard(http, {}, out.send, out.speak))
    bybit_watch._guard_seen["order:n1"] -= 60.0
    http.order_rows = [naked_order()]
    asyncio.run(bybit_watch.guard(http, {}, out.send, out.speak))

    assert len(http.orders) == 1
    assert out.sent[-1] == "🛑 CL: limit order without a stop cancelled by the risk manager"


def test_guard_waits_out_the_order_grace(guarding):
    http, out = ClosingHTTP(), Recorder()
    http.order_rows = [naked_order()]

    asyncio.run(bybit_watch.guard(http, {}, out.send, out.speak))
    asyncio.run(bybit_watch.guard(http, {}, out.send, out.speak))

    assert len(out.sent) == 1  # one warning, no cancel yet
    assert http.orders == []


def test_guard_leaves_exits_and_stopped_orders_alone(guarding, monkeypatch):
    monkeypatch.setattr(bybit_watch, "GUARD_GRACE", 0.0)
    http, out = ClosingHTTP(), Recorder()
    http.order_rows = [
        naked_order("r1", reduceOnly=True),
        naked_order("c1", closeOnTrigger=True),
        naked_order("s1", stopOrderType="StopLoss"),
        naked_order("ok1", stopLoss="91.0"),
    ]

    asyncio.run(bybit_watch.guard(http, {}, out.send, out.speak))

    assert out.sent == []
    assert http.orders == []


def test_guard_forgets_a_cancelled_or_fixed_order(guarding):
    http, out = ClosingHTTP(), Recorder()
    http.order_rows = [naked_order()]

    asyncio.run(bybit_watch.guard(http, {}, out.send, out.speak))
    http.order_rows = []
    asyncio.run(bybit_watch.guard(http, {}, out.send, out.speak))

    assert "order:n1" not in bybit_watch._guard_seen


def test_guard_reports_a_refused_cancel(guarding, monkeypatch):
    monkeypatch.setattr(bybit_watch, "GUARD_GRACE", 0.0)
    http, out = ClosingHTTP(), Recorder()
    http.order_rows = [naked_order()]
    http.refuse_order = True

    asyncio.run(bybit_watch.guard(http, {}, out.send, out.speak))

    assert out.sent == ["❌ CL: could not cancel the limit order (order rejected)"]


def test_guard_position_rules_survive_a_dead_order_listing(guarding, monkeypatch, caplog):
    monkeypatch.setattr(bybit_watch, "GUARD_GRACE", 0.0)

    class NoOrders(ClosingHTTP):
        async def get(self, url, headers=None, timeout=None):
            if "/v5/order/realtime" in url:
                raise OSError("down")
            return await super().get(url, headers=headers, timeout=timeout)

    http, out = NoOrders(), Recorder()

    with caplog.at_level("ERROR", logger="relay.bybit"):
        asyncio.run(bybit_watch.guard(http, {"CLUSDT": NAKED}, out.send, out.speak))

    assert "guard order listing failed" in caplog.text
    assert out.sent[-1] == "🛑 CL closed at market by the risk manager: no stop"


def test_guard_stays_dormant_when_disabled(keyed):
    http, out = ClosingHTTP(), Recorder()

    asyncio.run(bybit_watch.guard(http, {"CLUSDT": NAKED}, out.send, out.speak))

    assert out.sent == []
    assert bybit_watch._guard_seen == {}


# --------------------------------------------------------------------------- #
#  force leverage 1x                                                           #
# --------------------------------------------------------------------------- #
def test_lev1_needs_keys():
    assert (
        asyncio.run(bybit_watch.force_leverage_one(FakeHTTP()))
        == "Bybit not connected: no API keys"
    )


def test_lev1_caps_positions_and_orders(keyed):
    http = ClosingHTTP()
    http.position_pages = [[row()]]
    http.order_rows = [{"symbol": "OPUSDT"}]

    text = asyncio.run(bybit_watch.force_leverage_one(http))

    assert text == "✅ FARTCOIN → 1x\n✅ OP → 1x"
    assert [o["symbol"] for o in http.orders] == ["FARTCOINUSDT", "OPUSDT"]
    assert http.orders[0]["buyLeverage"] == "1"
    assert http.orders[0]["sellLeverage"] == "1"


def test_lev1_sweeps_the_rest_of_the_exchange_after_the_actives(keyed):
    class Mixed(ClosingHTTP):
        async def post(self, url, content=None, headers=None, timeout=None):
            import json as _json

            body = _json.loads(content)
            if body["symbol"] == "AUSDT":
                raise RuntimeError("110043 leverage not modified")
            if body["symbol"] == "BUSDT":
                raise OSError("margin mode conflict")
            return await super().post(url, content=content, headers=headers, timeout=timeout)

    http = Mixed()
    http.position_pages = [[row()]]
    http.order_rows = []
    http.instrument_pages = [
        {
            "list": [{"symbol": "AUSDT", "settleCoin": "USDT", "status": "Trading"}],
            "nextPageCursor": "page2",
        },
        {
            "list": [
                {"symbol": "BUSDT", "settleCoin": "USDT", "status": "Trading"},
                {"symbol": "CUSDT", "settleCoin": "USDT", "status": "Trading"},
                {"symbol": "DUSDC", "settleCoin": "USDC", "status": "Trading"},
                {"symbol": "EUSDT", "settleCoin": "USDT", "status": "Closed"},
                {"symbol": "FARTCOINUSDT", "settleCoin": "USDT", "status": "Trading"},
            ],
        },
    ]

    text = asyncio.run(bybit_watch.force_leverage_one(http))

    assert text == ("✅ FARTCOIN → 1x\nOther 3 instruments: ✅ 1 · already 1x 1 · ❌ 1")


def test_lev1_takes_a_bare_ticker(keyed):
    http = ClosingHTTP()

    text = asyncio.run(bybit_watch.force_leverage_one(http, "cl"))

    assert text == "✅ CL → 1x"
    assert http.orders[0]["symbol"] == "CLUSDT"


def test_lev1_reports_an_already_capped_symbol(keyed):
    class Already(ClosingHTTP):
        async def post(self, url, content=None, headers=None, timeout=None):
            raise RuntimeError("bybit /v5/position/set-leverage: 110043 leverage not modified")

    text = asyncio.run(bybit_watch.force_leverage_one(Already(), "CLUSDT"))

    assert text == "· CL already 1x"


def test_lev1_reports_a_refusal(keyed):
    http = ClosingHTTP()
    http.refuse_order = True

    text = asyncio.run(bybit_watch.force_leverage_one(http, "CL"))

    assert text.startswith("❌ CL:")


def test_lev1_with_nothing_open_says_so(keyed):
    http = ClosingHTTP()
    http.position_pages = [[]]

    text = asyncio.run(bybit_watch.force_leverage_one(http))

    assert "nothing to set" in text
    assert http.orders == []


def test_lev1_survives_a_listing_failure(keyed):
    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("down")

    text = asyncio.run(bybit_watch.force_leverage_one(Refusing()))

    assert text == "Bybit did not answer, try again"


def test_stopall_arms_first_and_places_nothing(keyed, disarmed):
    http = ClosingHTTP()
    http.position_pages = [[row(), row(symbol="OPUSDT", side="Sell", size="10")]]

    text = asyncio.run(bybit_watch.close_everything(http))

    assert "Will close 2 pos. at MARKET: FARTCOIN, OP" in text
    assert "Repeat /stopall" in text
    assert http.orders == []


def test_stopall_confirmed_closes_reduce_only(keyed, disarmed):
    http = ClosingHTTP()
    http.position_pages = [
        [row(), row(symbol="OPUSDT", side="Sell", size="10")],
        [row(), row(symbol="OPUSDT", side="Sell", size="10")],
    ]

    asyncio.run(bybit_watch.close_everything(http))  # arm
    text = asyncio.run(bybit_watch.close_everything(http))  # fire

    assert text.count("✅") == 2
    assert "💸 reports" in text
    assert http.orders == [
        {
            "category": "linear",
            "symbol": "FARTCOINUSDT",
            "side": "Sell",  # closes the long
            "orderType": "Market",
            "qty": "115661.3",
            "reduceOnly": True,
            "positionIdx": 0,
        },
        {
            "category": "linear",
            "symbol": "OPUSDT",
            "side": "Buy",  # closes the short
            "orderType": "Market",
            "qty": "10",
            "reduceOnly": True,
            "positionIdx": 0,
        },
    ]
    assert bybit_watch._stopall_armed == 0.0  # spent, next call re-arms


def test_stopall_confirmation_expires(keyed, disarmed, monkeypatch):
    # A zero-length window: by the second call the confirmation has lapsed.
    monkeypatch.setattr(bybit_watch, "_STOPALL_WINDOW", 0.0)
    http = ClosingHTTP()
    http.position_pages = [[row()], [row()]]

    asyncio.run(bybit_watch.close_everything(http))
    text = asyncio.run(bybit_watch.close_everything(http))

    assert "Repeat /stopall" in text  # re-armed instead of firing
    assert http.orders == []


def test_stopall_reports_a_refused_close(keyed, disarmed, caplog):
    http = ClosingHTTP()
    http.refuse_order = True
    http.position_pages = [[row()], [row()]]

    asyncio.run(bybit_watch.close_everything(http))
    with caplog.at_level("ERROR", logger="relay.bybit"):
        text = asyncio.run(bybit_watch.close_everything(http))

    assert "❌ FARTCOIN" in text
    assert "could not close" in caplog.text


# --------------------------------------------------------------------------- #
#  /close <ticker>                                                             #
# --------------------------------------------------------------------------- #
def test_close_without_keys(monkeypatch):
    monkeypatch.setattr(bybit_watch, "API_KEY", "")

    assert "no API keys" in asyncio.run(bybit_watch.close_position(FakeHTTP(), "CL"))


def test_close_without_a_ticker_explains_itself(keyed):
    assert "/close CL" in asyncio.run(bybit_watch.close_position(FakeHTTP(), "  "))


def test_close_survives_a_dead_api(keyed, caplog):
    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("bybit down")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        assert "did not answer" in asyncio.run(bybit_watch.close_position(Refusing(), "CL"))


def test_close_unknown_ticker_lists_the_open_ones(keyed):
    http = ClosingHTTP()
    http.position_pages = [[row()]]

    text = asyncio.run(bybit_watch.close_position(http, "CL"))

    assert "No CL position" in text
    assert "FARTCOIN" in text
    assert http.orders == []


def test_close_matches_the_base_symbol_case_insensitively(keyed):
    http = ClosingHTTP()
    http.position_pages = [[row()]]

    text = asyncio.run(bybit_watch.close_position(http, "fartcoin"))

    assert text.startswith("✅ FARTCOIN closing")
    assert http.orders == [
        {
            "category": "linear",
            "symbol": "FARTCOINUSDT",
            "side": "Sell",
            "orderType": "Market",
            "qty": "115661.3",
            "reduceOnly": True,
            "positionIdx": 0,
        }
    ]


def test_close_reports_a_refusal(keyed, caplog):
    http = ClosingHTTP()
    http.refuse_order = True
    http.position_pages = [[row(symbol="OPUSDT", side="Sell", size="10")]]

    with caplog.at_level("ERROR", logger="relay.bybit"):
        text = asyncio.run(bybit_watch.close_position(http, "OPUSDT"))

    assert text.startswith("❌ OP")
    assert "could not close" in caplog.text


# --------------------------------------------------------------------------- #
#  /positions report                                                           #
# --------------------------------------------------------------------------- #
def test_positions_report_album_notes_carry_the_deposit(keyed):
    http = ClosingHTTP()
    http.position_pages = [[dict(row(tp="0.19", sl="0.15"), unrealisedPnl="512.3")]]
    http.kline_rows = KLINES
    http.equity_rows = [{"totalEquity": "10000"}]
    albums = []

    async def send_album(caption, pngs):
        albums.append(caption)
        return True

    text = asyncio.run(bybit_watch.positions_report(http, send_album))

    assert text == ""
    assert "=depo" in albums[0]  # the tp line carries the resulting deposit


def test_positions_report_sends_one_album(keyed):
    http = ClosingHTTP()
    http.position_pages = [[dict(row(tp="0.19", sl="0.15"), unrealisedPnl="512.3")]]
    http.kline_rows = KLINES
    albums = []

    async def send_album(caption, pngs):
        assert all(png.startswith(b"\x89PNG") for png in pngs)
        albums.append((caption, len(pngs)))
        return True

    text = asyncio.run(bybit_watch.positions_report(http, send_album))

    assert text == ""  # everything travelled inside the single message
    caption, count = albums[0]
    assert count == 1
    assert caption.startswith("📈FARTCOIN 18,749$@0.1621")
    assert "<b>" in caption
    assert "Σ" not in caption  # one position: no repeating total line


# --- every chart through the layout, the drawings as the backup ----------
#
# "делай все через лейаут, чарты бота как бэкап", 17.10.2026. Until then
# only the journal saw the user's own panes.


def _pane(shade: int = 9) -> bytes:
    """A real PNG standing in for a screenshot of the layout.

    Real because market_report pastes its two pictures into one, and PIL
    will not paste bytes that merely begin with the magic number.
    """
    out = BytesIO()
    Image.new("RGB", (8, 8), (shade, shade, shade)).save(out, format="PNG")
    return out.getvalue()


def _layout(monkeypatch, *answers):
    """Make the capture answer `answers` in turn. Returns what it was asked."""
    asked = []
    queue = list(answers)

    async def _shot(_http, symbol):
        asked.append(symbol)
        return queue.pop(0) if queue else (None, "nothing left to give")

    monkeypatch.setattr(bybit_watch.tv_shot, "enabled", lambda: True)
    monkeypatch.setattr(bybit_watch.tv_shot, "shot", _shot)
    return asked


def test_positions_album_carries_the_layouts_own_panes(keyed, monkeypatch):
    http = ClosingHTTP()
    http.position_pages = [[row(), row(symbol="SOLUSDT")]]
    http.kline_rows = KLINES
    pane = _pane()
    asked = _layout(monkeypatch, (pane, ""), (pane, ""))
    albums = []

    async def send_album(caption, pngs):
        albums.append(pngs)
        return True

    asyncio.run(bybit_watch.positions_report(http, send_album))

    assert asked == ["FARTCOINUSDT", "SOLUSDT"]
    assert albums == [[pane, pane]]


def test_positions_stops_asking_the_layout_after_a_refusal(keyed, monkeypatch):
    """A sleeping Mac says no to the fourth symbol as slowly as to the first."""
    http = ClosingHTTP()
    http.position_pages = [[row(), row(symbol="SOLUSDT")]]
    http.kline_rows = KLINES
    asked = _layout(monkeypatch, (None, "the capture service did not answer"))
    albums = []

    async def send_album(caption, pngs):
        albums.append((caption, pngs))
        return True

    asyncio.run(bybit_watch.positions_report(http, send_album))

    assert asked == ["FARTCOINUSDT"]  # and not the second symbol
    caption, pngs = albums[0]
    # Both charts are there — the bot drew them — and the caption says why.
    assert len(pngs) == 2
    assert caption.count("📷") == 1
    assert "the capture service did not answer" in caption


def test_positions_report_falls_back_to_text_without_candles(keyed):
    http = ClosingHTTP()
    http.position_pages = [[dict(row(), unrealisedPnl="1")]]  # no klines -> no chart

    async def send_album(caption, pngs):
        raise AssertionError("no album should have been sent")

    text = asyncio.run(bybit_watch.positions_report(http, send_album))

    assert "📈FARTCOIN 18,749$@" in text


def test_positions_report_falls_back_when_telegram_refuses_the_album(keyed):
    http = ClosingHTTP()
    http.position_pages = [[dict(row(), unrealisedPnl="1")]]
    http.kline_rows = KLINES

    async def send_album(caption, pngs):
        return False

    text = asyncio.run(bybit_watch.positions_report(http, send_album))

    assert "📈FARTCOIN 18,749$@" in text  # the text answer still goes out


def test_positions_report_without_keys(monkeypatch):
    monkeypatch.setattr(bybit_watch, "API_KEY", "")

    assert "no API keys" in asyncio.run(bybit_watch.positions_report(FakeHTTP()))


def test_positions_report_survives_a_dead_api(keyed, caplog):
    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("bybit down")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        text = asyncio.run(bybit_watch.positions_report(Refusing()))

    assert "did not answer" in text


def test_positions_report_with_nothing_open(keyed):
    http = FakeHTTP()
    http.position_pages = [[]]

    assert asyncio.run(bybit_watch.positions_report(http)) == "No open positions"


def test_positions_report_lists_positions_with_depo_share(keyed):
    http = FakeHTTP()
    http.position_pages = [
        [
            dict(row(tp="0.19", sl="0.15"), unrealisedPnl="512.3"),
            dict(
                row(symbol="OPUSDT", side="Sell", size="10", price="1.2", value="12"),
                unrealisedPnl="-1.5",
            ),
        ]
    ]
    http.equity_rows = [{"totalEquity": "10000"}]

    text = asyncio.run(bybit_watch.positions_report(http))

    assert text.splitlines() == [
        "📈FARTCOIN 18,749$@0.1621 | RR2.31",
        "sl0.15:<b>-1,420.13(-14.20%)</b>",
        "tp0.19:<b>+3,206.33(+32.06%)=depo13,206.33$</b>",
        "PnL+512.30−fees20.62=<b>+491.68(+4.92%)</b>",
        "📉OP 12$@1.2",
        "PnL-1.50−fees0.013=<b>-1.51(-0.02%)</b>",
        "ΣPnL+510.80=<b>+490.16(+4.90%)</b>",
    ]


def test_positions_report_without_depo_keeps_plain_numbers(keyed):
    http = FakeHTTP()
    http.position_pages = [[dict(row(), unrealisedPnl="1")]]

    text = asyncio.run(bybit_watch.positions_report(http))

    assert "%" not in text  # no percent shares without an equity figure
    assert "Σ" not in text  # a single position needs no total


def test_tick_escapes_the_rr_warning_for_html(keyed):
    """Telegram parses the entry notice as HTML; "<" must not reach it raw."""
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row(sl="0.15", tp="0.17")]]  # thin reward: RR well under 2

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert "⚠️ RR 0.65 &lt; 2" in out.sent[0]
    assert "< 2" not in out.sent[0]


def test_sl_without_tp_shows_risk_but_no_rr(keyed):
    # /positions side of it.
    http = FakeHTTP()
    http.position_pages = [[dict(row(sl="0.15"), unrealisedPnl="1")]]

    report = asyncio.run(bybit_watch.positions_report(http))

    assert "sl0.15:<b>-1,420.13</b>" in report
    assert "RR" not in report

    # And the entry-notice side.
    http2, out = FakeHTTP(), Recorder()
    http2.position_pages = [[row(sl="0.15")]]

    asyncio.run(bybit_watch.tick(http2, {}, out.send, out.speak, out.send_photo))

    assert "sl0.15:" in out.sent[0]
    assert "RR" not in out.sent[0]


def test_positions_report_totals_without_depo(keyed):
    http = FakeHTTP()
    http.position_pages = [
        [dict(row(), unrealisedPnl="1"), dict(row(symbol="OPUSDT"), unrealisedPnl="2")]
    ]

    text = asyncio.run(bybit_watch.positions_report(http))

    assert text.endswith("ΣPnL+3.00=<b>-38.25</b>")


def test_klines_pages_past_bybits_request_cap(keyed):
    """More than 1000 bars must arrive via backward pagination on `end`."""

    class Paged(FakeHTTP):
        def __init__(self):
            super().__init__()
            # A full page of 1000, then the requested remainder of 500 —
            # newest first inside each page, like the real API.
            self.pages = [
                [
                    [str(2_000_999 - i * 1000), "1", "2", "0.5", "1.5", "1", "1"]
                    for i in range(1000)
                ],
                [[str(1_000_999 - i * 1000), "1", "2", "0.5", "1.5", "1", "1"] for i in range(500)],
            ]

        async def get(self, url, headers=None, timeout=None):
            self.requests.append(url)
            return FakeResponse({"retCode": 0, "result": {"list": self.pages.pop(0)}})

    http = Paged()
    times, candles = asyncio.run(bybit_watch._klines(http, "CLUSDT", "15", 1500))

    assert len(candles) == 1500  # trimmed nothing: both pages consumed
    assert times == sorted(times)  # oldest first
    assert len(http.requests) == 2
    assert "end=1001998" in http.requests[1]  # one ms below page one's oldest bar


def test_klines_stops_on_an_exhausted_range(keyed):
    http = FakeHTTP()
    http.kline_rows = KLINES  # two bars, fewer than the page asks for

    times, candles = asyncio.run(bybit_watch._klines(http, "CLUSDT", "15", 1500))

    assert len(candles) == 2
    assert len([u for u in http.requests if "kline" in u]) == 1


def test_klines_stops_at_the_start_bound(keyed):
    http = FakeHTTP()

    class AtStart(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            self.requests.append(url)
            # Newest first; the oldest bar in the page sits at `start`.
            rows = [[str(2499 - i), "1", "2", "0.5", "1.5", "1", "1"] for i in range(1000)]
            return FakeResponse({"retCode": 0, "result": {"list": rows}})

    http = AtStart()
    _, candles = asyncio.run(bybit_watch._klines(http, "CLUSDT", "15", 2000, start=1500, end=99999))

    assert len(candles) == 1000  # the oldest bar reached `start`; no second page
    assert len(http.requests) == 1


def test_klines_handles_an_empty_answer(keyed):
    http = FakeHTTP()  # kline_rows empty

    times, candles = asyncio.run(bybit_watch._klines(http, "CLUSDT", "15", 100))

    assert (times, candles) == ([], [])


def test_tick_appends_the_entry_fee_when_fills_are_fresh(keyed):
    import time

    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row(tp="0.2621", sl="0.15")]]
    now_ms = int(time.time() * 1000)
    http.exec_rows = [
        {"execFee": "0.05", "execTime": str(now_ms)},
        {"execFee": "0.023", "execTime": str(now_ms - 1000)},
        {"execFee": "9.99", "execTime": str(now_ms - 600_000)},  # stale, not the entry
    ]

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert out.sent == [
        "💰📈FARTCOIN 18,749$@0.1621 | RR8.26\n"
        "sl0.15:<b>-1,399.65</b>\ntp0.2621:<b>+11,565.98</b>\nfees0.073"
    ]


def test_the_entry_notice_names_the_rate_that_was_billed(keyed):
    """97% of entries on this account are taker — 2.75x what the ladder assumes.

    Knowing it at the moment it is paid is the difference between a choice
    and a fee report read three months later.
    """
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row(tp="0.2621", sl="0.15")]]
    import time

    now_ms = int(time.time() * 1000)
    # 18,748.7$ at the taker rate.
    http.exec_rows = [{"execFee": "10.31", "execTime": str(now_ms)}]

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert "fees10.31 (taker 0.055%)" in out.sent[0]


def test_the_entry_notice_says_maker_when_it_rested(keyed):
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row(tp="0.2621", sl="0.15")]]
    import time

    now_ms = int(time.time() * 1000)
    http.exec_rows = [{"execFee": "3.75", "execTime": str(now_ms)}]

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert "fees3.75 (maker 0.020%)" in out.sent[0]


def test_a_zero_fee_is_reported_rather_than_hidden(keyed):
    """10.12.2026: a 60,001$ maker entry on CLUSDT was billed nothing.

    The notice said nothing about it, because a fee of zero is falsy and the
    line was written only when there was a figure. Zero is a figure, and on
    a maker fill it is the one worth seeing.
    """
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row(tp="0.2621", sl="0.15")]]
    import time

    now_ms = int(time.time() * 1000)
    http.exec_rows = [{"execFee": "0", "execTime": str(now_ms), "isMaker": True}]

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert "fees0.00 (maker 0.000%)" in out.sent[0]


def test_a_zero_fee_does_not_cost_the_exits_a_taker_guess(keyed):
    """The exits were charged a fee the exchange never took.

    `fee or TAKER_FEE * value` reads a real zero as "unknown" and falls
    through to the guess. On the 60,001$ entry of 10.12.2026 that is 66$
    subtracted from both the stop and the target, on a fill that cost 0.
    """
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row(tp="0.2621", sl="0.15")]]
    import time

    http.exec_rows = [{"execFee": "0", "execTime": str(int(time.time() * 1000)), "isMaker": True}]

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert "sl0.15:<b>-1,399.50</b>\ntp0.2621:<b>+11,566.13</b>" in out.sent[0]


def test_fills_that_disagree_on_the_rate_name_none(keyed):
    """Half rested and half crossed: neither word is true of the entry."""
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row(tp="0.2621", sl="0.15")]]
    import time

    now_ms = int(time.time() * 1000)
    http.exec_rows = [
        {"execFee": "0", "execTime": str(now_ms), "isMaker": True},
        {"execFee": "0", "execTime": str(now_ms), "isMaker": False},
    ]

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert "fees0.00" in out.sent[0]
    assert "maker" not in out.sent[0]
    assert "taker" not in out.sent[0]


def test_no_fill_on_record_leaves_the_fee_line_out(keyed):
    """Nothing to go on is not the same as nothing paid.

    A fill older than the minute the entry looks at, or a position the log
    has forgotten, must not be reported as a free entry.
    """
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row(tp="0.2621", sl="0.15")]]
    import time

    http.exec_rows = [{"execFee": "9.99", "execTime": str(int(time.time() * 1000) - 600_000)}]

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert "fees" not in out.sent[0]
    # The taker guess still pays for the exits, as it did before.
    assert "sl0.15:<b>-1,420.13</b>" in out.sent[0]


def test_tick_reports_the_take_target_as_a_share_of_equity(keyed):
    http, out = FakeHTTP(), Recorder()
    # Clean numbers: 0.1 to the TP on 115661.3 coins = 11,566.13 USDT gross.
    http.position_pages = [[row(tp="0.2621", sl="0.15")]]
    http.equity_rows = [{"totalEquity": "20000"}]

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert out.sent == [
        "💰📈FARTCOIN 18,749$@0.1621 | RR8.26\n"
        "sl0.15:<b>-1,420.13(-7.10%)</b>\ntp0.2621:<b>+11,545.51(+57.73%)=depo31,545.51$</b>"
        "\n⚠️ risk 7.00% depo, target 0.5%"
    ]


def test_entry_fee_swallows_api_errors(keyed, caplog):
    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("bybit down")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        assert asyncio.run(bybit_watch.entry_fee(Refusing(), "FARTCOINUSDT")) is None

    assert "no entry fee" in caplog.text


def test_entry_order_type_swallows_api_errors(keyed, caplog):
    """An outage costs the notice a word, never the notice."""
    import time as _time

    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("bybit down")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        asked = bybit_watch.entry_order_type(Refusing(), "CLUSDT", int(_time.time() * 1000), "long")
        assert asyncio.run(asked) == ""

    assert "no entry order type" in caplog.text


def test_tick_sends_an_entry_chart_when_candles_exist(keyed):
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row(tp="0.19", sl="0.15")]]
    http.kline_rows = KLINES

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert out.photos == [
        "💰📈FARTCOIN 18,749$@0.1621 | RR2.31\nsl0.15:<b>-1,420.13</b>\ntp0.19:<b>+3,206.33</b>"
    ]
    assert out.sent == []  # the caption carries the notice
    assert out.spoken == ["Fartcoin long opened"]


def test_tick_falls_back_to_text_when_telegram_refuses_the_photo(keyed):
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row()]]
    http.kline_rows = KLINES
    out.photo_ok = False

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert out.photos == ["💰📈FARTCOIN 18,749$@0.1621\n⚠️ no stop"]
    assert out.sent == ["💰📈FARTCOIN 18,749$@0.1621\n⚠️ no stop"]


def test_tick_sends_a_close_chart_with_the_pnl_caption(keyed):
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[]]
    http.pnl_rows = [closed()]
    http.kline_rows = KLINES

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": LONG}, out.send, out.speak, out.send_photo))

    assert out.photos == ["💸<b>+512.30</b>·📈FARTCOIN (fees 0.15 (? entry 0.073, ? exit 0.078))"]
    assert out.sent == []
    assert out.spoken == ["Fartcoin long closed, profit 512"]


def test_close_draws_every_timeframe_and_pastes_them_into_one(keyed, monkeypatch):
    """The journal has one screenshot column, so the pair arrives as one image."""
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[]]
    http.pnl_rows = [closed()]
    http.kline_rows = KLINES
    asked: list[str] = []

    async def _one(_http, _symbol, _was, _record, exit_note="", interval=""):
        asked.append(interval)
        return b"\x89PNG" + interval.encode()

    monkeypatch.setattr(bybit_watch, "CLOSE_INTERVALS", ["15", "240"])
    monkeypatch.setattr(bybit_watch, "close_chart", _one)
    monkeypatch.setattr(bybit_watch.chart, "side_by_side", lambda pngs: b"|".join(pngs))

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": LONG}, out.send, out.speak, out.send_photo))

    assert asked == ["15", "240"]
    assert out.photo_bytes == [b"\x89PNG15|\x89PNG240"]


def test_close_sends_the_single_chart_when_only_one_timeframe_draws(keyed, monkeypatch):
    """A timeframe that fails to render is dropped, not allowed to blank the rest."""
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[]]
    http.pnl_rows = [closed()]
    http.kline_rows = KLINES

    async def _one(_http, _symbol, _was, _record, exit_note="", interval=""):
        return b"\x89PNG15" if interval == "15" else None

    monkeypatch.setattr(bybit_watch, "CLOSE_INTERVALS", ["15", "240"])
    monkeypatch.setattr(bybit_watch, "close_chart", _one)

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": LONG}, out.send, out.speak, out.send_photo))

    assert out.photo_bytes == [b"\x89PNG15"]


def test_journal_row_matches_the_diary_format():
    was = Position("short", 1.42, 92.0, 131.0, take_profit=84.1, stop_loss=92.88)
    bybit_watch.remember_levels("CLUSDT", was)
    record = {"avgEntryPrice": "92.04", "createdTime": "1788719433000", "closedPnl": "x"}

    row = bybit_watch.journal_row("CLUSDT", was, record, -1.19)

    assert row[1:6] == ["CL", "Шорт", "stop", "1:9.5", -1.0]
    assert row[0].count(".") == 2  # DD.MM.YY
    assert row[6] == ""  # the screenshot chip is the script's to fill
    assert row[7:] == [131.0, 92.04, "", -1.19, "", "", "", "", ""]


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        ([{"createType": "CreateByStopLoss", "stopOrderType": "StopLoss"}], "stop"),
        ([{"createType": "CreateByTakeProfit", "stopOrderType": "TakeProfit"}], "take"),
        ([{"createType": "CreateByUser", "stopOrderType": ""}], "manual"),
        ([{"createType": "CreateByAdl", "stopOrderType": ""}], ""),
        ([], ""),
    ],
)
def test_close_kind_reads_the_creating_order(keyed, history, expected):
    http = FakeHTTP()
    http.history_rows = history

    assert asyncio.run(bybit_watch.close_kind(http, {"orderId": "x1"})) == expected


def test_close_kind_without_an_order_id(keyed):
    assert asyncio.run(bybit_watch.close_kind(FakeHTTP(), {})) == ""


def test_close_kind_survives_a_refusal(keyed):
    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("down")

    assert asyncio.run(bybit_watch.close_kind(Refusing(), {"orderId": "x1"})) == ""


def test_journal_row_marks_a_guard_close():
    was = Position("long", 1.0, 199.12, 44.0)

    row = bybit_watch.journal_row("SAMSUNGUSDT", was, {}, -0.04, forced="no stop")

    assert row[4] == "принудительно остановлено: нет стопа"


@pytest.mark.parametrize(
    ("word", "cell"),
    [
        ("stop", "стоп"),
        ("take", "тейк"),
        ("manual", "руками"),
        ("risk-guard", "риск-гард"),
        ("no stop", "нет стопа"),
        # The leverage breach carries its own numbers: only the lead word turns.
        ("leverage 3x > 1x", "плечо 3x > 1x"),
        # Anything the table does not know reaches the sheet unchanged rather
        # than becoming an empty cell.
        ("something new", "something new"),
    ],
)
def test_sheet_cells_speak_the_journal_s_language(word, cell):
    assert bybit_watch._ru(word) == cell


def test_journal_row_names_a_long_in_russian():
    row = bybit_watch.journal_row(
        "CLUSDT",
        bybit_watch.Position("long", 1.0, 92.0, 92.0, stop_loss=91.0, take_profit=101.5),
        {"avgEntryPrice": "92.0", "createdTime": "1700000000000", "avgExitPrice": "101.5"},
        1.0,
    )

    assert row[2] == "Лонг"


def test_journal_row_extras_carry_the_full_arithmetic():
    was = Position("short", 1.42, 92.0, 131.0, stop_loss=92.88)
    record = {
        "avgEntryPrice": "92.04",
        "avgExitPrice": "91.9",
        "openFee": "0.0199",
        "closeFee": "0.0547",
    }

    row = bybit_watch.journal_row("CLUSDT", was, record, -1.19, 128.16, kind="manual")

    # The depo share is a fraction: the sheet's cell is formatted as a
    # percentage and multiplies it itself. -0.93 here showed as -93%.
    assert row[7:] == [131.0, 92.04, 91.9, -1.19, -0.009285, "0.020+0.055", 128.16, "", "руками"]


def test_journal_row_keeps_a_thin_share_from_rounding_to_nothing():
    """A 0.0746% trade must not arrive as 0.07% before the format sees it."""
    was = Position("long", 1.0, 100.0, 100.0)

    row = bybit_watch.journal_row("CLUSDT", was, {}, -67.80, 90844.48)

    assert row[11] == -0.000746


def test_journal_row_without_a_stop_leaves_the_r_column_empty():
    was = Position("long", 1.0, 100.0, 100.0)

    row = bybit_watch.journal_row("CLUSDT", was, {}, 5.4321)

    assert row[0] == ""
    assert row[4] == ""
    # No stop, no risk, no R. The USDT that used to land here made the
    # column's own total add R to dollars.
    assert row[5] == ""
    assert row[3] == "win"
    assert row[10] == 5.43  # the money is in the PnL column, where it belongs


def test_journal_row_ignores_levels_remembered_for_an_earlier_position():
    """A symbol traded twice must not borrow the first trade's stop."""
    first = Position("long", 1.0, 100.0, 100.0, take_profit=120.0, stop_loss=90.0, created_ms=1)
    bybit_watch.remember_levels("CLUSDT", first)
    second = Position("long", 1.0, 100.0, 100.0, created_ms=2)

    row = bybit_watch.journal_row("CLUSDT", second, {}, 5.0)

    assert row[4] == ""
    assert row[5] == ""


def test_bar_of_clamps_to_the_fetched_range(keyed):
    times = [100, 200, 300]

    assert bybit_watch._bar_of(times, 250) == 1
    assert bybit_watch._bar_of(times, 999) == 2
    assert bybit_watch._bar_of(times, 50) == 0  # before the first bar


def test_close_chart_stays_on_the_configured_timeframe(keyed):
    # A month of trade: the timeframe holds at 15m, the bar count caps at
    # Bybit's 1000-per-request ceiling.
    http = FakeHTTP()
    http.kline_rows = KLINES
    record = closed()
    record["updatedTime"] = str(int(record["createdTime"]) + 30 * 24 * 3600 * 1000)

    png = asyncio.run(bybit_watch.close_chart(http, "FARTCOINUSDT", LONG, record))

    assert png is not None
    assert png.startswith(b"\x89PNG")
    assert any("interval=15" in url and "limit=1000" in url for url in http.requests)


def test_close_chart_gives_up_quietly(keyed, caplog):
    # No candles in range: render refuses, the notice must still go out.
    http = FakeHTTP()

    with caplog.at_level("ERROR", logger="relay.bybit"):
        png = asyncio.run(bybit_watch.close_chart(http, "FARTCOINUSDT", LONG, closed()))

    assert png is None
    assert "no close chart" in caplog.text


def test_entry_chart_gives_up_quietly_without_candles(keyed, caplog):
    http = FakeHTTP()

    with caplog.at_level("ERROR", logger="relay.bybit"):
        png = asyncio.run(bybit_watch.entry_chart(http, "FARTCOINUSDT", LONG))

    assert png is None
    assert "no chart" in caplog.text


def test_positions_reads_tp_and_sl(keyed):
    http = FakeHTTP()
    http.position_pages = [[row(tp="0.19", sl="0.15")]]

    got = asyncio.run(bybit_watch.positions(http))

    assert got["FARTCOINUSDT"].take_profit == 0.19
    assert got["FARTCOINUSDT"].stop_loss == 0.15


def closed(
    pnl="512.3",
    entry="0.16",
    exit_price="0.17",
    open_fee="0.073",
    close_fee="0.078",
    orderType="",
):
    import time as _time

    return {
        "closedPnl": pnl,
        "createdTime": "1700000000000",
        "updatedTime": str(int(_time.time() * 1000)),  # written just now
        "avgEntryPrice": entry,
        "avgExitPrice": exit_price,
        "openFee": open_fee,
        "closeFee": close_fee,
        "orderType": orderType,
    }


def test_the_close_notice_says_which_order_paid_which_half(keyed):
    """11.12.2026: a CL trade paid 0.00 to enter and 0.63 to leave.

    The notice summed them into "fees 0.63", which reads as one charge at
    one rate. The limit that rested cost nothing and the market that
    crossed cost all of it, and that is the difference between the two
    ways out.
    """
    import time as _time

    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[]]
    http.pnl_rows = [closed(open_fee="0", close_fee="0.63", orderType="Market") | {"orderId": "o1"}]
    http.history_rows = [{"createType": "CreateByUser", "stopOrderType": ""}]
    now_ms = int(_time.time() * 1000)
    # execType=Trade: the opening fills, as the real log separates them.
    http.trade_rows = [
        {"side": "Buy", "orderType": "Limit", "execFee": "0", "execTime": str(now_ms)}
    ]
    opened = replace(LONG, created_ms=now_ms)

    asyncio.run(
        bybit_watch.tick(http, {"FARTCOINUSDT": opened}, out.send, out.speak, out.send_photo)
    )

    assert "(fees 0.63 (limit entry 0.00, market manual 0.63))" in out.sent[0]


def test_an_entry_the_log_cannot_reach_is_marked_not_guessed(keyed):
    """A position older than the execution log has no opening type on record.

    The fee is still exact — it comes from the closed-pnl record — so the
    figure is reported and only the type is left open.
    """
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[]]
    http.pnl_rows = [closed(orderType="Market")]

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": LONG}, out.send, out.speak, out.send_photo))

    assert "(fees 0.15 (? entry 0.073, market exit 0.078))" in out.sent[0]


def test_closed_record_retries_until_bybit_writes_it(keyed, monkeypatch):
    monkeypatch.setattr(bybit_watch, "PNL_RETRIES", 3)
    monkeypatch.setattr(bybit_watch, "PNL_RETRY_SEC", 0.0)

    class Late(FakeHTTP):
        def __init__(self):
            super().__init__()
            self.asked = 0

        async def get(self, url, headers=None, timeout=None):
            if "/v5/position/closed-pnl" in url:
                self.asked += 1
                if self.asked < 3:
                    return FakeResponse({"retCode": 0, "result": {"list": []}})
            return await super().get(url, headers=headers, timeout=timeout)

    http = Late()
    http.pnl_rows = [closed()]

    record = asyncio.run(bybit_watch.closed_record(http, "FARTCOINUSDT"))

    assert record is not None
    assert record["closedPnl"] == "512.3"
    assert http.asked == 3


def test_closed_record_refuses_a_stale_record(keyed, monkeypatch):
    monkeypatch.setattr(bybit_watch, "PNL_RETRIES", 2)
    monkeypatch.setattr(bybit_watch, "PNL_RETRY_SEC", 0.0)
    http = FakeHTTP()
    stale = closed()
    stale["updatedTime"] = "1700003600000"  # somebody else's old trade
    http.pnl_rows = [stale]

    assert asyncio.run(bybit_watch.closed_record(http, "FARTCOINUSDT")) is None


def test_tick_reports_a_resize_as_plain_text(keyed):
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row(size="231322.6", value="37497.4")]]

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": LONG}, out.send, out.speak, out.send_photo))

    assert out.photos == []
    assert out.sent == ["💰📈FARTCOIN 16→37,497"]


def test_tick_reports_pnl_on_a_close(keyed):
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[]]
    http.pnl_rows = [closed()]

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": LONG}, out.send, out.speak, out.send_photo))

    assert out.sent == ["💸<b>+512.30</b>·📈FARTCOIN (fees 0.15 (? entry 0.073, ? exit 0.078))"]
    assert out.spoken == ["Fartcoin long closed, profit 512"]


def test_tick_close_reports_the_pnl_as_a_share_of_equity(keyed):
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[]]
    http.pnl_rows = [closed() | {"orderId": "o1"}]
    http.equity_rows = [{"totalEquity": "10000"}]
    http.history_rows = [{"createType": "CreateByUser", "stopOrderType": ""}]

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": LONG}, out.send, out.speak, out.send_photo))

    assert out.sent == [
        "💸<b>+512.30</b>=<b>10,000.00$</b>(+5.12%)·📈FARTCOIN·manual (fees 0.15 (? entry 0.073, ? manual 0.078))"
    ]


def test_tick_close_links_the_figure_at_the_journal_row(keyed, monkeypatch):
    """The equity figure carries the deep link to the row just appended."""
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[]]
    http.pnl_rows = [closed() | {"orderId": "o1"}]
    http.equity_rows = [{"totalEquity": "10000"}]
    http.history_rows = [{"createType": "CreateByUser", "stopOrderType": ""}]

    async def _journaled(_http, _entry):
        return {"ok": True, "row": 42, "gid": 7}

    monkeypatch.setattr(bybit_watch.sheets, "log_close", _journaled)
    monkeypatch.setattr(bybit_watch.sheets, "JOURNAL_URL", "https://docs.google.com/d/x/edit")

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": LONG}, out.send, out.speak, out.send_photo))

    assert out.sent == [
        '💸<b>+512.30</b>=<a href="https://docs.google.com/d/x/edit#gid=7&range=A42">'
        "<b>10,000.00$</b>(+5.12%)</a>·📈FARTCOIN·manual (fees 0.15 (? entry 0.073, ? manual 0.078))"
    ]


def test_tick_close_stays_unlinked_when_the_journal_refuses(keyed, monkeypatch):
    """A dead sheet costs the link, never the notice."""
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[]]
    http.pnl_rows = [closed() | {"orderId": "o1"}]
    http.equity_rows = [{"totalEquity": "10000"}]
    http.history_rows = [{"createType": "CreateByUser", "stopOrderType": ""}]

    async def _refused(_http, _entry):
        return None

    monkeypatch.setattr(bybit_watch.sheets, "log_close", _refused)
    monkeypatch.setattr(bybit_watch.sheets, "JOURNAL_URL", "https://docs.google.com/d/x/edit")

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": LONG}, out.send, out.speak, out.send_photo))

    assert out.sent == [
        "💸<b>+512.30</b>=<b>10,000.00$</b>(+5.12%)·📈FARTCOIN·manual (fees 0.15 (? entry 0.073, ? manual 0.078))"
    ]


@pytest.mark.parametrize(
    ("interval", "label"),
    [("15", "15m"), ("60", "1h"), ("240", "4h"), ("90", "90m")],
)
def test_timeframe_label_reads_in_hours_past_the_hour(interval, label):
    assert bybit_watch._timeframe_label(interval) == label


@pytest.mark.parametrize(
    "rows",
    [
        [],  # no accounts at all
        [{"totalEquity": "", "totalWalletBalance": ""}],  # accounts without figures
    ],
)
def test_equity_absent_figures_return_none(keyed, rows):
    http = FakeHTTP()
    http.equity_rows = rows

    assert asyncio.run(bybit_watch.equity(http)) is None


def test_equity_falls_back_to_wallet_balance(keyed):
    http = FakeHTTP()
    http.equity_rows = [{"totalEquity": "", "totalWalletBalance": "42"}]

    assert asyncio.run(bybit_watch.equity(http)) == 42.0


def test_wallet_balance_ignores_unrealised_pnl(keyed):
    http = FakeHTTP()
    http.equity_rows = [{"totalEquity": "900", "totalWalletBalance": "1000"}]

    assert asyncio.run(bybit_watch.wallet_balance(http)) == 1000.0


def test_wallet_balance_never_falls_back_to_equity(keyed):
    http = FakeHTTP()
    http.equity_rows = [{"totalEquity": "900", "totalWalletBalance": ""}]

    assert asyncio.run(bybit_watch.wallet_balance(http)) is None


def test_deposit_line_names_the_wallet(keyed):
    http = FakeHTTP()
    http.equity_rows = [{"totalEquity": "1000", "totalWalletBalance": "1000"}]

    assert asyncio.run(bybit_watch.deposit_line(http)) == "💰 deposit 1,000.00$"


def test_deposit_line_names_the_open_pnl_when_equity_differs(keyed):
    http = FakeHTTP()
    http.equity_rows = [{"totalEquity": "1090.5", "totalWalletBalance": "1000"}]

    assert asyncio.run(bybit_watch.deposit_line(http)) == (
        "💰 deposit 1,000.00$ · equity 1,090.50$ (+90.50$ open)"
    )


def test_deposit_line_names_the_capped_risk_base(keyed, monkeypatch):
    monkeypatch.setattr(bybit_watch, "RISK_EQUITY_MAX", 100000.0)
    http = FakeHTTP()
    http.equity_rows = [{"totalEquity": "300000", "totalWalletBalance": "300000"}]

    assert asyncio.run(bybit_watch.deposit_line(http)) == (
        "💰 deposit 300,000.00$ · risk base 100,000.00$"
    )


def test_deposit_line_without_a_balance_says_so(keyed):
    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("bybit down")

    assert asyncio.run(bybit_watch.deposit_line(Refusing())) == "💰 deposit unavailable"


def test_equity_swallows_api_errors(keyed, caplog):
    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("bybit down")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        assert asyncio.run(bybit_watch.equity(Refusing())) is None

    assert "no totalEquity" in caplog.text


def test_tick_close_without_fee_fields_stays_plain(keyed):
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[]]
    http.pnl_rows = [closed(open_fee="", close_fee="")]

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": LONG}, out.send, out.speak, out.send_photo))

    assert out.sent == ["💸<b>+512.30</b>·📈FARTCOIN"]


def test_tick_close_survives_a_missing_pnl(keyed):
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[]]
    http.pnl_rows = []

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": LONG}, out.send, out.speak, out.send_photo))

    assert out.sent == ["💸📈FARTCOIN"]


# --------------------------------------------------------------------------- #
#  poll                                                                        #
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
#  money moves                                                                 #
# --------------------------------------------------------------------------- #
def money_http():
    http = FakeHTTP()
    http.deposit_rows = [
        {"txID": "t1", "amount": "50", "coin": "USDT", "status": "3"},
        {"txID": "t2", "amount": "10", "coin": "USDT", "status": "1"},  # pending
    ]
    http.withdraw_rows = [
        {"withdrawId": "w1", "amount": "100", "coin": "USDT", "status": "success"},
        {"withdrawId": "w2", "amount": "5", "coin": "USDT", "status": "Reject"},
    ]
    http.transfer_rows = [
        {
            "transferId": "a",
            "amount": "20",
            "coin": "USDT",
            "status": "SUCCESS",
            "fromAccountType": "FUND",
            "toAccountType": "UNIFIED",
        },
        {
            "transferId": "b",
            "amount": "30",
            "coin": "USDT",
            "status": "SUCCESS",
            "fromAccountType": "UNIFIED",
            "toAccountType": "FUND",
        },
        {
            "transferId": "c",
            "amount": "7",
            "coin": "USDT",
            "status": "SUCCESS",
            "fromAccountType": "FUND",
            "toAccountType": "SPOT",
        },  # not ours
        {
            "transferId": "d",
            "amount": "9",
            "coin": "USDT",
            "status": "PENDING",
            "fromAccountType": "FUND",
            "toAccountType": "UNIFIED",
        },
    ]
    return http


def test_money_moves_reads_finished_flows_only(keyed):
    moves = asyncio.run(bybit_watch.money_moves(money_http()))

    assert {(m["id"], m["amount"]) for m in moves} == {
        ("dep-t1", 50.0),
        ("wd-w1", -100.0),
        ("tr-a", 20.0),
        ("tr-b", -30.0),
    }


def test_money_moves_drops_the_withdrawal_covered_by_a_transfer(keyed):
    # Bybit's withdraw flow: inter-transfer out of UNIFIED, then the on-chain
    # withdrawal of the same money (minus the fee) from FUND. One move, not two.
    http = FakeHTTP()
    http.deposit_rows = []
    http.withdraw_rows = [
        {
            "withdrawId": "w9",
            "amount": "125.32",
            "withdrawFee": "0.2",
            "coin": "USDT",
            "status": "success",
        }
    ]
    http.transfer_rows = [
        {
            "transferId": "t9",
            "amount": "125.52",
            "coin": "USDT",
            "status": "SUCCESS",
            "fromAccountType": "UNIFIED",
            "toAccountType": "FUND",
        }
    ]

    moves = asyncio.run(bybit_watch.money_moves(http))

    assert [(m["id"], m["amount"]) for m in moves] == [("tr-t9", -125.52)]


def test_money_moves_drops_the_deposit_covered_by_a_transfer(keyed):
    # A deposit lands in FUND first; the transfer into UNIFIED is the event
    # that reaches the trading account.
    http = FakeHTTP()
    http.deposit_rows = [{"txID": "d9", "amount": "50", "coin": "USDT", "status": "3"}]
    http.withdraw_rows = []
    http.transfer_rows = [
        {
            "transferId": "t8",
            "amount": "50",
            "coin": "USDT",
            "status": "SUCCESS",
            "fromAccountType": "FUND",
            "toAccountType": "UNIFIED",
        }
    ]

    moves = asyncio.run(bybit_watch.money_moves(http))

    assert [(m["id"], m["amount"]) for m in moves] == [("tr-t8", 50.0)]


def test_money_tick_primes_silently(keyed):
    out = Recorder()

    seen = asyncio.run(bybit_watch.money_tick(money_http(), None, out.send))

    assert seen == {"dep-t1", "wd-w1", "tr-a", "tr-b"}
    assert out.sent == []


def test_money_tick_announces_and_journals_new_moves(keyed, monkeypatch):
    out = Recorder()
    journaled = []

    async def fake_log_close(http, entry):
        journaled.append(entry)
        return True

    monkeypatch.setattr(bybit_watch.sheets, "log_close", fake_log_close)
    http = money_http()
    http.equity_rows = [{"totalEquity": "128.0", "totalAvailableBalance": "50"}]

    seen = asyncio.run(bybit_watch.money_tick(http, {"dep-t1", "wd-w1", "tr-b"}, out.send))

    assert out.sent == ["💵 deposited +20.00 USDT · depo 128.00$"]
    assert seen == {"dep-t1", "wd-w1", "tr-a", "tr-b"}
    row = journaled[0]["row"]
    assert row[1] == "ввод"
    assert row[2] == "USDT"
    assert len(row) == 16
    assert row[13:] == [128.0, 20.0, ""]  # N депо, O сумма, P пусто


def test_money_tick_labels_a_withdrawal_as_such(keyed, monkeypatch):
    """The direction is a word in column B, not the sign of column O."""
    out = Recorder()
    journaled = []

    async def fake_log_close(http, entry):
        journaled.append(entry)
        return {"ok": True}

    monkeypatch.setattr(bybit_watch.sheets, "log_close", fake_log_close)
    http = FakeHTTP()
    http.deposit_rows = []
    http.transfer_rows = []
    http.withdraw_rows = [
        {"withdrawId": "w9", "amount": "125.52", "coin": "USDT", "status": "success"}
    ]
    http.equity_rows = [{"totalEquity": "1.29", "totalAvailableBalance": "1.29"}]

    asyncio.run(bybit_watch.money_tick(http, set(), out.send))

    row = journaled[0]["row"]
    assert row[1] == "вывод"
    assert row[2] == "USDT"
    assert row[14] == -125.52
    assert out.sent == ["💵 withdrew -125.52 USDT · depo 1.29$"]


def test_money_tick_without_equity_skips_the_depo(keyed, monkeypatch):
    out = Recorder()

    async def fake_log_close(http, entry):
        return True

    monkeypatch.setattr(bybit_watch.sheets, "log_close", fake_log_close)

    asyncio.run(bybit_watch.money_tick(money_http(), {"dep-t1", "tr-a", "tr-b"}, out.send))

    assert out.sent == ["💵 withdrew -100.00 USDT"]


def test_money_poll_survives_failures(keyed, monkeypatch, caplog):
    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("no assets permission")

    naps = []

    async def fake_sleep(seconds):
        naps.append(seconds)
        if len(naps) >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(bybit_watch.asyncio, "sleep", fake_sleep)
    out = Recorder()

    attempt = bybit_watch.money_poll(Refusing(), out.send)
    with caplog.at_level("ERROR", logger="relay.bybit"), pytest.raises(asyncio.CancelledError):
        asyncio.run(attempt)

    assert "money poll failed" in caplog.text
    assert out.sent == []


def test_money_poll_lets_cancellation_through(keyed):
    class Cancelling(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise asyncio.CancelledError

    out = Recorder()

    attempt = bybit_watch.money_poll(Cancelling(), out.send)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(attempt)

    assert out.sent == []


def test_money_poll_hands_ticks_through(keyed, monkeypatch):
    ticks = []

    async def fake_tick(http, seen, send):
        ticks.append(seen)
        return {"x"}

    async def fake_sleep(seconds):
        if len(ticks) >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(bybit_watch, "money_tick", fake_tick)
    monkeypatch.setattr(bybit_watch.asyncio, "sleep", fake_sleep)

    attempt = bybit_watch.money_poll(FakeHTTP(), Recorder().send)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(attempt)

    assert ticks == [None, {"x"}]


def test_poll_survives_failures_and_keeps_going(keyed, monkeypatch, caplog):
    """One bad poll must not end the loop, and must not wipe the snapshot."""
    out = Recorder()

    class Flaky(FakeHTTP):
        def __init__(self):
            super().__init__()
            self.list_calls = 0

        async def get(self, url, headers=None, timeout=None):
            if "/v5/position/list" in url:
                self.list_calls += 1
                if self.list_calls == 2:
                    raise OSError("bybit down")
            return await super().get(url, headers=headers, timeout=timeout)

    http = Flaky()
    # Prime with one long, fail once, then the position is gone -> "closed".
    http.position_pages = [[row()], []]

    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)
        if len(slept) >= 4:
            raise asyncio.CancelledError

    monkeypatch.setattr(bybit_watch.asyncio, "sleep", fake_sleep)

    attempt = bybit_watch.poll(http, out.send, out.speak, out.send_photo)
    with caplog.at_level("ERROR", logger="relay.bybit"), pytest.raises(asyncio.CancelledError):
        asyncio.run(attempt)

    assert "bybit poll failed" in caplog.text
    assert any(seconds >= 30 for seconds in slept)  # backed off after the failure
    assert out.sent
    assert out.sent[0].startswith("💸📈FARTCOIN")


def test_poll_lets_cancellation_through(keyed, monkeypatch):
    """Being cancelled mid-fetch must end the loop, not count as a bad poll."""

    class Cancelling(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise asyncio.CancelledError

    out = Recorder()

    attempt = bybit_watch.poll(Cancelling(), out.send, out.speak, out.send_photo)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(attempt)

    assert out.sent == []


def test_closed_record_swallows_api_errors(keyed, caplog):
    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("bybit down")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        assert asyncio.run(bybit_watch.closed_record(Refusing(), "FARTCOINUSDT")) is None

    assert "no closed pnl" in caplog.text


def test_market_report_sends_btc_and_eth_in_one_shot(keyed):
    http = FakeHTTP()
    http.kline_rows = KLINES
    shots = []

    async def send_photo(caption, png):
        shots.append((caption, png[:8]))
        return True

    asyncio.run(bybit_watch.market_report(http, send_photo))

    assert len(shots) == 1
    caption, magic = shots[0]
    assert magic == b"\x89PNG\r\n\x1a\n"
    assert caption.startswith("BTC 0 · ETH 0")  # test candles close at 0.169


def test_market_report_shows_the_layouts_btc_and_eth(keyed, monkeypatch):
    http = FakeHTTP()
    http.kline_rows = KLINES
    btc, eth = _pane(1), _pane(2)
    asked = _layout(monkeypatch, (btc, ""), (eth, ""))
    shots = []

    async def send_photo(caption, png):
        shots.append((caption, png))
        return True

    asyncio.run(bybit_watch.market_report(http, send_photo))

    assert asked == ["BTCUSDT", "ETHUSDT"]
    caption, png = shots[0]
    # The two panes pasted together, not the bot's drawings of them.
    assert png == bybit_watch.chart.side_by_side([btc, eth])
    assert "📷" not in caption


def test_market_report_says_when_the_layout_would_not_answer(keyed, monkeypatch):
    http = FakeHTTP()
    http.kline_rows = KLINES
    asked = _layout(monkeypatch, (None, "the TradingView profile is signed out"))
    shots = []

    async def send_photo(caption, png):
        shots.append(caption)
        return True

    asyncio.run(bybit_watch.market_report(http, send_photo))

    assert asked == ["BTCUSDT"]
    assert "📷 the TradingView profile is signed out" in shots[0]


def test_market_report_survives_a_dead_api(keyed, caplog):
    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("bybit down")

    async def send_photo(caption, png):
        raise AssertionError("nothing should be sent")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        asyncio.run(bybit_watch.market_report(Refusing(), send_photo))

    assert "no market snapshot" in caplog.text


# --------------------------------------------------------------------------- #
#  /statistics                                                                 #
# --------------------------------------------------------------------------- #
class HistoryHTTP(FakeHTTP):
    """Serves closed-pnl pages with one cursor hop on the first window."""

    def __init__(self):
        super().__init__()
        self.history_calls = 0

    async def get(self, url, headers=None, timeout=None):
        if "/v5/position/closed-pnl" in url:
            self.history_calls += 1
            if "cursor=" not in url and self.history_calls == 1:
                return FakeResponse(
                    {
                        "retCode": 0,
                        "result": {"list": [closed()], "nextPageCursor": "abc"},
                    }
                )
            if "cursor=abc" in url:
                return FakeResponse({"retCode": 0, "result": {"list": [closed(pnl="-3")]}})
            return FakeResponse({"retCode": 0, "result": {"list": []}})
        return await super().get(url, headers=headers, timeout=timeout)


def test_closed_history_walks_windows_and_cursors(keyed):
    http = HistoryHTTP()

    rows = asyncio.run(bybit_watch.closed_history(http, days=30))

    assert len(rows) == 2  # the page plus its cursor continuation
    assert http.history_calls >= 6  # five 7-day windows, one with an extra page


def test_stats_report_without_keys(monkeypatch):
    monkeypatch.setattr(bybit_watch, "API_KEY", "")

    async def send_photo(caption, png):
        raise AssertionError("nothing to send")

    assert "no API keys" in asyncio.run(bybit_watch.stats_report(FakeHTTP(), send_photo))


def test_stats_report_survives_a_dead_api(keyed, caplog, monkeypatch):
    async def boom(http, days=30):
        raise OSError("bybit down")

    monkeypatch.setattr(bybit_watch, "closed_history", boom)

    async def send_photo(caption, png):
        raise AssertionError("nothing to send")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        assert "did not answer" in asyncio.run(bybit_watch.stats_report(FakeHTTP(), send_photo))


def test_stats_report_with_no_trades(keyed, monkeypatch):
    async def empty(http, days=30):
        return []

    monkeypatch.setattr(bybit_watch, "closed_history", empty)

    async def send_photo(caption, png):
        raise AssertionError("nothing to send")

    assert "No closed trades" in asyncio.run(bybit_watch.stats_report(FakeHTTP(), send_photo))


def test_stats_report_sends_the_curve_with_the_figures(keyed, monkeypatch):
    import time as _time

    now_ms = int(_time.time() * 1000)

    async def history(http, days=30):
        return [
            {"closedPnl": "5", "updatedTime": str(now_ms)},
            {"closedPnl": "-2", "updatedTime": str(now_ms - 86_400_000)},
        ]

    monkeypatch.setattr(bybit_watch, "closed_history", history)
    http = FakeHTTP()
    http.equity_rows = [{"totalEquity": "133"}]
    shots = []

    async def send_photo(caption, png):
        assert png.startswith(b"\x89PNG")
        shots.append(caption)
        return True

    text = asyncio.run(bybit_watch.stats_report(http, send_photo))

    assert text == ""
    assert shots[0].startswith("📊 last 30 d: trades 2 · win 1/loss 1 (50%)")
    assert "+3.00 (+2.26% depo 133)" in shots[0]
    assert "best +5.00 · worst -2.00" in shots[0]


def test_stats_report_falls_back_to_text_when_the_photo_fails(keyed, monkeypatch):
    async def history(http, days=30):
        return [{"closedPnl": "1", "updatedTime": "0"}]

    monkeypatch.setattr(bybit_watch, "closed_history", history)

    async def send_photo(caption, png):
        return False

    text = asyncio.run(bybit_watch.stats_report(FakeHTTP(), send_photo))

    assert text.startswith("📊 last 30 d")


def test_stats_report_survives_a_broken_curve(keyed, monkeypatch, caplog):
    async def history(http, days=30):
        return [{"closedPnl": "1", "updatedTime": "0"}]

    monkeypatch.setattr(bybit_watch, "closed_history", history)
    monkeypatch.setattr(
        bybit_watch.chart, "equity_curve", lambda daily: (_ for _ in ()).throw(OSError("boom"))
    )

    async def send_photo(caption, png):
        raise AssertionError("no chart to send")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        text = asyncio.run(bybit_watch.stats_report(FakeHTTP(), send_photo))

    assert text.startswith("📊 last 30 d")
    assert "no equity curve" in caplog.text


def test_stats_report_takes_a_day_count(keyed, monkeypatch):
    seen = []

    async def history(http, days=30):
        seen.append(days)
        return []

    monkeypatch.setattr(bybit_watch, "closed_history", history)

    async def send_photo(caption, png):
        raise AssertionError("nothing to send")

    assert "in 7 d" in asyncio.run(bybit_watch.stats_report(FakeHTTP(), send_photo, "7"))
    assert seen == [7]
    assert "in 90 d" in asyncio.run(bybit_watch.stats_report(FakeHTTP(), send_photo, "500"))
    assert "e.g." in asyncio.run(bybit_watch.stats_report(FakeHTTP(), send_photo, "week"))


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        (512.3, "+512.30"),
        (0.532, "+0.53"),
        (0.04213, "+0.042"),
        (-0.0617, "-0.062"),
        (0.0, "+0.00"),
    ],
)
def test_usd_keeps_two_leading_fraction_digits(amount, expected):
    assert bybit_watch._usd(amount) == expected


def test_sig2_zero_stays_flat():
    assert bybit_watch._sig2(0.0) == "0.00"


# --------------------------------------------------------------------------- #
#  breakeven / funding                                                         #
# --------------------------------------------------------------------------- #
def test_breakeven_covers_both_fees():
    be = bybit_watch.breakeven_price("long", 100.0)

    # Selling the whole position at `be` pays both taker fees exactly.
    t = bybit_watch.TAKER_FEE
    assert be - 100.0 == pytest.approx(t * 100.0 + t * be)
    assert bybit_watch.breakeven_price("short", 100.0) < 100.0


def test_breakeven_carries_the_funding_cost():
    plain = bybit_watch.breakeven_price("long", 100.0)

    assert bybit_watch.breakeven_price("long", 100.0, 0.5) > plain
    assert bybit_watch.breakeven_price("short", 100.0, -0.5) > bybit_watch.breakeven_price(
        "short", 100.0
    )


# --- what the execution log will and will not answer ----------------------
#
# 17.10.2026, /positions: "10001 Can't query order earlier than 2 years".
# Bybit's createdTime for the open BTCUSDT position said 08.09.2020 — when
# the symbol's slot was made on the account, not when the trade opened.


def test_a_start_the_log_cannot_reach_is_never_asked_about(keyed):
    """Zero means "unknown" and every caller estimates. Asking means 10001."""
    http = FakeHTTP()
    http.trade_rows = [{"execFee": "99"}]
    ancient = 1_599_564_302_931  # 08.09.2020, as Bybit reported it

    paid = asyncio.run(bybit_watch.accrued_fees(http, "BTCUSDT", ancient, "Trade"))

    assert paid == 0.0
    assert not [url for url in http.requests if "execution/list" in url]


def test_fees_within_reach_are_still_measured(keyed):
    http = FakeHTTP()
    http.trade_rows = [{"execFee": "1.5"}]

    assert asyncio.run(
        bybit_watch.accrued_fees(http, "BTCUSDT", reachable_ms(), "Trade")
    ) == pytest.approx(1.5)


def test_funding_out_of_reach_is_clamped_rather_than_refused(keyed):
    """Funding is charged to whatever is open, so the window is this trade's.

    Half an answer beats none: a close notice subtracts funding from the
    PnL, and calling it zero overstates what the trade made.
    """
    http = FakeHTTP()
    http.funding_rows = [{"execFee": "12.3"}]
    ancient = 1_599_564_302_931

    assert asyncio.run(bybit_watch.accrued_funding(http, "BTCUSDT", ancient)) == pytest.approx(12.3)
    asked = [url for url in http.requests if "execution/list" in url][0]
    # Clamped to the log's reach, not sent as 2020.
    assert "startTime=1599564302931" not in asked


def test_the_window_ends_now_and_not_a_week_after_the_open(keyed):
    """Given only a start, Bybit answers the seven days that follow it.

    A fortnight-old position would then be billed for a window that closed
    a week ago, with everything since missing from the figure.
    """
    http = FakeHTTP()
    http.trade_rows = [{"execFee": "1"}]
    since = reachable_ms(hours_ago=48)

    asyncio.run(bybit_watch.accrued_fees(http, "BTCUSDT", since, "Trade"))

    asked = [url for url in http.requests if "execution/list" in url][0]
    assert f"startTime={since}" in asked
    end = int(asked.split("endTime=")[1].split("&")[0])
    assert end >= since
    assert abs(end - int(time.time() * 1000)) < 60_000


def test_every_page_of_fees_is_counted(keyed):
    """One page is a hundred fills; a hundred fills is a week of BTCUSDT.

    17.10.2026 that week read 170.54 from a single page where the window
    held 219.92 — not an estimate, a complete-looking answer that had
    quietly stopped counting.
    """

    class Paged(FakeHTTP):
        def __init__(self):
            super().__init__()
            self.pages = [
                {"list": [{"execFee": "170.54"}], "nextPageCursor": "more"},
                {"list": [{"execFee": "49.38"}], "nextPageCursor": ""},
            ]

        async def get(self, url, headers=None, timeout=None):
            if "/v5/execution/list" in url:
                self.requests.append(url)
                return FakeResponse({"retCode": 0, "result": self.pages.pop(0)})
            return await super().get(url, headers, timeout)

    http = Paged()

    paid = asyncio.run(bybit_watch.accrued_fees(http, "BTCUSDT", reachable_ms(), "Trade"))

    assert paid == pytest.approx(219.92)
    assert "cursor=more" in [u for u in http.requests if "execution/list" in u][1]


def test_an_empty_page_that_still_offers_a_cursor_does_not_spin(keyed):
    class Forever(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            if "/v5/execution/list" in url:
                return FakeResponse(
                    {"retCode": 0, "result": {"list": [], "nextPageCursor": "always"}}
                )
            return await super().get(url, headers, timeout)

    assert (
        asyncio.run(bybit_watch.accrued_fees(Forever(), "BTCUSDT", reachable_ms(), "Trade")) == 0.0
    )


def test_accrued_funding_sums_the_charges(keyed):
    http = FakeHTTP()
    http.funding_rows = [{"execFee": "0.012"}, {"execFee": "-0.004"}]

    assert asyncio.run(bybit_watch.accrued_funding(http, "BTCUSDT", reachable_ms())) == (
        pytest.approx(0.008)
    )


def test_accrued_funding_is_zero_for_a_fresh_position(keyed):
    assert asyncio.run(bybit_watch.accrued_funding(FakeHTTP(), "BTCUSDT", 0)) == 0.0


def test_accrued_funding_survives_a_refusal(keyed, caplog):
    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("down")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        got = asyncio.run(bybit_watch.accrued_funding(Refusing(), "BTCUSDT", 1))

    assert got == 0.0
    assert "no Funding history" in caplog.text


def test_breakeven_uses_the_real_entry_fee_when_known():
    # A maker fill paid 20$/unit where the taker assumption would say 55.
    be = bybit_watch.breakeven_price("long", 100_000.0, entry_fee_per_unit=20.0)
    assert be == pytest.approx((100_000 + 20) / (1 - 0.00055))

    be = bybit_watch.breakeven_price("short", 100_000.0, entry_fee_per_unit=20.0)
    assert be == pytest.approx((100_000 - 20) / (1 + 0.00055))


def test_entry_fee_per_unit_reads_the_trade_executions(keyed):
    http = FakeHTTP()
    http.trade_rows = [{"execFee": "0.3"}, {"execFee": "0.1"}]
    pos = Position("long", 10.0, 100.0, 1000.0, created_ms=reachable_ms())

    assert asyncio.run(bybit_watch.entry_fee_per_unit(http, "CLUSDT", pos)) == pytest.approx(0.04)


def test_entry_fee_per_unit_unknown_without_history(keyed):
    pos = Position("long", 10.0, 100.0, 1000.0, created_ms=reachable_ms())

    assert asyncio.run(bybit_watch.entry_fee_per_unit(FakeHTTP(), "CLUSDT", pos)) is None


def test_entry_fee_per_unit_unknown_for_a_zero_size(keyed):
    http = FakeHTTP()
    http.trade_rows = [{"execFee": "0.3"}]
    pos = Position("long", 0.0, 100.0, 0.0, created_ms=reachable_ms())

    assert asyncio.run(bybit_watch.entry_fee_per_unit(http, "CLUSDT", pos)) is None


def test_positions_pnl_line_uses_the_real_entry_fee(keyed):
    http = ClosingHTTP()
    http.position_pages = [[dict(row(), unrealisedPnl="512.3", createdTime=str(reachable_ms()))]]
    # 3.75 really paid on the way in, plus the taker exit still to come
    # (0.055% of 18748.7 = 10.31) — not the 20.62 double-taker estimate.
    http.trade_rows = [{"execFee": "3.75"}]
    http.funding_rows = [{"execFee": "0.4"}]

    report = asyncio.run(bybit_watch.positions_report(http))

    assert "−fees14.06−funding0.40=" in report


def test_positions_pnl_line_subtracts_funding(keyed):
    http = ClosingHTTP()
    http.position_pages = [[dict(row(), unrealisedPnl="512.3", createdTime=str(reachable_ms()))]]
    http.funding_rows = [{"execFee": "0.4"}]

    report = asyncio.run(bybit_watch.positions_report(http))

    assert "−fees20.62−funding0.40=" in report


def test_positions_pnl_line_adds_received_funding(keyed):
    http = ClosingHTTP()
    http.position_pages = [[dict(row(), unrealisedPnl="512.3", createdTime=str(reachable_ms()))]]
    http.funding_rows = [{"execFee": "-0.4"}]

    report = asyncio.run(bybit_watch.positions_report(http))

    assert "−fees20.62+funding0.40=" in report


def test_tick_close_subtracts_funding(keyed):
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[]]
    http.pnl_rows = [closed()]
    http.funding_rows = [{"execFee": "12.3"}]
    aged = Position("long", 100.0, 0.16, 16.0, created_ms=reachable_ms())

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": aged}, out.send, out.speak, out.send_photo))

    assert out.sent == [
        "💸<b>+500.00</b>·📈FARTCOIN (fees 0.15 (? entry 0.073, ? exit 0.078), funding 12.30)"
    ]


# --------------------------------------------------------------------------- #
#  risk trimmer                                                                #
# --------------------------------------------------------------------------- #
def trim_http(step="0.1", min_qty="0.1"):
    http = ClosingHTTP()
    # Equity sits below the wallet: an open loser. The target comes from
    # the wallet, so the loser is not what gets the position cut.
    http.equity_rows = [{"totalEquity": "900", "totalWalletBalance": "1000"}]
    http.instrument_pages = [
        {"list": [{"symbol": "CLUSDT", "lotSizeFilter": {"qtyStep": step, "minOrderQty": min_qty}}]}
    ]
    return http


# Entry 100, stop 99: 1$ of price risk per unit, 1.10945$ with both taker
# fees (199 × 0.00055). Size 10 risks 11.09$ against a 5$ target (0.5% of a
# 1000$ wallet). The budget also pays the entry fee on all ten units and the
# cut's own market close, so the keep is 3.9, not target/per_unit's 4.5.
OVERSIZED = Position("long", 10.0, 100.0, 1000.0, stop_loss=99.0)


@pytest.fixture
def trimming(keyed, monkeypatch):
    monkeypatch.setattr(bybit_watch, "RISK_TRIM", True)


def test_trim_cuts_back_to_the_target_risk(trimming):
    http, out = trim_http(), Recorder()

    asyncio.run(bybit_watch.trim(http, {"CLUSDT": OVERSIZED}, out.send, out.speak))

    assert http.orders == [
        {
            "category": "linear",
            "symbol": "CLUSDT",
            "side": "Sell",
            "orderType": "Market",
            "qty": "6.1",
            "reduceOnly": True,
            "positionIdx": 0,
        }
    ]
    # Nothing is announced here: the reason waits for the line that will
    # know what the cut realised and what it really cost.
    assert out.sent == []
    assert out.spoken == ["CL trimmed"]
    assert bybit_watch._trim_why["CLUSDT"] == ("✂️ risk 1.11% depo vs target 0.50% — cut 10→3.9")


def test_trim_sends_a_million_units_as_a_number(trimming):
    """11.10.2026, GALA: a 6,509,340 cut went out as "6.50934e+06".

    %g keeps six significant digits and switches to an exponent above a
    million, and the exchange answers 10001 "Qty invalid" — once every
    eleven seconds, for as long as the position stood too large.
    """
    http, out = trim_http(step="1", min_qty="1"), Recorder()
    # A cheap coin: the same arithmetic, seven digits of quantity.
    http.equity_rows = [{"totalEquity": "85000", "totalWalletBalance": "85342.2"}]
    huge = Position("short", 13143365.0, 0.00245277, 32243.0, stop_loss=0.002576)

    asyncio.run(bybit_watch.trim(http, {"GALAUSDT": huge}, out.send, out.speak))

    # "9.97016e+06" under %g, which is what Bybit called invalid.
    assert [o["qty"] for o in http.orders] == ["9970157"]


def test_trim_says_a_refusal_once(trimming):
    """One refused cut is one piece of news, not one every eleven seconds."""
    http, out = trim_http(), Recorder()
    http.refuse_order = True
    lot = http.instrument_pages[0]

    for _ in range(3):
        # The lot page is consumed per pass, and the cooldown is what keeps
        # the trimmer off a position Bybit has not caught up with yet.
        http.instrument_pages = [lot]
        bybit_watch._trim_cooldown.clear()
        asyncio.run(bybit_watch.trim(http, {"CLUSDT": OVERSIZED}, out.send, out.speak))

    assert out.sent == ["❌ CL: could not trim (order rejected)"]


def test_trim_speaks_again_when_the_refusal_changes(trimming, monkeypatch):
    http, out = trim_http(), Recorder()
    reasons = iter(["10001 Qty invalid", "110007 ab not enough"])

    async def _refuse(*_args, **_kwargs):
        raise RuntimeError(next(reasons))

    monkeypatch.setattr(bybit_watch, "_close_market", _refuse)
    lot = http.instrument_pages[0]

    for _ in range(2):
        http.instrument_pages = [lot]
        bybit_watch._trim_cooldown.clear()
        asyncio.run(bybit_watch.trim(http, {"CLUSDT": OVERSIZED}, out.send, out.speak))

    assert len(out.sent) == 2


def test_trim_forgets_the_refusal_once_it_cuts(trimming):
    http, out = trim_http(), Recorder()
    http.refuse_order = True
    bybit_watch._trim_cooldown.clear()
    asyncio.run(bybit_watch.trim(http, {"CLUSDT": OVERSIZED}, out.send, out.speak))

    http.refuse_order = False
    http.instrument_pages = [
        {"list": [{"symbol": "CLUSDT", "lotSizeFilter": {"qtyStep": "0.1", "minOrderQty": "0.1"}}]}
    ]
    bybit_watch._trim_cooldown.clear()
    asyncio.run(bybit_watch.trim(http, {"CLUSDT": OVERSIZED}, out.send, out.speak))

    # The refusal still speaks; the successful cut leaves its reason for
    # the line that will carry the figures.
    assert [line.split()[0] for line in out.sent] == ["❌"]
    assert "CLUSDT" in bybit_watch._trim_why


def test_trim_cuts_even_a_small_overshoot(trimming):
    """No tolerance band: 6.66$ of risk against a 5$ target gets cut."""
    http, out = trim_http(), Recorder()
    slightly = Position("long", 6.0, 100.0, 600.0, stop_loss=99.0)

    asyncio.run(bybit_watch.trim(http, {"CLUSDT": slightly}, out.send, out.speak))

    assert [o["qty"] for o in http.orders] == ["1.7"]
    assert out.sent == []
    assert bybit_watch._trim_why["CLUSDT"] == ("✂️ risk 0.67% depo vs target 0.50% — cut 6→4.3")


def test_trim_leaves_an_exact_position_alone(trimming):
    http, out = trim_http(), Recorder()
    # 4.5 units cost 4.99$ at the stop, fees included: inside the 5$ target.
    exact = Position("long", 4.5, 100.0, 450.0, stop_loss=99.0)

    asyncio.run(bybit_watch.trim(http, {"CLUSDT": exact}, out.send, out.speak))

    assert http.orders == []
    assert out.sent == []


def test_trim_cannot_cut_below_one_lot_step(trimming):
    """An overshoot smaller than the exchange step has nothing to sell."""
    http, out = trim_http(), Recorder()
    # 5.01$ of risk against 5$, but the 0.02 cut is below the 0.1 step.
    hair = Position("long", 4.52, 100.0, 452.0, stop_loss=99.0)

    asyncio.run(bybit_watch.trim(http, {"CLUSDT": hair}, out.send, out.speak))

    assert http.orders == []
    assert out.sent == []


def test_trim_skips_stopless_and_zero_positions(trimming):
    http, out = trim_http(), Recorder()

    asyncio.run(bybit_watch.trim(http, {"CLUSDT": NAKED}, out.send, out.speak))

    assert http.orders == []


def test_trim_respects_the_cooldown(trimming):
    http, out = trim_http(), Recorder()
    bybit_watch._trim_cooldown["CLUSDT"] = __import__("time").monotonic()

    asyncio.run(bybit_watch.trim(http, {"CLUSDT": OVERSIZED}, out.send, out.speak))

    assert http.orders == []


def test_trim_gives_up_below_the_exchange_minimum(trimming):
    http, out = trim_http(min_qty="7"), Recorder()

    asyncio.run(bybit_watch.trim(http, {"CLUSDT": OVERSIZED}, out.send, out.speak))

    assert http.orders == []


def test_trim_skips_an_unknown_instrument(trimming):
    http, out = trim_http(), Recorder()
    http.instrument_pages = [{"list": []}]

    asyncio.run(bybit_watch.trim(http, {"CLUSDT": OVERSIZED}, out.send, out.speak))

    assert http.orders == []


def test_trim_reports_a_refused_cut(trimming):
    http, out = trim_http(), Recorder()
    http.refuse_order = True

    asyncio.run(bybit_watch.trim(http, {"CLUSDT": OVERSIZED}, out.send, out.speak))

    assert out.sent == ["❌ CL: could not trim (order rejected)"]


def test_trim_stops_without_equity(trimming):
    http, out = trim_http(), Recorder()
    http.equity_rows = []

    asyncio.run(bybit_watch.trim(http, {"CLUSDT": OVERSIZED}, out.send, out.speak))

    assert http.orders == []


def test_trim_skips_a_stop_glued_to_the_entry(trimming):
    http, out = trim_http(), Recorder()
    glued = Position("long", 10.0, 100.0, 1000.0, stop_loss=100.0)

    asyncio.run(bybit_watch.trim(http, {"CLUSDT": glued}, out.send, out.speak))

    assert http.orders == []


def test_trim_stays_dormant_when_disabled(keyed):
    http, out = trim_http(), Recorder()

    asyncio.run(bybit_watch.trim(http, {"CLUSDT": OVERSIZED}, out.send, out.speak))

    assert http.orders == []


def test_trim_fetches_equity_once_for_many_positions(trimming):
    http, out = trim_http(), Recorder()
    fine = Position("long", 6.0, 100.0, 600.0, stop_loss=99.0)

    asyncio.run(bybit_watch.trim(http, {"AUSDT": fine, "BUSDT": fine}, out.send, out.speak))

    assert http.requests.count(next(u for u in http.requests if "wallet-balance" in u)) == 1


# --------------------------------------------------------------------------- #
#  maker takes                                                                  #
# --------------------------------------------------------------------------- #
TAKEN = Position("long", 2.0, 100.0, 200.0, take_profit=103.0)
EXITED = Position("long", 2.0, 100.0, 200.0, take_profit=103.0, maker_exit=True)


def exit_row(order_id="e1", symbol="CLUSDT", price="103", qty="2", **extra):
    return {
        "orderId": order_id,
        "symbol": symbol,
        "reduceOnly": True,
        "orderType": "Limit",
        "price": price,
        "qty": qty,
        "stopOrderType": "",
        **extra,
    }


@pytest.fixture
def making(keyed, monkeypatch):
    monkeypatch.setattr(bybit_watch, "TP_MAKER", True)


def test_tp_maker_reposts_the_take_as_a_limit(making):
    http, out = ClosingHTTP(), Recorder()

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": TAKEN}, out.send, out.speak))

    assert http.orders == [
        {
            "category": "linear",
            "symbol": "CLUSDT",
            "side": "Sell",
            "orderType": "Limit",
            "qty": "2",
            "price": "103",
            "reduceOnly": True,
            "timeInForce": "PostOnly",
            "positionIdx": 0,
        },
        {"category": "linear", "symbol": "CLUSDT", "takeProfit": "0", "positionIdx": 0},
    ]
    assert out.sent == ["🎯 CL: 103×100% (maker)"]
    assert out.spoken == ["CL take reposted"]


def test_tp_maker_only_clears_the_take_when_the_limit_already_stands(making):
    http, out = ClosingHTTP(), Recorder()
    http.order_rows = [exit_row()]

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": TAKEN}, out.send, out.speak))

    assert http.orders == [
        {"category": "linear", "symbol": "CLUSDT", "takeProfit": "0", "positionIdx": 0}
    ]


def test_tp_maker_resizes_the_exit_after_a_trim(making):
    http, out = ClosingHTTP(), Recorder()
    http.order_rows = [exit_row()]
    http.instrument_pages = [LOT_PAGE, LOT_PAGE]
    http.position_pages = [[row(symbol="CLUSDT", size="1.5")]]
    trimmed = Position("long", 1.5, 100.0, 150.0, take_profit=103.0, maker_exit=True)

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": trimmed}, out.send, out.speak))

    # The exit keeps its price and its place in the book; only the size it
    # carries is brought back to the position.
    assert http.orders == [
        {"category": "linear", "symbol": "CLUSDT", "orderId": "e1", "qty": "1.5"},
    ]
    assert out.sent == ["🎯 CL: 103×100% (resized)"]


def test_tp_maker_leaves_a_matching_exit_alone(making):
    http, out = ClosingHTTP(), Recorder()
    http.order_rows = [exit_row()]

    asyncio.run(
        bybit_watch.tp_maker(http, {"CLUSDT": EXITED, "OPUSDT": NAKED}, out.send, out.speak)
    )

    assert http.orders == []
    assert out.sent == []


def test_tp_maker_waits_for_the_exit_it_just_placed(making):
    # maker_exit but the order is not on the list yet: nothing to resize.
    http, out = ClosingHTTP(), Recorder()

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": EXITED}, out.send, out.speak))

    assert http.orders == []


def test_tp_maker_cancels_an_orphaned_exit(making):
    http, out = ClosingHTTP(), Recorder()
    http.order_rows = [exit_row()]

    asyncio.run(bybit_watch.tp_maker(http, {}, out.send, out.speak))

    assert http.orders == [{"category": "linear", "symbol": "CLUSDT", "orderId": "e1"}]
    assert out.sent == ["🎯 CL: take limit left without a position — cancelled"]


def test_tp_maker_orphan_cancel_survives_a_refusal(making, caplog):
    http, out = ClosingHTTP(), Recorder()
    http.order_rows = [exit_row()]
    http.refuse_order = True

    with caplog.at_level("ERROR", logger="relay.bybit"):
        asyncio.run(bybit_watch.tp_maker(http, {}, out.send, out.speak))

    assert out.sent == []
    assert "orphan exit cancel failed" in caplog.text


def test_tp_maker_orphan_respects_the_cooldown(making):
    http, out = ClosingHTTP(), Recorder()
    http.order_rows = [exit_row()]
    bybit_watch._tp_cooldown["CLUSDT"] = __import__("time").monotonic()

    asyncio.run(bybit_watch.tp_maker(http, {}, out.send, out.speak))

    assert http.orders == []


def test_tp_maker_respects_the_cooldown(making):
    http, out = ClosingHTTP(), Recorder()
    bybit_watch._tp_cooldown["CLUSDT"] = __import__("time").monotonic()

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": TAKEN}, out.send, out.speak))

    assert http.orders == []


def test_tp_maker_reports_a_refused_repost(making):
    http, out = ClosingHTTP(), Recorder()
    http.refuse_order = True

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": TAKEN}, out.send, out.speak))

    assert out.sent == ["❌ CL: could not repost the take (order rejected)"]


def test_tp_maker_says_a_refused_repost_once(making):
    """16.10.2026, HYPE: twelve identical refusals in three minutes.

    Resting entry orders had locked 48,680$ of the 86,680$ wallet, so there
    was no margin left to place the maker exits. A standing reason produces
    a standing refusal, and every sibling in this file already answers that
    with one message — the repost was the one that did not.
    """
    out = Recorder()

    for _ in range(4):
        http = ClosingHTTP()
        http.refuse_order = True
        bybit_watch._tp_cooldown.clear()
        asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": TAKEN}, out.send, out.speak))

    assert out.sent == ["❌ CL: could not repost the take (order rejected)"]


def test_tp_maker_speaks_again_when_the_repost_refusal_changes(making, monkeypatch):
    out = Recorder()
    reasons = iter(["110007 ab not enough for new order", "110001 order not exists"])

    async def _refuse(*_args, **_kwargs):
        raise RuntimeError(next(reasons))

    monkeypatch.setattr(bybit_watch, "_place_rung", _refuse)

    for _ in range(2):
        bybit_watch._tp_cooldown.clear()
        asyncio.run(bybit_watch.tp_maker(ClosingHTTP(), {"CLUSDT": TAKEN}, out.send, out.speak))

    assert len(out.sent) == 2


def test_tp_maker_forgets_the_repost_refusal_once_it_stands(making):
    """Silence must not outlive the reason for it.

    The same refusal after a take that stood is news again: something broke
    a second time, and a memory that is never cleared would swallow it.
    """
    out = Recorder()

    def pass_(refuse: bool):
        http = ClosingHTTP()
        http.refuse_order = refuse
        bybit_watch._tp_cooldown.clear()
        asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": TAKEN}, out.send, out.speak))

    pass_(True)  # refused — said once
    pass_(False)  # stood — the memory is dropped
    pass_(True)  # refused again, same reason, and it is news again

    assert [line.split()[0] for line in out.sent] == ["❌", "🎯", "❌"]


def test_tp_maker_reports_a_refused_resize(making):
    """The rung stays where it is: nothing was cancelled to make room."""
    http, out = ClosingHTTP(), Recorder()
    http.order_rows = [exit_row(qty="9")]
    http.instrument_pages = [LOT_PAGE, LOT_PAGE]
    http.position_pages = [[row(symbol="CLUSDT", size="2")]]
    http.refuse_order = True

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": EXITED}, out.send, out.speak))

    assert "would not resize" in out.sent[0]
    assert out.sent[0].startswith("🎯 CL:")


def test_tp_maker_stays_dormant_when_disabled(keyed):
    http, out = ClosingHTTP(), Recorder()

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": TAKEN}, out.send, out.speak))

    assert http.requests == []
    assert http.orders == []


def test_maker_exits_survives_a_listing_failure(making, caplog):
    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("down")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        got = asyncio.run(bybit_watch.maker_exits(Refusing()))

    assert got == {}
    assert "exit order listing failed" in caplog.text


def test_maker_exits_keeps_only_reduce_only_limits(keyed):
    http = FakeHTTP()
    http.order_rows = [
        exit_row(),
        exit_row(order_id="m1", symbol="AUSDT", reduceOnly=False),  # an entry
        exit_row(order_id="m2", symbol="BUSDT", orderType="Market"),
        exit_row(order_id="m3", symbol="CUSDT", stopOrderType="TakeProfit"),
        exit_row(order_id="m4", symbol="DUSDT", price="0"),
    ]

    exits = asyncio.run(bybit_watch.maker_exits(http))

    assert list(exits) == ["CLUSDT"]


def test_positions_fold_the_maker_exit_back_into_the_take(making):
    http = FakeHTTP()
    http.position_pages = [[row(sl="0.15"), row(symbol="OPUSDT", tp="1.5", sl="1.2")]]
    http.order_rows = [
        exit_row(symbol="FARTCOINUSDT", price="0.2621"),
        exit_row(order_id="g1", symbol="GHOSTUSDT"),  # no such position
    ]

    open_now = asyncio.run(bybit_watch.positions(http))

    assert open_now["FARTCOINUSDT"].take_profit == 0.2621
    assert open_now["FARTCOINUSDT"].maker_exit is True
    assert open_now["OPUSDT"].take_profit == 1.5
    assert open_now["OPUSDT"].maker_exit is False


def test_positions_skip_the_exit_lookup_when_every_take_is_set(making):
    http = FakeHTTP()
    http.position_pages = [[row(tp="0.3", sl="0.15")]]

    asyncio.run(bybit_watch.positions(http))

    assert not any("order/realtime" in u for u in http.requests)


def test_close_kind_calls_the_maker_exit_a_take(keyed, monkeypatch):
    monkeypatch.setattr(bybit_watch, "TP_MAKER", True)
    http = FakeHTTP()
    http.history_rows = [{"createType": "CreateByUser", "reduceOnly": True, "orderType": "Limit"}]

    assert asyncio.run(bybit_watch.close_kind(http, {"orderId": "x"})) == "take"


def test_close_kind_keeps_a_market_hand_close_manual(keyed, monkeypatch):
    monkeypatch.setattr(bybit_watch, "TP_MAKER", True)
    http = FakeHTTP()
    http.history_rows = [{"createType": "CreateByUser", "orderType": "Market"}]

    assert asyncio.run(bybit_watch.close_kind(http, {"orderId": "x"})) == "manual"


# --------------------------------------------------------------------------- #
#  the deposit ceiling the risk percent is taken from                          #
# --------------------------------------------------------------------------- #
def test_risk_base_passes_the_wallet_through_uncapped(monkeypatch):
    monkeypatch.setattr(bybit_watch, "RISK_EQUITY_MAX", 0.0)

    assert bybit_watch.risk_base(300_000.0) == 300_000.0


def test_risk_base_stops_at_the_ceiling(monkeypatch):
    monkeypatch.setattr(bybit_watch, "RISK_EQUITY_MAX", 100_000.0)

    assert bybit_watch.risk_base(300_000.0) == 100_000.0
    assert bybit_watch.risk_base(40_000.0) == 40_000.0


def test_trim_measures_against_the_capped_deposit(trimming, monkeypatch):
    """A 2000$ wallet capped at 1000$ gets the same cut as a 1000$ one."""
    monkeypatch.setattr(bybit_watch, "RISK_EQUITY_MAX", 1000.0)
    http, out = trim_http(), Recorder()
    http.equity_rows = [{"totalEquity": "2000", "totalWalletBalance": "2000"}]

    asyncio.run(bybit_watch.trim(http, {"CLUSDT": OVERSIZED}, out.send, out.speak))

    assert http.orders[0]["qty"] == "6.1"
    assert out.sent == []
    assert bybit_watch._trim_why["CLUSDT"] == ("✂️ risk 1.11% depo vs target 0.50% — cut 10→3.9")


def test_trade_warnings_measure_the_risk_against_the_cap(monkeypatch):
    monkeypatch.setattr(bybit_watch, "RISK_EQUITY_MAX", 1000.0)
    # 5$ of price risk: 0.5% of the capped 1000$, not 0.05% of the real depo.
    position = Position("long", 5.0, 100.0, 500.0, stop_loss=99.0)

    assert bybit_watch.trade_warnings(position, 10_000.0) == []


# --------------------------------------------------------------------------- #
#  exit buttons                                                                #
# --------------------------------------------------------------------------- #
def test_exit_buttons_offer_every_share():
    keyboard = bybit_watch.exit_buttons("FARTCOINUSDT")

    row_of = keyboard["inline_keyboard"][0]
    assert [b["text"] for b in row_of] == ["5%", "25%", "50%", "❌ 100%"]
    assert [b["callback_data"] for b in row_of] == [
        "x:FARTCOINUSDT:5",
        "x:FARTCOINUSDT:25",
        "x:FARTCOINUSDT:50",
        "x:FARTCOINUSDT:100",
    ]


def test_tick_hangs_the_exit_buttons_under_an_entry(keyed):
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row()]]
    http.kline_rows = KLINES

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert out.keyboards == [bybit_watch.exit_buttons("FARTCOINUSDT")]


def test_tick_keeps_the_buttons_when_there_is_no_chart(keyed):
    """A fresh listing has no candles; the entry still deserves its exits."""
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row()]]
    http.kline_rows = []

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert out.photos == []
    assert out.keyboards == [bybit_watch.exit_buttons("FARTCOINUSDT")]


def test_tick_keeps_the_buttons_when_telegram_refuses_the_photo(keyed):
    """The text fallback is the same notice, so it carries the same buttons."""
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row()]]
    http.kline_rows = KLINES
    out.photo_ok = False

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert out.keyboards == [bybit_watch.exit_buttons("FARTCOINUSDT")] * 2


def test_tick_sends_no_buttons_with_a_losing_close(keyed):
    """Nothing to set aside out of a loss, so no keyboard at all."""
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[]]
    http.pnl_rows = [closed(pnl="-12.3")]
    http.kline_rows = KLINES

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": LONG}, out.send, out.speak, out.send_photo))

    assert out.keyboards == [None]


def test_tick_offers_the_tithe_on_a_winning_close(keyed):
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[]]
    http.pnl_rows = [closed()]  # +512.30
    http.kline_rows = KLINES

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": LONG}, out.send, out.speak, out.send_photo))

    offered = out.keyboards[0]
    assert offered == bybit_watch.tithe_buttons(512.3)
    assert offered is not None
    assert offered["inline_keyboard"][0][0]["text"] == "🙏 десятина 51.23$"


# --------------------------------------------------------------------------- #
#  partial closes behind the buttons                                           #
# --------------------------------------------------------------------------- #
def part_http(size="10", step="0.1", min_qty="0.1"):
    http = ClosingHTTP()
    http.position_pages = [[row(symbol="CLUSDT", size=size, price="100", value="1000")]]
    http.instrument_pages = [
        {"list": [{"symbol": "CLUSDT", "lotSizeFilter": {"qtyStep": step, "minOrderQty": min_qty}}]}
    ]
    return http


def test_close_fraction_claims_the_trimmers_cooldown(keyed):
    """Bybit lags the smaller size; the trimmer polls twice a second."""
    http = part_http()

    asyncio.run(bybit_watch.close_fraction(http, "CLUSDT", 25))

    assert "CLUSDT" in bybit_watch._trim_cooldown


def test_close_fraction_claims_the_cooldown_even_when_refused(keyed, caplog):
    http = part_http()
    http.refuse_order = True

    with caplog.at_level("ERROR", logger="relay.bybit"):
        asyncio.run(bybit_watch.close_fraction(http, "CLUSDT", 25))

    assert "CLUSDT" in bybit_watch._trim_cooldown


# --------------------------------------------------------------------------- #
#  /cut <ticker> <%>                                                           #
# --------------------------------------------------------------------------- #
def test_cut_needs_keys():
    assert "no API keys" in asyncio.run(bybit_watch.cut_position(FakeHTTP(), "CL 25"))


@pytest.mark.parametrize("query", ["", "CL", "25", "CL 0", "CL 101", "CL half", "  "])
def test_cut_without_a_ticker_and_a_share_explains_itself(keyed, query):
    assert "/cut CL 25" in asyncio.run(bybit_watch.cut_position(FakeHTTP(), query))


@pytest.mark.parametrize("query", ["CL 25", "cl 25%", "CLUSDT 25", "CL 25,0"])
def test_cut_matches_the_ticker_and_hands_the_share_over(keyed, query):
    http = part_http()
    # Two listings: /cut resolves the ticker, close_fraction reads the size.
    http.position_pages *= 2

    text = asyncio.run(bybit_watch.cut_position(http, query))

    assert http.orders[0]["qty"] == "2.5"
    assert text.startswith("✂️ CL: closing 25% (2.5)")


def test_cut_of_a_position_that_is_gone_lists_the_open_ones(keyed):
    http = part_http()

    text = asyncio.run(bybit_watch.cut_position(http, "OP 25"))

    assert "No OP position" in text
    assert "CL" in text
    assert http.orders == []


def test_close_fraction_needs_keys():
    assert "no API keys" in asyncio.run(bybit_watch.close_fraction(FakeHTTP(), "CLUSDT", 25))


def test_close_fraction_cuts_the_share(keyed):
    http = part_http()

    text = asyncio.run(bybit_watch.close_fraction(http, "CLUSDT", 25))

    assert http.orders == [
        {
            "category": "linear",
            "symbol": "CLUSDT",
            "side": "Sell",
            "orderType": "Market",
            "qty": "2.5",
            "reduceOnly": True,
            "positionIdx": 0,
        }
    ]
    assert text.startswith("✂️ CL: closing 25% (2.5)")


def test_close_fraction_rounds_down_to_the_lot_step(keyed):
    http = part_http(size="10", step="1", min_qty="1")

    asyncio.run(bybit_watch.close_fraction(http, "CLUSDT", 25))

    assert http.orders[0]["qty"] == "2"


def test_close_fraction_at_a_hundred_closes_everything(keyed):
    http = part_http()

    text = asyncio.run(bybit_watch.close_fraction(http, "CLUSDT", 100))

    assert http.orders[0]["qty"] == "10"
    assert "the whole position" in text
    # No instrument lookup: the whole size needs no rounding.
    assert not any("instruments-info" in url for url in http.requests)


def test_close_fraction_takes_the_rest_when_the_remainder_is_dust(keyed):
    """95% of 10 leaves 0.5 — below the 1 minimum, so the lot goes whole."""
    http = part_http(size="10", step="0.1", min_qty="1")

    text = asyncio.run(bybit_watch.close_fraction(http, "CLUSDT", 95))

    assert http.orders[0]["qty"] == "10"
    assert "the whole position" in text


def test_close_fraction_refuses_a_share_below_the_minimum(keyed):
    http = part_http(size="10", step="1", min_qty="5")

    text = asyncio.run(bybit_watch.close_fraction(http, "CLUSDT", 5))

    assert "below the minimum lot" in text
    assert http.orders == []


def test_close_fraction_without_a_lot_step_says_no(keyed):
    http = part_http()
    http.instrument_pages = [{"list": []}]

    text = asyncio.run(bybit_watch.close_fraction(http, "CLUSDT", 25))

    assert "below the minimum lot" in text
    assert http.orders == []


def test_close_fraction_on_a_position_already_gone(keyed):
    http = ClosingHTTP()
    http.position_pages = [[]]

    text = asyncio.run(bybit_watch.close_fraction(http, "CLUSDT", 50))

    assert "already closed" in text


def test_close_fraction_survives_a_dead_api(keyed, caplog):
    class Refusing(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("bybit down")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        text = asyncio.run(bybit_watch.close_fraction(Refusing(), "CLUSDT", 50))

    assert "did not answer" in text
    assert "partial close listing failed" in caplog.text


def test_close_fraction_reports_a_refusal(keyed, caplog):
    http = part_http()
    http.refuse_order = True

    with caplog.at_level("ERROR", logger="relay.bybit"):
        text = asyncio.run(bybit_watch.close_fraction(http, "CLUSDT", 50))

    assert text.startswith("❌ CL:")
    assert "could not close" in caplog.text


# --- a position closed in pieces -------------------------------------------
#
# Six trims and a final close left the journal reporting the last slice only:
# 30.81 of a trade that made 116.73. Bybit files one record per closing
# execution and offers nothing to group them by, so the pieces are found by
# the average entry price they share.


def piece(pnl, size, exit_price, entry="88.90755643", side="Sell", fee="1.5"):
    import time as _time

    return {
        "closedPnl": pnl,
        "closedSize": size,
        "avgEntryPrice": entry,
        "avgExitPrice": exit_price,
        "side": side,
        "openFee": fee,
        "closeFee": fee,
        "createdTime": "1700000000000",
        "updatedTime": str(int(_time.time() * 1000)),
    }


def test_same_position_takes_the_run_sharing_the_entry():
    rows = [
        piece("30.81", "229.02", "89.14"),
        piece("17.13", "76.33", "89.23"),
        piece("-11.49", "103.72", "91.59", entry="91.58"),  # the trade before
        piece("6.16", "31.65", "89.20"),  # same entry, but past the boundary
    ]

    group = bybit_watch._same_position(rows)

    assert [row["closedPnl"] for row in group] == ["30.81", "17.13"]


def test_same_position_stops_at_a_flip():
    rows = [piece("1", "1", "2"), piece("2", "1", "2", side="Buy")]

    assert len(bybit_watch._same_position(rows)) == 1


def test_same_position_of_nothing_is_nothing():
    assert bybit_watch._same_position([]) == []


def test_merge_closes_adds_the_pieces_up():
    group = [
        piece("30.81", "229.02", "89.14", fee="11.20"),
        piece("17.13", "76.33", "89.23", fee="3.74"),
    ]

    merged = bybit_watch.merge_closes(group)

    assert merged["closedPnl"] == pytest.approx(47.94)
    assert merged["closedSize"] == pytest.approx(305.35)
    assert merged["openFee"] == pytest.approx(14.94)
    assert merged["closeFee"] == pytest.approx(14.94)
    # Weighted by size, not the arithmetic mean of the two prices.
    assert merged["avgExitPrice"] == pytest.approx(89.16249, abs=1e-5)
    assert merged["closes"] == 2


def test_merge_closes_survives_a_zero_sized_record():
    """A record with no size must not divide the weighted exit by zero."""
    merged = bybit_watch.merge_closes([piece("0", "0", "89.14")])

    assert merged["closedSize"] == 0
    assert merged["avgExitPrice"] == "89.14"  # left as Bybit wrote it


def test_closed_group_collects_the_whole_position(keyed):
    http = FakeHTTP()
    http.pnl_rows = [piece("30.81", "229.02", "89.14"), piece("17.13", "76.33", "89.23")]

    group = asyncio.run(bybit_watch.closed_group(http, "HYPEUSDT"))

    assert len(group) == 2
    assert "limit=50" in http.requests[-1]


def test_closed_group_is_empty_when_bybit_never_writes_it(keyed):
    http = FakeHTTP()

    assert asyncio.run(bybit_watch.closed_group(http, "HYPEUSDT")) == []


def test_close_notice_reports_the_whole_position(keyed):
    """The headline figure is the trade's, not its last slice's."""
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[]]
    http.pnl_rows = [
        piece("30.81", "229.02", "89.14", fee="11.20"),
        piece("17.13", "76.33", "89.23", fee="3.74"),
    ]
    was = Position("long", 229.02, 88.9076, 20414.84)

    asyncio.run(bybit_watch.tick(http, {"HYPEUSDT": was}, out.send, out.speak, out.send_photo))

    assert out.sent == [
        "💸<b>+47.94</b>·📈HYPE (fees 29.88 (? entry 14.94, ? exit 14.94)) · 2 закрытий"
    ]


def test_close_notice_stays_quiet_about_a_position_closed_in_one(keyed):
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[]]
    http.pnl_rows = [piece("30.81", "229.02", "89.14", fee="11.20")]
    was = Position("long", 229.02, 88.9076, 20414.84)

    asyncio.run(bybit_watch.tick(http, {"HYPEUSDT": was}, out.send, out.speak, out.send_photo))

    assert "закрытий" not in out.sent[0]


def test_journal_row_measures_the_whole_position(keyed):
    """Volume is the position's, not the remnant `was` was reduced to."""
    was = Position("long", 229.02, 88.9076, 20414.84)
    record = bybit_watch.merge_closes(
        [piece("30.81", "229.02", "89.14"), piece("85.92", "404.11", "89.22")]
    )

    row = bybit_watch.journal_row("HYPEUSDT", was, record, 116.73, 90850.04)

    assert row[7] == pytest.approx(56290.04, abs=0.01)  # 633.13 coins, not 229.02
    assert row[10] == 116.73


def test_trim_notice_reports_what_the_slice_realised(keyed):
    http = FakeHTTP()
    http.pnl_rows = [piece("6.16", "31.65", "89.20", fee="1.55")]

    note = asyncio.run(bybit_watch._trim_notice(http, "HYPEUSDT"))

    assert note == " · 💸<b>+6.16</b> (fees 3.10)"


# --- what an entry cost, said when it is paid ------------------------------
#
# Three months on this account: 6,963$ of commission against a 11,855$
# loss — 59% of it — and 97% of entries billed taker rather than the maker
# rate the ladder budgets for. The moment it is paid went unmentioned.


@pytest.mark.parametrize(
    "paid,notional,expected",
    [
        (5.5, 10_000.0, "taker 0.055%"),
        (2.0, 10_000.0, "maker 0.020%"),
        (0.0, 10_000.0, ""),
        (5.5, 0.0, ""),
        (90.0, 10_000.0, ""),  # neither rate explains it, so name neither
    ],
)
def test_fee_word_names_the_rate_that_was_billed(paid, notional, expected, keyed):
    assert bybit_watch.fee_word(paid, notional) == expected


def test_an_add_reports_what_the_add_cost(keyed):
    """Not the position's whole history: 90$ → 41,505$ said nothing at all."""
    http = FakeHTTP()
    http.trade_rows = [{"execFee": "22.83"}]
    bybit_watch._entry_paid["CLUSDT"] = 0.05
    was = Position("long", 1.0, 100.0, 90.0, created_ms=reachable_ms())
    now = Position("long", 460.0, 100.0, 41_505.0, created_ms=reachable_ms())

    note = asyncio.run(bybit_watch._added_notice(http, "CLUSDT", was, now))

    assert note == " · 💱22.78$ taker 0.055%"


def test_an_add_that_cost_nothing_new_says_nothing(keyed):
    """The same fee read twice is not a second payment."""
    http = FakeHTTP()
    http.trade_rows = [{"execFee": "22.83"}]
    bybit_watch._entry_paid["CLUSDT"] = 22.83
    was = Position("long", 1.0, 100.0, 90.0, created_ms=reachable_ms())
    now = Position("long", 2.0, 100.0, 200.0, created_ms=reachable_ms())

    assert asyncio.run(bybit_watch._added_notice(http, "CLUSDT", was, now)) == ""


def test_an_add_with_no_fee_on_record_says_nothing(keyed):
    was = Position("long", 1.0, 100.0, 90.0, created_ms=reachable_ms())
    now = Position("long", 2.0, 100.0, 200.0, created_ms=reachable_ms())

    assert asyncio.run(bybit_watch._added_notice(FakeHTTP(), "CLUSDT", was, now)) == ""


# --- the day in one message ------------------------------------------------
#
# Commission came to 6,963$ against an 11,855$ loss over three months —
# 59% of it — while being mentioned nowhere. A figure nobody is shown is a
# figure nobody weighs.


def test_the_digest_puts_the_day_in_one_message(keyed):
    text = bybit_watch.digest(
        pnls=[+76.42, -390.34, -26.55, -1_278.29],
        fees=410.26,
        turnover=865_507.0,
        taker_share=0.783,
        depo=84_821.0,
        opened=86_440.0,
        worst=("HYPE", -1_668.63),
        best=("XAU", +76.42),
        day="17.10",
    )

    assert text.splitlines() == [
        "📊 <b>Итог дня 17.10</b>",
        "сделок 4 · выигрышей 1 (25%)",
        "PnL <b>-1,618.76</b> (-1.91% депо)",
        "комиссия 410.26$ (0.48% депо) · оборот 865,507$",
        "тейкером 78% оборота",
        "депозит 86,440 → 84,821 (-1,619)",
        "лучшая  XAU +76.42",
        "худшая  HYPE -1,668.63",
    ]


# --- the week and the month in one message ---------------------------------


def test_the_profit_factor_weighs_the_wins_against_the_losses():
    assert bybit_watch.profit_factor([+300.0, -100.0, +100.0, -100.0]) == pytest.approx(2.0)


def test_a_period_without_a_loss_has_no_profit_factor():
    """Dividing by nothing would print infinity; the caller leaves it out."""
    assert bybit_watch.profit_factor([+300.0, +100.0]) is None
    assert bybit_watch.profit_factor([]) is None


def test_the_average_trade_splits_the_wins_from_the_losses():
    win, loss = bybit_watch.average_trade([+300.0, -100.0, +100.0, -300.0])

    assert win == pytest.approx(200.0)
    assert loss == pytest.approx(-200.0)


def test_an_average_needs_a_trade_of_that_kind():
    assert bybit_watch.average_trade([+5.0]) == (pytest.approx(5.0), None)
    assert bybit_watch.average_trade([-5.0]) == (None, pytest.approx(-5.0))
    assert bybit_watch.average_trade([]) == (None, None)


def test_the_period_digest_puts_the_week_in_one_message(keyed):
    import datetime as _dt

    text = bybit_watch.period_digest(
        pnls=[+3_387.10, -605.38, +161.95],
        by_day={
            _dt.date(2026, 12, 22): +3_387.10,
            _dt.date(2026, 12, 24): -605.38,
            _dt.date(2026, 12, 28): +161.95,
        },
        by_symbol={"BTC": +2_377.98, "BNB": -605.38},
        fees=109.71,
        turnover=222_971.0,
        taker_share=0.91,
        withdrawn={"USDC": 1_644.51},
        depo=60_620.0,
        title="Итог недели 22–28.12",
        span=7,
    )

    assert text.splitlines() == [
        "📈 <b>Итог недели 22–28.12</b>",
        "сделок 3 · выигрышей 2 (67%)",
        "PnL <b>+2,943.67</b> (+4.86% депо)",
        "комиссия 109.71$ (0.18% депо) · оборот 222,971$",
        "тейкером 91% оборота",
        "вывод 1,644.51 USDC",
        "торговал 3 дня из 7",
        "лучший день 22.12 +3,387.10 · худший 24.12 -605.38",
        "средняя прибыль +1,774.52 · средний убыток -605.38 · профит-фактор 5.86",
        "лучшая  BTC +2,377.98",
        "худшая  BNB -605.38",
    ]


def test_a_period_without_a_trade_says_so(keyed):
    assert bybit_watch.period_digest(
        [], {}, {}, 0, 0, 0, {}, 1_000.0, "Итог недели 22–28.12", 7
    ) == ("📈 Итог недели 22–28.12: ни одной закрытой сделки")


def test_the_period_digest_leaves_out_what_it_cannot_say(keyed):
    """No losses, no withdrawal, no deposit: those lines are not printed."""
    import datetime as _dt

    text = bybit_watch.period_digest(
        pnls=[+5.0],
        by_day={_dt.date(2026, 12, 28): +5.0},
        by_symbol={"LTC": +5.0},
        fees=0,
        turnover=0,
        taker_share=0,
        withdrawn={},
        depo=None,
        title="Итог месяца 12.2026",
        span=31,
    )

    assert text.splitlines() == [
        "📈 <b>Итог месяца 12.2026</b>",
        "сделок 1 · выигрышей 1 (100%)",
        "PnL <b>+5.00</b>",
        "торговал 1 день из 31",
        "лучший день 28.12 +5.00 · худший 28.12 +5.00",
        "средняя прибыль +5.00",
        "лучшая  LTC +5.00",
        "худшая  LTC +5.00",
    ]


def test_a_losing_period_has_no_average_win(keyed):
    import datetime as _dt

    text = bybit_watch.period_digest(
        pnls=[-10.0, -5.0],
        by_day={_dt.date(2026, 12, 28): -15.0},
        by_symbol={"LTC": -15.0},
        fees=0,
        turnover=0,
        taker_share=0,
        withdrawn={},
        depo=None,
        title="Итог недели",
        span=7,
    )

    assert "средний убыток -7.50" in text
    assert "средняя прибыль" not in text


def test_a_trade_that_closed_at_zero_is_neither_a_win_nor_a_loss(keyed):
    """Nothing to average and nothing to divide: the line is left out."""
    import datetime as _dt

    text = bybit_watch.period_digest(
        pnls=[0.0],
        by_day={_dt.date(2026, 12, 28): 0.0},
        by_symbol={"LTC": 0.0},
        fees=0,
        turnover=0,
        taker_share=0,
        withdrawn={},
        depo=None,
        title="Итог недели",
        span=7,
    )

    assert "средн" not in text
    assert "профит-фактор" not in text
    assert "сделок 1 · выигрышей 0 (0%)" in text


def test_a_span_whose_picture_carried_it_sends_no_text(keyed, monkeypatch):
    import datetime as _dt

    out = Recorder()
    day = _dt.datetime(2026, 12, 27, 23, 30)  # a Sunday

    class Frozen(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return day

    async def carried(http, photo, since, until, title, days):
        return ""

    monkeypatch.setattr(bybit_watch, "datetime", Frozen)
    monkeypatch.setattr(bybit_watch, "period_report", carried)

    async def photo(caption, png):  # pragma: no cover - the double never draws
        return True

    asyncio.run(bybit_watch._span_reports(FakeHTTP(), out.send, photo))

    assert out.sent == []


@pytest.mark.parametrize(
    ("count", "word"),
    [(1, "1 день"), (2, "2 дня"), (4, "4 дня"), (5, "5 дней"), (11, "11 дней"), (21, "21 день")],
)
def test_the_day_count_takes_the_right_russian_ending(count, word):
    assert bybit_watch.days_word(count) == word


def _withdrawal(wid, amount, coin="USDC", status="success", fee="0.2", at=None):
    return {
        "withdrawId": wid,
        "amount": amount,
        "coin": coin,
        "status": status,
        "withdrawFee": fee,
        "createTime": str(at if at is not None else DAY_START + 1),
    }


DAY_START = 1_766_617_200_000  # 25.12.2026, 00:00 CET
DAY_END = DAY_START + 86_400_000


def test_only_the_finished_withdrawals_of_the_day_are_counted(keyed):
    http = FakeHTTP()
    http.withdraw_rows = [
        _withdrawal("w1", "999.2"),
        _withdrawal("w2", "5", status="Reject"),
        _withdrawal("w3", "40", at=DAY_END + 1),
        _withdrawal("w4", "7", at=DAY_START - 1),
    ]

    moves = asyncio.run(bybit_watch.day_withdrawals(http, DAY_START, DAY_END))

    assert [m["amount"] for m in moves] == [999.2]


def test_a_withdrawal_carries_what_the_wallet_was_debited(keyed):
    """The transfer out of UNIFIED moved the amount plus the network fee."""
    http = FakeHTTP()
    http.withdraw_rows = [_withdrawal("w1", "999.2", fee="0.2")]

    moves = asyncio.run(bybit_watch.day_withdrawals(http, DAY_START, DAY_END))

    assert moves[0]["debited"] == pytest.approx(999.4)


def test_the_withdrawal_pages_are_followed_to_the_end(keyed):
    class Paged(FakeHTTP):
        def __init__(self):
            super().__init__()
            self.pages = [
                {"rows": [_withdrawal("w1", "100")], "nextPageCursor": "more"},
                {"rows": [_withdrawal("w2", "50")], "nextPageCursor": ""},
            ]

        async def get(self, url, headers=None, timeout=None):
            if "/v5/asset/withdraw/query-record" in url:
                self.requests.append(url)
                return FakeResponse({"retCode": 0, "result": self.pages.pop(0)})
            return await super().get(url, headers, timeout)

    http = Paged()

    moves = asyncio.run(bybit_watch.day_withdrawals(http, DAY_START, DAY_END))

    assert [m["amount"] for m in moves] == [100.0, 50.0]
    assert "cursor=more" in http.requests[1]


def test_an_empty_withdrawal_page_with_a_cursor_does_not_spin(keyed):
    class Forever(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            if "/v5/asset/withdraw/query-record" in url:
                return FakeResponse(
                    {"retCode": 0, "result": {"rows": [], "nextPageCursor": "always"}}
                )
            return await super().get(url, headers, timeout)

    assert asyncio.run(bybit_watch.day_withdrawals(Forever(), DAY_START, DAY_END)) == []


def test_the_coins_are_summed_one_by_one():
    moves = [
        {"coin": "USDC", "amount": 499.0, "debited": 499.2},
        {"coin": "USDT", "amount": 50.0, "debited": 50.2},
        {"coin": "USDC", "amount": 1.0, "debited": 1.2},
    ]

    assert bybit_watch.withdrawn_by_coin(moves) == {"USDC": 500.0, "USDT": 50.0}


def test_what_the_wallet_lost_is_known_only_for_stable_coins():
    stable = [{"coin": "USDC", "amount": 499.0, "debited": 499.2}]
    other = [{"coin": "BTC", "amount": 0.01, "debited": 0.0101}]

    assert bybit_watch.debited_usd(stable) == pytest.approx(499.2)
    assert bybit_watch.debited_usd(other) is None
    assert bybit_watch.debited_usd([]) == 0.0


def test_the_digest_names_every_coin_that_left_the_account(keyed):
    """Coins are not added up: a non-stable would turn into false dollars."""
    text = bybit_watch.digest(
        pnls=[+5.0],
        fees=0,
        turnover=0,
        taker_share=0,
        depo=1_000.0,
        opened=None,
        worst=None,
        best=None,
        day="25.12",
        withdrawn={"USDC": 499.0, "USDT": 50.0},
    )

    assert "вывод 499.00 USDC + 50.00 USDT" in text.splitlines()


def test_one_withdrawal_reads_as_one_line(keyed):
    text = bybit_watch.digest(
        [+5.0], 0, 0, 0, 1_000.0, None, None, None, "25.12", withdrawn={"USDC": 999.2}
    )

    assert "вывод 999.20 USDC" in text.splitlines()


def test_the_withdrawal_line_follows_the_taker_share(keyed):
    text = bybit_watch.digest(
        pnls=[+5.0],
        fees=10.0,
        turnover=1_000.0,
        taker_share=1.0,
        depo=1_000.0,
        opened=900.0,
        worst=None,
        best=None,
        day="25.12",
        withdrawn={"USDC": 100.0},
    )
    lines = text.splitlines()

    assert lines[lines.index("вывод 100.00 USDC") - 1] == "тейкером 100% оборота"


def test_a_day_without_a_withdrawal_keeps_quiet_about_it(keyed):
    text = bybit_watch.digest([+5.0], 0, 0, 0, 1_000.0, None, None, None, "25.12")

    assert not [line for line in text.splitlines() if "вывод" in line]


def test_a_coin_without_a_fixed_price_marks_the_opening_deposit(keyed):
    """BTC cannot be added to dollars, so the opening figure is an estimate."""
    text = bybit_watch.digest(
        pnls=[+5.0],
        fees=0,
        turnover=0,
        taker_share=0,
        depo=1_000.0,
        opened=995.0,
        worst=None,
        best=None,
        day="25.12",
        withdrawn={"BTC": 0.01},
    )

    assert "депозит ~995 → 1,000 (+5)" in text.splitlines()


def test_a_quiet_day_says_so_rather_than_printing_zeros(keyed):
    assert bybit_watch.digest([], 0, 0, 0, 1000.0, 1000.0, None, None, "18.10") == (
        "📊 18.10: ни одной закрытой сделки"
    )


def test_the_digest_leaves_out_what_it_does_not_know(keyed):
    """No deposit, no fills: the lines that would be empty are not printed."""
    text = bybit_watch.digest([+5.0], 0, 0, 0, None, None, None, None, "18.10")

    assert text.splitlines() == [
        "📊 <b>Итог дня 18.10</b>",
        "сделок 1 · выигрышей 1 (100%)",
        "PnL <b>+5.00</b>",
    ]


@pytest.mark.parametrize(
    "now,at,expected",
    [
        ("2026-10-17 10:00", "23:30", 13.5 * 3600),
        ("2026-10-17 23:29", "23:30", 60.0),
        ("2026-10-17 23:30", "23:30", 24 * 3600),  # just passed: tomorrow
        ("2026-10-17 23:31", "23:30", 24 * 3600 - 60),
        ("2026-10-17 10:00", "7", 21 * 3600),  # an hour with no minutes
    ],
)
def test_the_summary_waits_for_its_hour(now, at, expected, keyed):
    from datetime import datetime

    moment = datetime.strptime(now, "%Y-%m-%d %H:%M")

    assert bybit_watch.seconds_until(at, moment) == pytest.approx(expected)


def test_the_summary_gathers_the_day_from_the_exchange(keyed):
    import time as _time

    http = FakeHTTP()
    now_ms = int(_time.time() * 1000)
    http.pnl_rows = [
        {**piece("76.42", "4182.73", "4170.39"), "symbol": "XAUUSDT", "updatedTime": str(now_ms)},
        {**piece("-390.34", "79.21", "78.69"), "symbol": "HYPEUSDT", "updatedTime": str(now_ms)},
    ]
    http.trade_rows = [
        {"execFee": "22.83", "execValue": "41505", "isMaker": False},
        {"execFee": "1.10", "execValue": "5500", "isMaker": True},
    ]
    http.equity_rows = [{"totalEquity": "84821", "totalWalletBalance": "84821"}]

    text = asyncio.run(bybit_watch.daily_figures(http))

    assert "сделок 2 · выигрышей 1 (50%)" in text
    assert "PnL <b>-313.92</b>" in text
    assert "комиссия 23.93$" in text
    assert "оборот 47,005$" in text
    assert "тейкером 88% оборота" in text
    assert "лучшая  XAU +76.42" in text
    assert "худшая  HYPE -390.34" in text


def test_the_summary_takes_the_withdrawal_off_the_opening_deposit(keyed):
    """Without this the opening figure is short by what was withdrawn."""
    import time as _time

    now = int(_time.time() * 1000)
    earlier = now - 1_000  # the window ends at "now", and its end is exclusive
    http = FakeHTTP()
    http.pnl_rows = [{**piece("10.0", "1", "2"), "symbol": "LTCUSDT", "updatedTime": str(now)}]
    http.equity_rows = [{"totalWalletBalance": "1000.0"}]
    http.withdraw_rows = [
        {
            "withdrawId": "w1",
            "amount": "500",
            "coin": "USDC",
            "status": "success",
            "withdrawFee": "0.2",
            "createTime": str(earlier),
        }
    ]

    text = asyncio.run(bybit_watch.daily_figures(http))

    # 1,000 now = 1,490.20 this morning + 10 won - 500.20 debited.
    assert "вывод 500.00 USDC" in text.splitlines()
    assert "депозит 1,490 → 1,000 (-490)" in text.splitlines()


def test_the_summary_ignores_yesterday(keyed):
    """closed_history reaches back two days; only today belongs in today."""
    import time as _time

    http = FakeHTTP()
    yesterday = int(_time.time() * 1000) - 36 * 3600 * 1000
    http.pnl_rows = [
        {**piece("999.0", "1", "2"), "symbol": "XAUUSDT", "updatedTime": str(yesterday)}
    ]

    assert "ни одной закрытой сделки" in asyncio.run(bybit_watch.daily_figures(http))


def test_the_fills_are_paged_through(keyed):
    class Paged(FakeHTTP):
        def __init__(self):
            super().__init__()
            self.pages = [
                {"list": [{"execFee": "1"}], "nextPageCursor": "more"},
                {"list": [{"execFee": "2"}], "nextPageCursor": ""},
            ]

        async def get(self, url, headers=None, timeout=None):
            if "/v5/execution/list" in url:
                return FakeResponse({"retCode": 0, "result": self.pages.pop(0)})
            return await super().get(url, headers, timeout)

    fills = asyncio.run(bybit_watch._day_fills(Paged(), 0, 1))

    assert [f["execFee"] for f in fills] == ["1", "2"]


def test_a_log_that_will_not_answer_costs_only_the_fee_line(keyed, caplog):
    class Mute(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("no answer")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        assert asyncio.run(bybit_watch._day_fills(Mute(), 0, 1)) == []

    assert "no fills for the daily summary" in caplog.text


def test_the_week_report_gathers_the_span_and_draws_the_curve(keyed, monkeypatch):
    import time as _time

    now = int(_time.time() * 1000)
    http = FakeHTTP()
    http.pnl_rows = [
        {**piece("100.0", "1", "2"), "symbol": "BTCUSDT", "updatedTime": str(now - 1_000)},
        {**piece("-40.0", "1", "2"), "symbol": "BNBUSDT", "updatedTime": str(now - 2_000)},
    ]
    http.equity_rows = [{"totalWalletBalance": "1000.0"}]
    http.exec_rows = [{"execFee": "3.5", "execValue": "500", "isMaker": False}]
    shots = []

    async def photo(caption, png):
        shots.append((caption, png))
        return True

    monkeypatch.setattr(bybit_watch.chart, "equity_curve", lambda *a, **kw: b"png")

    text = asyncio.run(
        bybit_watch.period_report(http, photo, now - 7 * 86_400_000, now, "Итог недели", 7)
    )

    assert text == ""  # the picture carried it
    assert "сделок 2 · выигрышей 1 (50%)" in shots[0][0]
    assert "лучшая  BTC +100.00" in shots[0][0]
    assert shots[0][1] == b"png"


def test_a_refused_picture_still_leaves_the_figures(keyed, monkeypatch):
    import time as _time

    now = int(_time.time() * 1000)
    http = FakeHTTP()
    http.pnl_rows = [
        {**piece("100.0", "1", "2"), "symbol": "BTCUSDT", "updatedTime": str(now - 1_000)}
    ]
    http.equity_rows = [{"totalWalletBalance": "1000.0"}]

    async def refused(caption, png):
        return False

    monkeypatch.setattr(bybit_watch.chart, "equity_curve", lambda *a, **kw: b"png")

    text = asyncio.run(
        bybit_watch.period_report(http, refused, now - 7 * 86_400_000, now, "Итог недели", 7)
    )

    assert "сделок 1" in text


def test_a_curve_that_will_not_draw_costs_only_the_picture(keyed, monkeypatch, caplog):
    import time as _time

    now = int(_time.time() * 1000)
    http = FakeHTTP()
    http.pnl_rows = [
        {**piece("100.0", "1", "2"), "symbol": "BTCUSDT", "updatedTime": str(now - 1_000)}
    ]

    def explode(*a, **kw):
        raise RuntimeError("no pixels")

    monkeypatch.setattr(bybit_watch.chart, "equity_curve", explode)

    async def photo(caption, png):  # pragma: no cover - never reached
        raise AssertionError("no picture to send")

    with caplog.at_level("ERROR", logger="relay.bybit"):
        text = asyncio.run(
            bybit_watch.period_report(http, photo, now - 7 * 86_400_000, now, "Итог недели", 7)
        )

    assert "сделок 1" in text
    assert "no equity curve" in caplog.text


def test_a_quiet_span_needs_no_picture(keyed, monkeypatch):
    import time as _time

    now = int(_time.time() * 1000)

    async def photo(caption, png):  # pragma: no cover - never reached
        raise AssertionError("no picture for an empty span")

    text = asyncio.run(
        bybit_watch.period_report(FakeHTTP(), photo, now - 7 * 86_400_000, now, "Итог недели", 7)
    )

    assert text == "📈 Итог недели: ни одной закрытой сделки"


@pytest.mark.parametrize(
    ("when", "weekly", "monthly"),
    [
        ("2026-12-27", True, False),  # Sunday closes the week
        ("2026-12-28", False, False),  # Monday
        ("2026-12-31", False, True),  # the last day of December is a Thursday
        ("2027-01-31", True, True),  # a Sunday that is also the month's last day
    ],
)
def test_the_span_reports_follow_the_day(keyed, monkeypatch, when, weekly, monthly):
    import datetime as _dt

    sent: list[str] = []
    slept: list[float] = []

    async def once(seconds):
        if sent or len(slept) > 2:
            raise asyncio.CancelledError
        slept.append(seconds)

    day = _dt.datetime.fromisoformat(when + "T23:30:00")

    class Frozen(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return day

    monkeypatch.setattr(bybit_watch.asyncio, "sleep", once)
    monkeypatch.setattr(bybit_watch, "seconds_until", lambda at, now=None: 3600.0)
    monkeypatch.setattr(bybit_watch, "datetime", Frozen)
    monkeypatch.setattr(bybit_watch, "daily_figures", lambda http: _said("📊 день"))

    async def span(http, photo, since, until, title, days):
        sent.append(title)
        return title

    monkeypatch.setattr(bybit_watch, "period_report", span)

    async def photo(caption, png):  # pragma: no cover - the double never draws
        return True

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bybit_watch.daily_poll(FakeHTTP(), Recorder().send, photo))

    assert any("недели" in title for title in sent) == weekly
    assert any("месяца" in title for title in sent) == monthly


def test_the_summary_goes_out_at_its_hour(keyed, monkeypatch):
    out = Recorder()
    slept = []

    async def once(seconds):
        slept.append(seconds)
        if len(slept) > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(bybit_watch.asyncio, "sleep", once)
    monkeypatch.setattr(bybit_watch, "seconds_until", lambda at, now=None: 3600.0)
    monkeypatch.setattr(bybit_watch, "daily_figures", lambda http: _said("📊 день"))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bybit_watch.daily_poll(FakeHTTP(), out.send))

    assert out.sent == ["📊 день"]
    assert slept[0] == 3600.0


async def _said(text):
    return text


def test_waking_early_costs_a_sleep_and_not_a_second_summary(keyed, monkeypatch):
    """10. and 11.11.2026: the summary arrived at 23:29 and again at 23:30.

    asyncio.sleep counts on the monotonic clock, seconds_until reads the wall
    clock, and the two had drifted 18 seconds apart. The day's sleep ended
    before 23:30, so `target <= now` was false and seconds_until handed back
    those 18 seconds rather than a day: the loop re-armed for the very minute
    it had just reported on.
    """
    out = Recorder()
    slept = []
    # A day's wait that ends 17.8s early, the remainder, then tomorrow.
    waits = iter([86_398.6, 17.8, 86_400.0, 86_400.0])

    async def record(seconds):
        slept.append(seconds)
        if len(slept) > 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(bybit_watch.asyncio, "sleep", record)
    monkeypatch.setattr(bybit_watch, "seconds_until", lambda at, now=None: next(waits))
    monkeypatch.setattr(bybit_watch, "daily_figures", lambda http: _said("📊 день"))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bybit_watch.daily_poll(FakeHTTP(), out.send))

    # The day, the drift it woke early by, then tomorrow -- and one summary
    # between the second sleep and the third, not one after each.
    assert slept == [86_398.6, 17.8, 86_400.0]
    assert out.sent == ["📊 день"], "one summary a day, not one a minute"


def test_a_failed_summary_does_not_end_the_loop(keyed, monkeypatch, caplog):
    out = Recorder()
    rounds = {"n": 0}

    async def twice(seconds):
        rounds["n"] += 1
        if rounds["n"] > 2:
            raise asyncio.CancelledError

    async def explode(http):
        raise OSError("bybit is away")

    monkeypatch.setattr(bybit_watch.asyncio, "sleep", twice)
    monkeypatch.setattr(bybit_watch, "seconds_until", lambda at, now=None: 3600.0)
    monkeypatch.setattr(bybit_watch, "daily_figures", explode)

    with caplog.at_level("ERROR", logger="relay.bybit"), pytest.raises(asyncio.CancelledError):
        asyncio.run(bybit_watch.daily_poll(FakeHTTP(), out.send))

    assert "daily summary failed" in caplog.text


def test_a_cancelled_summary_stops_rather_than_being_swallowed(keyed, monkeypatch):
    """Shutdown cancels the task mid-gather; a broad except would ignore it."""

    async def no_wait(seconds):
        return None

    async def cancelled(http):
        raise asyncio.CancelledError

    monkeypatch.setattr(bybit_watch.asyncio, "sleep", no_wait)
    monkeypatch.setattr(bybit_watch, "seconds_until", lambda at, now=None: 3600.0)
    monkeypatch.setattr(bybit_watch, "daily_figures", cancelled)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bybit_watch.daily_poll(FakeHTTP(), Recorder().send))


def test_an_empty_hour_switches_the_summary_off(keyed, monkeypatch):
    monkeypatch.setattr(bybit_watch, "DAILY_AT", "")

    asyncio.run(bybit_watch.daily_poll(FakeHTTP(), Recorder().send))  # returns at once


def test_trim_notice_carries_the_reason_the_bot_cut(keyed):
    """One event, one message: why it cut, and what the cut actually cost.

    15.10.2026, BTC. The ✂️ line went out at 15:51:30 and the realised
    figures at 15:53:09 — one minute thirty-nine apart, reading as two
    unrelated events.
    """
    http = FakeHTTP()
    http.pnl_rows = [piece("6.16", "31.65", "89.20", fee="1.55")]
    bybit_watch._trim_why["HYPEUSDT"] = "✂️ risk 1.02% depo vs target 1.00% — cut 10→3.9"

    note = asyncio.run(bybit_watch._trim_notice(http, "HYPEUSDT"))

    assert note == (
        " · ✂️ risk 1.02% depo vs target 1.00% — cut 10→3.9 · 💸<b>+6.16</b> (fees 3.10)"
    )
    # Consumed, so a later shrink the bot did not cause stays silent about it.
    assert "HYPEUSDT" not in bybit_watch._trim_why


def test_trim_notice_says_why_even_when_the_record_is_late(keyed):
    """Bybit books the slice when it feels like it; the reason still goes out."""
    bybit_watch._trim_why["HYPEUSDT"] = "✂️ risk 1.02% depo vs target 1.00% — cut 10→3.9"

    note = asyncio.run(bybit_watch._trim_notice(FakeHTTP(), "HYPEUSDT"))

    assert note == " · ✂️ risk 1.02% depo vs target 1.00% — cut 10→3.9"


def test_a_shrink_the_bot_did_not_cause_carries_no_reason(keyed):
    """A hand-closed slice or a filled rung is not the trimmer's doing."""
    http = FakeHTTP()
    http.pnl_rows = [piece("6.16", "31.65", "89.20", fee="1.55")]

    assert asyncio.run(bybit_watch._trim_notice(http, "HYPEUSDT")) == (
        " · 💸<b>+6.16</b> (fees 3.10)"
    )


def test_trim_notice_is_empty_without_a_record(keyed):
    assert asyncio.run(bybit_watch._trim_notice(FakeHTTP(), "HYPEUSDT")) == ""


def test_trim_notice_drops_the_cost_line_when_there_is_none(keyed):
    http = FakeHTTP()
    http.pnl_rows = [piece("6.16", "31.65", "89.20", fee="0")]

    assert asyncio.run(bybit_watch._trim_notice(http, "HYPEUSDT")) == " · 💸<b>+6.16</b>"


def test_tick_hangs_the_realised_pnl_on_a_trim(keyed):
    """`/cut` promises a report; a trim leaves the position open, so this is it."""
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row(symbol="HYPEUSDT", size="229.02", value="20414.84")]]
    http.pnl_rows = [piece("6.16", "31.65", "89.20", fee="1.55")]
    before = {"HYPEUSDT": Position("long", 633.13, 88.9076, 56290.04)}

    asyncio.run(bybit_watch.tick(http, before, out.send, out.speak, out.send_photo))

    assert out.sent == ["💰📈HYPE 56,290→20,415 · 💸<b>+6.16</b> (fees 3.10)"]


def test_tick_says_nothing_of_pnl_when_a_position_grows(keyed):
    """Adding to a position realises nothing; the newest record is another trade's."""
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row(symbol="HYPEUSDT", size="633.13", value="56290.04")]]
    http.pnl_rows = [piece("6.16", "31.65", "89.20")]
    before = {"HYPEUSDT": Position("long", 229.02, 88.9076, 20414.84)}

    asyncio.run(bybit_watch.tick(http, before, out.send, out.speak, out.send_photo))

    assert out.sent == ["💰📈HYPE 20,415→56,290"]


def test_tick_says_what_the_add_cost(keyed):
    """A position that grew from 20,415$ to 56,290$ said only that.

    Taker on the way in, every time: on this account 97% of entries are,
    and over three months the commission came to 59% of the loss.
    """
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [
        [row(symbol="HYPEUSDT", size="633.13", value="56290.04", created=str(reachable_ms()))]
    ]
    http.trade_rows = [{"execFee": "19.73"}]
    before = {"HYPEUSDT": Position("long", 229.02, 88.9076, 20414.84)}

    asyncio.run(bybit_watch.tick(http, before, out.send, out.speak, out.send_photo))

    assert out.sent == ["💰📈HYPE 20,415→56,290 · 💱19.73$ taker 0.055%"]


def test_entry_levels_are_remembered_at_the_open_and_dropped_at_the_close(keyed):
    http, out = FakeHTTP(), Recorder()
    opened = row(symbol="HYPEUSDT", size="633.13", value="56290.04", tp="90.24", sl="88.31")
    http.position_pages = [[opened], []]
    http.pnl_rows = [piece("116.73", "633.13", "89.19")]

    after = asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert bybit_watch._entry_levels["HYPEUSDT"][1:3] == (88.31, 90.24)

    asyncio.run(bybit_watch.tick(http, after, out.send, out.speak, out.send_photo))

    assert "HYPEUSDT" not in bybit_watch._entry_levels


def test_r_is_measured_against_the_stop_the_trade_was_entered_on(keyed):
    """A stop dragged to breakeven once turned 0.31R into 2.34R and RR into 1:50.4."""
    entered = Position("long", 633.13, 88.9076, 56290.04, take_profit=90.24, stop_loss=88.31)
    bybit_watch.remember_levels("HYPEUSDT", entered)
    trailed = Position("long", 229.02, 88.9076, 20414.84, take_profit=90.24, stop_loss=88.85)
    record = bybit_watch.merge_closes([piece("116.73", "633.13", "89.19")])

    row_out = bybit_watch.journal_row("HYPEUSDT", trailed, record, 116.73, 90850.04)

    assert row_out[4] == "1:2.2"
    assert row_out[5] == pytest.approx(0.31)


def test_journal_date_comes_from_the_relay_seeing_the_open(monkeypatch):
    """`Position.created_ms` dated two trades closed a day apart to 12.07.26."""
    import datetime as _dt

    opened = Position("long", 1.0, 100.0, 100.0, created_ms=1783900000000)  # 12.07.26
    monkeypatch.setattr(bybit_watch.time, "time", lambda: 1791100000.0)  # 04.10.26
    bybit_watch.remember_levels("CLUSDT", opened)

    row = bybit_watch.journal_row("CLUSDT", opened, {}, 5.0)

    assert row[0] == _dt.datetime.fromtimestamp(1791100000.0).strftime("%d.%m.%y")


def test_journal_date_falls_back_to_the_closing_record(monkeypatch):
    """A relay restarted mid-trade never saw the open; the record's time will do."""
    import datetime as _dt

    was = Position("long", 1.0, 100.0, 100.0, created_ms=1783900000000)

    row = bybit_watch.journal_row("CLUSDT", was, {"createdTime": "1791100000000"}, 5.0)

    assert row[0] == _dt.datetime.fromtimestamp(1791100000.0).strftime("%d.%m.%y")


def test_journal_date_is_empty_when_nothing_knows_it():
    was = Position("long", 1.0, 100.0, 100.0)

    assert bybit_watch.journal_row("CLUSDT", was, {}, 5.0)[0] == ""


def test_a_trim_already_reported_cannot_stand_in_for_the_close(keyed):
    """Four trims then a close reported 153.25 of a trade that made 617.64.

    Bybit had not written the closing record yet, and the fourth trim's was
    297 seconds old — inside the five-minute freshness window, so it passed
    for the close that had just happened.
    """
    import time as _time

    http, out = FakeHTTP(), Recorder()
    now = int(_time.time() * 1000)
    trim = piece("38.44", "437", "4.98", entry="4.8869422")
    trim["updatedTime"] = str(now - 297_000)  # the real one was this old
    http.pnl_rows = [trim]
    was = Position("long", 8304.9, 4.8869422, 40588.0)

    # The trim announces itself, which is what records its time.
    asyncio.run(bybit_watch._trim_notice(http, "NEARUSDT"))
    # The position vanishes before Bybit writes the closing record.
    http.position_pages = [[]]
    asyncio.run(bybit_watch.tick(http, {"NEARUSDT": was}, out.send, out.speak, out.send_photo))

    # No figure beats the trim's figure wearing the close's clothes.
    assert out.sent == ["💸📈NEAR"]


def test_the_close_is_reported_once_bybit_writes_it(keyed):
    """The same close, with the real record present: all five pieces."""
    http, out = FakeHTTP(), Recorder()
    trim = piece("38.44", "437", "4.98", entry="4.8869422")
    trim["updatedTime"] = str(int(trim["updatedTime"]) - 297_000)
    http.pnl_rows = [trim]
    asyncio.run(bybit_watch._trim_notice(http, "NEARUSDT"))

    closing = piece("464.39", "8304.9", "4.9482688", entry="4.8869422")
    http.pnl_rows = [closing, trim]
    http.position_pages = [[]]
    was = Position("long", 8304.9, 4.8869422, 40588.0)

    asyncio.run(bybit_watch.tick(http, {"NEARUSDT": was}, out.send, out.speak, out.send_photo))

    assert "+502.83" in out.sent[0]  # 464.39 + 38.44, both pieces
    assert "2 закрытий" in out.sent[0]


# --- the tithe button ------------------------------------------------------


def test_tithe_buttons_are_absent_without_a_profit():
    assert bybit_watch.tithe_buttons(-5.0) is None
    assert bybit_watch.tithe_buttons(0.0) is None


def test_tithe_buttons_are_absent_when_switched_off(monkeypatch):
    monkeypatch.setattr(bybit_watch, "TITHE_PCT", 0.0)

    assert bybit_watch.tithe_buttons(500.0) is None


def test_tithe_buttons_are_absent_when_the_tenth_rounds_to_nothing():
    """A one-cent win owes nothing a sheet could hold."""
    assert bybit_watch.tithe_buttons(0.01) is None


def test_tithe_amount_is_a_tenth_by_default():
    assert bybit_watch.tithe_amount(617.64) == 61.76


def test_tithe_amount_follows_the_setting(monkeypatch):
    monkeypatch.setattr(bybit_watch, "TITHE_PCT", 25.0)

    assert bybit_watch.tithe_amount(100.0) == 25.0


def test_log_tithe_writes_its_own_word_not_a_withdrawal(keyed, monkeypatch):
    """`вывод` would claim the money left Bybit. It has not."""
    http = FakeHTTP()
    http.equity_rows = [{"totalEquity": "91445.81", "totalWalletBalance": "91445.81"}]
    written: list[dict] = []

    async def _log(_http, entry):
        written.append(entry)
        return None

    monkeypatch.setattr(bybit_watch.sheets, "log_close", _log)

    said = asyncio.run(bybit_watch.log_tithe(http, 61.76))

    row = written[0]["row"]
    assert len(row) == 16
    assert row[1:3] == ["десятина", "USDT"]
    assert row[13] == 91445.81
    assert row[14] == -61.76  # always out, however the caller signed it
    assert "61.76" in said


def test_log_tithe_links_the_row_when_the_sheet_answers(keyed, monkeypatch):
    http = FakeHTTP()
    monkeypatch.setattr(bybit_watch.sheets, "JOURNAL_URL", "https://sheet/edit")
    monkeypatch.setattr(
        bybit_watch.sheets, "log_close", lambda _h, _e: _answer({"row": 31, "gid": 0})
    )

    said = asyncio.run(bybit_watch.log_tithe(http, 61.76))

    assert 'href="https://sheet/edit#gid=0&range=A31"' in said


async def _answer(value):
    return value


def test_same_position_survives_bybits_wandering_precision():
    """One ZEC position rendered its average entry four different ways.

    1326.481626, ...595, ...597, ...592 across eleven closing records.
    String equality grouped two of them and booked 73.47 of 519.14.
    """
    rows = [
        piece("37.32", "3.07", "1340.10", entry="1326.481626"),
        piece("36.15", "3.06", "1339.76", entry="1326.481626"),
        piece("72.30", "6.12", "1339.76", entry="1326.48162595"),
        piece("46.76", "4.08", "1339.41", entry="1326.48162597"),
        piece("18.45", "1.14", "1344.13", entry="1326.48162592"),
        piece("210.23", "19.16", "1321.67", entry="1309.24786535"),  # the trade before
    ]

    group = bybit_watch._same_position(rows)

    assert len(group) == 5
    assert bybit_watch.merge_closes(group)["closedPnl"] == pytest.approx(210.98)


def test_same_position_still_parts_two_nearby_positions():
    """A millionth is the width; a tenth of a percent is a different trade."""
    rows = [
        piece("1", "1", "100", entry="1326.48"),
        piece("2", "1", "100", entry="1325.0"),
    ]

    assert len(bybit_watch._same_position(rows)) == 1


def test_same_price_refuses_what_is_not_a_number():
    assert bybit_watch._same_price("1326.48", "about 1326") is False
    assert bybit_watch._same_price(None, None) is True  # both nothing, both equal


# --- quantities the exchange reads back as the number we meant -------------


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (149314.2, "149314.2"),  # %g gave "149314" — the tenth, and the loop
        (436016.2, "436016.2"),
        (36.84, "36.84"),
        (0.1, "0.1"),
        (1.0, "1"),
        (0.0, "0"),
        (0.00000001, "0.00000001"),
    ],
)
def test_qty_keeps_every_digit_the_exchange_cares_about(size, expected):
    assert bybit_watch._qty(size) == expected


# --- the exit ladder -------------------------------------------------------
#
# The first rung stands where selling its share pays for the whole trade:
# fill it and a stop-out afterwards costs nothing. Its price fixes its share
# and the other way round, so the distance is the setting and the share is
# derived.

LADDER_LOT = {"qtyStep": "0.001", "minOrderQty": "0.001", "minNotionalValue": "5"}
BTC = Position("long", 1.0, 100000.0, 100000.0, take_profit=110000.0, stop_loss=99170.92)


def test_breakeven_share_pays_for_the_stop_out(making):
    """Sell f at 1R and the rest stops out for nothing. Fees included."""
    share = bybit_watch.breakeven_share(BTC, bybit_watch._rung_price(BTC, 1))
    risk = BTC.price - (BTC.stop_loss or 0)
    price = BTC.price + risk

    def square(share: float, entry_fee: float) -> None:
        took = share * (price - BTC.price) - share * price * bybit_watch.MAKER_FEE
        lost = (1 - share) * risk + (1 - share) * (BTC.stop_loss or 0) * bybit_watch.TAKER_FEE
        assert took == pytest.approx(lost + entry_fee, rel=1e-9)

    # Unmeasured, so the entry is assumed taker — the way it is actually billed.
    square(share, BTC.price * bybit_watch.TAKER_FEE)
    # And measured, for the entry that genuinely rested in the book.
    cheap = BTC.price * bybit_watch.MAKER_FEE
    square(bybit_watch.breakeven_share(BTC, price, cheap), cheap)


def test_breakeven_share_needs_somewhere_to_measure_from(making):
    no_stop = Position("long", 1.0, 100.0, 100.0, take_profit=110.0)
    assert bybit_watch.breakeven_share(no_stop, 105.0) == 0.0
    assert bybit_watch.breakeven_share(BTC, 0.0) == 0.0
    # A rung at the stop itself, and one at the entry: neither is a fraction.
    assert bybit_watch.breakeven_share(BTC, BTC.stop_loss or 0.0) == 0.0
    assert bybit_watch.breakeven_share(BTC, BTC.price) == 0.0
    assert bybit_watch.breakeven_share(replace(BTC, price=0.0), 105.0) == 0.0


def test_ladder_shares_add_up_to_the_whole_position(making):
    rungs = bybit_watch.ladder_rungs(BTC, LADDER_LOT)

    assert [price for price, _ in rungs] == pytest.approx(
        [100829.08, 101658.16, 102487.24, 103316.32, 110000.0], abs=0.01
    )
    assert sum(qty for _, qty in rungs) == pytest.approx(BTC.size)
    # Bigger than it used to be: the entry is now budgeted at taker, which
    # is what the exchange charges, so the rung has more to pay for.
    assert rungs[0][1] / BTC.size == pytest.approx(0.554, abs=0.001)


def test_the_ladder_strands_no_lot_step_above_the_take(making):
    """The tail carries the rounding, so the exits cover the whole position.

    0.554 + 0.111 x 3 leaves 1.0 - 0.887, which binary renders as
    0.11299999999999999 — floored, a whole step of the position would have
    had no exit order at all.
    """
    rungs = bybit_watch.ladder_rungs(BTC, LADDER_LOT)

    assert sum(qty for _, qty in rungs) == pytest.approx(BTC.size, abs=1e-9)
    assert rungs[-1][1] == pytest.approx(0.113, abs=1e-9)


def test_ladder_mirrors_for_a_short(making):
    short = Position("short", 10.0, 100.0, 1000.0, take_profit=80.0, stop_loss=104.0)

    rungs = bybit_watch.ladder_rungs(short, {"qtyStep": "0.01", "minOrderQty": "0.01"})

    assert [price for price, _ in rungs] == pytest.approx([96.0, 92.0, 88.0, 84.0, 80.0])
    # Every rung floors to the lot step, so up to one step stays in the
    # position rather than being sold above the take.
    assert short.size - sum(qty for _, qty in rungs) < 0.01


def test_ladder_drops_a_rung_that_crowds_the_take(making):
    """ZEC's take sat at 3.19R; the 4R rung stood half a percent short of it."""
    zec = Position("long", 36.84, 1326.48162595, 48867.58, take_profit=1403.65, stop_loss=1302.27)

    rungs = bybit_watch.ladder_rungs(zec, {"qtyStep": "0.01", "minOrderQty": "0.01"})

    assert [round(price, 2) for price, _ in rungs] == [1350.69, 1374.90, 1403.65]
    assert sum(qty for _, qty in rungs) == pytest.approx(zec.size)


def test_ladder_stands_down_without_a_stop(making):
    """No stop, no R, no rungs — the caller keeps the single limit."""
    assert bybit_watch.ladder_rungs(TAKEN, LADDER_LOT) == []


def test_ladder_stands_down_without_a_take_or_a_lot_step(making):
    no_take = Position("long", 1.0, 100.0, 100.0, stop_loss=99.0)
    assert bybit_watch.ladder_rungs(no_take, LADDER_LOT) == []
    assert bybit_watch.ladder_rungs(BTC, {"qtyStep": "0"}) == []


def test_ladder_is_off_when_maker_takes_are(keyed):
    assert bybit_watch.ladder_rungs(BTC, LADDER_LOT) == []


def test_ladder_drops_a_rung_the_exchange_would_refuse(making):
    """A tenth of a tiny position is below the minimum; its share goes up."""
    small = Position("long", 0.004, 100.0, 0.4, take_profit=110.0, stop_loss=99.0)

    rungs = bybit_watch.ladder_rungs(
        small, {"qtyStep": "0.001", "minOrderQty": "0.001", "minNotionalValue": "0.2"}
    )

    assert all(qty * price >= 0.2 for price, qty in rungs)
    assert sum(qty for _, qty in rungs) <= small.size


def test_ladder_without_a_breakeven_rung(making, monkeypatch):
    monkeypatch.setattr(bybit_watch, "TP_FREE", 0.0)

    rungs = bybit_watch.ladder_rungs(BTC, LADDER_LOT)

    assert [round(price, 2) for price, _ in rungs][0] == 101658.16
    assert sum(qty for _, qty in rungs) == pytest.approx(BTC.size)


def test_ladder_of_the_take_alone(making, monkeypatch):
    monkeypatch.setattr(bybit_watch, "TP_FREE", 0.0)
    monkeypatch.setattr(bybit_watch, "TP_LADDER", ())

    rungs = bybit_watch.ladder_rungs(BTC, LADDER_LOT)

    assert rungs == [(110000.0, 1.0)]


def test_floor_step_leaves_no_float_dust():
    assert bybit_watch._floor_step(0.3, 0.1) == 0.3
    assert bybit_watch._floor_step(1.26, 0.01) == 1.26
    assert bybit_watch._floor_step(1.269, 0.01) == 1.26


LADDERED = Position("long", 2.0, 100.0, 200.0, take_profit=110.0, stop_loss=99.0)
LOT_PAGE = {"list": [{"lotSizeFilter": {"qtyStep": "0.01", "minOrderQty": "0.01"}}]}


def test_tp_maker_stands_the_whole_ladder(making):
    http, out = ClosingHTTP(), Recorder()
    http.instrument_pages = [LOT_PAGE, LOT_PAGE]

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": LADDERED}, out.send, out.speak))

    placed = [o for o in http.orders if o.get("orderType") == "Limit"]
    assert [o["price"] for o in placed] == ["101", "102", "103", "104", "110"]
    # R is 1 here, so the breakeven rung stands at 101 and takes 55.5% —
    # floored to the lot step, 1.09 of 2.
    assert placed[0]["qty"] == "1.09"
    assert sum(float(o["qty"]) for o in placed) == pytest.approx(2.0, abs=0.01)
    assert out.sent[0] == ("🎯 CL: 101×55% · 102×11% · 103×11% · 104×11% · 110×12% (maker)")


def test_tp_maker_leaves_a_standing_ladder_alone(making):
    http, out = ClosingHTTP(), Recorder()
    http.instrument_pages = [LOT_PAGE, LOT_PAGE]
    laddered = replace(LADDERED, maker_exit=True)
    rungs = bybit_watch.ladder_rungs(laddered, LOT_PAGE["list"][0]["lotSizeFilter"])
    http.order_rows = [
        exit_row(order_id=f"e{n}", price=f"{price:g}", qty=f"{qty:g}")
        for n, (price, qty) in enumerate(rungs)
    ]

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": laddered}, out.send, out.speak))

    assert http.orders == []
    assert out.sent == []


def test_tp_maker_rebuilds_the_ladder_after_a_trim(making):
    http, out = ClosingHTTP(), Recorder()
    http.instrument_pages = [LOT_PAGE, LOT_PAGE]
    http.order_rows = [exit_row(order_id="e1", price="110", qty="2")]
    http.position_pages = [[row(symbol="CLUSDT", size="1")]]
    trimmed = replace(LADDERED, size=1.0, value=100.0, maker_exit=True)

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": trimmed}, out.send, out.speak))

    # Nothing is cancelled and nothing is re-placed: the standing rung is
    # amended down to what is left of the position.
    assert [o.get("orderId") for o in http.orders] == ["e1"]
    assert float(http.orders[0]["qty"]) == pytest.approx(1.0, abs=0.01)
    assert out.sent[0].endswith("(resized)")


# --- the breakeven rung must pay for the entry that really happened -------
#
# 16.10.2026, HYPE. The rung filled at 81.42 as designed, nothing was
# dragged, and the stop still cost 3.16$. The share was right for the
# formula and the formula was wrong: it budgeted a maker entry at 0.02%
# while the exchange had charged taker at 0.055% on all 106.19 units.
# Over seven days 72 of 74 entries paid taker.

HYPE_SHORT = Position("short", 106.19, 81.5537043, 8661.0, take_profit=80.105, stop_loss=81.687)


def test_entry_cost_reports_what_the_fill_really_charged(keyed):
    http = FakeHTTP()
    http.trade_rows = [{"execFee": "0.3"}, {"execFee": "0.1"}]
    pos = Position("long", 10.0, 100.0, 1000.0, created_ms=reachable_ms())

    assert asyncio.run(bybit_watch._entry_cost(http, "CLUSDT", pos)) == pytest.approx(0.04)


def test_entry_cost_is_zero_when_the_exchange_will_not_say(keyed):
    """Unknown means "assume taker" — the answer that cannot undersize the rung."""

    class Mute(FakeHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("no answer")

    pos = Position("long", 10.0, 100.0, 1000.0, created_ms=reachable_ms())

    assert asyncio.run(bybit_watch._entry_cost(Mute(), "CLUSDT", pos)) == 0.0


def test_the_ladder_sizes_its_rung_from_the_measured_entry(making):
    """A genuinely maker entry earns a smaller breakeven slice than taker."""
    cheap = bybit_watch.ladder_rungs(BTC, LADDER_LOT, 0.0, BTC.price * bybit_watch.MAKER_FEE)
    assumed = bybit_watch.ladder_rungs(BTC, LADDER_LOT)

    assert cheap[0][1] < assumed[0][1]
    assert cheap[0][1] / BTC.size == pytest.approx(0.533, abs=0.001)


def test_breakeven_assumes_a_taker_entry_when_it_cannot_measure():
    """Maker was the optimistic guess; taker is the one that does not lose."""
    share = bybit_watch.breakeven_share(HYPE_SHORT, 81.42)

    assert share == pytest.approx(0.7546, abs=0.0005)


def test_breakeven_rung_leaves_a_stop_out_square():
    """The whole promise: sell this much here, and the stop costs nothing."""
    share = bybit_watch.breakeven_share(HYPE_SHORT, 81.42)
    sell = HYPE_SHORT.size * share
    keep = HYPE_SHORT.size - sell
    entry, stop, rung = HYPE_SHORT.price, 81.687, 81.42

    net = (
        (entry - rung) * sell  # the rung's gain
        - sell * rung * bybit_watch.MAKER_FEE  # it rests, so maker
        + (entry - stop) * keep  # the stop's loss
        - keep * stop * bybit_watch.TAKER_FEE  # it fires at market
        - HYPE_SHORT.size * entry * bybit_watch.TAKER_FEE  # the entry, as billed
    )

    assert net == pytest.approx(0.0, abs=0.01)


def test_breakeven_uses_the_entry_fee_it_is_given():
    """A genuinely maker entry needs a smaller slice to pay for itself."""
    measured = HYPE_SHORT.price * bybit_watch.MAKER_FEE
    cheap = bybit_watch.breakeven_share(HYPE_SHORT, 81.42, measured)
    assumed = bybit_watch.breakeven_share(HYPE_SHORT, 81.42)

    assert cheap < assumed
    assert cheap == pytest.approx(0.658, abs=0.0005)


def test_beyond_says_no_without_a_take_or_a_stop():
    assert bybit_watch._beyond(Position("long", 1.0, 100.0, 100.0), 105.0) is False
    no_stop = Position("long", 1.0, 100.0, 100.0, take_profit=110.0)
    assert bybit_watch._beyond(no_stop, 105.0) is False


def test_ladder_drops_a_tail_the_exchange_would_refuse(making, monkeypatch):
    """When the rungs take it all, there is no tail worth an order."""
    monkeypatch.setattr(bybit_watch, "TP_LADDER", ())
    monkeypatch.setattr(bybit_watch, "TP_FREE", 0.5)
    tiny = Position("long", 0.02, 100.0, 2.0, take_profit=110.0, stop_loss=99.0)

    rungs = bybit_watch.ladder_rungs(
        tiny, {"qtyStep": "0.01", "minOrderQty": "0.01", "minNotionalValue": "1000"}
    )

    assert rungs == []


# --- the tick the exchange actually keeps ----------------------------------


def test_rungs_land_on_the_instrument_tick(making):
    """89.7622 on a tick of 0.01 comes back 89.77, and never matched again."""
    hype = Position("long", 253.26, 89.1660969, 22581.0, take_profit=90.17, stop_loss=88.57)
    lot = {"qtyStep": "0.01", "minOrderQty": "0.01", "minNotionalValue": "5"}

    rungs = bybit_watch.ladder_rungs(hype, lot, tick=0.01)

    assert [price for price, _ in rungs] == [89.77, 90.17]
    assert sum(qty for _, qty in rungs) == pytest.approx(hype.size, abs=0.01)


def test_the_tick_rounds_away_from_the_position():
    assert bybit_watch._on_tick(89.7621938, 0.0, True) == 89.7621938
    # A long sells its rungs, so up; a short buys them, so down.
    assert bybit_watch._on_tick(89.7621938, 0.01, True) == 89.77
    assert bybit_watch._on_tick(89.7621938, 0.01, False) == 89.76
    assert bybit_watch._on_tick(89.77, 0.01, True) == 89.77


# --- RISK_PCT as a ceiling -------------------------------------------------
#
# Coverage cannot see these: both are ternaries, and a ternary is not a
# branch arc. Named tests or nothing.


def test_under_the_cap_is_not_worth_a_warning(monkeypatch):
    """Risking less than the most you allow yourself is the plan working."""
    monkeypatch.setattr(bybit_watch, "RISK_GROW", False)
    # 1 USDT of risk on 1000 USDT is 0.1%, far under the 0.5% figure.
    assert bybit_watch.trade_warnings(WITH_STOP, 1000.0) == []


def test_over_the_cap_still_is(monkeypatch):
    monkeypatch.setattr(bybit_watch, "RISK_GROW", False)
    # 1 USDT on 100 USDT is 1%, double the figure.
    assert bybit_watch.trade_warnings(WITH_STOP, 100.0) == ["⚠️ risk 1.00% depo, cap 0.5%"]


def test_under_the_target_still_warns_when_the_sizer_may_grow():
    """The default calls it a target, and misses it in both directions."""
    assert bybit_watch.trade_warnings(WITH_STOP, 1000.0) == ["⚠️ risk 0.10% depo, target 0.5%"]


# --- the ladder is the bot's suggestion, not its decision ------------------


def test_a_ladder_that_still_covers_the_position_is_left_alone(making):
    """A rung dragged to a better price used to be put back within a second."""
    laddered = replace(LADDERED, maker_exit=True)
    moved = [
        exit_row(order_id="e0", price="105", qty="1.02"),  # dragged up by hand
        exit_row(order_id="e1", price="110", qty="0.98"),
    ]

    assert bybit_watch.ladder_covers(laddered, moved, 0.01) is True


def test_a_ladder_short_of_the_position_is_rebuilt(making):
    """A trim or a fill leaves the exits covering less than there is."""
    laddered = replace(LADDERED, maker_exit=True)
    half = [exit_row(order_id="e0", price="110", qty="1")]

    assert bybit_watch.ladder_covers(laddered, half, 0.01) is False


# --- a rebuild must never be able to execute -------------------------------
#
# 11.10.2026, GALA. A rung dragged to the price filled at 17:41:37. The
# position had been read a moment earlier, the exits a moment later, so the
# ladder looked short by exactly what had filled. The rebuild cancelled the
# two rungs that covered the remainder exactly and posted the whole position
# at the take, 0.002442, which the price had passed an hour before. A limit
# below the market does not rest: it crossed the book, filled at 0.0024643,
# and the trade closed in full. The next rung earned 110017.


def test_no_rebuild_while_the_size_is_stale(making):
    """A fill between the two reads is not a broken ladder."""
    http, out = ClosingHTTP(), Recorder()
    http.instrument_pages = [LOT_PAGE, LOT_PAGE]
    # The exchange has half of it left; the snapshot still carries the whole.
    http.position_pages = [[row(symbol="CLUSDT", size="1")]]
    http.order_rows = [exit_row(order_id="e1", price="110", qty="1")]
    stale = replace(LADDERED, maker_exit=True)

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": stale}, out.send, out.speak))

    assert http.orders == []
    assert out.sent == []


def test_an_unreadable_size_is_not_zero(making):
    """A caller about to cancel live orders must not act on a guess."""

    class Mute(ClosingHTTP):
        async def get(self, url, headers=None, timeout=None):
            raise OSError("no answer")

    assert asyncio.run(bybit_watch._position_size(Mute(), "CLUSDT")) is None


def test_a_size_of_zero_for_a_symbol_that_is_gone(making):
    """Rows for other symbols are not this one's size."""
    http = ClosingHTTP()
    http.position_pages = [[row(symbol="OPUSDT", size="7")]]

    assert asyncio.run(bybit_watch._position_size(http, "CLUSDT")) == 0.0


def test_a_rung_is_posted_post_only(making):
    """A maker exit that would cross the book is refused, not filled."""
    http, out = ClosingHTTP(), Recorder()

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": TAKEN}, out.send, out.speak))

    placed = [o for o in http.orders if o.get("orderType") == "Limit"]
    assert [o["timeInForce"] for o in placed] == ["PostOnly"]


def test_reshare_needs_a_lot_step_and_a_price(making):
    assert bybit_watch.reshare_rungs(LADDERED, [], LOT_PAGE["list"][0]["lotSizeFilter"]) == []
    assert bybit_watch.reshare_rungs(LADDERED, [105.0], {"qtyStep": "0"}) == []


def test_reshare_drops_a_rung_the_exchange_would_refuse(making):
    """A share too thin to stand goes to the one that carries the rest."""
    lot = {"qtyStep": "0.01", "minOrderQty": "1"}
    rungs = bybit_watch.reshare_rungs(LADDERED, [101.0, 105.0, 110.0], lot)

    # The breakeven rung clears the minimum; the even split behind it and the
    # remainder do not, and a rung the exchange would refuse is not sent. The
    # same bargain ladder_rungs has always made — part of the position is left
    # to the stop rather than covered by an order that cannot exist.
    assert rungs == [(101.0, 1.09)]


def test_reshare_drops_a_tail_below_the_minimum(making):
    """Nothing is left standing when even the remainder is dust."""
    tiny = replace(LADDERED, size=0.5)
    lot = {"qtyStep": "0.01", "minOrderQty": "1"}

    assert bybit_watch.reshare_rungs(tiny, [101.0, 110.0], lot) == []


def test_a_rung_already_the_right_size_is_left_alone(making):
    """A resize that changes nothing sends nothing to the exchange."""
    http, out = ClosingHTTP(), Recorder()
    http.instrument_pages = [LOT_PAGE, LOT_PAGE]
    http.position_pages = [[row(symbol="CLUSDT", size="2")]]
    laddered = replace(LADDERED, maker_exit=True)
    # The near rung already carries exactly its share; the far one does not,
    # so the ladder is short and the resize runs.
    http.order_rows = [
        exit_row(order_id="right", price="107.5", qty="0.26"),
        exit_row(order_id="wrong", price="123.75", qty="0.5"),
    ]

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": laddered}, out.send, out.speak))

    touched = [o.get("orderId") for o in http.orders]
    assert touched == ["wrong"]


def test_resize_says_nothing_when_it_cannot_size(making):
    """No lot rules, no quantities, no orders and no message."""
    http, out = ClosingHTTP(), Recorder()
    laddered = replace(LADDERED, maker_exit=True)

    asyncio.run(
        bybit_watch._resize_rungs(
            http, "CLUSDT", laddered, [exit_row()], {"qtyStep": "0"}, 0.0, out.send
        )
    )

    assert http.orders == []
    assert out.sent == []


def test_a_dragged_rung_survives_the_position_growing(making):
    """16.10.2026, HYPE. One entry order filled in six pieces.

    Every piece left the ladder short of the position, the rule said
    rebuild, and six times the rungs were cancelled and re-posted at
    computed prices — six times the places they had been dragged to were
    lost. The prices are the trader's; only the quantities have to add up.
    """
    http, out = ClosingHTTP(), Recorder()
    http.instrument_pages = [LOT_PAGE, LOT_PAGE]
    http.position_pages = [[row(symbol="CLUSDT", size="2")]]
    # Nowhere near where the bot would compute them: dragged by hand.
    http.order_rows = [
        exit_row(order_id="e1", price="107.5", qty="0.4"),
        exit_row(order_id="e2", price="123.75", qty="0.4"),
    ]
    laddered = replace(LADDERED, maker_exit=True)

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": laddered}, out.send, out.speak))

    assert [o for o in http.orders if o.get("orderType") == "Limit"] == []
    assert [o for o in http.orders if set(o) == {"category", "symbol", "orderId"}] == []
    amended = {o["orderId"]: o["qty"] for o in http.orders}
    assert sorted(amended) == ["e1", "e2"]
    assert sum(float(q) for q in amended.values()) == pytest.approx(2.0, abs=0.001)
    # 13%, not the 55% a rung at 1R would need: dragged out to 7.5R it pays
    # for the whole trade with far less, and the share follows the price the
    # rung really has.
    assert out.sent[0] == "🎯 CL: 107.5×13% · 123.75×87% (resized)"


def test_one_refused_amend_does_not_cost_the_others(making, monkeypatch):
    """A rung the exchange will not resize costs only itself.

    Nothing is cancelled on this path, so a refusal leaves that rung at the
    size it already had rather than leaving the position uncovered.
    """
    http, out = ClosingHTTP(), Recorder()
    http.instrument_pages = [LOT_PAGE, LOT_PAGE]
    http.position_pages = [[row(symbol="CLUSDT", size="2")]]
    http.order_rows = [
        exit_row(order_id="e1", price="101", qty="0.3"),
        exit_row(order_id="e2", price="105", qty="0.3"),
        exit_row(order_id="e3", price="110", qty="0.3"),
    ]
    laddered = replace(LADDERED, maker_exit=True)
    amends = {"n": 0}
    real = bybit_watch._post

    async def _second_one_refused(http_, path, params):
        if path == "/v5/order/amend":
            amends["n"] += 1
            if amends["n"] == 2:
                raise RuntimeError("bybit: 110079 order would take")
        return await real(http_, path, params)

    monkeypatch.setattr(bybit_watch, "_post", _second_one_refused)

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": laddered}, out.send, out.speak))

    amended = [o.get("orderId") for o in http.orders if "qty" in o and "price" not in o]
    assert amended == ["e1", "e3"]  # three asked, the middle one refused
    assert out.sent[0].startswith("🎯 CL:")
    assert "would not resize" in out.sent[0]


def test_no_take_means_no_fallback_rung(making):
    """A limit at price 0 is not an exit, so it is not asked for."""
    http, out = ClosingHTTP(), Recorder()
    takeless = Position("long", 2.0, 100.0, 200.0, maker_exit=True)

    asyncio.run(bybit_watch._repost_take(http, "CLUSDT", takeless, [], out.send, out.speak))

    assert [o for o in http.orders if o.get("orderType") == "Limit"] == []
    assert out.sent == []


def test_a_rebuild_that_changes_nothing_is_not_repeated(making):
    """Rebuilding into the same shortfall twice is a loop, not a repair.

    Five BTC rungs were cancelled and re-posted every eleven seconds for as
    long as the position stood, which is why none of them could be moved.
    """
    out = Recorder()
    laddered = replace(LADDERED, maker_exit=True)

    def fresh():
        http = ClosingHTTP()
        http.instrument_pages = [LOT_PAGE, LOT_PAGE]
        http.position_pages = [[row(symbol="CLUSDT", size="2")]]
        http.order_rows = [exit_row(order_id="e1", price="110", qty="1")]
        return http

    first, second = fresh(), fresh()
    asyncio.run(bybit_watch.tp_maker(first, {"CLUSDT": laddered}, out.send, out.speak))
    bybit_watch._tp_cooldown.clear()
    asyncio.run(bybit_watch.tp_maker(second, {"CLUSDT": laddered}, out.send, out.speak))

    assert first.orders != []
    assert second.orders == []


def test_a_hand_that_cancels_the_exits_gets_the_ladder_back(making):
    """The documented escape hatch: cancel them for the computed prices."""
    out = Recorder()
    laddered = replace(LADDERED, maker_exit=True)

    def fresh(exits):
        http = ClosingHTTP()
        http.instrument_pages = [LOT_PAGE, LOT_PAGE]
        http.position_pages = [[row(symbol="CLUSDT", size="2")]]
        http.order_rows = exits
        return http

    short = [exit_row(order_id="e1", price="110", qty="1")]
    first, second = fresh(short), fresh([exit_row(order_id="e2", price="110", qty="0.5")])
    asyncio.run(bybit_watch.tp_maker(first, {"CLUSDT": laddered}, out.send, out.speak))
    bybit_watch._tp_cooldown.clear()
    asyncio.run(bybit_watch.tp_maker(second, {"CLUSDT": laddered}, out.send, out.speak))

    assert second.orders != []


def test_coverage_forgives_a_lot_step_in_binary(making):
    """12.10.2026, BTC. Exits of 0.139 against a position of 0.14 are one
    lot step apart, which this is written to forgive. In float the gap is
    0.0010000000000000009, which is more than 0.001 by 8.7e-19, so the
    ladder was rebuilt every eleven seconds — cancelling all five rungs and
    posting them again, so no rung could be dragged anywhere.
    """
    position = Position("long", 0.14, 82759.3, 11586.0, take_profit=84293.7, stop_loss=82594.1)
    standing = [
        exit_row(order_id="e0", price="83089.7", qty="0.034"),
        exit_row(order_id="e1", price="83254.9", qty="0.034"),
        exit_row(order_id="e2", price="83420.1", qty="0.034"),
        exit_row(order_id="e3", price="84293.7", qty="0.037"),
    ]

    assert bybit_watch.ladder_covers(position, standing, 0.001) is True


def test_a_ladder_two_steps_short_is_still_rebuilt(making):
    """The slack is one step, not "whatever float says"."""
    position = Position("long", 0.14, 82759.3, 11586.0, take_profit=84293.7, stop_loss=82594.1)
    standing = [exit_row(order_id="e0", price="84293.7", qty="0.138")]

    assert bybit_watch.ladder_covers(position, standing, 0.001) is False


def test_coverage_forgives_a_lot_step(making):
    laddered = replace(LADDERED, maker_exit=True)
    dusty = [exit_row(order_id="e0", price="110", qty="1.995")]

    assert bybit_watch.ladder_covers(laddered, dusty, 0.01) is True


def test_tp_maker_does_not_touch_a_hand_moved_ladder(making):
    http, out = ClosingHTTP(), Recorder()
    http.instrument_pages = [LOT_PAGE, LOT_PAGE]
    laddered = replace(LADDERED, maker_exit=True)
    http.order_rows = [
        exit_row(order_id="e0", price="105", qty="1.02"),
        exit_row(order_id="e1", price="110", qty="0.98"),
    ]

    asyncio.run(bybit_watch.tp_maker(http, {"CLUSDT": laddered}, out.send, out.speak))

    assert http.orders == []
    assert out.sent == []


# --- a button eats the far end of the ladder -------------------------------
#
# Rebuilding after a partial close shrinks every rung in proportion,
# including the breakeven one — which is the rung the ladder exists for.


def _laddered_http(*rungs):
    """A fake with a position and the exits standing against it."""
    http = part_http()
    http.order_rows = [
        exit_row(order_id=f"e{n}", symbol="CLUSDT", price=f"{price:g}", qty=f"{qty:g}")
        for n, (price, qty) in enumerate(rungs)
    ]
    return http


def test_a_button_takes_its_share_off_the_far_rung(keyed):
    http = _laddered_http((103.0, 1.0), (110.0, 1.0))

    asyncio.run(bybit_watch.shave_ladder(http, "CLUSDT", "long", 0.4))

    amended = [o for o in http.orders if "qty" in o and "price" not in o]
    assert amended == [{"category": "linear", "symbol": "CLUSDT", "orderId": "e1", "qty": "0.6"}]


def test_a_short_eats_from_the_bottom(keyed):
    """A short's rungs buy below the entry, so the furthest is the lowest."""
    http = _laddered_http((90.0, 1.0), (97.0, 1.0))

    asyncio.run(bybit_watch.shave_ladder(http, "CLUSDT", "short", 0.4))

    amended = [o for o in http.orders if "qty" in o and "price" not in o]
    assert amended == [{"category": "linear", "symbol": "CLUSDT", "orderId": "e0", "qty": "0.6"}]


def test_a_cut_bigger_than_the_far_rung_eats_downwards(keyed):
    http = _laddered_http((103.0, 1.0), (110.0, 0.4))

    asyncio.run(bybit_watch.shave_ladder(http, "CLUSDT", "long", 0.9))

    cancelled = [o for o in http.orders if set(o) == {"category", "symbol", "orderId"}]
    amended = [o for o in http.orders if "qty" in o and "price" not in o]
    assert [o["orderId"] for o in cancelled] == ["e1"]  # the far one goes entirely
    assert amended == [{"category": "linear", "symbol": "CLUSDT", "orderId": "e0", "qty": "0.5"}]


def test_shaving_an_empty_ladder_does_nothing(keyed):
    http = _laddered_http()

    asyncio.run(bybit_watch.shave_ladder(http, "CLUSDT", "long", 0.4))

    assert http.orders == []


def test_a_refused_shave_is_logged_and_swallowed(keyed, caplog):
    """The position is already smaller; an uncut ladder is the next rebuild's."""
    http = _laddered_http((103.0, 1.0))
    http.refuse_order = True

    with caplog.at_level("ERROR", logger="relay.bybit"):
        asyncio.run(bybit_watch.shave_ladder(http, "CLUSDT", "long", 0.4))

    assert "could not shave the ladder" in caplog.text


def _closing_http():
    """A FakeHTTP with one closed FARTCOIN long on the books."""
    http = FakeHTTP()
    http.position_pages = [[]]
    http.pnl_rows = [closed() | {"orderId": "o1"}]
    http.equity_rows = [{"totalEquity": "10000"}]
    http.history_rows = [{"createType": "CreateByUser", "stopOrderType": ""}]
    http.kline_rows = KLINES  # so the bot's own chart really draws
    return http


def test_tick_close_journals_the_chart_the_trade_was_read_on(keyed, monkeypatch):
    """The user's own TradingView pane goes in the row, not the drawn one."""
    http, out = _closing_http(), Recorder()
    journaled = []

    async def _journaled(_http, entry):
        journaled.append(entry)
        return {"ok": True, "row": 42, "gid": 7}

    pane = _pane()

    async def _shot(_http, symbol):
        return pane, ""

    monkeypatch.setattr(bybit_watch.sheets, "log_close", _journaled)
    monkeypatch.setattr(bybit_watch.tv_shot, "shot", _shot)
    monkeypatch.setattr(bybit_watch.tv_shot, "take", lambda symbol: None)

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": LONG}, out.send, out.speak, out.send_photo))

    assert base64.b64decode(journaled[0]["png"]) == pane
    assert "png_entry" not in journaled[0]
    # And the chat gets the same pane: the drawing is the backup everywhere.
    assert out.photo_bytes == [pane]


def test_tick_close_keeps_the_drawn_chart_and_says_why(keyed, monkeypatch):
    """A shot that did not happen costs the picture and earns a reason."""
    http, out = _closing_http(), Recorder()
    journaled = []

    async def _journaled(_http, entry):
        journaled.append(entry)
        return None

    async def _shot(_http, symbol):
        return None, "the TradingView profile is signed out"

    monkeypatch.setattr(bybit_watch.sheets, "log_close", _journaled)
    monkeypatch.setattr(bybit_watch.tv_shot, "shot", _shot)
    monkeypatch.setattr(bybit_watch.tv_shot, "take", lambda symbol: None)

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": LONG}, out.send, out.speak, out.send_photo))

    # The row still gets a picture — the bot's own, exactly as before.
    assert base64.b64decode(journaled[0]["png"]).startswith(b"\x89PNG")
    assert out.photos[0].endswith("\n📷 the TradingView profile is signed out")


def test_tick_close_attaches_the_frame_kept_since_the_entry(keyed, monkeypatch):
    http, out = _closing_http(), Recorder()
    journaled = []
    taken = []

    async def _journaled(_http, entry):
        journaled.append(entry)
        return {"ok": True, "row": 42, "gid": 7}

    async def _shot(_http, symbol):
        return _pane(), ""

    def _take(symbol):
        taken.append(symbol)
        return b"ENTRYPNG"

    monkeypatch.setattr(bybit_watch.sheets, "log_close", _journaled)
    monkeypatch.setattr(bybit_watch.tv_shot, "shot", _shot)
    monkeypatch.setattr(bybit_watch.tv_shot, "take", _take)

    asyncio.run(bybit_watch.tick(http, {"FARTCOINUSDT": LONG}, out.send, out.speak, out.send_photo))

    assert taken == ["FARTCOINUSDT"]
    assert base64.b64decode(journaled[0]["png_entry"]) == b"ENTRYPNG"


def test_tick_entry_notice_carries_the_layouts_own_pane(keyed, monkeypatch):
    """The picture the trade was read on, not the bot's drawing of it."""
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row()]]
    kept = []
    pane = b"\x89PNG the layout"

    async def _shot(_http, symbol):
        return pane, ""

    def _keep(symbol, png):
        kept.append((symbol, png))
        return ""

    monkeypatch.setattr(bybit_watch.tv_shot, "enabled", lambda: True)
    monkeypatch.setattr(bybit_watch.tv_shot, "shot", _shot)
    monkeypatch.setattr(bybit_watch.tv_shot, "keep", _keep)

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert out.photo_bytes == [pane]
    # And the same frame waits for the close: one trip of the layout, not two.
    assert kept == [("FARTCOINUSDT", pane)]


def test_tick_entry_says_when_the_pane_could_not_be_kept(keyed, monkeypatch):
    """The notice has its picture; the close will not. Say so now."""
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row()]]

    async def _shot(_http, symbol):
        return _pane(), ""

    monkeypatch.setattr(bybit_watch.tv_shot, "enabled", lambda: True)
    monkeypatch.setattr(bybit_watch.tv_shot, "shot", _shot)
    monkeypatch.setattr(
        bybit_watch.tv_shot, "keep", lambda symbol, png: "the entry frame could not be saved"
    )

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    said = "\n".join(out.photos + out.sent)
    assert "📷 the entry frame could not be saved" in said


def test_tick_entry_says_why_the_layout_gave_nothing(keyed, monkeypatch):
    """A downgrade to the bot's drawing is announced, never silent."""
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row()]]

    async def _shot(_http, symbol):
        return None, "the TradingView profile is signed out"

    monkeypatch.setattr(bybit_watch.tv_shot, "enabled", lambda: True)
    monkeypatch.setattr(bybit_watch.tv_shot, "shot", _shot)
    monkeypatch.setattr(
        bybit_watch.tv_shot, "keep", lambda symbol, png: pytest.fail("nothing to keep")
    )

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    said = "\n".join(out.photos + out.sent)
    assert "📷 the TradingView profile is signed out" in said
    # And the notice itself went out regardless — a missing picture has
    # never been worth a missing entry.
    assert out.sent or out.photo_bytes


def test_tick_entry_shoots_nothing_when_the_feature_is_off(keyed, monkeypatch):
    http, out = FakeHTTP(), Recorder()
    http.position_pages = [[row()]]

    async def _never(_http, symbol):
        raise AssertionError("the capture must not be asked for")

    monkeypatch.setattr(bybit_watch.tv_shot, "enabled", lambda: False)
    monkeypatch.setattr(bybit_watch.tv_shot, "shot", _never)

    asyncio.run(bybit_watch.tick(http, {}, out.send, out.speak, out.send_photo))

    assert out.sent or out.photos
