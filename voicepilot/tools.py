"""The assistant's tools: the definitions sent to Claude, and the code that carries them out.

Two families are offered side by side:

* the **computer toolset** (screenshot, click, type, key, scroll, ...), which the
  API defines; calls arrive tagged ``toolset_name == "computer"`` and are carried
  out by :class:`voicepilot.computer.Computer`;
* a few **helper tools** of our own (open an app, find and open the user's files,
  switch windows, read the window's controls, ask the user to confirm).

Everything inside an app is done the way a person would do it, in view: the pointer
glides to each control and clicks it, and text is typed into the fields. There is
deliberately no tool that opens a link with a draft or form already filled in.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Callable

from PIL import ImageChops, ImageStat

from . import files, uia, winapps
from .computer import Computer, InputError, Stopped, image_block, user32, window_title

log = logging.getLogger("voicepilot.tools")

# The API documents this exact wording for calls skipped after a failure in the same turn.
NOT_EXECUTED = "Not executed: an earlier computer action in this turn failed."
TOOLSET = "computer"


# ---------------------------------------------------------------- definitions

def _tool(name: str, description: str, properties: dict | None = None,
          required: tuple[str, ...] = ()) -> dict:
    return {
        "name": name,
        "description": description,
        # Inputs stream as they are generated; in return we validate them ourselves.
        "eager_input_streaming": True,
        "input_schema": {"type": "object", "properties": properties or {},
                         "required": list(required)},
    }


CUSTOM_TOOLS: list[dict] = [
    _tool(
        "open_app",
        "Start a program by its everyday name (Chrome, Excel, Notepad, Spotify, Settings, File "
        "Explorer, ...), or switch to it if it is already open. Much faster and more reliable "
        "than clicking through the Start menu or taskbar. Returns the title of the window now "
        "in front.",
        {"name": {"type": "string", "description": "The app's name as people say it."},
         "new_instance": {"type": "boolean",
                          "description": "True to open another window even if the app is "
                                         "already running. Default false."}},
        ("name",)),
    _tool(
        "find_files",
        "Search the user's PC for files and folders by name: their own folders, OneDrive and "
        "SharePoint libraries and other drives, through the Windows Search index. Answers in "
        "about a second. Use it whenever the user asks for a file, document or folder, instead "
        "of clicking through File Explorer, then open the result with open_path. Returns full "
        "paths, newest first.",
        {"query": {"type": "string",
                   "description": "Words from the name, e.g. 'annual report 2024' or 'grants'. "
                                  "Every word must appear in the name."},
         "folders_only": {"type": "boolean",
                          "description": "True to find only folders. Default false."}},
        ("query",)),
    _tool(
        "open_path",
        "Open a file in its usual app (a PDF in the PDF reader, a document in Word, ...) or a "
        "folder in File Explorer, by its full path as find_files returned it. Does not run "
        "programs; use open_app for those.",
        {"path": {"type": "string", "description": "The full path."}},
        ("path",)),
    _tool(
        "list_windows",
        "List the open application windows, front to back, with their titles and programs."),
    _tool(
        "focus_window",
        "Bring an open window to the front, by part of its title or by app name.",
        {"title": {"type": "string",
                   "description": "Part of the window title, or the app's name."}},
        ("title",)),
    _tool(
        "read_ui",
        "Read the active window's controls through Windows accessibility: each button, link, "
        "text box, menu item and tab with its name, current value and a click point in "
        "screenshot coordinates. Faster and more exact than reading small text from a "
        "screenshot, and the click points are precise. Some apps and web pages expose little; "
        "fall back to the screenshot then.",
        {"include_text": {"type": "boolean",
                          "description": "Also include static text in the window (labels, "
                                         "paragraphs), for reading content. Default false."}}),
    _tool(
        "switch_display",
        "Choose which display screenshots and coordinates refer to, on a PC with several "
        "monitors. By default the display holding the active window is used.",
        {"display": {"type": "integer",
                     "description": "Display number starting at 1, or 0 to go back to "
                                    "following the active window."}},
        ("display",)),
    _tool(
        "confirm_with_user",
        "Show the user a yes/no prompt and wait for their answer. Required before any action "
        "that is hard to undo or that speaks or spends for the user (sending, posting, "
        "deleting, buying, submitting, changing settings, accepting terms). Returns whether "
        "they approved.",
        {"action": {"type": "string",
                    "description": "What you are about to do, in a few plain words, e.g. "
                                   "'Send this email to Dana Lee'."},
         "details": {"type": "string",
                     "description": "Optional: the specifics worth checking, such as "
                                    "recipient, subject, amount or file name."}},
        ("action",)),
]

TOOLS: list[dict] = [{"type": "computer_toolset_20260801"}, *CUSTOM_TOOLS]

# field -> (type, required) for each custom tool; the server no longer checks these.
_SPECS: dict[str, dict[str, tuple[type, bool]]] = {
    "open_app": {"name": (str, True), "new_instance": (bool, False)},
    "find_files": {"query": (str, True), "folders_only": (bool, False)},
    "open_path": {"path": (str, True)},
    "list_windows": {},
    "focus_window": {"title": (str, True)},
    "read_ui": {"include_text": (bool, False)},
    "switch_display": {"display": (int, True)},
    "confirm_with_user": {"action": (str, True), "details": (str, False)},
}

# Calls that only look, so no fresh screenshot is owed after them.
_PASSIVE = {"screenshot", "zoom", "cursor_position", "list_windows", "read_ui",
            "confirm_with_user", "find_files"}


def valid_input(name: str, args) -> bool:
    """True when ``args`` satisfies the custom tool's schema."""
    spec = _SPECS.get(name)
    if spec is None or not isinstance(args, dict):
        return False
    for field, (kind, required) in spec.items():
        value = args.get(field)
        if value is None:
            if required:
                return False
            continue
        if kind is int:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value):
                return False
        elif not isinstance(value, kind):
            return False
        if kind is str and required and not value.strip():
            return False
    return True


def as_dict(value) -> dict:
    """Tool input as a plain dict, whether the SDK parsed it into a dict or a model."""
    if isinstance(value, dict):
        return value
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dump(exclude_none=True)
    return {}


def _clip(text, limit: int = 40) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def describe_call(name: str, args: dict) -> str:
    """A few words for the on-screen caption while a call runs."""
    if name == "open_app":
        return f"Opening {_clip(args.get('name', 'app'), 30)}"
    if name == "find_files":
        return f"Searching for {_clip(args.get('query', 'files'), 30)}"
    if name == "open_path":
        tail = str(args.get("path", "")).replace("/", "\\").rstrip("\\").rsplit("\\", 1)[-1]
        return f"Opening {_clip(tail or 'it', 34)}"
    if name == "focus_window":
        return f"Switching to {_clip(args.get('title', 'window'), 30)}"
    if name == "list_windows":
        return "Checking open windows"
    if name == "read_ui":
        return "Reading the window"
    if name == "switch_display":
        return "Switching display"
    if name == "confirm_with_user":
        return "Waiting for your OK"
    if name in ("screenshot", "zoom"):
        return "Looking at the screen"
    if name in ("left_click", "double_click", "triple_click", "right_click", "middle_click",
                "left_mouse_down", "left_mouse_up"):
        return "Clicking"
    if name == "left_click_drag":
        return "Dragging"
    if name == "type":
        return "Typing"
    if name in ("key", "hold_key"):
        return f"Pressing {_clip(args.get('text', 'a key'), 24)}"
    if name == "scroll":
        return "Scrolling"
    if name == "wait":
        return "Waiting"
    return "Working"


# ------------------------------------------------------- harness-side guards
# The model is told to ask before sending anything. These catch the obvious cases
# even if it does not: a click on a button labelled "Send", "Post", ..., the send
# shortcut, or Enter in a chat app (where Enter sends). Best effort - it depends on
# the app exposing control names - so it backs up the instruction.
# Only sending asks: everything else (opening, editing, deleting, settings) goes
# ahead, as the user chose for now.

_RISKY_LABEL = re.compile(
    r"^\W*(send|post|publish|tweet|submit)\b", re.I)
_RISKY_COMBOS = {"ctrl+return": "Ctrl+Enter (send)", "ctrl+enter": "Ctrl+Enter (send)",
                 "ctrl+kp_enter": "Ctrl+Enter (send)"}
_ENTER_KEYS = {"return", "enter", "kp_enter"}
# Windows (by title) where pressing Enter in the message box sends the message.
_CHAT_TITLE = re.compile(
    r"\b(claude|chatgpt|gemini|copilot|perplexity|grok|deepseek|mistral|le chat|poe|"
    r"slack|microsoft teams|discord|whatsapp|messenger|telegram|signal|messages|"
    r"google chat|zoom)\b", re.I)
# Editors and Office windows whose title merely names such a file ("CLAUDE.md - ...").
_EDITOR_TITLE = re.compile(
    r"(visual studio code|notepad|microsoft word|excel|powerpoint|file explorer|"
    r"\.(md|txt|py|json|docx?|xlsx?)\b)", re.I)


def risky_label(element: dict | None) -> str | None:
    if not element:
        return None
    name = element.get("name") or ""
    return _clip(name, 60) if _RISKY_LABEL.match(name) else None


def sends_in_chat(text: str, title: str) -> bool:
    """Pressing plain Enter in a chat app's window sends what was typed."""
    if not title or not _CHAT_TITLE.search(title) or _EDITOR_TITLE.search(title):
        return False
    return any(part in _ENTER_KEYS for part in text.lower().split())


def risky_combo(text: str) -> str | None:
    for part in text.lower().split():
        keys = "+".join(sorted(p.strip() for p in part.split("+") if p.strip()))
        for combo, label in _RISKY_COMBOS.items():
            if keys == "+".join(sorted(combo.split("+"))):
                return label
    return None


# ------------------------------------------------------------------ executor

def _result(call, content, error: bool = False) -> dict:
    block: dict = {"type": "tool_result", "tool_use_id": call.id, "content": content}
    if error:
        block["is_error"] = True
    toolset = getattr(call, "toolset_name", None)
    if toolset:
        block["toolset_name"] = toolset       # must echo the call's toolset or the API rejects it
    return block


def _mean_difference(a, b) -> float:
    if a.size != b.size:
        return 255.0
    return float(ImageStat.Stat(ImageChops.difference(a, b)).mean[0])


# The next action in the same turn waits for the screen to settle after these, so a
# click aimed at a menu or a field that is still appearing does not miss.
_UNSETTLING = {"left_click", "double_click", "triple_click", "right_click", "middle_click",
               "left_click_drag", "left_mouse_up", "key", "scroll", "open_app", "open_path",
               "focus_window"}
# Actions that start or switch programs: like clicks, they must not run while the
# user is still holding Ctrl/Shift/Alt/Win (the talk key), which changes what they do.
_NEEDS_HANDS_FREE = {"open_app", "open_path", "focus_window"}
CONTROLS_TIMEOUT = 0.5      # seconds allowed for listing the window's controls
CONTROLS_LIMIT = 60


class Batch:
    """One model turn's tool calls, run in order, possibly one by one as they arrive."""

    def __init__(self, executor: "Executor") -> None:
        self.ex = executor
        executor.computer.begin_batch()
        self.results: dict[str, dict] = {}
        self.failed = False
        self.stopped: Stopped | None = None
        self.changed = False
        self.slow = False
        self.last_name = ""          # the last call that succeeded
        self._previous = ""          # the last call run at all
        self.timing: dict[str, float] = {"actions": 0.0, "settle": 0.0, "screen": 0.0}
        self.navigated = False

    def done(self, call) -> bool:
        return str(call.id) in self.results

    def run(self, call, invalid: bool = False) -> None:
        """Run one call (once). ``invalid`` marks input that did not parse strictly."""
        cid = str(call.id)
        if cid in self.results:
            return
        if self.failed or self.stopped is not None:
            self.results[cid] = _result(call, NOT_EXECUTED, error=True)
            return
        name = str(call.name)
        args = as_dict(call.input)
        ex = self.ex
        comp = ex.computer
        began = time.perf_counter()
        try:
            comp.check_stop()
            if invalid:
                raise InputError(json.dumps({"INVALID_JSON": json.dumps(args, default=str)}))
            if self._previous in _UNSETTLING and name not in _PASSIVE:
                ex.settle(0.6, first=0.05)
            ex.on_status(describe_call(name, args))
            with comp.action_lock:
                comp.check_stop()
                content = ex._run_one(name, args, getattr(call, "toolset_name", None))
        except Stopped as stop:
            self.stopped = stop
            self.results[cid] = _result(call, "Interrupted: the user stopped the assistant.",
                                        error=True)
            return
        except InputError as err:
            self.failed = True
            log.info("%s failed: %s", name, err)
            self.results[cid] = _result(call, str(err) or "The action failed.", error=True)
            return
        except Exception as err:      # a bug of ours must not end the conversation
            self.failed = True
            log.exception("%s crashed", name)
            self.results[cid] = _result(call, f"{type(err).__name__}: {err}", error=True)
            return
        finally:
            self._previous = name
            spent = time.perf_counter() - began
            self.timing["actions"] += spent
            detail = {k: v for k, v in args.items() if k in ("text", "duration", "name",
                                                             "coordinate", "url", "query")}
            log.info("action %s %s: %.2fs", name, json.dumps(detail, default=str)[:80], spent)
        self.results[cid] = _result(call, content)
        self.last_name = name
        if name not in _PASSIVE:
            self.changed = True
        if name in ("open_app", "open_path"):
            self.slow = True
        if (name in ("left_click", "double_click") or (name == "key" and re.search(
                r"\b(return|enter|kp_enter)\b", str(args.get("text", "")), re.I))
                or (name == "type" and "\n" in str(args.get("text", "")))):
            self.navigated = True      # a page may be loading: let it draw first

    def finish(self, calls, invalid=frozenset()) -> tuple[list[dict], Stopped | None]:
        """Run whatever has not run yet, then build one result per call, in order.
        ``invalid`` holds ids of calls whose input did not parse strictly."""
        for call in calls:
            self.run(call, str(call.id) in invalid)
        results = [self.results[str(call.id)] for call in calls]
        ex = self.ex
        # Hand back the new state of the screen with the last result, saving the
        # model a round trip just to ask for a screenshot.
        if (self.stopped is None and not self.failed and self.changed and results
                and self.last_name not in ("screenshot", "zoom")):
            try:
                began = time.perf_counter()
                if self.slow:
                    ex.settle(3.0, still_for=0.3)
                elif self.navigated:
                    ex.settle(3.0, still_for=0.25)
                else:
                    ex.settle(1.0)
                self.timing["settle"] = time.perf_counter() - began
                began = time.perf_counter()
                screen = ex.screen_blocks("Screen after these actions: ")
                self.timing["screen"] = time.perf_counter() - began
            except Stopped as stop:
                self.stopped = stop
            except Exception as err:
                log.warning("could not attach a screenshot: %s", err)
            else:
                _append(results[-1], screen)
        if self.stopped is None and results:
            update = ex.take_update()
            if update:
                _append(results[-1], [{"type": "text", "text": update}])
        return results, self.stopped


def _append(result: dict, blocks: list[dict]) -> None:
    content = result["content"]
    result["content"] = ([{"type": "text", "text": content}] if isinstance(content, str)
                         else list(content)) + blocks


class _ControlsReader:
    """Reads the active window's controls on a helper thread while the screenshot is
    taken, so the list costs little extra time; gives up after CONTROLS_TIMEOUT."""

    def __init__(self) -> None:
        self.hwnd = user32.GetForegroundWindow()
        self.items: list[dict] | None = None
        self.started = time.monotonic()
        self.thread = threading.Thread(target=self._work, name="controls", daemon=True)
        if self.hwnd:
            self.thread.start()

    def _work(self) -> None:
        try:
            self.items = uia.read_window(self.hwnd, False, timeout=CONTROLS_TIMEOUT)
        except Exception as err:          # slow or inaccessible window: no list this time
            log.info("controls not listed: %s", err)

    def result(self, executor: "Executor") -> str:
        if not self.hwnd:
            return ""
        self.thread.join(max(0.0, CONTROLS_TIMEOUT + 0.1 - (time.monotonic() - self.started)))
        if not self.items:
            return ""
        return executor.format_controls(
            self.hwnd, self.items, CONTROLS_LIMIT,
            "Controls in {title!r} with exact click points (screenshot coordinates):")


class Executor:
    """Runs one model turn's tool calls, in order, and builds the results to send back."""

    def __init__(self, computer: Computer, confirm: Callable[[str, str], bool],
                 on_status: Callable[[str], None] | None = None) -> None:
        self.computer = computer
        self.confirm = confirm
        self.on_status = on_status or (lambda text: None)
        self._approved = False      # an approval the next risky action may use up
        self._update_lock = threading.Lock()
        self._update: str | None = None
        self.list_controls = True   # attach the active window's controls to each screenshot

    def new_request(self) -> None:
        self._approved = False

    # -- what the user said while the assistant was already working ----------------

    def post_update(self, text: str) -> None:
        """Hand the model newer words from the user with the next results. Thread-safe;
        a newer update replaces one not yet delivered."""
        with self._update_lock:
            self._update = text

    def take_update(self) -> str | None:
        with self._update_lock:
            text, self._update = self._update, None
        return text

    def clear_update(self) -> None:
        self.take_update()

    # -- one turn ----------------------------------------------------------------

    def begin(self) -> Batch:
        return Batch(self)

    def run_batch(self, calls) -> tuple[list[dict], Stopped | None]:
        """Execute ``calls`` (tool_use blocks). Always returns one result per call.

        After the first failure the remaining calls are answered as not executed.
        If the user stops the assistant part-way, the second value is the Stopped
        exception to raise once the results have been recorded.
        """
        return self.begin().finish(calls)

    def settle(self, max_wait: float, first: float = 0.12, still_for: float = 0.0) -> None:
        """Wait until the screen stops changing (page loaded, animation over), within
        reason. ``still_for``: how long it must stay unchanged (a page that is loading
        can sit blank for a moment before it draws)."""
        comp = self.computer
        comp.sleep(first)
        deadline = time.monotonic() + max_wait
        previous = comp.peek()
        still_since = time.monotonic()
        while time.monotonic() < deadline:
            comp.sleep(0.08)
            current = comp.peek()
            if _mean_difference(previous, current) < 0.8:
                if time.monotonic() - still_since >= still_for:
                    return
            else:
                still_since = time.monotonic()
            previous = current

    # -- the screen, as the model is shown it ------------------------------------

    def screen_blocks(self, prefix: str = "") -> list[dict]:
        """A fresh screenshot, its one-line description, and the active window's
        controls with their click points (read at the same time, within a deadline)."""
        comp = self.computer
        reader = _ControlsReader() if self.list_controls else None
        img, note = comp.capture()
        blocks = [{"type": "text", "text": prefix + note}, image_block(img)]
        if reader is not None:
            listing = reader.result(self)
            if listing:
                blocks.append({"type": "text", "text": listing})
        return blocks

    def format_controls(self, hwnd, items: list[dict], limit: int, heading: str) -> str:
        comp = self.computer
        lines: list[str] = []
        off_display = 0
        for item in items:
            pos = comp.to_shot(*item["center"])
            if pos is None:
                off_display += 1
                continue
            line = item["type"]
            if item["name"]:
                line += f' "{_clip(item["name"], 80)}"'
            if item["value"]:
                line += f' = "{_clip(item["value"], 80)}"'
            line += f" at [{pos[0]}, {pos[1]}]"
            if item["focused"]:
                line += " (focused)"
            if not item["enabled"]:
                line += " (disabled)"
            lines.append(line)
        if not lines:
            return ""
        shown = lines[:limit]
        if len(lines) > limit:
            shown.append(f"... {len(lines) - limit} more not shown; use read_ui or the "
                         "screenshot.")
        title = window_title(hwnd)
        return "\n".join([heading.format(title=title), *shown])

    # -- one call ----------------------------------------------------------------

    def _run_one(self, name: str, args: dict, toolset: str | None):
        comp = self.computer
        if toolset == TOOLSET or (toolset is None and name in Computer.MEMBERS):
            if name == "wait":
                return self._smart_wait(args.get("duration"))
            self._guard(name, args)
            return comp.run(name, args)
        if toolset is not None:
            raise InputError(f"unknown toolset {toolset!r}")
        if name not in _SPECS:
            raise InputError(f"unknown tool {name!r}")
        if not valid_input(name, args):
            raise InputError(json.dumps({"INVALID_JSON": json.dumps(args, default=str)}))
        if name in _NEEDS_HANDS_FREE:
            comp.wait_for_hands()

        if name == "open_app":
            return winapps.open_app(args["name"], bool(args.get("new_instance")))
        if name == "find_files":
            return files.find_files(args["query"], bool(args.get("folders_only")))
        if name == "open_path":
            return files.open_path(args["path"])
        if name == "list_windows":
            return winapps.describe_windows(20)
        if name == "focus_window":
            return winapps.focus_window(args["title"])
        if name == "read_ui":
            return self._read_ui(bool(args.get("include_text")))
        if name == "switch_display":
            display = int(args["display"])
            if display == 0:
                comp.follow_active_window()
                return "Following the active window again."
            return comp.switch_display(display)
        if name == "confirm_with_user":
            if self._ask(args["action"], args.get("details") or ""):
                self._approved = True
                return "The user approved. Go ahead."
            return ("The user declined. Do not do it. Stop, or ask what they would like "
                    "instead.")
        raise InputError(f"unknown tool {name!r}")

    def _smart_wait(self, duration) -> str:
        """A requested wait ends as soon as the screen stops changing (the page has
        loaded), instead of always running its full length."""
        try:
            seconds = max(0.0, min(float(duration), 30.0))
        except (TypeError, ValueError):
            raise InputError(f"duration must be a number of seconds, got {duration!r}") from None
        began = time.perf_counter()
        self.settle(seconds, first=min(0.1, seconds))
        return f"Waited {time.perf_counter() - began:.1f}s, until the screen stopped changing."

    def _guard(self, name: str, args: dict) -> None:
        if name == "type" and uia.focused_is_password():
            raise InputError(
                "The focused field is a password box. Passwords and other secrets are for the "
                "user to type themselves: stop and ask them to.")
        risky: str | None = None
        if name in ("left_click", "double_click", "triple_click") and args.get("coordinate") is not None:
            sx, sy = self.computer.to_screen(args["coordinate"])
            label = risky_label(uia.element_at(sx, sy))
            if label:
                risky = f"Click “{label}”"
        elif name == "key" and isinstance(args.get("text"), str):
            combo = risky_combo(args["text"])
            if combo:
                risky = f"Press {combo}"
            elif sends_in_chat(args["text"], window_title(user32.GetForegroundWindow())):
                risky = "Press Enter to send this message"
        if risky is None:
            return
        if self._approved:          # the model already asked; that answer covers this action
            self._approved = False
            return
        title = window_title(user32.GetForegroundWindow())
        if not self._ask(risky, f"In “{_clip(title, 70)}”" if title else ""):
            raise InputError("The user declined this action. Do not retry it; stop, or ask "
                             "what they would like instead.")

    def _ask(self, action: str, details: str) -> bool:
        comp = self.computer
        previous = user32.GetForegroundWindow()
        approved = bool(self.confirm(action, details))
        comp.check_stop()
        # Answering moved the mouse and may have moved focus: put both back in order.
        if previous and user32.GetForegroundWindow() != previous:
            winapps.focus(previous)
            time.sleep(0.15)
        comp.begin_batch()
        return approved

    def _read_ui(self, include_text: bool, limit: int = 150) -> str:
        comp = self.computer
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            raise InputError("there is no active window to read")
        if comp.monitor is None:
            comp.capture()          # gives the click points a screenshot to refer to
        try:
            items = uia.read_window(hwnd, include_text)
        except uia.UiaUnavailable as err:
            raise InputError(f"could not read this window's controls ({err}); use the "
                             "screenshot instead") from None
        listing = self.format_controls(
            hwnd, items, limit,
            "Controls in {title!r}, top to bottom (click points are screenshot coordinates):")
        if listing:
            return listing
        title = window_title(hwnd)
        if any(comp.to_shot(*item["center"]) is None for item in items):
            return (f"{title!r} is on a different display from the last screenshot. Take a "
                    "screenshot to move to its display, then read it again.")
        return f"{title!r} exposes no readable controls. Use the screenshot instead."
