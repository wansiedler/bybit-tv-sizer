"""Tests for the two one-shot setup scripts.

`chat_id.py` is a script, not a module: everything happens at import time. It is
executed here from its own file into a throwaway module namespace, with httpx
and the environment replaced, so importing it never calls Telegram.
"""

import importlib.util
import os
import stat
from pathlib import Path

import dotenv
import httpx
import pytest

REPO = Path(__file__).parent


def _load_script(name: str, path: Path):
    """Execute a script file into a throwaway module and hand it back."""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- #
#  chat_id.py                                                                  #
# --------------------------------------------------------------------------- #
def _exec_chat_id(monkeypatch, payload, token="token"):
    """Run chat_id.py top to bottom with a canned getUpdates answer."""

    class FakeResponse:
        def json(self):
            return payload

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **kw: None)
    monkeypatch.setattr(httpx, "get", lambda url, timeout=None: FakeResponse())
    if token is None:
        monkeypatch.delenv("BOT_TOKEN", raising=False)
    else:
        monkeypatch.setenv("BOT_TOKEN", token)

    return _load_script("chat_id_under_test", REPO / "chat_id.py")


def test_chat_id_exits_without_token(monkeypatch):
    with pytest.raises(SystemExit) as exit_info:
        _exec_chat_id(monkeypatch, payload={}, token=None)

    assert "Missing BOT_TOKEN" in str(exit_info.value)


def test_chat_id_exits_on_api_error(monkeypatch):
    with pytest.raises(SystemExit) as exit_info:
        _exec_chat_id(monkeypatch, payload={"ok": False, "description": "Unauthorized"})

    assert "Telegram API error" in str(exit_info.value)


def test_chat_id_reports_nothing_to_show(monkeypatch, capsys):
    # An update carrying neither a message nor a channel post is skipped.
    _exec_chat_id(monkeypatch, payload={"ok": True, "result": [{"edited_message": {}}]})

    out = capsys.readouterr().out
    assert "No updates yet" in out


def test_chat_id_lists_every_kind_of_chat(monkeypatch, capsys):
    payload = {
        "ok": True,
        "result": [
            {
                "message": {
                    "chat": {
                        "id": 1,
                        "type": "private",
                        "first_name": "Ada",
                        "last_name": "Lovelace",
                    }
                }
            },
            {"channel_post": {"chat": {"id": -100, "type": "channel", "title": "Alerts"}}},
            {"message": {"chat": {"id": 2, "type": "group", "username": "squad"}}},
        ],
    }

    _exec_chat_id(monkeypatch, payload=payload)

    out = capsys.readouterr().out
    assert "TARGET_CHAT_ID candidates:" in out
    assert "private: Ada Lovelace" in out
    assert "channel: Alerts" in out
    assert "group: squad" in out


# --------------------------------------------------------------------------- #
#  setup_env.py                                                                #
# --------------------------------------------------------------------------- #
@pytest.fixture
def setup_env(tmp_path, monkeypatch):
    """Import setup_env with its .env pointed at a temporary directory."""
    monkeypatch.chdir(tmp_path)
    return _load_script("setup_env_under_test", REPO / "setup_env.py")


def test_load_existing_without_file(setup_env):
    assert setup_env.load_existing() == {}


def test_load_existing_skips_comments_and_junk(setup_env, tmp_path):
    (tmp_path / ".env").write_text(
        "# a comment\n\nTG_API_ID=123\nnot-a-pair\nBOT_TOKEN = spaced \n",
        encoding="utf-8",
    )

    assert setup_env.load_existing() == {"TG_API_ID": "123", "BOT_TOKEN": "spaced"}


def test_main_writes_every_answer(setup_env, tmp_path, monkeypatch, capsys):
    plain = iter(["12345", "777", "custom_source"])
    secrets = iter(["hash", "token"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(plain))
    monkeypatch.setattr(setup_env, "getpass", lambda prompt: next(secrets))

    setup_env.main()

    written = dict(
        line.split("=", 1) for line in (tmp_path / ".env").read_text().strip().splitlines()
    )
    assert written["TG_API_ID"] == "12345"
    assert written["TG_API_HASH"] == "hash"
    assert written["BOT_TOKEN"] == "token"
    assert written["TARGET_CHAT_ID"] == "777"
    assert written["SOURCE_CHAT"] == "custom_source"
    assert written["SESSION_NAME"] == "session/lexx_relay"

    mode = stat.S_IMODE(os.stat(tmp_path / ".env").st_mode)
    assert mode == stat.S_IRUSR | stat.S_IWUSR
    assert "wrote .env (0600)" in capsys.readouterr().out


def test_main_keeps_existing_values_on_blank_input(setup_env, tmp_path, monkeypatch, capsys):
    # A secret that is already set must be shown as "already set", never echoed.
    (tmp_path / ".env").write_text("TG_API_ID=999\nTG_API_HASH=old-hash\n", encoding="utf-8")
    prompts: list[str] = []

    def record(prompt):
        prompts.append(prompt)
        return "  "

    monkeypatch.setattr("builtins.input", record)
    monkeypatch.setattr(setup_env, "getpass", record)

    setup_env.main()

    written = dict(
        line.split("=", 1) for line in (tmp_path / ".env").read_text().strip().splitlines()
    )
    assert written["TG_API_ID"] == "999"
    assert written["TG_API_HASH"] == "old-hash"
    assert written["SOURCE_CHAT"] == "source_bot"  # default filled in
    assert written["BOT_TOKEN"] == ""

    assert any("[999]" in p for p in prompts)
    assert any("[already set]" in p for p in prompts)
    assert not any("old-hash" in p for p in prompts)
    assert any("[empty]" in p for p in prompts)


def test_main_reports_nothing_filled(setup_env, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    monkeypatch.setattr(setup_env, "getpass", lambda prompt: "")

    setup_env.main()

    assert "Filled: SOURCE_CHAT" in capsys.readouterr().out


def test_starting_the_bot_restarts_the_capture_service():
    """17.10.2026: three deploys reported success without touching it.

    The capture service runs on the Mac under launchd, not in the
    container, so `docker compose up` leaves it serving whatever code it
    started with — two days old, in that case.
    """
    lines = (REPO / "launchd-start.sh").read_text().splitlines()
    code = [line for line in lines if not line.lstrip().startswith("#")]
    kick = next(
        (n for n, line in enumerate(code) if "kickstart" in line and "tv-capture" in line), None
    )
    # However compose is spelled — plugin, standalone, resolved at runtime —
    # the line that brings the relay up is the one ending in "up -d".
    compose = next(n for n, line in enumerate(code) if line.rstrip().endswith("up -d"))

    assert kick is not None, "launchd-start.sh starts the bot, not the capture"
    # Failing to kick it must not stop the bot from coming up.
    assert code[kick].rstrip().endswith("|| true")
    # And it must happen before the bot, not after it or never.
    assert kick < compose


def test_the_startup_script_asks_where_docker_is():
    """02.11.2026: /usr/local/bin/docker was a symlink to a deleted app.

    Docker Desktop's symlink outlives the app. The relay was still up from
    before, so the only sign would have been silence after the next reboot.
    """
    script = (REPO / "launchd-start.sh").read_text()

    assert "/usr/local/bin/docker compose" not in script, "compose is hardcoded again"
    # Still a candidate — Docker Desktop may come back — but only one of
    # several, and only when it answers.
    assert "/opt/homebrew/opt/docker/bin/docker" in script
    assert "version >/dev/null 2>&1" in script, "a candidate is taken on trust"
    # And it refuses to run rather than exec a path that is not there.
    assert "the relay cannot start" in script


def test_the_startup_script_finds_compose_either_way():
    """A plugin in some builds, a separate binary in others, neither here."""
    script = (REPO / "launchd-start.sh").read_text()

    assert '"$docker" compose version' in script  # the plugin
    assert "docker-compose" in script  # the standalone
    assert 'exec "${compose[@]}" up -d' in script


def test_the_relay_container_has_no_tty():
    """09.11.2026: the daily report arrived twice, with no log to read it in.

    `tty: true` makes the relay's stdout a pty, and Docker records nothing
    that goes to one: two and a half days and 42 restarts left no trace at
    all. PYTHONUNBUFFERED in the Dockerfile is what keeps the lines prompt.
    The tty was only ever for the first interactive login, and that run
    brings its own terminal.
    """
    compose = (REPO / "docker-compose.yml").read_text()

    assert "tty: true" not in compose, "the relay's log goes to a pty again"
    assert "stdin_open: true" not in compose
    # The interactive login must still be documented, or the next first run
    # has no way in.
    assert "run --rm relay python relay.py --check" in compose
