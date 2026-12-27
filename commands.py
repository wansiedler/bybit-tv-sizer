"""Bot-side commands: /help, /status, /test, /ping.

The relay reads its source with a user account, but the bot can be talked to
directly — so this module long-polls `getUpdates` and answers. Delivery and
speech are passed in rather than imported, which keeps this module free of a
cycle with relay.py and lets the tests drive it without a network.

Only `OWNER_ID` writing in `TARGET_CHAT_ID` is obeyed. A bot's username is
public, so anyone can message it, and a group target has other members;
commands from any other chat or sender are ignored, not answered.
"""

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

import httpx
from dotenv import load_dotenv

log = logging.getLogger("relay.commands")

# relay.py imports this module before it calls load_dotenv, so the file has
# to be read here too — otherwise BOT_TOKEN and TARGET_CHAT_ID are None and
# the bot API is polled as /botNone/getUpdates.
load_dotenv("bipboop")

BOT_TOKEN = os.getenv("BOT_TOKEN")
TARGET_CHAT_ID = os.getenv("TARGET_CHAT_ID")
# Who may give orders. In a private chat the chat id is the owner's user id,
# so this defaults to TARGET_CHAT_ID; a group target has to name the owner
# explicitly, otherwise no sender matches and every command is refused.
OWNER_ID = os.getenv("OWNER_ID") or TARGET_CHAT_ID
SOURCE = os.getenv("SOURCE_CHAT", "source_bot")
POLL_TIMEOUT = int(os.getenv("POLL_TIMEOUT", "25"))


def parse_watch_users(raw: str) -> list[str]:
    """Comma-separated usernames, with @-prefixes and stray spaces forgiven."""
    return [name.strip().lstrip("@") for name in raw.split(",") if name.strip()]


# People whose messages are relayed verbatim, wherever they post.
WATCH_USERS = parse_watch_users(os.getenv("WATCH_USERS", "some_trader"))

SAMPLE_ALERT = "OP 📈 0.10277"

HELP = (
    "Commands:\n"
    "/status — uptime, counters, speaker, the deposit\n"
    "/positions — open Bybit positions with uPnL\n"
    "/statistics [days] — results with the equity curve, default 30\n"
    "/close <ticker> — close one position at market, e.g. /close CL\n"
    "/cut <ticker> <%> — trim a position at market, e.g. /cut CL 25\n"
    "/stopall — close every position at market (asks to confirm)\n"
    "/lev1 [ticker] — force 1x leverage (every open one, or one)\n"
    "/links — the journal and the TradingView webhook\n"
    "/test — push a sample alert through the whole chain\n"
    "/ping — answer if alive\n"
    "/help — this list\n"
    "Under the entry notice — buttons 5% · 25% · 50% · ❌100%: a tap cuts "
    "that share of the position at market."
)


@dataclass
class Stats:
    """What the relay knows about itself, for /status."""

    started: float = field(default_factory=time.time)
    relayed: int = 0
    watched: int = 0
    skipped: int = 0
    spoken: int = 0
    last_line: str = ""

    def record(self, line: str, spoke: bool) -> None:
        self.relayed += 1
        self.last_line = line
        if spoke:
            self.spoken += 1


class Refused(Exception):
    """Telegram answered, but said no. Backing off is the only sane response."""


class Polls(Protocol):
    """What a long poll needs: a GET that is told to expect the wait.

    The relay hands every module `pool.Renewing` under an
    `httpx.AsyncClient` annotation, and httpx declares no `expect_wait`.
    This states what the call really needs, so the test doubles fit too.
    """

    async def get(  # pragma: no cover - a declaration, never a call
        self,
        url: str,
        *,
        params: dict[str, int],
        timeout: float,
        expect_wait: bool,
    ) -> Any: ...


async def fetch_updates(http: Polls, offset: int | None) -> list[dict]:
    """One long poll. Raises Refused when Telegram rejects the request."""
    params: dict[str, int] = {"timeout": POLL_TIMEOUT}
    if offset is not None:
        params["offset"] = offset
    response = await http.get(
        f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
        params=params,
        timeout=POLL_TIMEOUT + 10,
        expect_wait=True,  # an empty poll holds the line its full term on purpose
    )
    payload = response.json()
    if not payload.get("ok"):
        # Returning an empty list here would send us straight back for more,
        # hammering the API for as long as the token stays invalid.
        raise Refused(str(payload))
    updates: list[dict] = payload.get("result", [])
    return updates


def command_of(update: dict) -> tuple[str, str] | None:
    """The command and its argument, if the update is one from the owner.

    "/close@some_bot CL" -> ("close", "CL"); no argument -> ("status", "").
    """
    message = update.get("message")
    if not message:
        return None
    if str(message.get("chat", {}).get("id")) != str(TARGET_CHAT_ID):
        log.warning("ignoring command from chat %s", message.get("chat", {}).get("id"))
        return None
    sender = message.get("from") or {}
    if str(sender.get("id")) != str(OWNER_ID) or sender.get("is_bot"):
        log.warning("ignoring command from user %s", sender.get("id"))
        return None
    text = message.get("text", "").strip()
    if not text.startswith("/"):
        return None
    word, _, rest = text.partition(" ")
    return word.removeprefix("/").split("@")[0].lower(), rest.strip()


def exit_tap(update: dict) -> tuple[str, str, float] | None:
    """(callback id, symbol, percent) for an exit button the owner tapped.

    The buttons are drawn by bybit_watch under an entry notice and carry
    "x:<symbol>:<percent>". Anyone who can see the chat can tap them, so the
    sender is checked exactly the way a typed command is.
    """
    query = update.get("callback_query")
    if not query:
        return None
    sender = query.get("from") or {}
    if str(sender.get("id")) != str(OWNER_ID):
        log.warning("ignoring button tap from user %s", sender.get("id"))
        return None
    prefix, _, rest = str(query.get("data", "")).partition(":")
    symbol, _, share = rest.partition(":")
    if prefix != "x" or not symbol:
        return None
    try:
        percent = float(share)
    except ValueError:
        log.warning("button carried no percent: %s", query.get("data"))
        return None
    return str(query.get("id")), symbol, percent


async def answer_tap(http: httpx.AsyncClient, query_id: str, text: str = "") -> None:
    """Stop the button's spinner. Telegram wants this within seconds."""
    try:
        await http.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/answerCallbackQuery",
            json={"callback_query_id": query_id, "text": text},
            timeout=10,
        )
    except httpx.HTTPError:
        log.exception("answerCallbackQuery failed")


def menu_commands(help_text: str = HELP) -> list[dict[str, str]]:
    """The command menu, read off the /help list rather than kept beside it.

    Two lists drift; one cannot. A line that does not open with a slash is
    prose, and the argument placeholders — `<ticker>`, `[days]` — belong to
    the description, not to the name Telegram matches.
    """
    menu = []
    for line in help_text.splitlines():
        if not line.startswith("/") or "—" not in line:
            continue
        head, description = line.split("—", 1)
        menu.append(
            {"command": head.strip().lstrip("/").split()[0], "description": description.strip()}
        )
    return menu


async def publish_menu(http: httpx.AsyncClient) -> None:
    """Hand Telegram the command list, so the client offers its menu button.

    Without this the bot has no menu at all. The commands inside /help look
    tappable only because Telegram linkifies any word that opens with a
    slash — the button beside the message box comes from setMyCommands, and
    it was never called.

    Best effort: a bot that cannot publish its menu still answers.
    """
    try:
        await http.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/setMyCommands",
            json={"commands": menu_commands()},
            timeout=10,
        )
    except httpx.HTTPError:
        log.exception("setMyCommands failed")


def uptime(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d{hours}h"
    if hours:
        return f"{hours}h{minutes}m"
    return f"{minutes}m{secs}s"


def status_text(stats: Stats, speaking: bool) -> str:
    watching = ", ".join(f"@{name}" for name in WATCH_USERS) or "—"
    return (
        f"🟢 up {uptime(time.time() - stats.started)}\n"
        f"source: {SOURCE}\n"
        f"watching: {watching} (all chats)\n"
        f"relayed: {stats.relayed} · watched: {stats.watched} · "
        f"skipped: {stats.skipped} · spoken: {stats.spoken}\n"
        f"speaker: {'on' if speaking else 'off'}\n"
        f"last: {stats.last_line or '—'}"
    )


@dataclass
class Handlers:
    """The report and action callables the commands can reach, all optional.

    Async callables from the Bybit side (and the IP watcher); a command whose
    handler is missing falls through to the help text.
    """

    positions: Any = None
    stop_all: Any = None
    close_one: Any = None
    market: Any = None
    statistics: Any = None
    links: str = ""
    ip: Any = None
    deposit: Any = None
    lev_one: Any = None
    close_part: Any = None
    tithe: Any = None
    cut: Any = None
    capture: Any = None


def tithe_tap(update: dict) -> tuple[str, float] | None:
    """(callback id, amount) for a tithe button the owner tapped.

    Drawn by bybit_watch under a profitable close and carrying "t:<amount>".
    The sender is checked exactly as for an exit button — anyone who can see
    the chat can tap it.
    """
    query = update.get("callback_query")
    if not query:
        return None
    sender = query.get("from") or {}
    if str(sender.get("id")) != str(OWNER_ID):
        log.warning("ignoring button tap from user %s", sender.get("id"))
        return None
    prefix, _, rest = str(query.get("data", "")).partition(":")
    if prefix != "t":
        return None
    try:
        return str(query.get("id")), float(rest)
    except ValueError:
        log.warning("tithe button carried no amount: %s", query.get("data"))
        return None


# Telegram re-delivers an update that was not acknowledged, and a finger
# slips: either would write the tithe down twice. The ids already acted on
# are remembered, newest last, and the oldest are dropped — the list only
# has to outlive a retry, not the session.
_TAPPED_CAP = 64
_tapped: list[str] = []


def _already_tapped(query_id: str) -> bool:
    """True when this very tap has been acted on before."""
    if query_id in _tapped:
        return True
    _tapped.append(query_id)
    del _tapped[:-_TAPPED_CAP]
    return False


async def _handle_tap(http: httpx.AsyncClient, update: dict, h: Handlers, send) -> bool:
    """Act on an exit or tithe button; True when the update was one."""
    gift = tithe_tap(update)
    if gift is not None:
        query_id, amount = gift
        await answer_tap(http, query_id, f"десятина {amount:,.2f}$")
        if h.tithe is not None and not _already_tapped(query_id):
            await send(await h.tithe(amount))
        return True
    tap = exit_tap(update)
    if tap is None:
        # A refused or malformed tap is still not a command: swallow it.
        return "callback_query" in update
    query_id, symbol, percent = tap
    log.info("exit button: %s %g%%", symbol, percent)
    await answer_tap(http, query_id, f"{percent:g}%")
    if h.close_part is not None:
        await send(await h.close_part(symbol, percent))
    return True


async def _status(stats: Stats, speaking: bool, handlers: Handlers, send) -> None:
    """/status: uptime and counters, the deposit, the IP, the market snapshot."""
    text = status_text(stats, speaking)
    if handlers.deposit is not None:
        try:
            text += f"\n{await handlers.deposit()}"
        # Deliberately broad: a flaky Bybit call must not eat /status.
        except Exception:  # noqa: BLE001
            log.exception("no deposit figure for /status")
            text += "\n💰 deposit unavailable"
    if handlers.capture is not None:
        try:
            seen = await handlers.capture()
            if seen:
                text += f"\n📷 {seen}"
        # Deliberately broad: a version line must not eat /status either.
        except Exception:  # noqa: BLE001
            log.exception("no capture version for /status")
    if handlers.ip is not None:
        try:
            text += f"\n🌐 {await handlers.ip()}"
        # Deliberately broad: a flaky IP lookup must not eat /status.
        except Exception:  # noqa: BLE001
            text += "\n🌐 IP unavailable"
    await send(text)
    if handlers.market is not None:
        await handlers.market()


async def _report(pending, send) -> None:
    """Send a report; an empty one already went out with its own media."""
    report = await pending
    if report:
        await send(report, True)  # our own markup: HTML bold is safe


async def _test_delivery(stats: Stats, send, speak) -> None:
    """/test: one sample line through both the bot and the speaker."""
    await send(f"{SAMPLE_ALERT} (test)")
    spoke = await speak(SAMPLE_ALERT, stats.relayed + 1)
    await send("spoke it" if spoke else "speaker silent")


async def _handled_command(command: str, arg: str, h: Handlers, send) -> bool:
    """Answer a command that needs a handler; False when it has none to reach."""
    if command == "positions" and h.positions is not None:
        await _report(h.positions(), send)
    elif command in ("statistics", "stats") and h.statistics is not None:
        await _report(h.statistics(arg), send)
    elif command == "stopall" and h.stop_all is not None:
        await send(await h.stop_all())
    elif command == "close" and h.close_one is not None:
        await send(await h.close_one(arg))
    elif command == "cut" and h.cut is not None:
        await send(await h.cut(arg))
    elif command == "lev1" and h.lev_one is not None:
        await send(await h.lev_one(arg))
    elif command == "links" and h.links:
        await send(h.links)
    else:
        return False
    return True


async def dispatch(
    command: str,
    arg: str,
    stats: Stats,
    send,
    speak,
    speaking: bool,
    handlers: Handlers | None = None,
) -> None:
    """Answer one command. Unknown commands get the help text."""
    h = handlers or Handlers()
    if command == "ping":
        await send("pong")
    elif command == "status":
        await _status(stats, speaking, h, send)
    elif command == "test":
        await _test_delivery(stats, send, speak)
    elif not await _handled_command(command, arg, h, send):
        await send(HELP)


async def poll(
    http: httpx.AsyncClient,
    stats: Stats,
    send,
    speak,
    speaking: bool,
    handlers: Handlers | None = None,
) -> None:
    """Answer commands until cancelled. Never lets one failure end the loop."""
    offset: int | None = None
    log.info("listening for bot commands")
    while True:
        try:
            updates = await fetch_updates(cast(Polls, http), offset)
        except (httpx.HTTPError, ValueError, Refused):
            log.exception("getUpdates failed")
            await asyncio.sleep(5)
            continue
        for update in updates:
            offset = update["update_id"] + 1
            try:
                if await _handle_tap(http, update, handlers or Handlers(), send):
                    continue
            # Deliberately broad: one bad tap must not end the loop.
            except Exception:  # noqa: BLE001
                log.exception("exit button failed")
                continue
            parsed = command_of(update)
            if parsed is None:
                continue
            command, arg = parsed
            log.info("command: /%s %s", command, arg)
            try:
                await dispatch(command, arg, stats, send, speak, speaking, handlers)
            # Deliberately broad: one bad command must not end the loop.
            except Exception:  # noqa: BLE001
                log.exception("/%s failed", command)
