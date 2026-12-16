"""The Claude plan sign-in: who is signed in, and how to sign in.

Voice Pilot does not handle the sign-in itself. It asks the Claude Code program that
ships inside Anthropic's Agent SDK, which keeps the sign-in in the user's own
``.claude`` folder (the same one the Claude desktop app's Code tab uses).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

log = logging.getLogger("voicepilot.account")

_PLAN_NAMES = {"free": "Free", "pro": "Pro", "max": "Max", "ultra": "Ultra", "team": "Team",
               "enterprise": "Enterprise"}
_CACHE_SECONDS = 600.0


@dataclass(frozen=True)
class Status:
    signed_in: bool = False
    plan: str = ""              # "Team", "Max", ... ("" when unknown)
    email: str = ""
    organization: str = ""
    problem: str = ""           # why the check itself failed, if it did

    @property
    def summary(self) -> str:
        if self.problem:
            return self.problem
        if not self.signed_in:
            return "Not signed in"
        plan = f"Claude {self.plan} plan" if self.plan else "Claude plan"
        return f"Signed in · {plan}"


_lock = threading.Lock()
_cached: Status | None = None
_cached_at = 0.0


def cli_path() -> Path | None:
    """The Claude Code program bundled with the Agent SDK, if it is installed."""
    try:
        import claude_agent_sdk
    except Exception as err:
        # The downloadable app leaves it out on purpose: it runs on an API key.
        log.info("Claude Code is not included here (%s); use an API key", err)
        return None
    path = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude.exe"
    return path if path.is_file() else None


def _expired(value) -> bool:
    """True when ``loginExpiresAt`` (an ISO time, or seconds/milliseconds) has passed."""
    if not value:
        return False
    try:
        if isinstance(value, (int, float)):
            seconds = value / 1000 if value > 1e11 else value
            return seconds < time.time()
        when = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt.timezone.utc)
        return when < dt.datetime.now(dt.timezone.utc)
    except (ValueError, OverflowError, OSError):
        return False


def parse_status(text: str) -> Status:
    """Turn the output of ``claude auth status`` into a Status."""
    try:
        data = json.loads(text)
    except ValueError:
        return Status(problem="Could not read the sign-in status")
    if not isinstance(data, dict):
        return Status(problem="Could not read the sign-in status")
    method = str(data.get("authMethod") or "")
    signed_in = bool(data.get("loggedIn")) and method in ("claude.ai", "oauth_token")
    if bool(data.get("loggedIn")) and not signed_in:
        return Status(problem="Claude Code is using an API key, not a Claude plan")
    if signed_in and _expired(data.get("loginExpiresAt")):
        return Status(problem="Your sign-in has expired")
    plan = str(data.get("subscriptionType") or "").lower()
    return Status(signed_in=signed_in, plan=_PLAN_NAMES.get(plan, plan.title()),
                  email=str(data.get("email") or ""),
                  organization=str(data.get("orgName") or ""))


def check(timeout: float = 45.0) -> Status:
    """Ask Claude Code who is signed in. Blocks for a second or three."""
    global _cached, _cached_at
    cli = cli_path()
    if cli is None:
        status = Status(problem="Claude Code is missing from this install")
    else:
        try:
            done = subprocess.run([str(cli), "auth", "status"], capture_output=True, text=True,
                                  timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW)
            status = parse_status(done.stdout)
        except subprocess.TimeoutExpired:
            status = Status(problem="Checking the sign-in took too long")
        except OSError as err:
            log.warning("could not run Claude Code: %s", err)
            status = Status(problem="Claude Code could not be started")
    with _lock:
        _cached, _cached_at = status, time.monotonic()
    log.info("plan sign-in: %s", status.summary)
    return status


def cached() -> Status | None:
    """The last known status, or None if it has never been checked or is stale."""
    with _lock:
        if _cached is not None and time.monotonic() - _cached_at < _CACHE_SECONDS:
            return _cached
    return None


def remember(status: Status) -> None:
    global _cached, _cached_at
    with _lock:
        _cached, _cached_at = status, time.monotonic()


def forget() -> None:
    global _cached
    with _lock:
        _cached = None


def check_async(done: Callable[[Status], None] | None = None) -> None:
    def work() -> None:
        status = check()
        if done is not None:
            done(status)

    threading.Thread(target=work, name="plan-status", daemon=True).start()


def sign_in_command(cli: Path, *arguments: str, keep_open: bool = True) -> str:
    """A cmd.exe line that runs Claude Code and then waits, so the outcome can be read."""
    tail = " & echo. & pause" if keep_open else ""
    return (f'cmd.exe /d /s /c "title Voice Pilot: sign in to Claude & "{cli}" '
            f'{" ".join(arguments)}{tail}"')


def start_sign_in() -> bool:
    """Open a console window in which Claude Code walks the user through signing in.

    The user completes it in their browser; Voice Pilot never sees the password.
    """
    cli = cli_path()
    if cli is None:
        return False
    try:
        subprocess.Popen(sign_in_command(cli, "auth", "login"),
                         creationflags=subprocess.CREATE_NEW_CONSOLE)
    except OSError as err:
        log.warning("could not start the sign-in: %s", err)
        return False
    forget()
    return True


def hide_console() -> None:
    """Keep Claude Code from flashing a console window when a windowless app starts it.

    The Agent SDK starts it without asking Windows to hide the console, which is fine
    from a terminal but not from a tray app. Only that one program is affected.
    """
    cli = cli_path()
    if cli is None or getattr(subprocess.Popen, "_voicepilot", False):
        return
    ours = os.path.normcase(str(cli))
    original = subprocess.Popen.__init__

    def quiet(self, args, *rest, **kwargs):
        try:
            program = args if isinstance(args, (str, bytes, os.PathLike)) else args[0]
            match = os.path.normcase(os.fspath(program)) == ours
        except Exception:
            match = False
        flags = kwargs.get("creationflags") or 0
        if match and not flags & subprocess.CREATE_NEW_CONSOLE:
            kwargs["creationflags"] = flags | subprocess.CREATE_NO_WINDOW
        original(self, args, *rest, **kwargs)

    subprocess.Popen.__init__ = quiet
    subprocess.Popen._voicepilot = True
