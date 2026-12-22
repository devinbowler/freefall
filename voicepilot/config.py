"""Settings, paths, the stored API key and the process environment."""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

# Run from source, everything lives in this folder. As the packaged app (PyInstaller),
# the program may sit anywhere (Downloads, Program Files), so what it writes - settings,
# the log and the downloaded speech model - goes in the user's own app-data folder.
FROZEN = bool(getattr(sys, "frozen", False))
if FROZEN:
    ROOT = Path(sys.executable).resolve().parent
    _HOME = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Voice Pilot"
    DATA_DIR = _HOME / "data"
    MODELS_DIR = _HOME / "models"
    ASSETS_DIR = Path(getattr(sys, "_MEIPASS", ROOT)) / "assets"
else:
    ROOT = Path(__file__).resolve().parent.parent
    DATA_DIR = ROOT / "data"
    MODELS_DIR = ROOT / "models"
    ASSETS_DIR = ROOT / "assets"
SETTINGS_PATH = DATA_DIR / "settings.json"
LOG_PATH = DATA_DIR / "voicepilot.log"

KEYRING_SERVICE = "VoicePilot"
KEYRING_USER = "anthropic_api_key"

# Prices of the models the app may use: id -> (name, $ per million input, output tokens).
# Which one does the work is not a setting: see router.py.
MODELS: dict[str, tuple[str, float, float]] = {
    "claude-opus-5-5": ("Claude Opus 5.5 · most reliable", 4.00, 20.00),
    "claude-sonnet-5-5": ("Claude Sonnet 5.5 · faster, lighter on usage", 2.00, 10.00),
    "claude-haiku-5-5": ("Claude Haiku 5.5 · fastest, lightest on usage", 0.10, 0.50),
    "claude-fable-5-2": ("Claude Fable 5.2 · most capable, slowest", 8.00, 40.00),
}
FAST_MODE_MODELS = {"claude-opus-5-5", "claude-fable-5-2"}
# How the app reaches Claude: the user's Claude plan sign-in, or an Anthropic API key.
CONNECTIONS = ("plan", "api")


def plan_included() -> bool:
    """Is the Claude Code needed for a Claude plan sign-in here? (The downloadable app
    leaves it out, about 300 MB, and works with an API key.) Does not import it."""
    try:
        spec = importlib.util.find_spec("claude_agent_sdk")
    except (ImportError, ValueError):
        return False
    if spec is None or not spec.origin:
        return False
    return (Path(spec.origin).parent / "_bundled" / "claude.exe").is_file()
THEMES = ("system", "light", "dark")
# When it listens: all the time, for its name ("always"), or with the talk key
# ("hold": tap it and speak, and it stops when you do; or hold it while you speak).
LISTEN_MODES = ("always", "hold")
# How quickly the on-screen cursor glides and text is typed, slowest first.
CURSOR_SPEEDS = ("relaxed", "normal", "fast")

VK_CONTROL, VK_SHIFT, VK_SPACE = 0x11, 0x10, 0x20

log = logging.getLogger("voicepilot")


@dataclass
class Settings:
    # Keys held together to talk, as generic virtual-key codes. Default: Ctrl+Shift+Space.
    hotkey: list[int] = field(default_factory=lambda: [VK_CONTROL, VK_SHIFT, VK_SPACE])
    connection: str = "plan"      # "plan" = Claude subscription sign-in, "api" = API key
    theme: str = "system"         # "system", "light" or "dark"
    listen_mode: str = "always"   # "always": hears its name; "hold": with the talk key
    show_bar: bool = True         # keep the small bar at the bottom of the screen
    memory: str = "auto"          # the speech model: "auto", "ready" (kept) or "light"
    muted: bool = False           # always listening, but switched off with the key for now
    follow_ups: bool = True       # after an exchange, take follow-ups without the name
    deep_work: bool = True        # hand code, drawing and long writing to a stronger model
    mic_device: str = ""          # input device name; empty = Windows default
    mic_warm_seconds: int = 45    # keep the mic open this long after use; 0 = never, -1 = always
    attach_screenshot: bool = True
    sounds: bool = True
    stop_on_mouse_takeover: bool = True
    show_cursor: bool = True      # draw Voice Pilot's own pointer badge while it works
    cursor_speed: str = "normal"  # "relaxed", "normal" or "fast"
    max_steps: int = 80           # model round trips allowed for one spoken command
    screenshot_max_edge: int = 1280   # Anthropic's recommended size for computer use
    session_idle_seconds: int = 270   # start a fresh conversation after this much quiet
    stt_threads: int = 4

    def validate(self) -> None:
        if self.connection not in CONNECTIONS:
            self.connection = "plan"
        if self.connection == "plan" and not plan_included():
            self.connection = "api"
        if self.theme not in THEMES:
            self.theme = "system"
        if self.listen_mode not in LISTEN_MODES:
            self.listen_mode = "always"
        if self.memory not in ("auto", "ready", "light"):
            self.memory = "auto"
        if self.cursor_speed not in CURSOR_SPEEDS:
            self.cursor_speed = "normal"
        if not isinstance(self.hotkey, list) or not self.hotkey or not all(
                isinstance(v, int) and 0 < v < 256 for v in self.hotkey):
            self.hotkey = [VK_CONTROL, VK_SHIFT, VK_SPACE]
        self.max_steps = max(5, min(int(self.max_steps), 200))
        self.screenshot_max_edge = max(960, min(int(self.screenshot_max_edge), 2576))
        self.session_idle_seconds = max(30, int(self.session_idle_seconds))
        self.stt_threads = max(1, min(int(self.stt_threads), 16))
        self.mic_warm_seconds = max(-1, int(self.mic_warm_seconds))


def load_settings() -> Settings:
    settings = Settings()
    try:
        raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        settings.validate()          # e.g. no Claude Code in this install: use an API key
        return settings
    except (OSError, ValueError) as err:
        log.warning("could not read settings (%s); using defaults", err)
        settings.validate()
        return settings
    known = {f.name: f for f in fields(Settings)}
    for key, value in raw.items() if isinstance(raw, dict) else ():
        if key in known and isinstance(value, type(getattr(settings, key))):
            setattr(settings, key, value)
    settings.validate()
    return settings


def save_settings(settings: Settings) -> None:
    settings.validate()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
    os.replace(tmp, SETTINGS_PATH)


# ------------------------------------------------------------------- API key
# The key lives in Windows Credential Manager, never in a file in this folder.

def get_api_key() -> str | None:
    try:
        import keyring
        return keyring.get_password(KEYRING_SERVICE, KEYRING_USER) or None
    except Exception as err:  # keyring backends raise their own types
        log.warning("could not read the API key from Credential Manager: %s", err)
        return None


def set_api_key(key: str) -> None:
    import keyring
    keyring.set_password(KEYRING_SERVICE, KEYRING_USER, key.strip())


def delete_api_key() -> None:
    try:
        import keyring
        keyring.delete_password(KEYRING_SERVICE, KEYRING_USER)
    except Exception:
        pass


# Credentials found in the environment at start-up. They are taken out of the
# environment (see isolate_environment) so that a plan sign-in is never silently
# replaced by an API key, and handed to the API connection explicitly instead.
_env_credentials: dict[str, str] = {}
_HOST_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID")
_HOST_PREFIXES = ("CLAUDE_CODE_", "CLAUDE_AGENT_SDK_", "CLAUDE_PREVIEW_")


def isolate_environment() -> None:
    """Make this process's environment safe to hand to the Claude Code it starts.

    * An API key in the environment outranks a plan sign-in inside Claude Code, which
      would quietly bill the API. Keys are removed here and kept for the API connection.
    * When Voice Pilot is itself started from inside a Claude Code session, that
      session's private variables (its proxy address, session ids) must not leak into
      ours: they would point our Claude Code at someone else's session.
    """
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        value = os.environ.pop(name, None)
        if value:
            _env_credentials[name] = value
    if any(marker in os.environ for marker in _HOST_MARKERS):
        for name in list(os.environ):
            if (name in ("CLAUDECODE", "CLAUDE_PID", "ANTHROPIC_BASE_URL")
                    or name.startswith(_HOST_PREFIXES)):
                del os.environ[name]


def env_credentials() -> dict[str, str]:
    return dict(_env_credentials)


def has_api_credentials() -> bool:
    """A saved key, or credentials the Anthropic SDK can find by itself (an
    environment variable, or a profile left by ``ant auth login``)."""
    return bool(get_api_key() or _env_credentials or os.environ.get("ANTHROPIC_API_KEY")
                or os.environ.get("ANTHROPIC_AUTH_TOKEN")
                or (Path.home() / ".config" / "anthropic").is_dir())
