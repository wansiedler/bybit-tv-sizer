"""Relay LEXX Draco alerts to your own bot in a compact form.

A Telegram bot cannot read messages sent by another bot, so the source side
runs on your user account (Telethon) and only the delivery side uses the bot.

    python relay.py --check    verify config, resolve source, send a test line
    python relay.py            listen and relay
"""

import argparse
import asyncio
import html as html_mod
import logging
import os
import signal
import sys
import time
from pathlib import Path
from typing import cast

import httpx
from dotenv import load_dotenv
from telethon import TelegramClient, events

import bybit_watch
import commands
import errors
import ip_watch
import loopwatch
import pool
import sheets
import sizer
import speaker
import tv_alerts
import tv_shot
from parser import parse_alert

load_dotenv("bipboop")

API_ID = os.getenv("TG_API_ID")
API_HASH = os.getenv("TG_API_HASH")
SOURCE = os.getenv("SOURCE_CHAT", "source_bot")
BOT_TOKEN = os.getenv("BOT_TOKEN")
# People whose messages are relayed verbatim, wherever they post.
WATCH_USERS = commands.parse_watch_users(os.getenv("WATCH_USERS", "some_trader"))
TARGET_CHAT_ID = os.getenv("TARGET_CHAT_ID")
# Where each stream goes when it is not to live with the trading. Empty
# leaves that stream in TARGET_CHAT_ID, which is where all of it has always
# been; pointed at a group or channel it moves there whole. What is left in
# TARGET_CHAT_ID is the account itself: entries, exits, the risk manager and
# the answers to commands.
ALERTS_CHAT_ID = os.getenv("ALERTS_CHAT_ID") or None  # SOURCE_CHAT and the TV webhook
ERRORS_CHAT_ID = os.getenv("ERRORS_CHAT_ID") or None  # everything logged at ERROR
WATCHED_CHAT_ID = os.getenv("WATCHED_CHAT_ID") or None  # the WATCH_USERS relay
DAILY_CHAT_ID = os.getenv("DAILY_CHAT_ID") or None  # the end-of-day summary
# `or` rather than a getenv default: a SESSION_NAME left blank in bipboop is an
# empty string, not a missing key, and an empty session path is nobody's
# intent.
SESSION = os.getenv("SESSION_NAME") or "session/lexx_relay"
RELAY_NAME = os.getenv("RELAY_NAME", "bybit-tv-sizer")
NOTIFY_LIFECYCLE = os.getenv("NOTIFY_LIFECYCLE", "1").lower() not in (
    "0",
    "false",
    "no",
    "",
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("relay")
# httpx logs the full request URL at INFO, which would print BOT_TOKEN.
logging.getLogger("httpx").setLevel(logging.WARNING)


def require_config() -> tuple[int, str]:
    """Fail fast on missing config, and hand back the Telegram app credentials."""
    missing = [
        name
        for name, value in (
            ("TG_API_ID", API_ID),
            ("TG_API_HASH", API_HASH),
            ("BOT_TOKEN", BOT_TOKEN),
            ("TARGET_CHAT_ID", TARGET_CHAT_ID),
        )
        if not value
    ]
    if missing:
        sys.exit(f"Missing in bipboop: {', '.join(missing)}")
    # `or ""` is what narrows str | None to str; the list above has already
    # ruled the empty case out, so no unreachable branch is left behind.
    api_id, api_hash = API_ID or "", API_HASH or ""
    if not api_id.isdigit():
        sys.exit(f"TG_API_ID must be numeric, got {api_id!r}")
    return int(api_id), api_hash


def _accepted(response, what: str) -> bool:
    """Whether Telegram actually took the message.

    A 200 is not acceptance: Telegram reports refusals in the body, and
    treating those as delivered loses the message silently.
    """
    if response.status_code != 200:
        log.error("%s %s: %s", what, response.status_code, response.text)
        return False
    try:
        payload = response.json()
    except ValueError:
        log.error("%s returned no JSON: %s", what, response.text[:200])
        return False
    if not payload.get("ok"):
        log.error("%s refused: %s", what, payload)
        return False
    return True


async def send_via_bot(
    http: httpx.AsyncClient,
    text: str,
    html: bool = False,
    *,
    quiet: bool = False,
    preview: bool = True,
    buttons: dict | None = None,
    chat: str | None = None,
) -> bool:
    """Post one line through the bot. Returns True when Telegram accepted it.

    `html` turns on Telegram's HTML parse mode — only for text we compose
    ourselves (foreign text gets escaped first); `preview` off keeps a link
    in the text from unfurling under the message; `buttons` is an inline
    keyboard, for an entry notice that had no chart to hang one on; `chat`
    sends somewhere other than TARGET_CHAT_ID.
    """
    payload: dict[str, object] = {"chat_id": chat or TARGET_CHAT_ID, "text": text}
    if html:
        payload["parse_mode"] = "HTML"
    if not preview:
        payload["link_preview_options"] = {"is_disabled": True}
    if buttons:
        payload["reply_markup"] = buttons
    try:
        response = await http.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json=payload,
            timeout=15,
        )
    except httpx.HTTPError:
        log.exception("sendMessage failed")
        return False

    if not _accepted(response, "sendMessage"):
        return False
    if not quiet:
        log.info("sent: %s", text)
    return True


async def send_album_via_bot(http: httpx.AsyncClient, caption: str, pngs: list[bytes]) -> bool:
    """Post several pictures as one media group — a single Telegram message.

    The caption rides on the first photo; Telegram caps a group at ten.
    """
    import json as _json

    media = []
    files = {}
    for i, png in enumerate(pngs[:10]):
        name = f"p{i}"
        item: dict[str, str] = {"type": "photo", "media": f"attach://{name}"}
        if i == 0:
            item["caption"] = caption
            item["parse_mode"] = "HTML"
        media.append(item)
        files[name] = (f"{name}.png", png, "image/png")
    try:
        response = await http.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMediaGroup",
            data={"chat_id": TARGET_CHAT_ID, "media": _json.dumps(media)},
            files=files,
            timeout=60,
        )
    except httpx.HTTPError:
        log.exception("sendMediaGroup failed")
        return False

    if not _accepted(response, "sendMediaGroup"):
        return False
    log.info("sent album of %s: %s", len(files), caption.splitlines()[0])
    return True


async def send_photo_via_bot(
    http: httpx.AsyncClient,
    caption: str,
    png: bytes,
    buttons: dict | None = None,
    chat_id: str | None = None,
) -> bool:
    """Post one picture with a caption. Returns True when Telegram accepted it.

    `buttons` is an inline keyboard (the exit shares under an entry notice);
    Telegram wants it as JSON inside the multipart form. `chat_id` aims the
    picture somewhere other than the chat the bot normally speaks in.
    """
    import json as _json

    data = {"chat_id": chat_id or TARGET_CHAT_ID, "caption": caption, "parse_mode": "HTML"}
    if buttons:
        data["reply_markup"] = _json.dumps(buttons)
    try:
        response = await http.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
            data=data,
            files={"photo": ("chart.png", png, "image/png")},
            timeout=60,
        )
    except httpx.HTTPError:
        log.exception("sendPhoto failed")
        return False

    if not _accepted(response, "sendPhoto"):
        return False
    log.info("sent photo: %s", caption)
    return True


def human(seconds: float) -> str:
    """Uptime as something readable in a phone notification."""
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d{hours}h"
    if hours:
        return f"{hours}h{minutes}m"
    if minutes:
        return f"{minutes}m{secs}s"
    return f"{secs}s"


async def notify(http: httpx.AsyncClient, text: str) -> None:
    """Lifecycle ping. A missed notice must never take the relay down."""
    if not NOTIFY_LIFECYCLE:
        return
    try:
        # Quiet: the up notice carries links, and the log needs none of them.
        await send_via_bot(http, text, quiet=True)
    # Deliberately broad: the shutdown path must not raise on its way out.
    except Exception:  # noqa: BLE001
        log.exception("lifecycle notice failed")


def _client(api_id: int, api_hash: str) -> TelegramClient:
    """A Telethon client whose session directory is guaranteed to exist.

    Telethon opens the store with sqlite3, which does not create the directory
    above it, and `session/` is gitignored — so on a fresh clone the first run
    would die on "unable to open database file" instead of asking for a login
    code.
    """
    Path(SESSION).parent.mkdir(parents=True, exist_ok=True)
    _lock_down(_session_file())
    return TelegramClient(SESSION, api_id, api_hash)


def _session_file() -> Path:
    """The sqlite store Telethon will open: SESSION plus the suffix it adds."""
    return Path(SESSION if SESSION.endswith(".session") else f"{SESSION}.session")


def _lock_down(store: Path) -> None:
    """Keep the Telegram login readable by its owner alone, on every start.

    Telethon creates the store through sqlite3 with the process umask —
    0644 on a stock machine, which leaves a full account login readable by
    every local user. The file is created here first, at 0600, and both it
    and the -journal sqlite writes beside it are chmod'ed each run, so a
    store left over from an earlier version is tightened too. Best-effort:
    a bind-mounted volume that refuses the chmod must not stop the relay.
    """
    journal = store.with_name(f"{store.name}-journal")
    try:
        store.touch(mode=0o600, exist_ok=True)
        for path in (store, journal):
            if path.exists():
                path.chmod(0o600)
    except OSError:
        log.warning("could not restrict %s to 0600", store)


async def check() -> None:
    """Validate every moving part before leaving the relay unattended."""
    api_id, api_hash = require_config()
    client = _client(api_id, api_hash)
    await client.start()

    me = await client.get_me()
    log.info("account: @%s (%s)", me.username or "-", me.id)

    for name in (SOURCE, *WATCH_USERS):
        try:
            entity = await client.get_entity(name)
            log.info("resolved: %s (%s)", name, entity.id)
        except (ValueError, TypeError):
            log.exception("cannot resolve %r", name)
            await client.disconnect()
            sys.exit(1)

    async with httpx.AsyncClient() as http:
        bot = (await http.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getMe", timeout=15)).json()
        if not bot.get("ok"):
            # `bot` is the getMe error body ({"ok": false, "error_code": 401,
            # "description": "Unauthorized"}), never the token itself. The
            # rule matches the word "token" in the message, not what is
            # logged. The marker has to sit on the line directly above.
            # nosemgrep: python-logger-credential-disclosure
            log.error("bot token rejected: %s", bot)
            await client.disconnect()
            sys.exit(1)
        log.info("bot: @%s", bot["result"]["username"])

        sample = parse_alert(
            "🔔 #OPUSDT OPUSDT, Crossing 0.10282\n"
            "-  exchange:  #BybitFutures\n"
            "-  trend: 📈\n"
            "-  price: 0.10277"
        )
        ok = await send_via_bot(http, f"{sample} (relay test)")

    await client.disconnect()
    if not ok:
        sys.exit(1)
    log.info("check passed")


class _Shutdown:
    """SIGTERM/SIGINT wired to an event, remembering which signal arrived."""

    def __init__(self) -> None:
        self.event = asyncio.Event()
        self.reason = "connection lost"

    def install(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self._request, sig.name)

    def _request(self, signame: str) -> None:
        if self.event.is_set():
            return
        self.reason = signame
        log.info("%s received, shutting down", signame)
        self.event.set()


def _message_link(chat, message_id: int) -> str:
    """A t.me link to the original message, when the chat can carry one.

    Public chats link by username; private supergroups and channels by the
    t.me/c/ form (opens for members only). A small private group or a DM has
    no message links at all — empty then.
    """
    username = getattr(chat, "username", None)
    if username:
        return f"https://t.me/{username}/{message_id}"
    # Telethon's Channel covers supergroups too; its id is the bare internal
    # one, without Bot-API's -100 prefix.
    if getattr(chat, "megagroup", None) or getattr(chat, "broadcast", None):
        return f"https://t.me/c/{chat.id}/{message_id}"
    return ""


async def send_to(
    http: httpx.AsyncClient, chat: str | None, text: str, html: bool = False, **kw
) -> bool:
    """Post to `chat`, falling back to the main one. None means the main one.

    A mistyped id, a bot removed from the group, a channel deleted — any of
    those would otherwise swallow the stream in silence, and for the errors
    that is precisely the failure the whole path exists to prevent. So a
    refusal is retried against TARGET_CHAT_ID, where somebody is certainly
    looking, and nothing is ever lost to a wrong number.
    """
    if chat is None:
        return await send_via_bot(http, text, html, **kw)
    if await send_via_bot(http, text, html, chat=chat, **kw):
        return True
    return await send_via_bot(http, text, html, **kw)


async def _relay_watched(http: httpx.AsyncClient, stats: commands.Stats, event) -> None:
    """Forward one watched user's message verbatim, with who and where — the
    chat name linking back to the original message when the chat allows it."""
    text = event.raw_text
    if not text:
        return
    sender = await event.get_sender()
    who = getattr(sender, "username", None) or getattr(sender, "first_name", None) or "?"
    chat = await event.get_chat()
    where = getattr(chat, "title", None) or getattr(chat, "username", None) or "?"
    link = _message_link(chat, event.message.id)
    where_html = (
        f'<a href="{link}">{html_mod.escape(where)}</a>' if link else html_mod.escape(where)
    )
    # 4096 is Telegram's hard cap on sendMessage; the cut lands on the raw
    # text so it can never split an HTML entity or the link tag.
    body = html_mod.escape(text[: 3800 - len(who) - len(where)])
    await send_to(
        http,
        WATCHED_CHAT_ID,
        f"👤 @{html_mod.escape(who)} · {where_html}:\n{body}",
        True,
        preview=False,
    )
    stats.watched += 1


def _register_listeners(client, http: httpx.AsyncClient, stats: commands.Stats) -> None:
    """Attach the alert relay, and the watched-user relay when configured."""

    @client.on(events.NewMessage(chats=SOURCE))
    async def handler(event):
        compact = parse_alert(event.raw_text)
        if compact is None:
            stats.skipped += 1
            log.debug("skipped: %s", event.raw_text[:80].replace("\n", " "))
            return
        await send_to(http, ALERTS_CHAT_ID, compact)
        spoke = await speaker.announce(compact, stats.relayed + 1)
        stats.record(compact, spoke)

    if not WATCH_USERS:
        return

    @client.on(events.NewMessage(from_users=WATCH_USERS))
    async def watched(event):
        await _relay_watched(http, stats, event)


# How long the dead hand may take. The container's stop grace is 30s and
# the notice still has to go out after it.
DEAD_HAND_SEC = float(os.getenv("DEAD_HAND_SEC", "12"))


async def _dead_hand(http: httpx.AsyncClient) -> str:
    """What to add to the down notice about what was left unattended."""
    try:
        said = await asyncio.wait_for(bybit_watch.dead_hand(http), DEAD_HAND_SEC)
    except TimeoutError:
        log.error("the dead hand ran out of time")
        said = "🤚 не успел проверить стопы на выходе — проверьте вручную"
    # Deliberately broad: nothing here is worth failing the shutdown over.
    except Exception:  # noqa: BLE001
        log.exception("the dead hand failed")
        said = "🤚 не смог проверить стопы на выходе — проверьте вручную"
    return f"\n{said}" if said else ""


def _links_pair() -> tuple[str, str]:
    """(full links for /links, masked links for the up notice).

    /links hands out the full webhook URL on request; the up notice masks
    the secret, since it is the webhook's only auth and the chat history
    outlives the moment.
    """
    links = shown = ""
    if tv_alerts.JOURNAL_URL:
        links = shown = f"\n📒 {tv_alerts.JOURNAL_URL}"
    if tv_alerts.enabled() and tv_alerts.TV_PUBLIC_URL:
        links += f"\n📡 {tv_alerts.TV_PUBLIC_URL}/tv/{tv_alerts.TV_WEBHOOK_SECRET}"
        shown += f"\n📡 {tv_alerts.TV_PUBLIC_URL}/tv/… (/links)"
    return links, shown


def _command_handlers(http: httpx.AsyncClient, links: str) -> commands.Handlers:
    """The Bybit-side callables the chat commands reach."""
    return commands.Handlers(
        positions=lambda: bybit_watch.positions_report(
            http, lambda caption, pngs: send_album_via_bot(http, caption, pngs)
        ),
        stop_all=lambda: bybit_watch.close_everything(http),
        close_one=lambda arg: bybit_watch.close_position(http, arg),
        cut=lambda arg: bybit_watch.cut_position(http, arg),
        market=lambda: bybit_watch.market_report(
            http, lambda caption, png: send_photo_via_bot(http, caption, png)
        ),
        statistics=lambda arg: bybit_watch.stats_report(
            http, lambda caption, png: send_photo_via_bot(http, caption, png), arg
        ),
        links=links.strip(),
        capture=lambda: tv_shot.version(http),
        ip=lambda: ip_watch.current(http),
        deposit=lambda: bybit_watch.deposit_line(http),
        lev_one=lambda arg: bybit_watch.force_leverage_one(http, arg),
        close_part=lambda symbol, percent: bybit_watch.close_fraction(http, symbol, percent),
        tithe=lambda amount: bybit_watch.log_tithe(http, amount),
    )


def _spawn_watchers(http: httpx.AsyncClient) -> set[asyncio.Task]:
    """Start every configured background watcher except the TV webhook."""
    background: set[asyncio.Task] = set()
    if bybit_watch.enabled():
        background.add(
            asyncio.create_task(
                bybit_watch.poll(
                    http,
                    # The watcher composes its own markup: HTML is safe. Only
                    # a chartless entry notice passes buttons; the rest None.
                    lambda text, buttons=None: send_via_bot(http, text, True, buttons=buttons),
                    speaker.trade,
                    lambda caption, png, buttons=None: send_photo_via_bot(
                        http, caption, png, buttons
                    ),
                )
            )
        )
        background.add(
            asyncio.create_task(bybit_watch.money_poll(http, lambda text: send_via_bot(http, text)))
        )
        background.add(
            asyncio.create_task(
                bybit_watch.daily_poll(
                    http,
                    lambda text: send_to(http, DAILY_CHAT_ID, text, True),
                    lambda caption, png: send_photo_via_bot(
                        http, caption, png, chat_id=DAILY_CHAT_ID
                    ),
                )
            )
        )
    if sizer.enabled():
        background.add(asyncio.create_task(sizer.poll(http, lambda text: send_via_bot(http, text))))
    if sheets.enabled():
        background.add(asyncio.create_task(sheets.weekly(http)))
    if ip_watch.enabled():
        background.add(
            asyncio.create_task(
                ip_watch.poll(http, lambda text: send_via_bot(http, text), speaker.urgent)
            )
        )
    return background


async def run() -> None:
    api_id, api_hash = require_config()
    client = _client(api_id, api_hash)

    shutdown = _Shutdown()
    shutdown.install()
    audio = None
    webhook = None
    uptime = "0s"

    # Everything below runs under try/finally: an exception on the way up —
    # a rejected login, a speaker port already taken — must still close the
    # client and the audio server rather than leak both.
    try:
        # Not the client itself but a holder that replaces it: the pool this
        # relay shares between every watcher wedged on 21.12.2026 and stayed
        # wedged. The holder also keeps Telegram on a client of its own, so
        # a starved trading pool still lets the reports out. Everything
        # downstream only ever calls get and post, which is what the cast
        # tells the type checkers — the same bargain the tests strike with
        # their fakes.
        async with pool.Renewing() as holder:
            http = cast(httpx.AsyncClient, holder)
            stats = commands.Stats()
            _register_listeners(client, http, stats)

            await client.start()
            me = await client.get_me()
            who = me.username or me.id
            log.info("listening to %s as @%s", SOURCE, who)
            if WATCH_USERS:
                log.info("watching users: %s", ", ".join(f"@{u}" for u in WATCH_USERS))

            # The speaker fetches its audio from us, so the file server has to be
            # up before the first alert can arrive.
            audio = speaker.serve_forever() if speaker.enabled() else None
            speaking = f" · 🔊 {speaker.hours_text()}" if audio is not None else ""
            if audio is not None:
                log.info("speaking hours: %s", speaker.hours_text())

            started = time.time()
            try:
                ip = await ip_watch.current(http)
            # Deliberately broad: no IP answer must not delay the start.
            except Exception:  # noqa: BLE001
                ip = ""
            net = f" · 🌐 {ip}" if ip else ""
            links, shown = _links_pair()
            await notify(
                http, f"🟢 {RELAY_NAME} up — listening {SOURCE} as @{who}{speaking}{net}{shown}"
            )
            if audio is not None:
                await speaker.lifecycle("Relay up")

            # From here anything logged at ERROR, anywhere, reaches the chat.
            # Installed after the up notice so a failure during startup is
            # still reported by the thing that failed, and before the
            # watchers, which are what tends to fail later.
            errors.watch(
                asyncio.get_running_loop(),
                lambda text: send_to(http, ERRORS_CHAT_ID, text, quiet=True, preview=False),
            )

            # The menu button beside the message box is Telegram's, built
            # from setMyCommands. Without the call there is no menu at all.
            await commands.publish_menu(http)
            answering = asyncio.create_task(
                commands.poll(
                    http,
                    stats,
                    lambda text, html=False: send_via_bot(http, text, html),
                    speaker.announce,
                    speaker.enabled(),
                    _command_handlers(http, links),
                )
            )
            # The watchdog is one of the watchers only in that it runs
            # beside them: it calls nothing and reports the loop's own
            # lateness, which is the one thing a stalled watcher cannot.
            background = {answering, asyncio.create_task(loopwatch.watch())}
            background |= _spawn_watchers(http)
            if tv_alerts.enabled():
                alerts: asyncio.Queue = asyncio.Queue()
                webhook = tv_alerts.serve(asyncio.get_running_loop(), alerts)
                background.add(
                    asyncio.create_task(
                        tv_alerts.pump(
                            alerts,
                            lambda text: send_to(http, ALERTS_CHAT_ID, text),
                            speaker.trade,
                            lambda symbol: bybit_watch.price_before(http, symbol),
                        )
                    )
                )
            listening = asyncio.create_task(client.run_until_disconnected())
            stopping = asyncio.create_task(shutdown.event.wait())
            done, pending = await asyncio.wait(
                {listening, stopping}, return_when=asyncio.FIRST_COMPLETED
            )
            pending |= background
            for task in pending:
                task.cancel()
            # `done` is gathered too: if run_until_disconnected raised, its
            # exception has to be retrieved here, or asyncio complains about it
            # at garbage-collection time long after the fact.
            await asyncio.gather(*pending, *done, return_exceptions=True)

            uptime = human(time.time() - started)
            # The guard dies with this process; a stop on the position does
            # not. Before saying goodbye, leave one on anything bare —
            # bounded, because the stop grace is 30s and a hung exchange
            # must not turn a shutdown into a kill.
            parting = await _dead_hand(http)
            # Telegram first: it is quick, while a dead speaker can eat its
            # timeouts out of the 30s stop grace period.
            await notify(
                http, f"🔴 {RELAY_NAME} down — {shutdown.reason}, uptime {uptime}{parting}"
            )
            if audio is not None:
                await speaker.lifecycle("Relay down")

    finally:
        if audio is not None:
            audio.shutdown()
        if webhook is not None:
            webhook.shutdown()
        await client.disconnect()
    log.info("stopped cleanly after %s", uptime)


def main() -> None:
    argparser = argparse.ArgumentParser(description=__doc__)
    argparser.add_argument(
        "--check",
        action="store_true",
        help="verify config and send one test line, then exit",
    )
    args = argparser.parse_args()
    asyncio.run(check() if args.check else run())


if __name__ == "__main__":
    main()
