"""Watch the household's external IP and the tunnel it rides through.

The Bybit API key is locked to a whitelist; a silent IP change from the
provider would cut the sizer and the watcher off without a word. This
watcher notices within a minute and tells the bot to update the list.

Every Bybit call also leaves through the proxy named in `HTTPS_PROXY` —
httpx reads that variable on its own, so the tunnel is load-bearing without
appearing anywhere in the code. When it drops, nothing recovers by itself
and nothing complains: the calls simply start failing. So the same loop
asks the proxy to carry a connection and shouts the moment it will not.

    IP_WATCH=1                      # 0 disables the watcher
    IP_POLL_SEC=60                  # seconds between checks
    TUNNEL_TIMEOUT=5                # seconds to wait for the proxy's answer
    TUNNEL_PROBE=api.bybit.com:443  # what the proxy is asked to carry
"""

import asyncio
import ipaddress
import logging
import os
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv

log = logging.getLogger("relay.ip")

# relay.py imports this module before its own load_dotenv, same as speaker.
load_dotenv("bipboop")

ENABLED = os.getenv("IP_WATCH", "1") == "1"
POLL = float(os.getenv("IP_POLL_SEC", "60"))
URL = "https://api.ipify.org"
# The same variable httpx reads; empty means there is no tunnel to watch.
PROXY = os.getenv("HTTPS_PROXY", "") or os.getenv("https_proxy", "")
TUNNEL_TIMEOUT = float(os.getenv("TUNNEL_TIMEOUT", "5"))
# What the proxy is asked to reach. The endpoint the account depends on,
# not a third-party service: an outage of somebody else's site is not this
# tunnel going down, and announcing it as one is the mistake of 12.12.2026.
PROBE = os.getenv("TUNNEL_PROBE", "api.bybit.com:443")


def enabled() -> bool:
    return ENABLED


def proxy_endpoint() -> tuple[str, int] | None:
    """Host and port of the proxy every Bybit call rides through, if any."""
    if not PROXY:
        return None
    # A bare "host:port" is a legal value for the variable, and urlparse
    # needs a scheme before it will look for a netloc at all.
    # The scheme is a parsing crutch, not a request: urlparse needs one
    # before it will look for a netloc at all.
    parsed = urlparse(PROXY if "://" in PROXY else f"http://{PROXY}")  # NOSONAR
    if not parsed.hostname:
        return None
    return parsed.hostname, parsed.port or 80


async def relaying(host: str, port: int) -> bool:
    """True when the proxy agrees to carry a connection, not merely accept one.

    This used to be a bare TCP handshake. On 21.12.2026 tinyproxy kept
    completing that handshake for two days while nothing it forwarded
    arrived: the watcher heard its own knock answered and said nothing,
    and the relay sat cut off from Bybit until somebody looked. A proxy is
    up when it relays, so ask it to — CONNECT is the smallest question
    that gets a real answer, and it asks about the tunnel alone.
    """
    writer = None
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), TUNNEL_TIMEOUT)
        writer.write(f"CONNECT {PROBE} HTTP/1.1\r\nHost: {PROBE}\r\n\r\n".encode())
        await asyncio.wait_for(writer.drain(), TUNNEL_TIMEOUT)
        status = await asyncio.wait_for(reader.readline(), TUNNEL_TIMEOUT)
        return status.split()[1].startswith(b"2")
    except asyncio.CancelledError:
        raise
    # Deliberately broad: refused, timed out, no route, a reply that is no
    # status line — every one of them means nothing is getting through.
    except Exception:  # noqa: BLE001
        return False
    finally:
        if writer is not None:
            writer.close()


async def current(http: httpx.AsyncClient) -> str:
    """The external IPv4 as the world sees it; a body that is not one raises.

    12.12.2026 the service answered `error code: 502` through the tunnel.
    Taken on trust, that body became the new "IP": the watcher shouted that
    the whitelist was stale at 22:25, and shouted again at 22:26 when the
    service recovered. The address had not moved. An answer that does not
    parse is no answer, and the caller already treats a failed check as one
    lost minute rather than news.
    """
    response = await http.get(URL, timeout=10)
    text: str = response.text
    ip = text.strip()
    ipaddress.ip_address(ip)
    return ip


async def _announce_tunnel(up: bool, tunnel: bool | None, send, speak) -> None:
    """Shout when the tunnel's reachability flips; a healthy start is quiet."""
    endpoint = proxy_endpoint()
    if endpoint is None or up is tunnel:
        return
    where = f"{endpoint[0]}:{endpoint[1]}"
    if not up:
        await send(
            f"🚨 Tunnel to {where} is not answering — the bot is cut off from Bybit.\n"
            f"The API key only goes through it. Check WireGuard on the VPS!"
        )
        await speak("Tunnel down, Bybit unreachable")
    elif tunnel is not None:
        await send(f"✅ Tunnel to {where} is back up")
        await speak("Tunnel back up")


async def _announce_ip(http: httpx.AsyncClient, known: str | None, send, speak) -> str:
    """The current IP, shouted when it differs from the known one."""
    ip = await current(http)
    if known is None:
        log.info("external ip: %s", ip)
    elif ip != known:
        await send(
            f"⚠️ External IP changed: {known} → {ip}\n"
            f"Update the API key whitelist on Bybit, or the bot will drop off!"
        )
        await speak("External IP changed, update the Bybit whitelist")
    return ip


async def poll(http: httpx.AsyncClient, send, speak) -> None:
    """Announce IP changes until cancelled. Failures never end the loop."""
    log.info("watching the external ip every %ss", POLL)
    known: str | None = None
    # None until the first check: a tunnel already down at startup is worth
    # shouting about, a working one is not.
    tunnel: bool | None = None
    while True:
        try:
            endpoint = proxy_endpoint()
            up = await relaying(*endpoint) if endpoint else True
            await _announce_tunnel(up, tunnel, send, speak)
            tunnel = up
            # A dead tunnel fails the IP check too; asking would only log noise.
            if up:
                known = await _announce_ip(http, known, send, speak)
        except asyncio.CancelledError:
            raise
        # Deliberately broad: a flaky check must not kill the watcher.
        except Exception:  # noqa: BLE001
            log.exception("ip check failed")
        await asyncio.sleep(POLL)
