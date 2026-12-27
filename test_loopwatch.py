"""What the loop watchdog must report, and what it must keep quiet about."""

import asyncio
import logging

import pytest

import loopwatch


class Clock:
    """A hand-wound monotonic clock, so lateness needs no real waiting."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def tick(self, seconds: float) -> None:
        self.now += seconds


def sleeper(clock: Clock, rounds: int, *takes: float):
    """A sleep that advances the clock by `takes`, then ends the watch."""
    spent = list(takes)

    async def sleep(_):
        if not spent:
            raise asyncio.CancelledError
        clock.tick(spent.pop(0))

    assert rounds == len(takes)
    return sleep


def run(clock: Clock, sleep, tick=0.5, late=1.0) -> None:
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loopwatch.watch(tick=tick, late=late, now=clock, sleep=sleep))


def test_a_sleep_that_comes_back_late_is_reported(caplog):
    """27.12.2026: a stalled loop was the one thing nothing could report."""
    clock = Clock()

    with caplog.at_level(logging.WARNING, logger="relay.loop"):
        run(clock, sleeper(clock, 1, 4.5))

    assert "event loop 4.0s late on a 0.5s sleep" in caplog.text


def test_a_sleep_that_comes_back_on_time_says_nothing(caplog):
    clock = Clock()

    with caplog.at_level(logging.WARNING, logger="relay.loop"):
        run(clock, sleeper(clock, 2, 0.5, 0.6))

    assert caplog.text == ""


def test_lateness_just_short_of_the_limit_stays_quiet(caplog):
    """The limit is a line to cross, not one to reach."""
    clock = Clock()

    with caplog.at_level(logging.WARNING, logger="relay.loop"):
        run(clock, sleeper(clock, 1, 1.4))

    assert caplog.text == ""
