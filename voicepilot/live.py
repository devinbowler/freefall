"""Acting on a request while the user is still saying it.

While the user is talking, what they have said so far is transcribed every third
of a second or so. As soon as two readings in a row agree on a complete command
("hey, open up Chrome"), the assistant starts on it; what the user says after that
reaches it as an update while it works (see tools.Executor.post_update), or as an
immediate follow-up if it has already finished. Readings are made on a timer, not
only at pauses, because in a noisy room the microphone never goes quiet.
"""
from __future__ import annotations

import dataclasses
import logging
import queue
import re
import threading
from typing import Callable

import numpy as np

log = logging.getLogger("voicepilot.live")

READ_EVERY = 0.2             # before starting: read what has been said this often
SLOW_READ_AFTER = 12.0       # ...but after this long without a command, every SLOW_READ
SLOW_READ = 1.5
UPDATE_EVERY = 1.2           # once started: pass on newer words this often, or at a pause
PAUSE_SECONDS = 0.4          # this much quiet after speech counts as a pause
MIN_NEW_SPEECH = 0.35        # seconds of new speech before another pause is worth reading
VERB_WITHIN = 6              # the action word must come this early in the request
SETTLE_AGE = 0.8             # words read the same twice and this old are not read again
WINDOW_MAX = 5.0             # never read more than about this many seconds of speech

# Openings that carry no instruction ("okay so can you ..."), the assistant's own
# name among them ("Freefall, open Chrome"; spelled the ways the speech model hears it).
_FILLER = re.compile(
    r"^((free|tree)[\s-]*(fall|ball)|pre[\s-]*fall|refall|"
    r"ok(ay)?|so|um+|uh+|er+|mm+|mm-hmm|hmm+|hey|hi|yo|yeah|yep|yes|alright|all right|"
    r"right|well|please|now|first|then|and|also|actually|"
    r"can (you|we|i)|could (you|we)|would (you|we)|will (you|we)|should we|"
    r"i want (you )?to|i need (you )?to|i'd like (you )?to|we want to|we need to|"
    r"we're going to|we are going to|i'm going to|i wanna|we wanna|gonna|let's|lets|"
    r"let me|let us|help me|go ahead and|just|quickly|real quick|for me)\b[\s,.]*",
    re.I)
_VERB = re.compile(
    r"(open|launch|start|run|go|navigate|visit|search|find|look|play|pause|resume|stop|"
    r"skip|close|quit|exit|switch|show|bring|pull|click|press|tap|type|write|draft|compose|"
    r"email|message|text|send|reply|forward|scroll|maximi[sz]e|minimi[sz]e|turn|set|"
    r"create|make|new|read|check|take|copy|paste|cut|delete|remove|move|rename|save|print|"
    r"download|upload|add|schedule|book|call|join|mute|unmute|refresh|reload|select|"
    r"highlight|zoom|put|fill|sign|log|enter|choose|pick|change|update|edit|undo|redo|"
    r"summari[sz]e|translate)")
# A pause after one of these is mid-sentence ("open up the", "go to").
_DANGLING = {
    "and", "or", "but", "so", "then", "to", "the", "a", "an", "for", "with", "about", "in",
    "on", "of", "at", "into", "onto", "from", "by", "my", "your", "our", "their", "his",
    "her", "its", "this", "that", "these", "those", "up", "go", "some", "any", "me", "it's",
    "is", "are", "be", "like", "um", "uh", "please", "can", "could", "would", "will",
    "should", "you", "i", "we", "if", "when", "where", "which", "who", "what", "called",
    "named", "titled", "saying", "says", "say",
}


def _strip_filler(text: str) -> str:
    text = " ".join(text.split()).strip(" ,.!?;:")
    previous = None
    while previous != text:
        previous = text
        text = _FILLER.sub("", text).strip(" ,.!?;:")
    return text


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def command_prefix(text: str) -> list[str] | None:
    """The first complete command in what has been said so far, as words, or None.

    Complete means: an action word near the start ("open", "go", "search", ...),
    followed by at least one word that carries meaning ("chrome" in "open up
    chrome"; not "up" or "the", after which the sentence is still unfinished).
    """
    words = _words(_strip_filler(text))
    for start, word in enumerate(words[:VERB_WITHIN]):
        if _VERB.fullmatch(word):
            break
    else:
        return None
    for end in range(start + 1, len(words)):
        if words[end] not in _DANGLING:
            return words[:end + 1]
    return None


def actionable(text: str) -> bool:
    """Does what has been said so far contain a complete command to start on?"""
    return command_prefix(text) is not None


def agreed_command(previous: str, text: str) -> bool:
    """Do two readings in a row hold the same complete command? (Stricter than
    :func:`settled_command`: a misheard first reading, "take new open", will not do.)"""
    command = command_prefix(text)
    return command is not None and bool(previous) and command_prefix(previous) == command


def settled_command(previous: str, text: str) -> bool:
    """Is a complete command in what has been said, and surely finished being said?

    Surely finished: another word already follows it in this reading ("open up chrome
    and"), or two readings in a row agree on it. A word still being spoken when it was
    read ("open up chro...") would differ at the next reading.
    """
    command = command_prefix(text)
    if command is None:
        return False
    if len(_words(_strip_filler(text))) > len(command):
        return True
    return bool(previous) and command_prefix(previous) == command


def agreed_prefix(previous: str, text: str) -> int:
    """Where, in ``text``, the words it shares with ``previous`` from the start end
    (case and punctuation aside). 0 when even the first word differs."""
    old = _words(previous)
    end = 0
    for index, match in enumerate(re.finditer(r"[A-Za-z0-9']+", text)):
        if index >= len(old) or match.group(0).lower() != old[index]:
            break
        end = match.end()
    return end


def adds_to(full: str, told: str) -> bool:
    """Does ``full`` say more than (or something different from) ``told``?"""
    a, b = _words(full), _words(told)
    if a == b:
        return False
    # Polite endings add nothing: "open chrome" -> "open chrome thanks".
    tail = a[len(b):] if a[:len(b)] == b else None
    if tail is not None and all(w in {"thanks", "thank", "you", "please", "okay", "ok",
                                      "cheers", "um", "uh"} for w in tail):
        return False
    return True


# Words a finished request does not end on: said just before a pause, they mean the
# speaker is still finding the rest ("...and could you draw like", "go to the").
_HANGING = frozenset("""
a an the and or but so then to of for with in on at by from into onto about like as than
that which who because if when while is are was were be can could would should will do does
did my your our their his her its this these those some any please also just maybe um uh er
hmm well i you we it they he she not no called named say says said
""".split())


def left_hanging(text: str) -> bool:
    """Do these words stop in the middle of a thought? (The speech model writes a full
    stop when a sentence sounds finished, and leaves one off when it does not.)"""
    text = text.strip()
    if not text or text[-1] in ".?!":
        return False
    if text[-1] in ",;:-" or text.endswith("…"):
        return True
    words = re.findall(r"[a-z']+", text.lower())
    return bool(words) and words[-1] in _HANGING


def update_text(full: str, finished: bool) -> str:
    """How newer words reach the model, inside a tool result."""
    said = " ".join(full.replace("<", "(").replace(">", ")").split())
    state = ("The user has finished speaking." if finished
             else "The user is still speaking; more may follow.")
    return (f"<voice_request_update>\n{state} Everything they have said so far, which is "
            f"now the full request:\n{said}\n</voice_request_update>")


def followup_text(full: str) -> str:
    """The request to run when the user's later words arrived after the model finished."""
    said = " ".join(full.split())
    return (f"{said}\n\n(The user started this request while still speaking, and you have "
            "already acted on the first part of it above. This is everything they said. "
            "Do whatever of it is not done yet. If it is all done, say so in a few words.)")


@dataclasses.dataclass
class Heard:
    """One reading: the text (settled words carried over, then the newly read part)
    and, for the newly read part, its pieces and when each starts (seconds into the
    whole utterance)."""
    text: str
    prefix: str = ""
    tokens: list = dataclasses.field(default_factory=list)
    times: list = dataclasses.field(default_factory=list)

    def cut_after(self, end: int) -> tuple[str, float] | None:
        """Settle the words up to character ``end`` of ``text``: returns (those words,
        when the next piece starts), so later readings need only read from there.
        None when that point is not inside the newly read part, or is not clear."""
        if not self.tokens or end <= len(self.prefix):
            return None
        joined = "".join(self.tokens)
        lead = len(joined) - len(joined.lstrip())
        if joined.strip() != self.text[len(self.prefix):].strip():
            return None
        at = len(self.prefix) + (1 if self.prefix else 0)
        position = at - lead
        previous = " "
        for token, start in zip(self.tokens, self.times):
            # Only where a word begins: a word can come in pieces ("s" + "orry").
            begins_word = token.startswith(" ") or not re.search(r"[A-Za-z0-9']$", previous)
            word_at = position + len(token) - len(token.lstrip())
            if (word_at >= end and begins_word and token.strip()
                    and re.search(r"[A-Za-z0-9]", token)):
                cut = max(position, 0)
                return self.text[:cut].rstrip(), start
            position += len(token)
            previous = token
        return None


class Ears(threading.Thread):
    """Transcribes speech off the UI thread: partial reads at pauses, and the final read
    once the user stops. A newer partial supersedes an older one still waiting; a final
    read is never skipped."""

    def __init__(self, transcriber: Callable[[], object | None],
                 on_partial: Callable[[int, str], None],
                 on_final: Callable[[int, str], None], quiet: bool = False) -> None:
        super().__init__(name="ears", daemon=True)
        self._quiet = quiet                 # leave no trace of these reads in the log
        self._transcriber = transcriber
        self._on_partial = on_partial
        self._on_final = on_final
        self._jobs: queue.Queue[tuple | None] = queue.Queue()
        self._busy = False

    def idle(self) -> bool:
        """Nothing being read and nothing waiting: a new reading would start at once."""
        return not self._busy and self._jobs.empty()

    def hear(self, utterance: int, samples: np.ndarray, rate: int, final: bool,
             start: float = 0.0, prefix: str = "") -> None:
        """Read ``samples`` from ``start`` seconds on, after the settled words ``prefix``."""
        self._jobs.put((utterance, samples, rate, final, start, prefix))

    def close(self) -> None:
        self._jobs.put(None)

    def run(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            utterance, samples, rate, final, start, prefix = job
            if not final and not self._jobs.empty():
                continue                    # a newer read is already waiting
            self._busy = True
            try:
                heard = Heard(prefix, prefix)
                transcriber = self._transcriber()
                part = samples[int(start * rate):] if start > 0 else samples
                if transcriber is not None and part.size:
                    try:
                        if self._quiet and hasattr(transcriber, "transcribe_quietly"):
                            text, tokens, times = transcriber.transcribe_quietly(part, rate)
                        elif hasattr(transcriber, "transcribe_timed"):
                            text, tokens, times = transcriber.transcribe_timed(part, rate)
                        else:
                            text, tokens, times = transcriber.transcribe(part, rate), [], []
                        text = text.strip()
                        heard = Heard((prefix + " " + text).strip() if prefix else text,
                                      prefix, tokens, [start + t for t in times])
                    except Exception:
                        log.exception("live transcription failed")
                (self._on_final if final else self._on_partial)(utterance, heard.text, heard)
            finally:
                self._busy = False
