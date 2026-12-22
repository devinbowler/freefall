"""The assistant's tools: the definitions sent to Claude, and the code that carries them out.

Two families are offered side by side:

* the **computer toolset** (screenshot, click, type, key, scroll, ...), which the
  API defines; calls arrive tagged ``toolset_name == "computer"`` and are carried
  out by :class:`voicepilot.computer.Computer`;
* a few **helper tools** of our own (open an app, find and open the user's files,
  switch windows, read the window's controls, click controls by name, ask the user
  to confirm).

Everything inside an app is done the way a person would do it, in view: the pointer
glides to each control and clicks it, and text is typed into the fields. There is
deliberately no tool that opens a link with a draft or form already filled in.

Finding things is where a look-at-the-screen assistant loses its time: every "scroll
and look again" is a round trip to the model. So the controls of the whole window,
in view or not, are read through Windows accessibility, and ``click_named`` takes a
list of names: each is found wherever it is, scrolled into view and clicked.
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import threading
import time
import unicodedata
from typing import Callable

import ctypes
from ctypes import wintypes

import numpy as np

from . import files, strokes, uia, winapps
from .stillness import Stillness
from .computer import (Computer, InputError, Stopped, image_block, user32, window_pid,
                       window_title)

log = logging.getLogger("voicepilot.tools")

user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))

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
        "press",
        "Press a control from the list that came with the latest screenshot, by its ref "
        "(such as e12): a button, link, checkbox, option, tab, menu item, switch. The "
        "pointer goes to it, and it is pressed through Windows accessibility, so it "
        "cannot miss, even if the page has moved since the screenshot or the control is "
        "out of view (it is scrolled to). The first choice for anything in the list; use "
        "several calls in one turn for several controls. Pressing a checkbox or switch "
        "flips it, so leave out ones already set the way you want.",
        {"ref": {"type": "string", "description": "The control's ref, e.g. e12."}},
        ("ref",)),
    _tool(
        "set_text",
        "Fill in a text field from the list, by its ref: replaces what is in it with the "
        "text given and leaves the keyboard in it, so pressing Return afterwards works. "
        "One call does what clicking the field, clearing it and typing would, and it "
        "reports what the field reads afterwards. Use it for form fields, search boxes, "
        "address bars and message bodies in the list, several calls in one turn for a "
        "whole form. In a drop-down (a ComboBox) it chooses the entry you name, with no "
        "need to open it. Use type or paste_text to add to text that is already there, or "
        "where there is no such field in the list.",
        {"ref": {"type": "string", "description": "The field's ref, e.g. e7."},
         "text": {"type": "string", "description": "The whole new text of the field. Empty "
                                                   "to clear it."}},
        ("ref", "text")),
    _tool(
        "click_named",
        "Click controls in the active window by name, in order, in one call: buttons, links, "
        "checkboxes, options, tabs, menu items, fields. Each one is found through Windows "
        "accessibility wherever it is in the window or page, scrolled into view if it is out "
        "of view, and clicked with the pointer. Use this instead of scrolling and looking "
        "whenever you know or can guess what a control is called but it is not in the list "
        "yet (options of a dialog that is about to open, say), and give every control you "
        "need in the one call: all the options to tick on an order or a form, then the button "
        "that confirms them. Stops at the first name it cannot find and tells you the nearest "
        "names. Clicking a checkbox or switch flips it, so leave out ones already set the way "
        "you want.",
        {"names": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                   "description": "Control names as listed with the screenshot (the start of "
                                  "a long name is enough), or refs like e12 from find, in the "
                                  "order to click them."}},
        ("names",)),
    _tool(
        "find",
        "Search the whole active window or web page, including what is scrolled out of view, "
        "for controls (and, failing that, text) whose name contains the words you give. "
        "Returns up to 20 matches with a ref for click_named, their state, and a click point "
        "when in view. Use it when you are not sure what something is called or whether it "
        "is on the page at all, instead of scrolling to look.",
        {"query": {"type": "string",
                   "description": "A few words from the name, e.g. 'pita chips' or 'checkout'."},
         "scroll_to": {"type": "boolean",
                       "description": "True to scroll the best match into view, to read what "
                                      "is around it. Default false."}},
        ("query",)),
    _tool(
        "paste_text",
        "Put text where the keyboard focus is, all at once and exactly as written, by pasting "
        "it. Use this instead of type for code and for anything longer than a few lines: an "
        "editor that indents and closes brackets as you type would mangle typed code, and "
        "pasting a page takes a moment where typing it takes many seconds. Click where it "
        "should go first; to replace existing text, select that first. The user's own "
        "clipboard is put back afterwards.",
        {"text": {"type": "string",
                  "description": "The text, complete, with its line breaks and indentation."}},
        ("text",)),
    _tool(
        "draw_strokes",
        "Draw freehand in a drawing or whiteboard app, the way a pen does: each stroke is one "
        "press of the left button, a line, and a release. Give many strokes in one call (a "
        "whole pass of a drawing: all its outlines, say). Select the app's pen, pencil or "
        "brush first; this only moves the mouse. A stroke is either "
        '{"points": [[x, y], ...]}, a line through those points, rounded into a smooth curve '
        'unless "smooth" is false and joined back to its start when "closed" is true; or '
        '{"ellipse": [cx, cy, rx, ry]} with an optional "rotation" in degrees, and "start" '
        'and "end" angles in degrees for an arc (0 points right, 90 points down). A handful '
        "of well-placed points makes a long flowing curve; add more only where the line "
        "bends tightly, and set smooth to false for straight edges and sharp corners. "
        "Coordinates are pixels in the most recent screenshot.",
        {"strokes": {
            "type": "array", "minItems": 1,
            "description": "The strokes, in the order to draw them.",
            "items": {"type": "object", "properties": {
                "points": {"type": "array",
                           "items": {"type": "array", "items": {"type": "number"},
                                     "minItems": 2, "maxItems": 2}},
                "smooth": {"type": "boolean"},
                "closed": {"type": "boolean"},
                "ellipse": {"type": "array", "items": {"type": "number"},
                            "minItems": 4, "maxItems": 4},
                "rotation": {"type": "number"},
                "start": {"type": "number"},
                "end": {"type": "number"}}}}},
        ("strokes",)),
    _tool(
        "read_ui",
        "Read the active window's controls through Windows accessibility: each button, link, "
        "text box, menu item and tab with its name, current value and a click point in "
        "screenshot coordinates, plus the names of those out of view. Faster and more exact "
        "than reading small text from a screenshot. Some apps expose little; fall back to "
        "the screenshot then.",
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

# Offered to the quick model only, when careful work may go to the more capable one.
HAND_OVER_TOOL = _tool(
    "hand_over",
    "Pass this request to the slower, more capable model, which carries on from what is on "
    "screen. Only for making something that has to be good: writing or changing code, "
    "drawing a picture or diagram, writing more than a few sentences, a worked analysis. "
    "Never for something done step by step on screen in real time (playing a game, working "
    "through a form, shopping, navigating), however much thought each step takes: those "
    "are yours, and the other model takes ten times as long over every step. Do the quick "
    "part first if there is one (open the app, page or file it needs), then make this the "
    "last call of your turn. Do not start on the careful part yourself.",
    {"reason": {"type": "string",
                "description": "A few words on what needs care, e.g. 'write the function'."}})

TOOLS: list[dict] = [{"type": "computer_toolset_20260801"}, *CUSTOM_TOOLS]


def custom_tools(hand_over: bool = False) -> list[dict]:
    """The helper tools for one request; ``hand_over`` adds the tool that passes it on."""
    return [*CUSTOM_TOOLS, HAND_OVER_TOOL] if hand_over else list(CUSTOM_TOOLS)

# field -> (type, required) for each custom tool; the server no longer checks these.
_SPECS: dict[str, dict[str, tuple[type, bool]]] = {
    "open_app": {"name": (str, True), "new_instance": (bool, False)},
    "find_files": {"query": (str, True), "folders_only": (bool, False)},
    "open_path": {"path": (str, True)},
    "list_windows": {},
    "focus_window": {"title": (str, True)},
    "press": {"ref": (str, True)},
    "set_text": {"ref": (str, True), "text": (object, True)},      # "" is a text too
    "click_named": {"names": (list, True)},
    "find": {"query": (str, True), "scroll_to": (bool, False)},
    "paste_text": {"text": (str, True)},
    "draw_strokes": {"strokes": (object, True)},      # checked in full by strokes.expand
    "hand_over": {"reason": (str, False)},
    "read_ui": {"include_text": (bool, False)},
    "switch_display": {"display": (int, True)},
    "confirm_with_user": {"action": (str, True), "details": (str, False)},
}

# Calls that only look, so no fresh screenshot is owed after them.
_PASSIVE = {"screenshot", "zoom", "cursor_position", "list_windows", "read_ui",
            "confirm_with_user", "find_files"}


def passive(name: str, args: dict) -> bool:
    """Does this call leave the screen as it was?"""
    return name in _PASSIVE or (name == "find" and not args.get("scroll_to"))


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
        elif kind is list:          # a non-empty list of non-empty strings
            if (not isinstance(value, list) or not value or len(value) > 60
                    or not all(isinstance(v, str) and v.strip() for v in value)):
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


_POINT = re.compile(r"\s*\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]\s*")


def _read_points(args: dict) -> dict:
    """The same input, with a point written as text ("[720, 313]") read as the two
    numbers it plainly is. The model writes one so now and then, after a run of calls
    that take only text, and refusing it cost a turn. Anything less plain is left as it
    is, to be refused."""
    for key in ("coordinate", "start_coordinate"):
        found = _POINT.fullmatch(args[key]) if isinstance(args.get(key), str) else None
        if found:
            args = {**args, key: [float(found[1]), float(found[2])]}
    return args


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
    if name == "click_named":
        names = args.get("names")
        first = names[0] if isinstance(names, list) and names else "it"
        more = f" and {len(names) - 1} more" if isinstance(names, list) and len(names) > 1 else ""
        return f"Clicking {_clip(first, 26)}{more}"
    if name == "press":
        return "Clicking"
    if name == "set_text":
        return "Filling it in"
    if name == "find":
        return f"Looking for {_clip(args.get('query', 'it'), 30)}"
    if name == "switch_display":
        return "Switching display"
    if name == "paste_text":
        return "Writing it in"
    if name == "draw_strokes":
        return "Drawing"
    if name == "hand_over":
        return "Thinking carefully"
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
    """The name of a control that sends something when pressed, or None. A box to tick
    or a field to fill in sends nothing, whatever it is called ("Send me the
    newsletter"); a control of a kind that is not known is taken to be a button."""
    if not element or element.get("type") in _STAYS_PUT:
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


# ------------------------------------------------------------ which controls to list

_FILLED_IN = {"Edit", "ComboBox"}


def _which_to_list(count: int, fields: list[int], limit: int) -> list[int]:
    """Which of ``count`` controls in view to list when there is room for ``limit``.
    Every field to fill in; then the last ones, because what has just opened (a message
    being written, a dialog, a menu) is added at the end of a page; then the first. In
    Gmail, with 240 controls in view, the first sixty were all toolbar and inbox, and
    the message being written was never listed."""
    if count <= limit:
        return list(range(count))
    keep = set(fields[-limit:])
    for index in range(count - 1, -1, -1):
        if len(keep) >= max(limit // 2, len(fields[-limit:])):
            break
        keep.add(index)
    for index in range(count):
        if len(keep) >= limit:
            break
        keep.add(index)
    return sorted(keep)


# ------------------------------------------------------------ controls by name

_REF = re.compile(r"e\d+")


def _norm(text: str) -> str:
    """A name reduced to its words, so "Greens + Grains Bowl" meets "greens and grains bowl"."""
    text = unicodedata.normalize("NFKC", str(text)).casefold()
    text = text.replace("&", " and ").replace("+", " and ")
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


def rank_controls(items: list[dict], query: str) -> list[list[dict]]:
    """Controls matching ``query``, best kind of match first: the whole name, the
    start of the name, all of its words, part of the name. Empty tiers are left out."""
    wanted = _norm(query)
    if not wanted:
        return []
    words = wanted.split()
    exact, starts, has_words, contains = [], [], [], []
    for item in items:
        name = _norm(item["name"])
        if not name:
            continue
        if name == wanted:
            exact.append(item)
        elif name.startswith(wanted + " "):
            starts.append(item)
        elif all(word in name.split() for word in words):
            has_words.append(item)
        elif wanted in name:
            contains.append(item)
    return [tier for tier in (exact, starts, has_words, contains) if tier]


def nearest_names(items: list[dict], query: str, limit: int = 6) -> list[str]:
    """Names to suggest when nothing matched: similar spellings, then shared words."""
    by_norm: dict[str, str] = {}
    for item in items:
        if item["name"]:
            by_norm.setdefault(_norm(item["name"]), item["name"])
    wanted = _norm(query)
    close = difflib.get_close_matches(wanted, list(by_norm), n=limit, cutoff=0.55)
    words = [word for word in wanted.split() if len(word) > 2]
    shared = [name for name in by_norm
              if name not in close and any(word in name.split() for word in words)]
    return [by_norm[name] for name in (close + shared)[:limit]]


class Halt(Exception):
    """A call did part of its job and reports that as its (ordinary) result; nothing
    after it in the same turn runs, since the model planned those steps on the
    assumption that all of it would work."""


class HandOver(Halt):
    """The quick model passed the request on: nothing more of its turn runs."""


class Stale(Halt):
    """The screen is not the one this action was decided on. It is not done, nor is
    anything after it, and the model is shown the screen as it is now."""


# An action belongs to the screen it was decided on (the idea is NVIDIA NOCA's, where
# every action names the state it was planned against; see NOTICE). The model decides
# from a screenshot that is seconds old by the time it acts: a dialog may have opened
# or another window come to the front since. What is checked is the window in front
# and where it is.
#
# Actions aimed at a point: the window must be the one in the screenshot. Whatever
# changed it, no point in the new one can have been known.
_AT_A_POINT = {"left_click", "right_click", "middle_click", "double_click", "triple_click",
               "left_click_drag", "draw_strokes", "scroll"}
# Actions that go to whatever is in front: the window must be the one expected, which is
# the one in the screenshot or the one this turn's own actions have led to ("open the
# app, then type" is planned in one go, and rightly).
_AT_THE_FRONT = {"type", "key", "hold_key", "paste_text", "press", "set_text", "click_named",
                 "left_mouse_down", "left_mouse_up"}
# What may bring another window to the front, so that what is there next was asked for.
_MAY_SWITCH = {"left_click", "right_click", "middle_click", "double_click", "triple_click",
               "left_click_drag", "left_mouse_up", "key", "hold_key", "press", "click_named",
               "open_app", "open_path", "focus_window", "confirm_with_user"}


# ------------------------------------------------------------------ executor

def _result(call, content, error: bool = False) -> dict:
    block: dict = {"type": "tool_result", "tool_use_id": call.id, "content": content}
    if error:
        block["is_error"] = True
    toolset = getattr(call, "toolset_name", None)
    if toolset:
        block["toolset_name"] = toolset       # must echo the call's toolset or the API rejects it
    return block


# The most the screen is waited for to stop changing (see stillness.py), in seconds:
SETTLE_BETWEEN = 0.4        # before the next action of the same turn
SETTLE = 0.6                # after a turn's actions, before looking
SETTLE_PAGE = 1.5           # ... when they may have opened something
SETTLE_APP = 2.0            # ... when they started a program or opened a file


# The next action in the same turn waits for the screen to settle after these, so a
# click aimed at a menu or a field that is still appearing does not miss.
_UNSETTLING = {"left_click", "double_click", "triple_click", "right_click", "middle_click",
               "left_click_drag", "left_mouse_up", "key", "scroll", "open_app", "open_path",
               "focus_window", "click_named", "press", "find", "paste_text"}
# Clicking one of these changes it in place; anything else may open a page or a dialog,
# which takes longer to draw.
_STAYS_PUT = {"Edit", "CheckBox", "RadioButton", "ComboBox", "Slider", "Spinner"}
# Actions that start or switch programs: like clicks, they must not run while the
# user is still holding Ctrl/Shift/Alt/Win (the talk key), which changes what they do.
_NEEDS_HANDS_FREE = {"open_app", "open_path", "focus_window"}
# Seconds allowed for listing the window's controls. (Gmail and Wikipedia take up to
# 0.6 s, and at that limit half their screenshots went out with no list at all. The
# list is what press and set_text go by, and a turn without it is a turn of guessing.)
CONTROLS_TIMEOUT = 1.2
# A page is used as soon as there is something of it to use. Many sites never finish
# loading as far as the browser is concerned (adverts, trackers, live connections:
# chess.com said "loading" for as long as it was open), so "finished" is not waited
# for: that cost two half-minute waits in one request (2026-12-17). What is waited
# for is a page of which nothing has arrived yet, and one that has arrived blank.
PAGE_PATIENCE = 12.0        # seconds one turn waits for a page with nothing to show yet
PAGE_CONTROLS = 4           # a page with this many things to click or fill in can be used
PAGE_CONTENT = 0.04         # ... or one with this share of it drawn (a splash screen has less)
PAGE_TURN = 6.0             # seconds to wait for a page just asked for to replace the old one
PAGE_BLANK = 5.0            # still blank this long after it began to arrive: reload it
PAGE_RELOADS = 1            # times a blank page is reloaded by the app itself
PAGE_ERROR_WAITS = (2.0, 6.0)       # before each reload of the browser's error page
_BROWSER_EXES = {"chrome", "msedge", "brave", "vivaldi", "opera", "arc", "chromium"}
# Keys that put the keyboard in the browser's address bar: Return after one of these
# opens a page (which is safe to load again), where Return in a form may submit it.
_ADDRESS_KEYS = re.compile(r"\b(ctrl\+l|ctrl\+t|ctrl\+n|alt\+d|f6|ctrl\+k|ctrl\+e)\b", re.I)
_RETURN = re.compile(r"\b(return|enter|kp_enter)\b", re.I)
CONTROLS_LIMIT = 60         # controls in view, listed with their click points
AWAY_LIMIT = 70             # controls out of view, listed by name only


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
        self.between = 0.0           # of "actions": waiting for the screen between two of them
        self.page = 0.0              # of "settle": waiting for a page to show something
        self.steps: list[dict] = []  # each call run: its tool, seconds, and whether it worked
        self.navigated = False
        self.halted = False          # stopped early by a call that did only part of its job
        self.stale = False           # ... or because the screen had changed
        self.ran: list[tuple[str, dict, str]] = []      # (tool, input, call id), as carried out
        # How the page now loading was asked for: "open" (an address, a link, an app:
        # loading it again does no harm), "form" (a button or Return in a page: it may
        # have sent something) or "" (nothing that loads a page, or not known).
        self.asked_by = ""
        self._at_address = False     # is the keyboard in the browser's address bar?
        self._page_before: dict | None = None   # the browser's page as this turn found it
        self._looked = False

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
        args = _read_points(as_dict(call.input))
        ex = self.ex
        comp = ex.computer
        began = time.perf_counter()
        between = 0.0
        try:
            comp.check_stop()
            if invalid:
                raise InputError(json.dumps({"INVALID_JSON": json.dumps(args, default=str)}))
            if self._previous in _UNSETTLING and not passive(name, args):
                waiting = time.perf_counter()
                try:
                    ex.settle(SETTLE_BETWEEN, first=0.04)
                finally:
                    between = time.perf_counter() - waiting
                    self.between += between
            self._check_front(name)
            if not self._looked and not passive(name, args) and name != "wait":
                self._looked = True
                self._page_before = ex.page_state(light=True)
            ex.on_status(describe_call(name, args))
            ex.may_navigate = True
            with comp.action_lock:
                comp.check_stop()
                content = ex._run_one(name, args, getattr(call, "toolset_name", None))
        except Halt as halt:
            # Part of it was done, and the screen may have moved: answer normally (the
            # fresh screenshot goes with this result) but run nothing after it.
            self.failed = self.halted = True
            self.stale = isinstance(halt, Stale)
            self.changed = self.changed or not isinstance(halt, HandOver)
            self.last_name = name
            self.navigated = self.navigated or ex.may_navigate
            self.results[cid] = _result(call, str(halt))
            return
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
            self.steps.append({"tool": name, "s": spent - between,
                               "ok": not self.failed and self.stopped is None,
                               **({"stale": True} if self.stale else {})})
            detail = {k: v for k, v in args.items() if k in ("text", "duration", "name",
                                                             "coordinate", "url", "query")}
            log.info("action %s %s: %.2fs", name, json.dumps(detail, default=str)[:80], spent)
        self.results[cid] = _result(call, content)
        self.last_name = name
        if name in ("screenshot", "zoom"):
            ex.note_front()                 # what is decided next is decided on this one
        elif name in _MAY_SWITCH:
            ex.expected_front = None        # whatever is in front next, this led to it
        self.ran.append((name, args, cid))
        self._note_how_asked(name, args)
        if not passive(name, args):
            self.changed = True
        if name in ("open_app", "open_path"):
            self.slow = True
        if ((name in ("left_click", "double_click", "click_named", "press") and ex.may_navigate)
                or (name == "key" and re.search(
                    r"\b(return|enter|kp_enter|f5|ctrl\+r|alt\+left|alt\+right|browser_back|"
                    r"browser_forward|browser_refresh)\b", str(args.get("text", "")), re.I))
                or (name == "type" and "\n" in str(args.get("text", "")))):
            self.navigated = True      # a page may be loading: let it draw first

    def _check_front(self, name: str) -> None:
        """Raise Stale if this action was decided on a screen that is no longer there."""
        ex = self.ex
        if not ex.bind_actions or name not in _AT_A_POINT | _AT_THE_FRONT:
            return
        now = ex.front()
        if now is None:
            return                          # nothing to go by (one of our own windows, say)
        ours = ex.expected_front is None    # our own last action led to what is in front
        if ours:
            ex.expected_front = now
        wanted = ex.seen_front if name in _AT_A_POINT else ex.expected_front
        if wanted is None or now == wanted:
            return
        if name in _AT_A_POINT and (ex.computer.pinned
                                    or ours and ex.seen_windows.get(now[0]) == now[1]):
            return      # another display on purpose; or a window that was in the picture
                        # all along and that we have just clicked on, where it was
        what = (f"another window is in front now: {_clip(window_title(now[0]) or 'untitled', 60)!r}"
                if now[0] != wanted[0] else "the window has moved or changed size")
        log.info("not doing %s: the screen changed since the last screenshot (%s)", name,
                 "another window" if now[0] != wanted[0] else "moved")
        raise Stale(f"Not done: the screen changed since the last screenshot ({what}). "
                    "Nothing after it was done either. This is the screen now; go on from here.")

    def _note_how_asked(self, name: str, args: dict) -> None:
        """Keep track of whether the page being loaded may be loaded again."""
        ex = self.ex
        text = str(args.get("text", ""))
        if name in ("open_app", "open_path"):
            self.asked_by, self._at_address = "open", False
        elif name == "key":
            if _ADDRESS_KEYS.search(text):
                self._at_address = True
            if _RETURN.search(text):
                self.asked_by = "open" if self._at_address else "form"
                self._at_address = False
            elif re.search(r"\b(f5|ctrl\+r)\b", text, re.I):
                self.asked_by = "open"
        elif name == "type":
            if "\n" in text:
                self.asked_by = "open" if self._at_address else "form"
                self._at_address = False
        elif name in ("left_click", "double_click"):
            kind = ex.clicked_kind
            self._at_address = kind == "Edit" and ex.clicked_address
            if kind in ("Link", "ListItem", "Tab", "TreeItem", "DataItem"):
                self.asked_by = "open"
            elif kind and kind not in _STAYS_PUT:
                self.asked_by = "form"
        elif name in ("click_named", "press"):
            self._at_address = False
            self.asked_by = "open" if ex.clicked_kind == "Link" else "form"
        elif name == "set_text":
            self._at_address = ex.clicked_address

    def finish(self, calls, invalid=frozenset()) -> tuple[list[dict], Stopped | None]:
        """Run whatever has not run yet, then build one result per call, in order.
        ``invalid`` holds ids of calls whose input did not parse strictly."""
        for call in calls:
            self.run(call, str(call.id) in invalid)
        results = [self.results[str(call.id)] for call in calls]
        ex = self.ex
        # Hand back the new state of the screen with the last result, saving the
        # model a round trip just to ask for a screenshot.
        answered = [result for result in results if not result.get("is_error")]
        if (self.stopped is None and (not self.failed or self.halted) and self.changed
                and answered and self.last_name not in ("screenshot", "zoom")):
            try:
                began = time.perf_counter()
                note = ""
                if self.slow or self.navigated:
                    # Something may be opening. First until there is something of it to
                    # use, then until it has stopped being drawn.
                    ex.computer.sleep(0.08)
                    note = ex.wait_for_page(self.asked_by == "open", before=self._page_before)
                    self.page = time.perf_counter() - began - 0.08
                    ex.settle(SETTLE_APP if self.slow else SETTLE_PAGE, first=0.0,
                              still_for=0.3 if self.slow else 0.2, new_page=True)
                    if not note and self.page < 0.4:
                        # It had not begun to load when first asked: has it now?
                        waiting = time.perf_counter()
                        now = ex.page_state(light=True)
                        if now is not None and now["loading"]:
                            note = ex.wait_for_page(self.asked_by == "open",
                                                    before=self._page_before)
                        self.page += time.perf_counter() - waiting
                else:
                    ex.settle(SETTLE)
                self.timing["settle"] = time.perf_counter() - began
                began = time.perf_counter()
                screen = ex.screen_blocks("Screen after these actions: ")
                if note:
                    screen.append({"type": "text", "text": note})
                self.timing["screen"] = time.perf_counter() - began
            except Stopped as stop:
                self.stopped = stop
            except Exception as err:
                log.warning("could not attach a screenshot: %s", err)
            else:
                _append(answered[-1], screen)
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
        self.dialog = ""
        self.took = 0.0             # seconds the reading took; 0 if it never finished
        self.started = time.monotonic()
        self.thread = threading.Thread(target=self._work, name="controls", daemon=True)
        if self.hwnd:
            self.thread.start()

    def _work(self) -> None:
        try:
            snap = uia.snapshot(self.hwnd, False, timeout=CONTROLS_TIMEOUT)
            self.dialog, self.items = snap["dialog"], snap["items"]
            self.took = time.monotonic() - self.started
        except Exception as err:          # slow or inaccessible window: no list this time
            log.info("controls not listed: %s", err)

    def result(self, executor: "Executor") -> str:
        if not self.hwnd:
            return ""
        self.thread.join(max(0.0, CONTROLS_TIMEOUT + 0.1 - (time.monotonic() - self.started)))
        executor.seen_controls = self.items or []
        away = sum(1 for item in executor.seen_controls if item.get("offscreen"))
        executor.controls_read = {"s": self.took, "in_view": len(executor.seen_controls) - away,
                                  "out_of_view": away, "read": self.items is not None}
        if not self.items:
            return ""
        heading = ("Controls in the open dialog {dialog!r} of {title!r}" if self.dialog
                   else "Controls in {title!r}")
        return executor.format_controls(
            self.hwnd, self.items, CONTROLS_LIMIT,
            heading + " with exact click points (screenshot coordinates):", self.dialog)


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
        self.seen_controls: list[dict] = []     # those listed with the latest screenshot
        self.controls_read: dict = {}           # how that listing went, for the timing log
        self.may_navigate = True    # could the click just made open a page or a dialog?
        self.bind_actions = True    # refuse actions decided on a screen that has changed
        self.seen_front: tuple | None = None    # the window in front in the last screenshot
        self.seen_windows: dict[int, tuple] = {}        # ... and where every window was
        # The window the next action should find in front: the one in the screenshot, or
        # None once our own actions may have brought up another.
        self.expected_front: tuple | None = None
        self.watch_pages = True     # wait for browser pages to have something to use
        self.still = Stillness()    # what moves in the active window, and what always does
        self.clicked_kind: str | None = None    # the kind of control the last click landed on
        self.clicked_address = False            # ... and whether it was the address bar
        self.moved_to: tuple[int, int] | None = None    # where the control aimed at is now
        self.name_meant = ""                    # ... and what it is called
        self.handover: str | None = None        # set when the quick model passes a request on
        self.keep_here = ""         # why this request may not be handed over ("" if it may)
        self.delivered: str | None = None       # the user's newer words, once handed to the model

    def new_request(self) -> None:
        self._approved = False
        self.handover = None
        self.delivered = None

    def take_handover(self) -> str | None:
        """Why the quick model passed this request on, if it just did. (Once.)"""
        reason, self.handover = self.handover, None
        return reason

    def take_delivered(self) -> str | None:
        """The newer words most recently handed to the model, if any since last asked."""
        text, self.delivered = self.delivered, None
        return text

    # -- what the user said while the assistant was already working ----------------

    def post_update(self, text: str) -> None:
        """Hand the model newer words from the user with the next results. Thread-safe;
        a newer update replaces one not yet delivered."""
        with self._update_lock:
            self._update = text

    def take_update(self) -> str | None:
        with self._update_lock:
            text, self._update = self._update, None
        if text:
            self.delivered = text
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

    def settle(self, max_wait: float, first: float = 0.08, still_for: float = 0.0,
               new_page: bool = False) -> None:
        """Wait until the active window stops changing (a menu has opened, a page has
        been drawn), within reason. What never stops (a video, an advert, a spinner) is
        left out once it is known. ``still_for``: how long the rest must stay unchanged;
        ``new_page``: what was done may have replaced what the window shows."""
        comp = self.computer
        comp.sleep(first)
        deadline = time.monotonic() + max_wait
        area = comp.active_area()
        self.still.begin((user32.GetForegroundWindow(), area), new_page)
        self.still.moved(comp.peek(area=area), time.monotonic())
        still_since = time.monotonic()
        while time.monotonic() < deadline:
            comp.sleep(0.05)
            now = time.monotonic()
            if self.still.moved(comp.peek(area=area), now):
                still_since = now
            elif now - still_since >= still_for:
                return

    # -- pages that are slow to load -----------------------------------------------

    def page_state(self, light: bool = False) -> dict | None:
        """How far along the page in the active browser window is; None when the
        active window is not a browser, or will not say."""
        if not self.watch_pages:
            return None
        hwnd = user32.GetForegroundWindow()
        if not hwnd or winapps.exe_of(hwnd) not in _BROWSER_EXES:
            return None
        try:
            state = uia.page_state(hwnd, light=light)
        except uia.UiaUnavailable:
            return None
        return state if state["known"] else None

    def wait_for_page(self, may_reload: bool = False, patience: float | None = None,
                      before: dict | None = None) -> str:
        """After something that may load a page: wait until there is something of it to
        use, and no longer. Whether it says it has *finished* loading is not asked (many
        never do). ``before``: the page as it was before the action, to know the old
        page from the new one. A page that has arrived blank is reloaded once (when that
        is safe: ``may_reload``); the browser's could-not-load page is tried again.
        Returns a note for the model when what it is about to see is not a page it can
        use; "" otherwise."""
        comp = self.computer
        patience = PAGE_PATIENCE if patience is None else patience
        state = self.page_state()
        if state is None:
            return ""
        # The action set a page loading, and the one on screen is still the old one:
        # shown that, the model can only wait and look again, which takes far longer.
        turning = bool(before and state["loading"] and not before["loading"]
                       and state["page"] == before["page"])
        began = quiet_since = time.monotonic()
        arrived_at: float | None = None
        previous = None
        reloads = errors = 0
        told = False
        while True:
            now = time.monotonic()
            waited = now - began
            if state["error"]:
                # The browser's own "can't reach this page". Try again, a little later
                # each time: connections come back.
                if not may_reload or errors >= len(PAGE_ERROR_WAITS):
                    return ("The browser is showing its could-not-load page"
                            + (f", after {errors} more tries" if errors else "")
                            + ". The connection may be down or slow: wait and reload (F5) "
                            "a few more times before telling the user it cannot be reached.")
                self.on_status("Trying the page again")
                comp.sleep(PAGE_ERROR_WAITS[errors])
                errors += 1
                self._reload()
                arrived_at, turning = None, False
            elif turning:
                if not state["loading"] or state["page"] != before["page"]:
                    turning = False
                    continue
                if waited >= min(PAGE_TURN, patience):
                    return ("The next page is still on its way; this is the page from "
                            "before. Call wait and look again.")
            else:
                if state["controls"] >= PAGE_CONTROLS:
                    break                       # there are things to click: use it
                view = self._page_view()
                if view is None:
                    return ""
                if previous is None or previous.shape != view.shape \
                        or int((np.abs(view - previous) > 14).sum()) >= 6:
                    quiet_since = now
                previous = view
                # (What can be seen counts even when the browser does not own up to a
                # page yet: chess.com was up for three seconds before it did.)
                drawn = self._drawn(view)
                here, done = state["committed"], state["committed"] and not state["loading"]
                if here or drawn:
                    arrived_at = arrived_at or now
                quiet = now - quiet_since
                if drawn >= PAGE_CONTENT:
                    # A page that keeps its controls to itself, or has none: a picture,
                    # a document, a game. Give them a moment, then use what can be seen.
                    if (quiet >= (0.3 if done or state["controls"] else 1.0)
                            or now - arrived_at >= 2.5):
                        break
                elif done and drawn and quiet >= (0.5 if state["controls"] else 1.5):
                    break                       # a small, plain page, and that is all of it
                elif done and quiet >= 3.0:
                    break                       # it says it is finished, and it is empty
                elif (here and drawn == 0.0 and now - arrived_at >= PAGE_BLANK and may_reload
                        and reloads < PAGE_RELOADS):
                    log.info("the page has been blank for %.0fs; reloading it",
                             now - arrived_at)
                    self.on_status("Reloading the page")
                    reloads += 1
                    self._reload()
                    arrived_at = None
            if waited >= patience:
                return (f"There is still next to nothing of the page after {waited:.0f} seconds"
                        + (" and a reload" if reloads else "")
                        + ": the site or the connection is slow. Call wait and look again "
                        "rather than giving up; reload (F5) if it stays blank.")
            if not told and waited > 1.0:
                self.on_status("Waiting for the page")
                told = True
            comp.sleep(0.12)
            state = self.page_state()
            if state is None:                   # the window changed under us: stop guessing
                return ""
        waited = time.monotonic() - began
        if waited >= 0.3:
            log.info("waited %.1fs for the page to be usable%s", waited,
                     f" ({reloads + errors} reload(s))" if reloads + errors else "")
        return ""

    def _page_view(self) -> np.ndarray | None:
        """A small grey view of the active window's middle, clear of the browser's own
        bars and of Windows' notifications. None if it cannot be had."""
        comp = self.computer
        try:
            left, top, right, bottom = comp.active_area()
            wide, high = right - left, bottom - top
            area = (left + wide * 3 // 20, top + high * 3 // 10,
                    right - wide * 3 // 20, bottom - high // 10)
            area = comp.beside_notifications(area)
            view = np.asarray(comp.peek(area=area), dtype=np.int16)
        except (OSError, ValueError, InputError):
            return None
        return view if view.size else None

    def _blank(self) -> bool:
        """Is the active window's page showing nothing at all?"""
        view = self._page_view()
        return view is not None and self._drawn(view) == 0.0

    @staticmethod
    def _drawn(view: np.ndarray) -> float:
        """How much of the page is anything but its background: 0.0 when it is blank."""
        values = np.bincount(np.clip(view, 0, 255).astype(np.uint8).ravel(), minlength=256)
        shade = int(values.argmax())
        share = float((np.abs(view - shade) > 14).mean())
        return share if share >= 0.0008 else 0.0

    def _reload(self) -> None:
        with self.computer.action_lock:
            self.computer.key("F5")
        self.computer.sleep(0.4)

    # -- which screen an action belongs to -----------------------------------------

    def front(self) -> tuple | None:
        """The window in front and where it is; None if there is none to speak of, or it
        is one of our own (the box to type in, a question to the user: they come and go).
        (Windows has none for a moment while it switches from one to another.)"""
        for _ in range(6):
            hwnd = user32.GetForegroundWindow()
            if hwnd and window_pid(hwnd) == os.getpid():
                return None
            if hwnd:
                rect = wintypes.RECT()
                if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return int(hwnd), (rect.left, rect.top, rect.right, rect.bottom)
            time.sleep(0.03)
        return None

    def note_front(self) -> None:
        """Remember which screen the model's next actions are decided on."""
        self.seen_front = self.expected_front = self.front()
        self.seen_windows = winapps.places()

    # -- the screen, as the model is shown it ------------------------------------

    def screen_blocks(self, prefix: str = "") -> list[dict]:
        """A fresh screenshot, its one-line description, and the active window's
        controls with their click points (read at the same time, within a deadline)."""
        comp = self.computer
        reader = _ControlsReader() if self.list_controls else None
        self.note_front()           # (first: a change during the picture is then noticed)
        img, note = comp.capture()
        blocks = [{"type": "text", "text": prefix + note}, image_block(img)]
        if reader is not None:
            listing = reader.result(self)
            if listing:
                blocks.append({"type": "text", "text": listing})
        return blocks

    def format_controls(self, hwnd, items: list[dict], limit: int, heading: str,
                        dialog: str = "", away_limit: int = AWAY_LIMIT) -> str:
        """The controls as the model reads them: those in view with a click point each,
        then the names of those out of view (which click_named can reach)."""
        comp = self.computer
        lines: list[str] = []
        fields: list[int] = []          # which of the lines are things to fill in
        away: dict[str, str] = {}
        for item in items:
            if item.get("offscreen"):
                if item["name"] and item["name"] not in away:
                    away[item["name"]] = item.get("ref", "")
                continue
            pos = comp.to_shot(*item["center"])
            if pos is None:
                continue
            lines.append(self._control_line(item) + f" at [{pos[0]}, {pos[1]}]")
            if item["type"] in _FILLED_IN:
                fields.append(len(lines) - 1)
        if not lines and not away:
            return ""
        shown = [lines[index] for index in _which_to_list(len(lines), fields, limit)]
        if len(lines) > limit:
            shown.append(f"... {len(lines) - limit} more not shown; use read_ui or the "
                         "screenshot.")
        if away:
            names = "; ".join(f'{ref} "{_clip(name, 44)}"'.strip()
                              for name, ref in list(away.items())[:away_limit])
            more = (f"; and {len(away) - away_limit} more (find searches them all)"
                    if len(away) > away_limit else "")
            shown.append("Out of view, further up or down (press scrolls to them): "
                         + names + more)
        title = window_title(hwnd)
        return "\n".join([heading.format(title=title, dialog=dialog), *shown])

    @staticmethod
    def _control_line(item: dict) -> str:
        line = f'{item["ref"]} {item["type"]}' if item.get("ref") else item["type"]
        if item["name"]:
            line += f' "{_clip(item["name"], 80)}"'
        if item["value"]:
            line += f' = "{_clip(item["value"], 80)}"'
        notes = [note for note in (item.get("state"), "focused" if item["focused"] else "",
                                   "" if item["enabled"] else "disabled") if note]
        return line + "".join(f" ({note})" for note in notes)

    def kind_at(self, sx: int, sy: int) -> str | None:
        """The kind of control at a screen point, by the same list. None if unknown."""
        control = self.control_at(sx, sy)
        return control["type"] if control else None

    def control_at(self, sx: int, sy: int) -> dict | None:
        """The control at a screen point, going by the list sent with the latest
        screenshot (which is what the model aimed from). None if unknown."""
        best: dict | None = None
        for item in self.seen_controls:
            rect = item.get("rect")
            if (rect and not item.get("offscreen") and rect[0] <= sx < rect[2]
                    and rect[1] <= sy < rect[3]
                    and (best is None or item["area"] < best["area"])):
                best = item
        return best

    def name_at(self, sx: int, sy: int) -> str:
        """The name of the control at a screen point, by the same list. "" if unknown."""
        control = self.control_at(sx, sy)
        return control["name"] if control else ""

    # -- one call ----------------------------------------------------------------

    def _run_one(self, name: str, args: dict, toolset: str | None):
        comp = self.computer
        if toolset == TOOLSET or (toolset is None and name in Computer.MEMBERS):
            if name == "wait":
                return self._smart_wait(args.get("duration"))
            self._guard(name, args)
            if self.moved_to is not None:
                back = comp.to_shot(*self.moved_to)
                if back is not None:
                    args = {**args, "coordinate": list(back)}
                    comp.run(name, args)
                    return (f"The page had moved since the screenshot. Clicked "
                            f'"{_clip(self.name_meant, 50)}" where it is now, at {list(back)}.')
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
        if name == "press":
            return self._press(args["ref"])
        if name == "set_text":
            if not isinstance(args["text"], str):
                raise InputError("text must be a string")
            return self._set_text(args["ref"], args["text"])
        if name == "click_named":
            return self._click_named([str(n) for n in args["names"]])
        if name == "find":
            self.note_front()
            return self._find(args["query"], bool(args.get("scroll_to")))
        if name == "paste_text":
            return self._paste(args["text"])
        if name == "draw_strokes":
            return self._draw(args["strokes"])
        if name == "hand_over":
            if self.keep_here:
                return (f"Not handed over: {self.keep_here}. Carry on with it yourself, "
                        "now, and do not call hand_over again for this request.")
            self.handover = " ".join(str(args.get("reason") or "").split())[:200] or "careful work"
            raise HandOver("Handed over. The more capable model carries on from here: end "
                           "your turn now without doing or saying anything more.")
        if name == "read_ui":
            self.note_front()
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
        """A requested wait is for something to happen: it ends as soon as the window
        has changed and stopped changing again (the opponent has moved, the page has
        drawn), and otherwise runs its length. What is always moving does not count, and
        in a browser the page must have something to use as well: a page is drawn in
        several goes, and back at the first of them the model could only wait again."""
        try:
            seconds = max(0.0, min(float(duration), 30.0))
        except (TypeError, ValueError):
            raise InputError(f"duration must be a number of seconds, got {duration!r}") from None
        comp = self.computer
        began = time.monotonic()
        deadline = began + seconds
        area = comp.active_area()
        self.still.begin((user32.GetForegroundWindow(), area))
        self.still.moved(comp.peek(area=area), began)
        changed = False
        still_since = began
        while time.monotonic() < deadline:
            comp.sleep(min(0.05, max(deadline - time.monotonic(), 0.0)))
            now = time.monotonic()
            if self.still.moved(comp.peek(area=area), now):
                changed = True
                still_since = now
            elif changed and now - still_since >= 0.3:
                state = self.page_state()
                if state is None or not state["loading"] or state["controls"] >= PAGE_CONTROLS:
                    break
                view = self._page_view()
                if view is None or self._drawn(view) >= PAGE_CONTENT:
                    break
                changed = False             # a splash screen: go on waiting for the page
                still_since = now
        waited = time.monotonic() - began
        if changed:
            return f"Waited {waited:.1f}s: the screen changed, and has settled."
        return f"Waited {waited:.1f}s: nothing on the screen changed."

    def _guard(self, name: str, args: dict) -> None:
        if name == "type" and uia.focused_is_password():
            raise InputError(
                "The focused field is a password box. Passwords and other secrets are for the "
                "user to type themselves: stop and ask them to.")
        risky: str | None = None
        self.moved_to = None
        if name in ("left_click", "double_click", "triple_click") and args.get("coordinate") is not None:
            sx, sy = self.computer.to_screen(args["coordinate"])
            self.clicked_kind = self.kind_at(sx, sy)
            self.clicked_address = self.name_at(sx, sy).lower().startswith(("address", "search or"))
            self.may_navigate = self.clicked_kind not in _STAYS_PUT
            there = uia.element_at(sx, sy)
            if self.bind_actions:
                there = self._follow(sx, sy, there)
            label = risky_label(there)
            if label:
                risky = f"Click “{label}”"
        elif name == "key" and isinstance(args.get("text"), str):
            combo = risky_combo(args["text"])
            if combo:
                risky = f"Press {combo}"
            elif sends_in_chat(args["text"], window_title(user32.GetForegroundWindow())):
                risky = "Press Enter to send this message"
        if risky is not None:
            self._confirm_risky(risky)

    def _follow(self, sx: int, sy: int, there: dict | None) -> dict | None:
        """The page may have moved under the point since the screenshot (a banner slid
        in, a list grew). The control that was listed there is looked up by its ref, not
        by its name: in a list that has moved by a row, the next "Delete" is under the
        point. If it is somewhere else now, that is where to click. Returns what will be
        clicked."""
        meant = self.control_at(sx, sy)
        if meant is None or not meant.get("ref"):
            return there
        name = meant["name"]
        try:
            rect = uia.where(meant["ref"])
            if rect is not None and rect[0] <= sx < rect[2] and rect[1] <= sy < rect[3]:
                return there                # still where it was
            point = uia.reveal(meant["ref"])["point"]
        except uia.ControlGone:
            # Pages also make a control anew in the same place, so: is there another one?
            if name and there and there.get("name") and _norm(there["name"]) != _norm(name):
                raise Stale(f'Not done: the screen changed since the last screenshot '
                            f'("{_clip(name, 50)}" is not at that point any more). Nothing after '
                            "it was done either. This is the screen now; go on from here.") from None
            return there
        except uia.UiaUnavailable:
            return there                    # cannot be told: click as asked
        if point is None:
            return there
        log.info("the page had moved: clicking the control that was there, where it is now")
        self.moved_to, self.name_meant = point, meant["name"]
        return {"name": meant["name"], "type": meant["type"]}

    def _confirm_risky(self, risky: str) -> None:
        """Ask the user before an action that sends something, unless the model just did."""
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

    def _paste(self, text: str) -> str:
        if uia.focused_is_password():
            raise InputError(
                "The focused field is a password box. Passwords and other secrets are for the "
                "user to type themselves: stop and ask them to.")
        self.computer.paste_text(text)
        lines = text.count("\n") + 1
        return (f"Pasted {len(text)} characters"
                + (f" ({lines} lines)." if lines > 1 else "."))

    def _draw(self, given) -> str:
        comp = self.computer
        if comp.monitor is None:
            comp.capture()          # gives the coordinates a screenshot to refer to
        try:
            paths = strokes.expand(given)
        except ValueError as err:
            raise InputError(f"{err}") from None
        on_screen: list[list[tuple[int, int]]] = []
        for path in paths:
            line: list[tuple[int, int]] = []
            for point in path:
                spot = comp.to_screen(point)
                if not line or spot != line[-1]:
                    line.append(spot)
            on_screen.append(line)
        comp.draw_paths(on_screen)
        return f"Drew {len(on_screen)} stroke{'' if len(on_screen) == 1 else 's'}."

    def _snapshot(self, hwnd, include_text: bool = False) -> dict:
        try:
            return uia.snapshot(hwnd, include_text)
        except uia.UiaUnavailable as err:
            raise InputError(f"could not read this window's controls ({err}); use the "
                             "screenshot and left_click instead") from None

    def _read_ui(self, include_text: bool, limit: int = 150) -> str:
        comp = self.computer
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            raise InputError("there is no active window to read")
        if comp.monitor is None:
            comp.capture()          # gives the click points a screenshot to refer to
        try:
            snap = uia.snapshot(hwnd, include_text)
        except uia.UiaUnavailable as err:
            raise InputError(f"could not read this window's controls ({err}); use the "
                             "screenshot instead") from None
        items = snap["items"]
        heading = ("Controls in the open dialog {dialog!r} of {title!r}" if snap["dialog"]
                   else "Controls in {title!r}")
        listing = self.format_controls(
            hwnd, items, limit,
            heading + ", top to bottom (click points are screenshot coordinates):",
            snap["dialog"], away_limit=150)
        if listing:
            return listing
        title = window_title(hwnd)
        if any(comp.to_shot(*item["center"]) is None for item in items):
            return (f"{title!r} is on a different display from the last screenshot. Take a "
                    "screenshot to move to its display, then read it again.")
        return f"{title!r} exposes no readable controls. Use the screenshot instead."

    # -- controls by ref ---------------------------------------------------------------

    def _control(self, ref: str) -> tuple[str, dict]:
        """The control a ref stands for, as it is now."""
        ref = ref.strip().lstrip("#").strip()
        if ref.isdigit():
            ref = "e" + ref
        if not _REF.fullmatch(ref):
            raise InputError(f"{ref!r} is not a ref from the list of controls (they look like "
                             "e12). For a control you know by name, use click_named.")
        if self.computer.monitor is None:
            self.computer.capture()
        try:
            return ref, uia.describe(ref)
        except uia.ControlGone:
            raise InputError(f"{ref} is not there any more: the page or window has changed. "
                             "Look at the new list and use a ref from that.") from None
        except uia.UiaUnavailable as err:
            raise InputError(f"could not reach {ref} ({err}). Click it at its point "
                             "instead.") from None

    def _press(self, ref: str) -> str:
        """Press a control through its own pattern, the pointer leading the way. One
        that has no pattern is clicked with the mouse."""
        comp = self.computer
        self.may_navigate = False
        ref, control = self._control(ref)
        label = f'{control["type"]} "{_clip(control["name"] or control["value"], 60)}"'
        if not control["enabled"]:
            raise InputError(f"{label} is disabled, so it was not pressed.")
        risky = risky_label(control)
        if risky:
            self._confirm_risky(f"Click “{risky}”")
        self.clicked_kind = control["type"]
        if control["type"] == "Edit":           # (a field is not pressed but entered)
            point = self._reach(ref, label)
            if point is not None:
                comp.click_point(*point)
            elif not uia.focus(ref):
                raise InputError(f"{label} could not be given the keyboard.")
            return f"{label} has the keyboard."
        self.may_navigate = control["type"] not in _STAYS_PUT
        point = self._reach(ref, label)
        if point is not None:
            comp.point_at(*point)
        before = uia.state(ref)
        comp.wait_for_hands()
        try:
            how = uia.press(ref)
        except uia.MaybeDone:
            return (f"Pressed {label}; the program has not answered yet, as when a dialog "
                    "opens. Look at the screen before pressing it again.")
        except uia.ControlGone:
            raise InputError(f"{label} went away before it could be pressed: the page or "
                             "window has changed. Look again.") from None
        except uia.UiaUnavailable as err:
            log.info("pressing %s through accessibility: %s; using the mouse", ref, err)
            how = ""
        if not how:
            if point is None:
                raise InputError(f"{label} offers no way to press it and cannot be clicked "
                                 "where it is. Scroll it into view and click it at its point.")
            comp.click_point(*point)
            comp.sleep(0.04)
        now = uia.state(ref)
        if how == "toggle" and now == before:
            end = time.monotonic() + 0.3        # give a slow one a moment
            while now == before and time.monotonic() < end:
                comp.sleep(0.04)
                now = uia.state(ref)
            if now == before:
                return (f"Pressed {label}, but it still reads {now or 'the same'}. It was "
                        "not pressed twice: look whether it did anything.")
        return f"Pressed {label}" + (f" (now {now})" if now else "") + "."

    def _reach(self, ref: str, label: str) -> tuple[int, int] | None:
        """Bring a control into view: the point to go to, or None if the pointer
        cannot get at it (something lies over it)."""
        try:
            return uia.reveal(ref)["point"]
        except uia.ControlGone:
            raise InputError(f"{label} went away: the page or window has changed. Look "
                             "again.") from None
        except uia.UiaUnavailable as err:
            log.info("could not bring %s into view: %s", ref, err)
            return None

    def _set_text(self, ref: str, text: str) -> str:
        """Fill in a field, and say what it reads afterwards."""
        comp = self.computer
        ref, field = self._control(ref)
        label = f'{field["type"]} "{_clip(field["name"], 60)}"'
        if field["protected"]:
            raise InputError(
                "That is a password box. Passwords and other secrets are for the user to "
                "type themselves: stop and ask them to.")
        if not field["enabled"]:
            raise InputError(f"{label} is disabled, so nothing was put in it.")
        if field["type"] not in ("Edit", "ComboBox", "Document", "Spinner") \
                and not field["takes_value"]:
            raise InputError(f"{label} is not a text field.")
        if field["read_only"] and field["type"] != "ComboBox":
            raise InputError(f"{label} is read-only.")
        self.clicked_kind = "Edit"
        browser = winapps.exe_of(user32.GetForegroundWindow()) in _BROWSER_EXES
        self.clicked_address = browser and not field["role"]    # the browser's own bar
        point = self._reach(ref, label)
        if point is not None:
            comp.point_at(*point)
        comp.wait_for_hands()
        # A field that offers suggestions as you type (a search box, an address, a
        # recipient) needs the typing itself, and so does a rich text editor (see
        # uia.set_value). Those are filled in with the keyboard.
        by_keys = (field["role"] in ("combobox", "searchbox") or field["type"] != "Edit"
                   or field["multiline"] or self.clicked_address)
        now = field["value"]
        if field["type"] == "ComboBox" and not field["editable"]:
            return self._choose(ref, label, text)
        try:
            if not by_keys:
                uia.focus(ref)
                now = uia.set_value(ref, text)
                if uia.same_text(now, text):
                    return f"{label} now reads: {_clip(now, 120) or '(empty)'}"
                log.info("%s took a value and does not show it; typing instead", ref)
        except uia.Protected:
            raise InputError("That is a password box: stop and ask the user to fill it in "
                             "themselves.") from None
        except uia.ControlGone:
            raise InputError(f"{label} went away: the page or window has changed. Look "
                             "again.") from None
        except uia.UiaUnavailable as err:
            log.info("setting %s through accessibility: %s; typing instead", ref, err)
        if now != field["value"] and not by_keys and now.strip():
            # It took something, and made something else of it (a mask, a length limit).
            # Typing the same again would come out the same.
            return f"{label} now reads: {_clip(now, 120)} (not exactly what was given)."
        # The keyboard's way: into the field, everything in it selected, typed over.
        if point is not None:
            comp.click_point(*point)
        elif not uia.focus(ref):
            raise InputError(f"{label} could not be given the keyboard.")
        comp.sleep(0.05)
        if uia.focused_is_password():
            raise InputError("The keyboard is in a password box: stop and ask the user to fill "
                             "it in themselves.")
        comp.key("ctrl+a")
        if not text:
            comp.key("Delete")
        elif "\n" in text or len(text) > 400:
            comp.paste_text(text)               # (a typed line end could send a message)
        else:
            comp.type(text)
        try:
            now = uia.read_value(ref, text)
        except uia.UiaUnavailable:
            return f"Typed into {label}."
        if uia.same_text(now, text):
            return f"{label} now reads: {_clip(now, 120) or '(empty)'}"
        if not now.strip() or now == field["value"]:
            return f"Typed into {label}; what it reads now cannot be told from here."
        return f"{label} now reads: {_clip(now, 120)} (not exactly what was given)."

    def _choose(self, ref: str, label: str, text: str) -> str:
        """Choose an entry of a drop-down by typing its name while it has the keyboard,
        as anyone would (it is not opened, so nothing is left hanging over the page)."""
        if not text.strip():
            raise InputError("say which entry of the drop-down to choose")
        if not uia.focus(ref):
            raise InputError(f"{label} could not be given the keyboard. Press it, then press "
                             "the entry in the list that opens.")
        self.computer.type(text)
        try:
            now = uia.read_value(ref, text)
        except uia.UiaUnavailable:
            now = ""
        if uia.same_text(now.lower(), text.lower()):
            return f"{label} now reads: {_clip(now, 80)}"
        return (f"{label} now reads: {_clip(now, 80) or '(unknown)'}, not {_clip(text, 60)!r}. "
                "Press it to open it, then press the entry you want.")

    # -- controls by name ----------------------------------------------------------

    def _pick(self, items: list[dict], target: str) -> tuple[dict | None, str]:
        """The one control ``target`` names, or (None, why not)."""
        target = target.strip()
        if _REF.fullmatch(target):
            for item in items:
                if item["ref"] == target:
                    return item, ""
            return None, f"{target} is not on this page any more."
        tiers = rank_controls(items, target)
        if not tiers:
            near = nearest_names(items, target)
            hint = ("The nearest names are: " + "; ".join(f'"{_clip(n, 50)}"' for n in near) + "."
                    if near else "Nothing here has a similar name.")
            return None, f'Found no control called "{_clip(target, 60)}". {hint}'
        best = tiers[0]
        if len(best) > 1:
            usable = [item for item in best if item["enabled"] and not item["offscreen"]]
            if len(usable) == 1:
                return usable[0], ""
            listed = "; ".join(self._describe_match(item) for item in best[:8])
            return None, (f'"{_clip(target, 60)}" fits {len(best)} controls. Say which by its '
                          f"ref: {listed}.")
        return best[0], ""

    def _describe_match(self, item: dict) -> str:
        where = "out of view"
        if not item["offscreen"]:
            pos = self.computer.to_shot(*item["center"])
            where = f"at [{pos[0]}, {pos[1]}]" if pos else "on another display"
        return f"{self._control_line(item)} {where}"

    def _click_named(self, names: list[str]) -> str:
        comp = self.computer
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            raise InputError("there is no active window")
        if comp.monitor is None:
            comp.capture()
        done: list[str] = []
        self.may_navigate = False

        def stop_here(problem: str, index: int) -> Exception:
            """Nothing clicked yet: a plain failure. Otherwise report what was done."""
            if not done:
                return InputError(problem)
            left = names[index + 1:]
            report = done + [problem]
            if left:
                report.append("Not attempted: " + "; ".join(f'"{_clip(n, 40)}"' for n in left)
                              + ".")
            return Halt("\n".join(report))

        items: list[dict] | None = None
        for index, target in enumerate(names):
            comp.check_stop()
            # Ticking a box leaves the page as it was, so the list read for the last
            # name still holds; after anything else (or a miss) the page is read afresh.
            item = None
            if items is not None:
                item, problem = self._pick(items, target)
            if item is None:
                items = self._snapshot(hwnd)["items"]
                item, problem = self._pick(items, target)
            if item is None:
                raise stop_here(problem, index)
            label = f'{item["type"]} "{_clip(item["name"] or item["value"], 60)}"'
            if not item["enabled"]:
                raise stop_here(f"{label} is disabled, so it was not clicked.", index)
            risky = risky_label(item)
            if risky:
                self._confirm_risky(f"Click “{risky}”")
            try:
                spot = uia.reveal(item["ref"])
            except uia.UiaUnavailable as err:
                raise stop_here(f"{label} went away before it could be clicked ({err}).",
                                index) from None
            self.clicked_kind = item["type"]
            if item["type"] not in _STAYS_PUT:
                self.may_navigate = True
                items = None                # what it opens or changes must be read again
            if spot["point"] is not None:
                comp.click_point(*spot["point"])
                comp.sleep(0.04)            # let the page take in the click
                now = uia.state(item["ref"])
                done.append(f"Clicked {label}" + (f" (now {now})" if now else "") + ".")
                continue
            # In the way of the pointer (a bar floating over the page), or it would not
            # scroll into view: press it through accessibility itself.
            how = ""
            try:
                how = uia.activate(item["ref"])
            except uia.MaybeDone:
                how = "invoke"
            except uia.UiaUnavailable:
                pass
            if not how:
                why = ("something is covering it" if spot["covered"]
                       else "it would not scroll into view")
                raise stop_here(f"Could not click {label}: {why}. Scroll it into view "
                                "yourself and click it at its point.", index)
            items = None
            comp.sleep(0.06)
            now = uia.state(item["ref"])
            done.append(f"Pressed {label} without the pointer, because it could not be "
                        "clicked where it is" + (f" (now {now})" if now else "") + ".")
        return "\n".join(done)

    def _find(self, query: str, scroll_to: bool) -> str:
        comp = self.computer
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            raise InputError("there is no active window to search")
        if comp.monitor is None:
            comp.capture()
        title = window_title(hwnd)
        snap = self._snapshot(hwnd)
        matches = [item for tier in rank_controls(snap["items"], query) for item in tier]
        if not matches:             # no control by that name: look in the page's text
            snap = self._snapshot(hwnd, include_text=True)
            matches = [item for tier in rank_controls(snap["items"], query) for item in tier]
        if not matches:
            near = nearest_names(snap["items"], query)
            hint = (" The nearest names are: " + "; ".join(f'"{_clip(n, 50)}"' for n in near)
                    + "." if near else "")
            return (f'Nothing in {title!r} is called anything like "{_clip(query, 60)}".{hint} '
                    "It may be on another page, or only appear after something else is opened.")
        note = ""
        if scroll_to:
            try:
                spot = uia.reveal(matches[0]["ref"])
            except uia.UiaUnavailable:
                spot = {"point": None}
            note = ("\nScrolled the first one into view." if spot["point"] is not None
                    else "\nThe first one would not scroll into view.")
            comp.sleep(0.05)
            fresh = {item["ref"]: item for item in self._snapshot(hwnd, True)["items"]}
            matches = [fresh.get(item["ref"], item) for item in matches]
        lines = [self._describe_match(item) for item in matches[:20]]
        more = f"\n... and {len(matches) - 20} more." if len(matches) > 20 else ""
        where = f"the open dialog {snap['dialog']!r}" if snap["dialog"] else repr(title)
        return (f'{len(matches)} match(es) for "{_clip(query, 60)}" in {where}:\n'
                + "\n".join(lines) + more + note)
