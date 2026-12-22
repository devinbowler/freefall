"""Always listening: knowing when the room is talking to the assistant.

In "always" mode the microphone stays open and nobody presses a key. Three things
decide whether anything said becomes a request:

1. **Is anyone speaking?** :class:`Vad` judges that from loudness against a noise
   floor that adapts, so a quiet voice from across the room counts in a quiet room
   and a steady fan does not.
2. **Was the assistant's name said, the way a name is said to someone?** While there
   is speech, the last few seconds are transcribed on this PC and :func:`find` looks
   for the name where a name goes when you address somebody: at the start of a
   sentence ("Hey Freefall, open Chrome") or at the end of a command ("open the
   calculator, Freefall"). In the middle of a sentence ("the market was in free fall
   again") it is somebody talking about something else. Nothing heard before the
   name is kept, shown, logged or sent anywhere.
3. **Is what follows a request?** That is Claude's call, with the screen in view; it
   answers :data:`NOT_FOR_ME` and does nothing when it is not (see agent.py).
"""
from __future__ import annotations

import collections
import dataclasses
import re

from .live import actionable

NAME = "Freefall"
NOT_FOR_ME = "[not for me]"

# How the speech model writes the name. Clearly heard: "free fall", "freefall",
# "Free Fall". From across a room it also comes out as "free ball", "freeball",
# "free call", "pre-fall" and "refall" (measured with the app's own model on quiet,
# echoing speech), and at the end of a sentence now and then as "tree fall".
_NAME = (r"(?:free[\s-]*(?:fall|ball|call|paul|fell|full)|(?:tree|three)[\s-]*fall|"
         r"pre[\s-]*fall|re[\s-]*fall)")
_NAME_RE = re.compile(rf"(?<![a-z'])(?:hay|hey)?{_NAME}(?![a-z])", re.I)
# Words that may come before a name at the start of a sentence ("oh hey ...").
_LEAD = {"hey", "hay", "hi", "hello", "oh", "ok", "okay", "yo", "you'll", "yeah", "yes", "yep",
         "so", "um", "uh", "and", "alright", "right", "well", "now", "a", "excuse", "me",
         "there", "please", "say"}
_SENTENCE_END = re.compile(r"[.!?]+")
_STOP_WORDS = {"stop", "stop it", "stop that", "stop stop", "cancel", "cancel that",
               "never mind", "nevermind", "hold on", "wait stop", "stop please", "please stop"}

# Reading speech for the name is the one costly thing always listening does, so it is
# done sparingly: a few short looks at the start of each burst of speech (where a name
# said to someone goes), a look now and then while the talking goes on, and one at the
# end (for a name said after the request).
WINDOW_SECONDS = 3.0         # how much recent speech a look reads...
END_WINDOW_SECONDS = 4.5     # ...and the look at the end of a burst
FIRST_READ = 0.7             # seconds into a burst of speech before the first look
READ_EVERY = 0.6             # then this often for the first couple of seconds...
EAGER_FOR = 2.6
SLOW_READ = 2.2              # ...and this often for as long as the speech goes on
JOIN_PAUSE = 3.0             # a pause shorter than this does not separate two sentences:
JOIN_BEFORE = 3.0            # ...then this much of what came before the pause is read too,
JOIN_LONGEST = 7.5           # up to this much in all
# In conversation (judge.py), what is said without the name may be a follow-up: then a
# look reads the whole burst of speech, since all of it is the request.
FOLLOW_UP_EARLY_SECONDS = 6.0
FOLLOW_UP_SECONDS = 16.0
WAIT_AFTER_NAME = 6.0        # "Hey Freefall" and nothing more: listen this long for the rest


@dataclasses.dataclass(frozen=True)
class Wake:
    kind: str            # "start": the request follows the name; "end": it came before
    request_at: int      # where, in the text, the request begins
    name_at: int         # where the name begins
    name_end: int
    follows: bool        # is anything said after the name yet?


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def find(text: str) -> Wake | None:
    """Is the assistant being addressed in ``text`` (a reading of recent speech)?

    Returns where its request begins, taking the most recent time it was addressed,
    or None when the name is absent or only mentioned in passing.
    """
    best: Wake | None = None
    for match in _NAME_RE.finditer(text):
        ends = [0] + [end.end() for end in _SENTENCE_END.finditer(text, 0, match.start())]
        sentence_at = ends[-1]
        before = text[sentence_at:match.start()]
        lead = _words(before)
        after = text[match.end():]
        after_words = _words(after)
        rest_of_sentence = _SENTENCE_END.split(after, maxsplit=1)[0]
        if len(lead) <= 4 and all(word in _LEAD for word in lead):
            earlier = text[ends[-2]:sentence_at] if len(ends) > 1 else ""
            if not after_words and actionable(earlier):
                # "Open the calculator. Freefall." (the speech model put a full stop
                # before the name): the command is the sentence before it.
                best = Wake("end", _skip(text, ends[-2]), match.start(), match.end(), False)
            else:
                best = Wake("start", _skip(text, match.end()), match.start(), match.end(),
                            bool(after_words))
        elif actionable(before) and (not _words(rest_of_sentence)
                                     or before.rstrip().endswith(",")):
            # "Open the calculator, Freefall." or "Can you open Chrome, Freefall, and go
            # to Gmail": the request is the whole sentence the name sits in.
            best = Wake("end", _skip(text, sentence_at), match.start(), match.end(),
                        bool(after_words))
    return best


def _skip(text: str, at: int) -> int:
    """``at`` moved past any spaces and punctuation there."""
    while at < len(text) and text[at] in " ,.!?;:-":
        at += 1
    return at


def is_stop(text: str) -> bool:
    """Is the last thing said nothing but "stop" (or the like)? Said while the
    assistant is working, that stops it even without its name. Only a sentence of its
    own counts: "I can't stop" and "stop the video" are something else."""
    sentences = [part for part in _SENTENCE_END.split(text) if _words(part)]
    return bool(sentences) and " ".join(_words(sentences[-1])) in _STOP_WORDS


_GOODBYES = {"thanks", "thank you", "thanks a lot", "thank you so much", "that's all",
             "thats all", "that is all", "that's it", "that will be all", "that's all for now",
             "we're done", "goodbye", "bye", "ok thanks", "okay thanks", "okay thank you",
             "great thanks", "perfect thanks"}


def is_goodbye(text: str) -> bool:
    """Is this nothing but a thank-you or a goodbye (with or without the name)? That
    ends a conversation with the assistant; it goes back to waiting for its name."""
    return " ".join(_words(_NAME_RE.sub(" ", text))) in _GOODBYES


_NOISE_WORDS = {"yeah", "yep", "yes", "uh", "um", "oh", "ok", "okay", "mm", "hmm", "mhm", "ah",
                "huh", "right", "so", "well", "and", "the", "a", "i", "you", "it", "bye"}
# One word that is a whole request on its own, said in a conversation with the assistant.
_ONE_WORD = {"yes", "no", "yep", "nope", "undo", "redo", "next", "again", "back", "forward",
             "scroll", "continue", "cancel", "send", "save", "copy", "paste", "close",
             "refresh", "reload", "pause", "play", "resume", "skip", "enter", "submit",
             "down", "up", "more", "stop", "go", "okay", "ok"}


def worth_judging(text: str) -> bool:
    """Could this be a follow-up at all? A cough or a clack of keys can come out of the
    speech model as "yeah" or "uh": those are not worth asking about, and must not
    count as talk with someone else either."""
    words = _words(text)
    if not words:
        return False
    if len(words) == 1:
        return words[0] in _ONE_WORD
    return any(word not in _NOISE_WORDS for word in words)


def not_for_me(reply: str) -> bool:
    """Did Claude judge that what it heard was not a request to it?"""
    said = " ".join(_words(reply))
    return said == "not for me" or NOT_FOR_ME in reply.lower()


class Vad:
    """Is someone speaking? Loudness against a noise floor that follows the room.

    Fed the microphone's level several times a second. ``speaking`` turns on after two
    loud readings in a row and off after END_QUIET seconds of quiet; :meth:`feed`
    reports those two moments as "start" and "end".
    """

    MIN_SPEECH = 0.0006      # never call anything quieter than this speech
    RATIO = 3.0              # speech is at least this many times the noise floor
    END_QUIET = 0.6
    DEFAULT_FLOOR = 0.0004

    def __init__(self) -> None:
        self._levels: collections.deque[float] = collections.deque(maxlen=320)   # ~25 s
        self.speaking = False
        self.onset = 0.0
        self.gap = float("inf")      # how long it was quiet before this burst of speech
        self._ended = float("-inf")
        self._loud_run = 0
        self._last_loud = 0.0

    def reset(self) -> None:
        self._levels.clear()
        self.speaking = False
        self._loud_run = 0

    @property
    def floor(self) -> float:
        """The room's background level: about the quietest of the recent readings.
        (Not their average or middle: when people talk for minutes that would become
        the level of speech itself, and the name would no longer stand out. Even
        non-stop talk has gaps between words that fall back to the room's level.)"""
        if len(self._levels) < 8:
            return self.DEFAULT_FLOOR
        ordered = sorted(self._levels)
        return ordered[len(ordered) // 12]

    @property
    def speech_level(self) -> float:
        return max(self.floor * self.RATIO, self.MIN_SPEECH)

    @property
    def quiet_level(self) -> float:
        return self.speech_level * 0.6

    def feed(self, level: float, now: float) -> str | None:
        threshold = self.speech_level
        self._levels.append(level)
        if level >= threshold:
            self._loud_run += 1
            self._last_loud = now
            if not self.speaking and self._loud_run >= 2:
                self.speaking = True
                self.onset = now
                self.gap = now - self._ended
                return "start"
        else:
            self._loud_run = 0
            if self.speaking and now - self._last_loud >= self.END_QUIET:
                self.speaking = False
                self._ended = self._last_loud
                return "end"
        return None

    def window(self, now: float, longest: float) -> float:
        """How many seconds back a look for the name should read: this burst of speech."""
        return min(now - self.onset + 0.4, longest)

    def after_a_breath(self) -> bool:
        """Did this burst of speech begin only a breath after the one before it?"""
        return self.gap < JOIN_PAUSE

    def joined_window(self, now: float) -> float:
        """This burst and the end of the one before it: for when the name is said alone
        after a short pause ("open the calculator ... Freefall" is one request)."""
        return min(now - self.onset + 0.4 + self.gap + JOIN_BEFORE, JOIN_LONGEST)

    def read_due(self, now: float, last_read: float) -> bool:
        """While someone speaks: is it time to read what they have said for the name?"""
        if not self.speaking:
            return False
        spoken = now - self.onset
        if spoken < FIRST_READ:
            return False
        return now - last_read >= (READ_EVERY if spoken < EAGER_FOR else SLOW_READ)
