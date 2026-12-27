"""A watchdog on the event loop, so a stall leaves a trace of its own.

On 27.12.2026 every watcher timed out in bursts of two to four, a few
times a minute, for hours. The network was not at fault and this was
measured, not assumed: a second client in the same container, on the same
proxy, answered 200 of 200 handshakes and ran five minutes of polling
without one failure, while the relay beside it failed fourteen times. The
resolver answered 360 of 360 lookups. A stack dump of the live process
showed the loop idle in epoll, which rules out a blocked loop — but only
for the six seconds the dumps covered.

So this leaves a record for every tick instead. A sleep of a known length
that comes back late says the loop had no time for it, and the lateness
says how much. The line is a warning, not an error: a slow loop is a
symptom to read in the log, and the error channel has enough to carry.

    LOOP_TICK_SEC=0.5   # how long the watchdog sleeps each round
    LOOP_LATE_SEC=1.0   # lateness worth a line in the log
"""

import asyncio
import logging
import os
import time

from dotenv import load_dotenv

# relay.py imports this module before its own load_dotenv, same as speaker.
load_dotenv("bipboop")

log = logging.getLogger("relay.loop")

TICK_SEC = float(os.getenv("LOOP_TICK_SEC", "0.5"))
LATE_SEC = float(os.getenv("LOOP_LATE_SEC", "1.0"))


async def watch(
    tick: float = TICK_SEC,
    late: float = LATE_SEC,
    now=time.monotonic,
    sleep=asyncio.sleep,
) -> None:
    """Sleep a known time, and report how much longer it really took."""
    while True:
        started = now()
        await sleep(tick)
        overdue = now() - started - tick
        if overdue >= late:
            log.warning("event loop %.1fs late on a %.1fs sleep", overdue, tick)
