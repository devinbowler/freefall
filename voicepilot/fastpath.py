"""Opening apps and websites the instant they are named, without asking Claude.

"Open up Edge and go to YouTube and then go to this video": Edge is brought up the
moment "Edge" has clearly been said, YouTube opens in a new tab the moment "YouTube"
has, and only "go to this video" goes to Claude, which is told what is already done.

Only an exact name counts: an installed app's own name (or a common short name for
it, "Chrome", "Edge", "Word"), or a well-known website. Anything less certain, and
anything more than "open / go to X", is left to Claude.

Corrections ("no, sorry", "I meant", "wait", "actually", "stop") are found here too;
the app (see app.py) cancels what is under way and acts on what follows.
"""
from __future__ import annotations

import dataclasses
import logging
import queue
import re
import threading
import time
from typing import Callable

from . import winapps
from .live import _DANGLING, _VERB
from .computer import Computer, InputError, Stopped

log = logging.getLogger("voicepilot.fastpath")

# Well-known websites: what people say -> address.
SITES: dict[str, str] = {
    "youtube": "youtube.com", "you tube": "youtube.com", "gmail": "mail.google.com",
    "google mail": "mail.google.com", "google": "google.com", "google drive": "drive.google.com",
"google docs": "docs.google.com", "google sheets":
    "sheets.google.com", "google calendar": "calendar.google.com", "google maps":
    "maps.google.com", "google photos": "photos.google.com", "outlook web": "outlook.office.com",
    "facebook": "facebook.com", "instagram": "instagram.com", "twitter": "x.com",
    "reddit": "reddit.com", "amazon": "amazon.com", "netflix": "netflix.com",
    "github": "github.com", "git hub": "github.com", "linkedin": "linkedin.com",
    "linked in": "linkedin.com", "wikipedia": "wikipedia.org", "twitch": "twitch.tv",
    "chatgpt": "chatgpt.com", "chat gpt": "chatgpt.com", "claude ai": "claude.ai",
    "claude dot ai": "claude.ai", "hulu": "hulu.com", "spotify web": "open.spotify.com",
    "ebay": "ebay.com", "pinterest": "pinterest.com", "tiktok": "tiktok.com",
    "tik tok": "tiktok.com", "yahoo": "yahoo.com", "bing": "bing.com", "espn": "espn.com",
    "cnn": "cnn.com", "zillow": "zillow.com", "canva": "canva.com", "notion": "notion.so",
    "figma": "figma.com", "slack web": "app.slack.com", "duckduckgo": "duckduckgo.com",
}
# Everyday words that are also app names. "Go to settings" in a browser means the
# browser's settings, "go to calendar" may mean Google Calendar: Claude decides these.
GENERIC = {
    "settings", "files", "file", "mail", "email", "calendar", "photos", "photo", "camera",
    "clock", "maps", "map", "news", "weather", "store", "music", "media player", "video",
    "videos", "tips", "notes", "phone", "people", "messages", "code", "terminal", "drive",
    "home", "start", "search", "help", "feedback", "recorder", "voice recorder", "chat",
    "copilot", "widgets", "desktop", "documents", "downloads", "pictures", "the",
}
BROWSER_EXES = {"chrome": "Google Chrome", "msedge": "Microsoft Edge", "firefox": "Firefox",
                "brave": "Brave"}
# Apps people also use in a browser. Right after a browser is named ("open Edge and go
# to Outlook") these mean the web version, which Claude opens in that browser.
WEB_TOO = ("outlook", "teams", "word", "excel", "powerpoint", "onenote", "spotify", "slack",
           "notion", "figma", "discord", "whatsapp", "zoom", "to do", "onedrive", "canva",
           "trello", "asana", "jira", "clickup", "linear", "dropbox", "messenger")


def is_browser(action: "Action") -> bool:
    return action.kind == "app" and action.target in BROWSER_EXES.values()


def web_too(action: "Action") -> bool:
    name = action.target.lower()
    return action.kind == "app" and any(re.search(rf"\b{re.escape(w)}\b", name)
                                        for w in WEB_TOO)

_FILLER = re.compile(
    r"^((free|tree)[\s-]*(fall|ball)|pre[\s-]*fall|refall|"           # the assistant's own name
    r"ok(ay)?|so|um+|uh+|er+|mm+|mm-hmm|hmm+|oh|hey|hi|yo|yeah|yep|yes|alright|"
    r"all right|right|well|please|now|first|then|and|also|next|after that|"
    r"can (you|we|i)|could (you|we)|would (you|we)|will (you|we)|should we|"
    r"i want (you )?to|i need (you )?to|i'd like (you )?to|we want to|we need to|"
    r"we're going to|we are going to|i'm going to|i wanna|we wanna|gonna|let's|lets|"
    r"let me|let us|help me|go ahead and|just|quickly|real quick|for me)\b[\s,.]*",
    re.I)
_OPEN = re.compile(
    r"^(open( it)?( up)?|launch|start( up)?|run|fire up|load( up)?|bring up|pull up|"
    r"go (in)?to|go on( to)?|go over to|switch (over )?to|change to|get (me )?to|take me to|"
    r"jump (in)?to|head (over )?to|show me|navigate to|visit|bring me to)\b\s*", re.I)
_DETERMINER = re.compile(r"^(the|my|our|a|up)\b\s*", re.I)
_SUFFIX = re.compile(r"\s*\b(app|application|program|browser|desktop app|desktop|website|"
                     r"web site|site|page|dot com|for me|please|real quick|quickly|now|"
                     r"right now)$", re.I)
_SITE_WORDS = re.compile(r"\b(website|web site|site|page|dot com)$", re.I)
# Where one request in a sentence ends and the next begins.
_CLAUSE = re.compile(r"[.,;!?]+|\b(?:and then|and also|and|then|after that|also)\b", re.I)

# Corrections. "no", "wait", "stop" and "cancel" count only at the start of a phrase
# ("no, open Edge"), not inside one ("I have no idea", "stop the music").
_LEAD_CUE = r"(no+|nope|wait|stop|cancel|hold on|hang on)"
_ANY_CUE = (r"(sorry|my bad|i meant|i mean|actually|not that( one)?|wrong one|that's wrong|"
            r"scratch that|never ?mind|instead)")
_BEFORE_CUE = r"(?:^|[.,;!?]\s*|\b(?:oh|um|uh|and|no+|wait|sorry|okay|ok)\s+)"
_CUE = re.compile(rf"(?:{_BEFORE_CUE}{_LEAD_CUE}\b(?=\s*([.,;!?]|$))"
                  rf"|{_BEFORE_CUE}{_LEAD_CUE}[,.!]"
                  rf"|{_BEFORE_CUE}(?:no+|wait)\b(?=\s+(?:no+|wait|sorry|actually)\b)"
                  rf"|\b{_ANY_CUE}\b)", re.I)


@dataclasses.dataclass(frozen=True)
class Action:
    kind: str            # "app" or "site"
    target: str          # app name to open, or web address
    said: str            # the words it came from, for comparing readings

    def label(self) -> str:
        return f"opened {self.target}" if self.kind == "app" else f"went to {self.target}"


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9']+", text.lower()))


def _strip(text: str) -> str:
    text = " ".join(text.split()).strip(" ,.!?;:")
    previous = None
    while previous != text:
        previous = text
        text = _FILLER.sub("", text).strip(" ,.!?;:")
    return text


def clauses(text: str) -> list[str]:
    """The phrases of a sentence, in order (empty ones dropped)."""
    return [c.strip() for c in _CLAUSE.split(text) if c and c.strip(" ,.!?;:")]


def resolve(name: str, allow_site: bool = True) -> Action | None:
    """An app or website named exactly by ``name``, or None."""
    said = _norm(name)
    site_wanted = bool(_SITE_WORDS.search(said))
    core = _norm(_SUFFIX.sub("", said)) if said else ""
    while core and _SUFFIX.search(core):
        core = _norm(_SUFFIX.sub("", core))
    if not core or len(core.split()) > 4:
        return None
    if core in GENERIC and not re.search(r"\b(app|application|program)$", said):
        return None
    if not site_wanted:
        app = winapps.APPS.exact(core)
        if app:
            return Action("app", app, said)
    if allow_site and core in SITES:
        return Action("site", SITES[core], said)
    return None


def fast_action(clause: str) -> Action | None:
    """The app or website a phrase like "open up Edge" / "go to YouTube" names."""
    core = _strip(clause)
    match = _OPEN.match(core)
    if not match:
        return None
    rest = core[match.end():]
    rest = _DETERMINER.sub("", rest).strip()
    rest = _DETERMINER.sub("", rest).strip()
    return resolve(rest) if rest else None


@dataclasses.dataclass
class Reading:
    """What one reading of the speech so far means."""
    actions: list[Action]          # fast actions in the leading phrases, surely finished
    last: Action | None            # a fast action in the final phrase, maybe unfinished
    rest: str                      # the words after the leading fast phrases ("" if none)


def read(text: str, browser: bool = False) -> Reading:
    """Split speech into the leading open-X phrases and whatever follows them.
    ``browser``: a browser was already opened in this utterance."""
    parts = [p for p in clauses(text) if _strip(p)]      # "Hey," on its own says nothing
    actions: list[Action] = []
    index = 0
    while index < len(parts):
        action = fast_action(parts[index])
        if action is None:
            break
        if web_too(action) and (browser or any(is_browser(a) for a in actions)):
            break                       # "open Edge and go to Outlook": Outlook on the web
        actions.append(action)
        index += 1
    rest = ""
    if index < len(parts):
        # The rest, from the first phrase that is not an open-X, in the original words.
        rest = _tail_from(text, parts[index])
    last = None
    ended_on_fast = index == len(parts) and actions
    if ended_on_fast and not _words_after(text, parts[-1]):
        last = actions.pop()          # nothing after it yet: it may still be being said
    return Reading(actions, last, rest)


def _tail_from(text: str, part: str) -> str:
    at = text.find(part)
    return text[at:].strip() if at >= 0 else part


def _words_after(text: str, part: str) -> bool:
    at = text.rfind(part)
    if at < 0:
        return False
    after = text[at + len(part):]
    return bool(re.search(r"[a-z0-9]", after.lower()))


def clause_end(text: str, count: int) -> int | None:
    """Where the ``count``-th phrase (fillers like "Oh," not counted) ends in ``text``."""
    cursor, seen = 0, 0
    for part in clauses(text):
        at = text.find(part, cursor)
        if at < 0:
            return None
        cursor = at + len(part)
        if _strip(part):
            seen += 1
            if seen == count:
                return cursor
    return None


def drop_first_clause(text: str) -> str:
    """``text`` without its first phrase ("Edge and go to YouTube" -> "go to YouTube")."""
    parts = [p for p in clauses(text) if _strip(p)]
    return _tail_from(text, parts[1]) if len(parts) > 1 else ""


def first_cue_start(text: str, after: int = 0) -> int:
    """Where the first correction at or after character ``after`` begins (where the
    match's own punctuation ends, so "chat. No, sorry" gives the "N"); len(text) if none."""
    for match in _CUE.finditer(text):
        if match.start() >= after:
            word = re.search(r"[A-Za-z]", text[match.start():])
            return match.start() + word.start() if word else match.start()
    return len(text)


def last_cue_start(text: str) -> int:
    """Where the last correction begins in ``text`` (len(text) if there is none)."""
    matches = list(_CUE.finditer(text))
    return matches[-1].start() if matches else len(text)


def corrections(text: str) -> int:
    """How many times the speaker has corrected themselves so far."""
    return len(_CUE.findall(text))


def after_correction(text: str) -> str:
    """What comes after the last correction ("no sorry, go to Edge" -> "go to Edge").
    For a trailing correction ("open Edge instead") it is the phrase it ends."""
    matches = list(_CUE.finditer(text))
    if not matches:
        return text
    last = matches[-1]
    tail = text[last.end():].strip(" ,.!?;:")
    while tail:                       # several cues in a row: "no, sorry, I meant ..."
        cut = _CUE.match(tail)
        if not cut or cut.end() == 0:
            break
        tail = tail[cut.end():].strip(" ,.!?;:")
    if _strip(tail):
        return tail
    phrase = clauses(text[:last.start()])
    return phrase[-1] if phrase and re.search(r"\b(actually|instead)\b", last.group(0), re.I) \
        else ""


_DESKTOP = re.compile(r"^(?:go (?:in)?to |open (?:up )?|switch to |use )?(?:the |my )?"
                      r"(?:desktop|desktop app|desktop version|desktop one|app|app version)$", re.I)


def correction_action(tail: str, before: str = "") -> Action | None:
    """An app or site in what follows a correction: "go to Edge", or just "Edge".

    "...go to Claude Code. No, sorry, the desktop one" means the Claude app: when the
    correction only says "the desktop (app)", the name being corrected is looked at,
    from its first word on ("claude code" -> "claude").
    """
    parts = [p for p in clauses(tail) if _strip(p)]
    if not parts:
        return None
    part = parts[0]
    action = fast_action(part)
    if action is None:
        action = resolve(_DETERMINER.sub("", _strip(part)).strip(), allow_site=True)
    if action is None and before and _DESKTOP.match(_strip(part)):
        earlier = [p for p in clauses(before) if _strip(p)]
        for phrase in reversed(earlier):
            core = _strip(phrase)
            opener = _OPEN.match(core)
            if not opener:
                continue
            name = _DETERMINER.sub("", core[opener.end():]).strip().split()
            for size in range(len(name) - 1, 0, -1):
                found = resolve(" ".join(name[:size]), allow_site=False)
                if found is not None:
                    return found
    return action


_EMPTY = {"no", "stop", "wait", "please", "um", "uh", "ok", "okay", "that", "it", "this",
          "thanks", "thank", "you", "sorry", "yeah", "yes", "oh"}


def meaningful(text: str) -> bool:
    """Is there anything to act on yet? Not "no", "stop" or "um", and not an unfinished
    "go to": at least one word that names something ("desktop", "Edge", "cats")."""
    words = _norm(_strip(_CUE.sub(" ", text))).split()
    return any(w not in _EMPTY and w not in _DANGLING and not _VERB.fullmatch(w)
               for w in words)


# ------------------------------------------------------------------------- hands

class Hands(threading.Thread):
    """Carries out fast actions in order, on its own thread, as soon as they are queued.

    Uses its own Computer (keys only), so a stop meant for Claude's work does not stop
    it, and the shared lock, so it never interleaves with an action of Claude's.
    """

    def __init__(self, lock: threading.RLock, before: Callable[[], None] | None = None,
                 on_done: Callable[[int, str], None] | None = None) -> None:
        super().__init__(name="hands", daemon=True)
        self._lock = lock
        self._before = before or (lambda: None)
        self._on_done = on_done or (lambda tag, label: None)
        self._jobs: queue.Queue[tuple[int, int, Action] | None] = queue.Queue()
        self._busy = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._generation = 0
        self._browser: str | None = None          # browser exe used in this utterance
        self._done: dict[int, list[str]] = {}     # tag -> what was done, in words
        self.computer = Computer(detect_takeover=False)
        self.computer.pace = "fast"

    # -- control (any thread) --------------------------------------------------------

    def new_utterance(self) -> None:
        self.cancel()
        self._browser = None

    def done_for(self, tag: int) -> list[str]:
        """What has been done for ``tag``, in words. A live list: it is filled in, on
        this thread, before the action counts as finished (see wait_idle)."""
        for old in [t for t in self._done if t < tag - 4]:
            del self._done[old]
        return self._done.setdefault(tag, [])

    def cancel(self) -> None:
        """Drop queued actions; one already running finishes."""
        self._generation += 1
        while True:
            try:
                self._jobs.get_nowait()
            except queue.Empty:
                break
        if not self._busy.is_set():
            self._idle.set()

    def queue(self, action: Action, tag: int = 0) -> None:
        """Do ``action`` as soon as the ones before it are done. ``tag`` comes back
        with the report that it was done (the app passes the utterance number)."""
        self._idle.clear()
        self._jobs.put((self._generation, tag, action))

    def wait_idle(self, timeout: float) -> bool:
        return self._idle.wait(timeout)

    def close(self) -> None:
        self._jobs.put(None)

    # -- the thread ----------------------------------------------------------------

    def run(self) -> None:
        while True:
            item = self._jobs.get()
            if item is None:
                return
            generation, tag, action = item
            if generation == self._generation:
                self._busy.set()
                try:
                    self._do(action, tag)
                except (InputError, Stopped) as err:
                    log.info("could not %s: %s", action.label(), err)
                except Exception:
                    log.exception("fast action failed: %s", action)
                finally:
                    self._busy.clear()
            if self._jobs.empty() and not self._busy.is_set():
                self._idle.set()

    def _do(self, action: Action, tag: int) -> None:
        started = time.perf_counter()
        self._before()                       # let go of the talk keys, if they are held
        with self._lock:
            self.computer.stop_event.clear()
            self.computer.wait_for_hands()
            if action.kind == "app":
                result = winapps.open_app(action.target)
                fg = winapps.foreground_window()
                if fg is not None and fg.exe in BROWSER_EXES:
                    self._browser = fg.exe
                label = action.label()
            else:
                browser = self._browser_for_site()
                self.computer.key("ctrl+t")
                time.sleep(0.12)
                self.computer.type(action.target)
                self.computer.key("Return")
                result = f"typed {action.target} in a new {BROWSER_EXES[browser]} tab"
                label = f"opened {action.target} in a new {BROWSER_EXES[browser]} tab"
        log.info("fast: %s in %.2fs (%s)", label, time.perf_counter() - started, result)
        self._done.setdefault(tag, []).append(label)
        self._on_done(tag, label)

    def _browser_for_site(self) -> str:
        """Bring up the browser to use: the one opened in this sentence, the one in
        front, or the default one. Returns its exe name once it is in front."""
        fg = winapps.foreground_window()
        exe = self._browser or (fg.exe if fg is not None and fg.exe in BROWSER_EXES else None)
        exe = exe or winapps.default_browser_exe() or "msedge"
        if exe not in BROWSER_EXES:
            exe = "msedge"
        if fg is None or fg.exe != exe:
            winapps.open_app(BROWSER_EXES[exe])
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            fg = winapps.foreground_window()
            if fg is not None and fg.exe == exe:
                self._browser = exe
                return exe
            time.sleep(0.05)
        raise InputError(f"{BROWSER_EXES[exe]} did not come to the front")
