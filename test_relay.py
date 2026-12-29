"""Tests for the relay itself: config, delivery, lifecycle and shutdown.

Nothing here touches the network or Telegram. `TelegramClient` and
`httpx.AsyncClient` are replaced with fakes, and the signal handlers the relay
installs are captured through a recording event loop so the shutdown path can
be driven deterministically instead of by actually killing the test process.
"""

import asyncio
import signal
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import httpx
import pytest

import relay


# --------------------------------------------------------------------------- #
#  Fakes                                                                       #
# --------------------------------------------------------------------------- #
class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        # Telegram answers {"ok": true} on success; the relay checks it.
        self._payload = payload if payload is not None else {"ok": True}
        self.text = text

    def json(self):
        return self._payload


class FakeHTTP:
    """Stands in for httpx.AsyncClient: records posts, replays canned answers."""

    def __init__(self, post_response=None, post_error=None, get_response=None):
        self._post_response = post_response or FakeResponse()
        self._post_error = post_error
        self._get_response = get_response or FakeResponse(
            payload={"ok": True, "result": {"username": "bot"}}
        )
        self.posted: list[object] = []
        self.called: list[str] = []
        # (chat_id, text) for every message, so routing can be read off it.
        self.sent_to: list[tuple[object, object]] = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aclose(self):
        """The relay now holds the client through pool.Renewing, which closes it."""
        self.closed = True

    async def post(self, url, json=None, data=None, files=None, timeout=None):
        if self._post_error is not None:
            raise self._post_error
        if json is not None and "text" in json:
            self.posted.append(json["text"])
            self.sent_to.append((json.get("chat_id"), json["text"]))
        elif json is not None:
            # setMyCommands and friends: an API call, not a message.
            self.called.append(url.rsplit("/", 1)[-1])
        elif "media" in (data or {}):
            import json as _json

            media = _json.loads(data["media"])
            self.posted.append((media[0].get("caption", ""), len(media), len(files or {})))
        else:
            self.posted.append(data["caption"])
            self.sent_to.append((data.get("chat_id"), data["caption"]))
        return self._post_response

    async def get(self, url, timeout=None):
        return self._get_response


class FakeClient:
    """Stands in for telethon's TelegramClient."""

    instances: list["FakeClient"] = []

    def __init__(self, session, api_id, api_hash):
        self.session = session
        self.api_id = api_id
        self.api_hash = api_hash
        self.handlers: list = []
        self.disconnected = False
        self.entity_error = None
        self.on_run = None
        FakeClient.instances.append(self)

    @property
    def handler(self):
        """The first registered handler — the alert relay."""
        return self.handlers[0]

    def on(self, event):
        def register(fn):
            self.handlers.append(fn)
            return fn

        return register

    async def start(self):
        return self

    async def get_me(self):
        return SimpleNamespace(username="tester", id=42)

    async def get_entity(self, name):
        if self.entity_error is not None:
            raise self.entity_error
        return SimpleNamespace(id=99)

    async def run_until_disconnected(self):
        if self.on_run is not None:
            await self.on_run(self)

    async def disconnect(self):
        self.disconnected = True


def as_client(fake: FakeHTTP) -> httpx.AsyncClient:
    """The fake implements only what the relay calls; tell mypy that is enough."""
    return cast(httpx.AsyncClient, fake)


class RecordingLoop:
    """Wraps the real loop so the relay's signal handlers can be called by hand."""

    def __init__(self, real, sink):
        self._real = real
        self._sink = sink

    def add_signal_handler(self, sig, callback, *args):
        self._sink[sig] = (callback, args)

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.fixture
def config(monkeypatch):
    """A complete, valid configuration."""
    monkeypatch.setattr(relay, "API_ID", "12345")
    monkeypatch.setattr(relay, "API_HASH", "cafe")
    monkeypatch.setattr(relay, "BOT_TOKEN", "token")
    monkeypatch.setattr(relay, "TARGET_CHAT_ID", "777")
    monkeypatch.setattr(relay, "NOTIFY_LIFECYCLE", True)
    monkeypatch.setattr(relay, "WATCH_USERS", ["some_trader"])


@pytest.fixture(autouse=True)
def _reset_clients():
    FakeClient.instances.clear()
    yield
    FakeClient.instances.clear()


# --------------------------------------------------------------------------- #
#  require_config                                                              #
# --------------------------------------------------------------------------- #
def test_require_config_returns_credentials(config):
    assert relay.require_config() == (12345, "cafe")


def test_require_config_lists_every_missing_name(monkeypatch):
    monkeypatch.setattr(relay, "API_ID", None)
    monkeypatch.setattr(relay, "API_HASH", "")
    monkeypatch.setattr(relay, "BOT_TOKEN", "token")
    monkeypatch.setattr(relay, "TARGET_CHAT_ID", None)

    with pytest.raises(SystemExit) as exit_info:
        relay.require_config()

    message = str(exit_info.value)
    assert "TG_API_ID" in message
    assert "TG_API_HASH" in message
    assert "TARGET_CHAT_ID" in message
    assert "BOT_TOKEN" not in message


def test_require_config_rejects_non_numeric_api_id(config, monkeypatch):
    monkeypatch.setattr(relay, "API_ID", "not-a-number")

    with pytest.raises(SystemExit) as exit_info:
        relay.require_config()

    assert "must be numeric" in str(exit_info.value)


# --------------------------------------------------------------------------- #
#  send_via_bot                                                                #
# --------------------------------------------------------------------------- #
def test_send_via_bot_accepted(config):
    http = FakeHTTP()

    assert asyncio.run(relay.send_via_bot(as_client(http), "OP 📈 1.0")) is True
    assert http.posted == ["OP 📈 1.0"]


def test_send_via_bot_rejected_by_telegram(config):
    http = FakeHTTP(post_response=FakeResponse(status_code=400, text="bad chat"))

    assert asyncio.run(relay.send_via_bot(as_client(http), "OP 📈 1.0")) is False


def test_send_via_bot_rejects_a_200_that_says_no(config):
    # Telegram reports refusals in the body; a 200 alone is not delivery.
    http = FakeHTTP(post_response=FakeResponse(payload={"ok": False, "description": "blocked"}))

    assert asyncio.run(relay.send_via_bot(as_client(http), "OP 📈 1.0")) is False


def test_send_via_bot_rejects_a_body_that_is_not_json(config):
    class NotJSON(FakeResponse):
        def json(self):
            raise ValueError("no json here")

    http = FakeHTTP(post_response=NotJSON(text="<html>gateway</html>"))

    assert asyncio.run(relay.send_via_bot(as_client(http), "OP 📈 1.0")) is False


def test_send_via_bot_survives_transport_error(config):
    http = FakeHTTP(post_error=httpx.ConnectError("no route"))

    assert asyncio.run(relay.send_via_bot(as_client(http), "OP 📈 1.0")) is False


# --------------------------------------------------------------------------- #
#  human                                                                       #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (9, "9s"),
        (65, "1m5s"),
        (3 * 3600 + 12 * 60, "3h12m"),
        (2 * 86400 + 5 * 3600, "2d5h"),
    ],
)
def test_human_uptime(seconds, expected):
    assert relay.human(seconds) == expected


# --------------------------------------------------------------------------- #
#  send_photo_via_bot                                                          #
# --------------------------------------------------------------------------- #
def test_send_photo_posts_the_caption_and_accepts(config):
    http = FakeHTTP()

    ok = asyncio.run(relay.send_photo_via_bot(as_client(http), "💰 entry", b"\x89PNGfake"))

    assert ok is True
    assert http.posted == ["💰 entry"]


def test_a_photo_can_be_aimed_at_another_chat(config):
    """The week's equity curve belongs in the journal, not the bot's chat."""
    http = FakeHTTP()

    asyncio.run(relay.send_photo_via_bot(as_client(http), "📈 неделя", b"png", chat_id="-100777"))

    assert _where(http, "📈 неделя") == ["-100777"]


def test_a_photo_without_a_chat_goes_where_the_bot_speaks(config):
    http = FakeHTTP()

    asyncio.run(relay.send_photo_via_bot(as_client(http), "💰 entry", b"png"))

    assert _where(http, "💰 entry") == [relay.TARGET_CHAT_ID]


def test_send_photo_reports_transport_failure(config, caplog):
    http = FakeHTTP(post_error=relay.httpx.ConnectError("no route"))

    with caplog.at_level("ERROR", logger="relay"):
        ok = asyncio.run(relay.send_photo_via_bot(as_client(http), "💰 entry", b"png"))

    assert ok is False
    assert "sendPhoto failed" in caplog.text


def test_send_photo_reports_a_refusal(config, caplog):
    http = FakeHTTP(post_response=FakeResponse(payload={"ok": False, "description": "too big"}))

    with caplog.at_level("ERROR", logger="relay"):
        ok = asyncio.run(relay.send_photo_via_bot(as_client(http), "💰 entry", b"png"))

    assert ok is False
    assert "sendPhoto refused" in caplog.text


def test_send_photo_carries_the_exit_keyboard(config):
    import json as _json

    class CapturingHTTP(FakeHTTP):
        def __init__(self):
            super().__init__()
            self.forms: list[dict] = []

        async def post(self, url, json=None, data=None, files=None, timeout=None):
            self.forms.append(data)
            return self._post_response

    http = CapturingHTTP()
    buttons = {"inline_keyboard": [[{"text": "25%", "callback_data": "x:CLUSDT:25"}]]}

    ok = asyncio.run(relay.send_photo_via_bot(as_client(http), "💰 entry", b"png", buttons))

    assert ok is True
    assert _json.loads(http.forms[0]["reply_markup"]) == buttons


def test_send_via_bot_carries_an_inline_keyboard(config):
    """A chartless entry notice falls back to text and keeps its buttons."""

    class CapturingHTTP(FakeHTTP):
        def __init__(self):
            super().__init__()
            self.payloads: list[dict] = []

        async def post(self, url, json=None, data=None, files=None, timeout=None):
            self.payloads.append(json)
            return self._post_response

    http = CapturingHTTP()
    buttons = {"inline_keyboard": [[{"text": "25%", "callback_data": "x:CLUSDT:25"}]]}

    assert asyncio.run(relay.send_via_bot(as_client(http), "entry", buttons=buttons)) is True
    assert http.payloads[0]["reply_markup"] == buttons


def test_send_via_bot_without_buttons_sends_no_markup(config):
    class CapturingHTTP(FakeHTTP):
        def __init__(self):
            super().__init__()
            self.payloads: list[dict] = []

        async def post(self, url, json=None, data=None, files=None, timeout=None):
            self.payloads.append(json)
            return self._post_response

    http = CapturingHTTP()

    assert asyncio.run(relay.send_via_bot(as_client(http), "plain")) is True
    assert "reply_markup" not in http.payloads[0]


def test_send_photo_without_buttons_sends_no_markup(config):
    class CapturingHTTP(FakeHTTP):
        def __init__(self):
            super().__init__()
            self.forms: list[dict] = []

        async def post(self, url, json=None, data=None, files=None, timeout=None):
            self.forms.append(data)
            return self._post_response

    http = CapturingHTTP()

    asyncio.run(relay.send_photo_via_bot(as_client(http), "💰 entry", b"png"))

    assert "reply_markup" not in http.forms[0]


def test_send_via_bot_html_mode_sets_parse_mode(config):
    class CapturingHTTP(FakeHTTP):
        def __init__(self):
            super().__init__()
            self.payloads: list[dict] = []

        async def post(self, url, json=None, data=None, files=None, timeout=None):
            self.payloads.append(json)
            return self._post_response

    http = CapturingHTTP()

    assert asyncio.run(relay.send_via_bot(as_client(http), "<b>x</b>", html=True)) is True
    assert http.payloads[0]["parse_mode"] == "HTML"


# --------------------------------------------------------------------------- #
#  send_album_via_bot                                                          #
# --------------------------------------------------------------------------- #
def test_send_album_puts_the_caption_on_the_first_photo(config):
    http = FakeHTTP()

    ok = asyncio.run(relay.send_album_via_bot(as_client(http), "report", [b"png1", b"png2"]))

    assert ok is True
    assert http.posted == [("report", 2, 2)]


def test_send_album_reports_transport_failure(config, caplog):
    http = FakeHTTP(post_error=relay.httpx.ConnectError("no route"))

    with caplog.at_level("ERROR", logger="relay"):
        ok = asyncio.run(relay.send_album_via_bot(as_client(http), "report", [b"png"]))

    assert ok is False
    assert "sendMediaGroup failed" in caplog.text


def test_send_album_reports_a_refusal(config, caplog):
    http = FakeHTTP(post_response=FakeResponse(payload={"ok": False, "description": "nope"}))

    with caplog.at_level("ERROR", logger="relay"):
        ok = asyncio.run(relay.send_album_via_bot(as_client(http), "report", [b"png"]))

    assert ok is False
    assert "sendMediaGroup refused" in caplog.text


# --------------------------------------------------------------------------- #
#  notify                                                                      #
# --------------------------------------------------------------------------- #
def test_notify_posts_when_enabled(config):
    http = FakeHTTP()

    asyncio.run(relay.notify(as_client(http), "🟢 up"))

    assert http.posted == ["🟢 up"]


def test_notify_keeps_the_notice_out_of_the_log(config, caplog):
    http = FakeHTTP()

    with caplog.at_level("INFO", logger="relay"):
        asyncio.run(relay.notify(as_client(http), "🟢 up"))

    assert http.posted == ["🟢 up"]
    assert "sent:" not in caplog.text


def test_send_via_bot_logs_what_it_sent(config, caplog):
    with caplog.at_level("INFO", logger="relay"):
        asyncio.run(relay.send_via_bot(as_client(FakeHTTP()), "OP 📈 1.0"))

    assert "sent: OP 📈 1.0" in caplog.text


def test_notify_silent_when_disabled(config, monkeypatch):
    monkeypatch.setattr(relay, "NOTIFY_LIFECYCLE", False)
    http = FakeHTTP()

    asyncio.run(relay.notify(as_client(http), "🟢 up"))

    assert http.posted == []


def test_notify_swallows_failures(config, monkeypatch):
    async def explode(http, text):
        raise RuntimeError("telegram is down")

    monkeypatch.setattr(relay, "send_via_bot", explode)

    asyncio.run(relay.notify(as_client(FakeHTTP()), "🔴 down"))  # must not raise


# --------------------------------------------------------------------------- #
#  _client                                                                     #
# --------------------------------------------------------------------------- #
def test_client_creates_the_session_directory(monkeypatch, tmp_path):
    """sqlite3 will not make the directory, and session/ is not in the repo."""
    store = tmp_path / "session" / "lexx_relay"
    monkeypatch.setattr(relay, "SESSION", str(store))
    monkeypatch.setattr(relay, "TelegramClient", FakeClient)

    relay._client(1, "hash")

    assert store.parent.is_dir()


def test_client_accepts_a_session_beside_the_script(monkeypatch, tmp_path):
    """A bare name has "." for a parent, which already exists."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(relay, "SESSION", "lexx_relay")
    monkeypatch.setattr(relay, "TelegramClient", FakeClient)

    assert isinstance(relay._client(1, "hash"), FakeClient)


def test_client_creates_the_session_store_owner_only(monkeypatch, tmp_path):
    """A fresh login must never start life world-readable."""
    store = tmp_path / "lexx_relay"
    monkeypatch.setattr(relay, "SESSION", str(store))
    monkeypatch.setattr(relay, "TelegramClient", FakeClient)

    relay._client(1, "hash")

    assert (tmp_path / "lexx_relay.session").stat().st_mode & 0o777 == 0o600


def test_client_tightens_an_existing_store_and_its_journal(monkeypatch, tmp_path):
    """A store left at 0644 by an earlier version is fixed on the next start."""
    store = tmp_path / "lexx_relay.session"
    journal = tmp_path / "lexx_relay.session-journal"
    for path in (store, journal):
        path.write_bytes(b"")
        path.chmod(0o644)
    monkeypatch.setattr(relay, "SESSION", str(store))  # suffix already present
    monkeypatch.setattr(relay, "TelegramClient", FakeClient)

    relay._client(1, "hash")

    assert store.stat().st_mode & 0o777 == 0o600
    assert journal.stat().st_mode & 0o777 == 0o600


def test_client_survives_a_volume_that_refuses_chmod(monkeypatch, tmp_path, caplog):
    """Docker bind mounts can refuse; a warning, not a dead relay."""
    store = tmp_path / "lexx_relay"
    monkeypatch.setattr(relay, "SESSION", str(store))
    monkeypatch.setattr(relay, "TelegramClient", FakeClient)

    def refuse(self, mode):
        raise PermissionError("read-only volume")

    monkeypatch.setattr(Path, "chmod", refuse)
    with caplog.at_level("WARNING", logger="relay"):
        assert isinstance(relay._client(1, "hash"), FakeClient)

    assert "could not restrict" in caplog.text


# --------------------------------------------------------------------------- #
#  check                                                                       #
# --------------------------------------------------------------------------- #
@pytest.fixture
def patched(config, monkeypatch):
    """Wire the fakes in and hand back the HTTP double the code will use."""
    http = FakeHTTP()
    monkeypatch.setattr(relay, "TelegramClient", FakeClient)
    monkeypatch.setattr(relay.httpx, "AsyncClient", lambda *a, **kw: http)
    return http


def test_check_passes(patched):
    asyncio.run(relay.check())

    assert patched.posted
    assert patched.posted[0].endswith("(relay test)")
    assert FakeClient.instances[0].disconnected is True


def test_check_exits_when_source_unresolvable(patched, monkeypatch):
    def make_client(session, api_id, api_hash):
        client = FakeClient(session, api_id, api_hash)
        client.entity_error = ValueError("no such user")
        return client

    monkeypatch.setattr(relay, "TelegramClient", make_client)

    checking = relay.check()  # built here so only asyncio.run can raise below

    with pytest.raises(SystemExit) as exit_info:
        asyncio.run(checking)

    assert exit_info.value.code == 1
    assert FakeClient.instances[0].disconnected is True


def test_check_exits_when_bot_token_rejected(config, monkeypatch):
    http = FakeHTTP(get_response=FakeResponse(payload={"ok": False}))
    monkeypatch.setattr(relay, "TelegramClient", FakeClient)
    monkeypatch.setattr(relay.httpx, "AsyncClient", lambda *a, **kw: http)

    checking = relay.check()  # built here so only asyncio.run can raise below

    with pytest.raises(SystemExit) as exit_info:
        asyncio.run(checking)

    assert exit_info.value.code == 1


def test_check_exits_when_test_line_not_delivered(config, monkeypatch):
    http = FakeHTTP(post_response=FakeResponse(status_code=403, text="blocked"))
    monkeypatch.setattr(relay, "TelegramClient", FakeClient)
    monkeypatch.setattr(relay.httpx, "AsyncClient", lambda *a, **kw: http)

    checking = relay.check()  # built here so only asyncio.run can raise below

    with pytest.raises(SystemExit) as exit_info:
        asyncio.run(checking)

    assert exit_info.value.code == 1


# --------------------------------------------------------------------------- #
#  run                                                                         #
# --------------------------------------------------------------------------- #
def _run_relay(monkeypatch, on_run, http=None):
    """Drive run() with a fake client, returning (http double, signal handlers)."""
    http = http or FakeHTTP()
    handlers: dict = {}

    def make_client(session, api_id, api_hash):
        client = FakeClient(session, api_id, api_hash)
        client.on_run = on_run
        return client

    real_get_loop = asyncio.get_running_loop

    def recording_loop():
        return RecordingLoop(real_get_loop(), handlers)

    monkeypatch.setattr(relay, "TelegramClient", make_client)
    monkeypatch.setattr(relay.httpx, "AsyncClient", lambda *a, **kw: http)
    monkeypatch.setattr(relay.asyncio, "get_running_loop", recording_loop)

    asyncio.run(relay.run())
    return http, handlers


def test_run_reports_up_and_down(config, monkeypatch):
    async def disconnect_immediately(client):
        return None

    http, handlers = _run_relay(monkeypatch, disconnect_immediately)

    assert signal.SIGTERM in handlers
    assert signal.SIGINT in handlers
    assert str(http.posted[0]).startswith("🟢")
    # Nothing signalled the relay, so the reason is the dropped connection.
    assert "connection lost" in str(http.posted[-1])
    assert FakeClient.instances[0].disconnected is True


def test_run_up_notice_carries_the_journal_and_webhook_links(config, monkeypatch):
    monkeypatch.setattr(relay.tv_alerts, "JOURNAL_URL", "https://example.test/sheet")
    monkeypatch.setattr(relay.tv_alerts, "TV_PUBLIC_URL", "https://tv.example.test")
    monkeypatch.setattr(relay.tv_alerts, "TV_WEBHOOK_SECRET", "s3cret")
    monkeypatch.setattr(relay.tv_alerts, "TV_PORT", 0)  # ephemeral: no clash

    async def disconnect_immediately(client):
        return None

    http, _ = _run_relay(monkeypatch, disconnect_immediately)

    up = str(http.posted[0])
    assert "📒 https://example.test/sheet" in up
    # The secret is the webhook's only auth: shown masked, handed out by /links.
    assert "📡 https://tv.example.test/tv/… (/links)" in up
    assert "s3cret" not in up


def test_run_announces_speaking_hours_with_a_speaker(config, monkeypatch):
    class FakeAudio:
        def shutdown(self):
            pass

    monkeypatch.setattr(relay.speaker, "enabled", lambda: True)
    monkeypatch.setattr(relay.speaker, "serve_forever", FakeAudio)
    monkeypatch.setattr(relay.speaker, "hours_text", lambda: "23:00–08:00")

    async def no_lifecycle(text):
        return False

    monkeypatch.setattr(relay.speaker, "lifecycle", no_lifecycle)

    async def disconnect_immediately(client):
        return None

    http, _ = _run_relay(monkeypatch, disconnect_immediately)

    assert "🔊 23:00–08:00" in str(http.posted[0])


def test_run_speaks_its_own_lifecycle(config, monkeypatch):
    class FakeAudio:
        def shutdown(self):
            pass

    said: list[str] = []

    async def fake_lifecycle(text):
        said.append(text)
        return True

    monkeypatch.setattr(relay.speaker, "enabled", lambda: True)
    monkeypatch.setattr(relay.speaker, "serve_forever", FakeAudio)
    monkeypatch.setattr(relay.speaker, "lifecycle", fake_lifecycle)

    async def disconnect_immediately(client):
        return None

    _run_relay(monkeypatch, disconnect_immediately)

    assert said == ["Relay up", "Relay down"]


def test_run_starts_the_bybit_watcher_when_keyed(config, monkeypatch):
    started = []

    async def fake_poll(http, send, speak, send_photo):
        started.append((send, speak, send_photo))
        await asyncio.sleep(3600)  # runs until the relay cancels it

    money_started = []

    async def fake_money_poll(http, send):
        money_started.append(send)
        await asyncio.sleep(3600)

    monkeypatch.setattr(relay.bybit_watch, "enabled", lambda: True)
    monkeypatch.setattr(relay.bybit_watch, "poll", fake_poll)
    monkeypatch.setattr(relay.bybit_watch, "money_poll", fake_money_poll)

    async def disconnect_immediately(client):
        return None

    _run_relay(monkeypatch, disconnect_immediately)

    assert len(started) == 1
    assert started[0][1] is relay.speaker.trade
    assert len(money_started) == 1


def test_run_starts_the_sizer_when_opted_in(config, monkeypatch):
    started = []

    async def fake_poll(http, send):
        started.append(send)
        await asyncio.sleep(3600)  # runs until the relay cancels it

    monkeypatch.setattr(relay.sizer, "enabled", lambda: True)
    monkeypatch.setattr(relay.sizer, "poll", fake_poll)

    async def disconnect_immediately(client):
        return None

    _run_relay(monkeypatch, disconnect_immediately)

    assert len(started) == 1


def test_run_starts_the_ip_watcher_when_enabled(config, monkeypatch):
    started = []

    async def fake_poll(http, send, speak):
        started.append(speak)
        await asyncio.sleep(3600)  # runs until the relay cancels it

    monkeypatch.setattr(relay.ip_watch, "enabled", lambda: True)
    monkeypatch.setattr(relay.ip_watch, "poll", fake_poll)

    async def disconnect_immediately(client):
        return None

    _run_relay(monkeypatch, disconnect_immediately)

    assert started == [relay.speaker.urgent]


def test_run_starts_the_weekly_journal_when_sheets_are_wired(config, monkeypatch):
    started = []

    async def fake_weekly(http):
        started.append(http)
        await asyncio.sleep(3600)  # runs until the relay cancels it

    monkeypatch.setattr(relay.sheets, "enabled", lambda: True)
    monkeypatch.setattr(relay.sheets, "weekly", fake_weekly)

    async def disconnect_immediately(client):
        return None

    _run_relay(monkeypatch, disconnect_immediately)

    assert len(started) == 1


def test_run_starts_the_tv_webhook_when_a_secret_is_set(config, monkeypatch):
    stopped = []

    class FakeWebhook:
        def shutdown(self):
            stopped.append(True)

    started = []

    def fake_serve(loop, queue):
        started.append(queue)
        return FakeWebhook()

    async def fake_pump(queue, send, speak, price_of=None):
        await asyncio.sleep(3600)  # runs until the relay cancels it

    monkeypatch.setattr(relay.tv_alerts, "enabled", lambda: True)
    monkeypatch.setattr(relay.tv_alerts, "serve", fake_serve)
    monkeypatch.setattr(relay.tv_alerts, "pump", fake_pump)

    async def disconnect_immediately(client):
        return None

    _run_relay(monkeypatch, disconnect_immediately)

    assert len(started) == 1
    assert stopped == [True]  # the webhook came down with the relay


def test_run_does_not_speak_lifecycle_without_a_speaker(config, monkeypatch):
    said: list[str] = []

    async def fake_lifecycle(text):
        said.append(text)
        return True

    monkeypatch.setattr(relay.speaker, "enabled", lambda: False)
    monkeypatch.setattr(relay.speaker, "lifecycle", fake_lifecycle)

    async def disconnect_immediately(client):
        return None

    _run_relay(monkeypatch, disconnect_immediately)

    assert said == []


def test_run_up_notice_stays_plain_without_a_speaker(config, monkeypatch):
    monkeypatch.setattr(relay.speaker, "enabled", lambda: False)

    async def disconnect_immediately(client):
        return None

    http, _ = _run_relay(monkeypatch, disconnect_immediately)

    assert "🔊" not in str(http.posted[0])


def test_run_shuts_down_on_sigterm(config, monkeypatch):
    async def signal_then_hang(client):
        callback, args = _handlers[signal.SIGTERM]
        callback(*args)
        callback(*args)  # second delivery must not overwrite the reason
        await asyncio.sleep(3600)

    _handlers: dict = {}

    def make_client(session, api_id, api_hash):
        client = FakeClient(session, api_id, api_hash)
        client.on_run = signal_then_hang
        return client

    http = FakeHTTP()
    real_get_loop = asyncio.get_running_loop
    monkeypatch.setattr(relay, "TelegramClient", make_client)
    monkeypatch.setattr(relay.httpx, "AsyncClient", lambda *a, **kw: http)
    monkeypatch.setattr(
        relay.asyncio,
        "get_running_loop",
        lambda: RecordingLoop(real_get_loop(), _handlers),
    )

    asyncio.run(relay.run())

    last = str(http.posted[-1])
    assert "SIGTERM" in last
    assert last.startswith("🔴")


def test_run_relays_alerts_and_skips_noise(config, monkeypatch):
    async def feed_messages(client):
        await client.handler(SimpleNamespace(raw_text="Bot started"))
        await client.handler(
            SimpleNamespace(
                raw_text=(
                    "🔔 #OPUSDT OPUSDT, Crossing 0.10282\n"
                    "-  exchange:  #BybitFutures\n"
                    "-  trend: 📈\n"
                    "-  price: 0.10277"
                )
            )
        )

    http, _ = _run_relay(monkeypatch, feed_messages)

    # startup notice, the one relayed alert, shutdown notice — the noise line
    # never reaches Telegram.
    assert http.posted[1] == "OP 📈 0.10277"
    assert len(http.posted) == 3


class FakeWatchedEvent:
    """A message from a watched user, as the watched-user handler sees it."""

    def __init__(self, raw_text, sender=None, chat=None, message_id=7):
        self.raw_text = raw_text
        self.message = SimpleNamespace(id=message_id)
        self._sender = sender if sender is not None else SimpleNamespace(username="some_trader")
        self._chat = chat if chat is not None else SimpleNamespace(title="Trading Club")

    async def get_sender(self):
        return self._sender

    async def get_chat(self):
        return self._chat


def test_run_relays_watched_user_messages(config, monkeypatch):
    async def feed(client):
        await client.handlers[1](FakeWatchedEvent("placing a grid on OP"))

    http, _ = _run_relay(monkeypatch, feed)

    assert http.posted[1] == "👤 @some_trader · Trading Club:\nplacing a grid on OP"


def test_watched_handler_skips_messages_without_text(config, monkeypatch):
    async def feed(client):
        await client.handlers[1](FakeWatchedEvent(""))

    http, _ = _run_relay(monkeypatch, feed)

    # Only the lifecycle notices — a sticker or photo has nothing to relay.
    assert len(http.posted) == 2


def test_watched_handler_falls_back_when_names_are_missing(config, monkeypatch):
    async def feed(client):
        await client.handlers[1](
            FakeWatchedEvent(
                "no names here",
                sender=SimpleNamespace(username=None, first_name="Alexey"),
                chat=SimpleNamespace(username=None),
            )
        )
        await client.handlers[1](
            FakeWatchedEvent(
                "nobody at all",
                sender=SimpleNamespace(username=None, first_name=None),
                chat=SimpleNamespace(username="lexx_club"),
            )
        )

    http, _ = _run_relay(monkeypatch, feed)

    assert http.posted[1] == "👤 @Alexey · ?:\nno names here"
    assert (
        http.posted[2] == '👤 @? · <a href="https://t.me/lexx_club/7">lexx_club</a>:\nnobody at all'
    )


def test_watched_handler_truncates_to_telegram_limit(config, monkeypatch):
    async def feed(client):
        await client.handlers[1](FakeWatchedEvent("x" * 5000))

    http, _ = _run_relay(monkeypatch, feed)

    assert len(http.posted[1]) <= 4000
    assert http.posted[1].endswith("x")


def test_watched_handler_links_a_private_supergroup(config, monkeypatch):
    async def feed(client):
        await client.handlers[1](
            FakeWatchedEvent(
                "the voice is gone",
                chat=SimpleNamespace(
                    title="TF by Gussardi", username=None, megagroup=True, id=123456
                ),
                message_id=42,
            )
        )

    http, _ = _run_relay(monkeypatch, feed)

    assert http.posted[1] == (
        '👤 @some_trader · <a href="https://t.me/c/123456/42">TF by Gussardi</a>:\nthe voice is gone'
    )


def test_watched_handler_escapes_foreign_markup(config, monkeypatch):
    async def feed(client):
        await client.handlers[1](FakeWatchedEvent("beware <b> & such"))

    http, _ = _run_relay(monkeypatch, feed)

    assert http.posted[1] == "👤 @some_trader · Trading Club:\nbeware &lt;b&gt; &amp; such"


def test_run_without_watch_users_registers_only_the_alert_handler(config, monkeypatch):
    monkeypatch.setattr(relay, "WATCH_USERS", [])

    async def nothing(client):
        return None

    _run_relay(monkeypatch, nothing)

    assert len(FakeClient.instances[0].handlers) == 1


def test_run_stops_the_audio_server_it_started(config, monkeypatch):
    """With a speaker configured, the file server must come down with the relay."""
    stopped = []

    class FakeAudio:
        def shutdown(self):
            stopped.append(True)

    spoken: list[str] = []

    async def fake_announce(compact, counter):
        spoken.append(compact)
        return True

    async def no_lifecycle(text):
        return False

    monkeypatch.setattr(relay.speaker, "enabled", lambda: True)
    monkeypatch.setattr(relay.speaker, "serve_forever", FakeAudio)
    monkeypatch.setattr(relay.speaker, "announce", fake_announce)
    monkeypatch.setattr(relay.speaker, "lifecycle", no_lifecycle)

    async def one_alert(client):
        await client.handler(
            SimpleNamespace(
                raw_text=(
                    "🔔 #OPUSDT OPUSDT, Crossing 0.10282\n"
                    "-  exchange:  #BybitFutures\n"
                    "-  trend: 📈\n"
                    "-  price: 0.10277"
                )
            )
        )

    _run_relay(monkeypatch, one_alert)

    assert stopped == [True]
    assert spoken == ["OP 📈 0.10277"]


# --------------------------------------------------------------------------- #
#  main                                                                        #
# --------------------------------------------------------------------------- #
def test_main_runs_the_relay(monkeypatch):
    called = []

    async def fake_run():
        called.append("run")

    monkeypatch.setattr(relay.sys, "argv", ["relay.py"])
    monkeypatch.setattr(relay, "run", fake_run)

    relay.main()

    assert called == ["run"]


def test_main_check_flag_runs_the_check(monkeypatch):
    called = []

    async def fake_check():
        called.append("check")

    monkeypatch.setattr(relay.sys, "argv", ["relay.py", "--check"])
    monkeypatch.setattr(relay, "check", fake_check)

    relay.main()

    assert called == ["check"]


def test_run_starts_forwarding_errors_to_the_chat(config, monkeypatch):
    """The journal refused for five days and the only trace was the log."""
    installed = {}

    def fake_watch(loop, send):
        installed["loop"], installed["send"] = loop, send
        return None

    monkeypatch.setattr(relay.errors, "watch", fake_watch)

    async def disconnect_immediately(client):
        return None

    _run_relay(monkeypatch, disconnect_immediately)

    assert installed["send"] is not None


def test_run_publishes_the_command_menu(config, monkeypatch):
    """Without setMyCommands the chat offers no menu button at all."""

    async def disconnect_immediately(client):
        return None

    http, _ = _run_relay(monkeypatch, disconnect_immediately)

    assert "setMyCommands" in http.called


def test_run_up_notice_carries_the_external_ip(config, monkeypatch):
    async def fake_current(http):
        return "203.0.113.7"

    monkeypatch.setattr(relay.ip_watch, "current", fake_current)

    async def disconnect_immediately(client):
        return None

    http, _ = _run_relay(monkeypatch, disconnect_immediately)

    assert "🌐 203.0.113.7" in str(http.posted[0])


def test_run_up_notice_skips_an_unanswerable_ip(config, monkeypatch):
    async def broken_current(http):
        raise OSError("no network")

    monkeypatch.setattr(relay.ip_watch, "current", broken_current)

    async def disconnect_immediately(client):
        return None

    http, _ = _run_relay(monkeypatch, disconnect_immediately)

    assert "🌐" not in str(http.posted[0])


def test_every_command_handler_reaches_a_real_function():
    """A lambda's body does not run when the table is built.

    So a name misspelled in one, or a module nobody imported, stays invisible
    until the command is first used. 17.10.2026: `capture` called tv_shot,
    which relay.py did not import, and because _status swallows its own
    failures /status simply went on without the version line. Calling each
    handler once — and never awaiting what comes back — runs exactly the
    lambda body, which is the part no other test reaches.
    """
    import dataclasses
    import inspect

    handlers = relay._command_handlers(cast(httpx.AsyncClient, FakeHTTP()), "")
    called = []
    for field in dataclasses.fields(handlers):
        made = getattr(handlers, field.name)
        if not callable(made):
            continue
        # One empty string per argument: nothing is awaited, so no handler
        # gets as far as looking at it.
        count = len(inspect.signature(made).parameters)
        answer = made(*[""] * count)
        if inspect.iscoroutine(answer):
            answer.close()
        called.append(field.name)

    # Every callable field, and the one that was broken among them.
    assert "capture" in called
    assert len(called) == sum(1 for f in dataclasses.fields(handlers) if f.name != "links")


# --- the noise lives somewhere else --------------------------------------
#
# "Я хочу алармы в отдельный канал", 21.10.2026. TARGET_CHAT_ID had carried
# everything: the alerts, the watched users, every error, and the trading
# in among them.


@pytest.fixture
def split(monkeypatch):
    """One group per stream, the way the account is actually set up."""
    monkeypatch.setattr(relay, "ALERTS_CHAT_ID", "-1009999")
    monkeypatch.setattr(relay, "ERRORS_CHAT_ID", "-1008888")
    monkeypatch.setattr(relay, "WATCHED_CHAT_ID", "-1007777")
    monkeypatch.setattr(relay, "DAILY_CHAT_ID", "-1006666")


def _where(http, needle):
    """Which chat the one message containing `needle` went to."""
    return [chat for chat, text in http.sent_to if needle in str(text)]


# One real alert, in the shape the source bot sends them.
ALERT = "🔔 #OPUSDT OPUSDT, Crossing 0.10282 -  trend: 📈 -  price: 0.10277"


def test_an_alert_goes_to_the_alerts_chat(config, split, monkeypatch):
    async def feed(client):
        await client.handlers[0](FakeWatchedEvent(ALERT))

    http, _ = _run_relay(monkeypatch, feed)

    assert _where(http, "OP 📈 0.10277") == ["-1009999"]


def test_a_watched_message_goes_to_its_own_chat(config, split, monkeypatch):
    async def feed(client):
        await client.handlers[1](FakeWatchedEvent("beware <b> & such"))

    http, _ = _run_relay(monkeypatch, feed)

    assert _where(http, "some_trader") == ["-1007777"]


def test_an_error_goes_to_its_own_chat(config, split, monkeypatch):
    """Taken from the sender the relay hands the error handler, and used."""
    senders: list[Callable[[str], Coroutine[object, object, bool]]] = []

    def fake_watch(loop, send):
        senders.append(send)
        return None

    monkeypatch.setattr(relay.errors, "watch", fake_watch)

    async def feed(client):
        return None

    http, _ = _run_relay(monkeypatch, feed)
    assert senders, "the relay never started the error reporting"
    asyncio.run(senders[0]("⛔️ relay.bybit: boom"))

    assert _where(http, "boom") == ["-1008888"]


def test_the_daily_summary_goes_to_its_own_chat(config, split, monkeypatch):
    """Caught by taking the sender the relay hands daily_poll and using it."""
    senders: list[Callable[[str], Coroutine[object, object, bool]]] = []

    shooters: list[Callable[..., Coroutine[object, object, bool]]] = []

    async def fake_daily(http, send, send_photo=None):
        senders.append(send)
        shooters.append(send_photo)

    async def idle(*a, **kw):
        return None

    # The watchers only start with Bybit keys; the rest are stubbed so the
    # run tears down cleanly on the fake client.
    monkeypatch.setattr(relay.bybit_watch, "enabled", lambda: True)
    monkeypatch.setattr(relay.bybit_watch, "daily_poll", fake_daily)
    monkeypatch.setattr(relay.bybit_watch, "poll", idle)
    monkeypatch.setattr(relay.bybit_watch, "money_poll", idle)

    async def feed(client):
        return None

    http, _ = _run_relay(monkeypatch, feed)
    assert senders, "the relay never started the daily summary"
    asyncio.run(senders[0]("📊 Итог дня"))
    asyncio.run(shooters[0]("📈 Итог недели", b"png"))

    assert _where(http, "Итог дня") == ["-1006666"]
    assert _where(http, "Итог недели") == ["-1006666"]


def test_the_trading_stays_in_the_main_chat(config, split, monkeypatch):
    """The whole point: what is left there is the account, not the noise."""

    async def nothing(client):
        return None

    http, _ = _run_relay(monkeypatch, nothing)

    # The lifecycle notices are the relay talking about itself, not an alert.
    assert _where(http, "bybit-tv-sizer") == ["777", "777"]


def test_without_a_channel_everything_stays_where_it_was(config, monkeypatch):
    async def feed(client):
        await client.handlers[0](FakeWatchedEvent(ALERT))

    http, _ = _run_relay(monkeypatch, feed)

    assert _where(http, "OP 📈 0.10277") == ["777"]


def test_a_channel_that_refuses_does_not_swallow_the_message(config, split, monkeypatch):
    """A mistyped id must not be able to silence the error channel."""
    tried: list[object] = []

    class Picky(FakeHTTP):
        async def post(self, url, json=None, data=None, files=None, timeout=None):
            if json is not None and "text" in json:
                tried.append(json.get("chat_id"))
                if json.get("chat_id") == "-1009999":
                    return FakeResponse(payload={"ok": False, "description": "chat not found"})
            return await super().post(url, json=json, data=data, files=files, timeout=timeout)

    http = Picky()
    monkeypatch.setattr(relay.httpx, "AsyncClient", lambda *a, **k: http)
    assert asyncio.run(relay.send_to(http, "-1009999", "⛔️ something broke")) is True

    # Asked the channel first, then the chat that is certainly watched.
    assert tried == ["-1009999", "777"]


# --- the dead hand, from the relay's side ---------------------------------


def test_the_down_notice_carries_what_was_left_unattended(config, monkeypatch):
    async def parting(http):
        return "🤚 стоп на выходе: BTC 80288.8"

    monkeypatch.setattr(relay.bybit_watch, "dead_hand", parting)

    async def nothing(client):
        return None

    http, _ = _run_relay(monkeypatch, nothing)

    down = [t for t in http.posted if str(t).startswith("🔴")][0]
    assert "🤚 стоп на выходе: BTC 80288.8" in down


def test_a_dead_hand_that_hangs_does_not_hold_the_shutdown(config, monkeypatch, caplog):
    """The stop grace is 30s; a hung exchange must not turn it into a kill."""

    async def forever(http):
        await asyncio.sleep(60)
        return "never"

    monkeypatch.setattr(relay, "DEAD_HAND_SEC", 0.05)
    monkeypatch.setattr(relay.bybit_watch, "dead_hand", forever)

    async def nothing(client):
        return None

    with caplog.at_level("ERROR", logger="relay"):
        http, _ = _run_relay(monkeypatch, nothing)

    down = [t for t in http.posted if str(t).startswith("🔴")][0]
    assert "не успел проверить стопы" in down
    assert "ran out of time" in caplog.text


def test_a_dead_hand_that_throws_still_lets_the_relay_stop(config, monkeypatch):
    async def boom(http):
        raise OSError("exchange down")

    monkeypatch.setattr(relay.bybit_watch, "dead_hand", boom)

    async def nothing(client):
        return None

    http, _ = _run_relay(monkeypatch, nothing)

    down = [t for t in http.posted if str(t).startswith("🔴")][0]
    assert "не смог проверить стопы" in down
