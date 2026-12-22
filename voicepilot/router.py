"""Which model does the work, and how. Not a setting: chosen by measurement.

Benchmarks on this PC, 2026-12-15 (tests/live_task.py: "In Microsoft Edge, open a new
tab, go to wikipedia.org, search for Skydiving and open the article", real desktop,
smart waits on):

  API key, effort low      whole task (two runs)    first decision (bench, 2 runs)
  Opus 5.5 + fast mode     9.6s, 5.5s               0.43s, 0.48s
  Haiku 5.5                10.1s, 7.8s              0.77s, 1.04s
  Sonnet 5.5               27.1s, 7.1s              1.35s, 1.60s
  Opus 5.5                 (not run whole)          1.63s, 1.67s

Opus in fast mode decides fastest and needs the fewest turns, so it does the work on
an API key. A Claude plan cannot use fast mode; of the rest Haiku was the quickest
and most consistent, so it does the work there. Effort low throughout: the fewest
thinking tokens before each step.

That is the right trade for getting somewhere: opening, clicking, filling in. It is
the wrong one for making something that has to be good: code, a drawing, a piece of
writing, an analysis. At the lowest effort, told to hurry, any model writes thin code
and draws a stick figure. Those requests go to a second, "deep" engine: the most
capable model at high effort, told that quality comes first. A request reaches it in
one of three ways: the words plainly ask for that kind of work (:func:`needs_depth`,
no model involved); it follows closely on one that did; or the quick model, seeing
the request and the screen, hands it over (the ``hand_over`` tool).

Measured 2026-12-16 with tests/live_deep.py (a made-up drawing app, real API):
the quick model handed over two of two requests whose wording did not give them
away, and kept the one everyday request, deciding in 1-4 s. "Draw a detailed
picture of a cat sitting on a windowsill, with the moon outside" on the careful
engine: a finished, recognisable picture of 177 strokes in ten colours, but 319 s
and about $1.78 for 8 turns (it was still refining when the test's limit of 8 turns
ended it). Careful work is minutes and dollars where an everyday request is seconds
and cents; that is why nothing reaches it by accident, and why it is a setting.

The same drawing, same day, with the instructions that now tell it when to stop:

  careful engine                  whole drawing   turns   strokes   cost
  Fable 5.2, high (as above)      319 s           8+      177       $1.78
  Fable 5.2, medium               112 s           2       116       $0.68
  Opus 5.5, high, fast mode        61 s           7       183       $1.02

All three are detailed and recognisable; the first is filled in with colour, the
other two are line drawings. A drawing is mostly output (hundreds of strokes), which
is what fast mode speeds up, so drawings go to Opus 5.5 at high effort in fast mode
(``DEEP_VISUAL``): a fifth of the wait. Code, writing and analysis are mostly
thinking and stay with the most capable model. Asking in so many words ("take your
time", "think hard") gets the most capable model for a drawing too.

From an afternoon of real use (2026-12-16, 47 requests): "open up a TL draw" was read
as a drawing; and because every careful request renewed the three minutes in which
the next one stays careful, a run of them never ended (a chess game was played at
high effort for $7.50). So: the name of a drawing app is not a request to draw; only
a request that is careful work in its own right (by its words, or handed over) starts
the three minutes; and what follows stays careful only in the window the work was
done in.

The next morning (2026-12-17) the quick model handed "play this game of chess as fast
as you can" over after one move, and the careful engine took 6 to 40 seconds a move:
five and a half minutes for thirty moves. A game, a form, an order are done step by
step on screen, and the quick engine does those however much thought a step takes;
and anything asked for "fast" or "quickly" is never handed over.

How that is enforced matters. The first version took the hand_over tool, and the
paragraph about it, away for such a request. But a conversation's instructions and
tools may not change part-way: the API ties the model's reasoning to the conversation
that produced it, instructions and tools included, and refuses a request whose
earlier reasoning was produced under different ones. "Go to Mini Sudoku and solve it
as fast as you can" was refused five times running (2026-12-18), because "Sudoku"
and "fast" arrived after the conversation had begun. So the tool is always there for
the quick engine, the request itself says when it is not to be used, and a call made
all the same is answered with "not handed over".
"""
from __future__ import annotations

import dataclasses
import re


@dataclasses.dataclass(frozen=True)
class Engine:
    model: str
    effort: str
    fast: bool
    deep: bool = False      # the careful engine, for work where quality comes first


ENGINES = {
    "api": Engine("claude-opus-5-5", "low", fast=True),
    "plan": Engine("claude-haiku-5-5", "low", fast=False),
}
DEEP = {
    "api": Engine("claude-fable-5-2", "high", fast=False, deep=True),
    "plan": Engine("claude-opus-5-5", "high", fast=False, deep=True),
}
# Drawings and diagrams, where the connection has fast mode (see the table above).
DEEP_VISUAL = {
    "api": Engine("claude-opus-5-5", "high", fast=True, deep=True),
}
# For an API key that may not use the most capable model.
DEEP_FALLBACK = Engine("claude-opus-5-5", "high", fast=False, deep=True)
# After careful work, what the user says next is most likely about it ("now add a
# docstring", "make the ears bigger"): it stays with the careful engine this long.
STICKY_SECONDS = 180.0


def best(connection: str) -> Engine:
    """The quick engine for a connection ("api" or "plan")."""
    return ENGINES.get(connection, ENGINES["api"])


def deep(connection: str) -> Engine:
    """The careful engine for a connection."""
    return DEEP.get(connection, DEEP["api"])


def _named(words: str) -> str:
    return r"(?<!\w)(?:" + words + r")(?!\w)"


_SOON = r"[^.?!]{0,80}?"
# Asked for in so many words.
_ASKED = re.compile(_named(
    r"think (?:hard|harder|carefully|deeply|it through|this through|step by step)|"
    r"take your time|carefully|thoroughly|"
    r"do (?:a|an) (?:really |very )?(?:good|great|excellent|proper|thorough) job|"
    r"(?:smart|smarter|smartest|powerful|strong|stronger|better|best|big|bigger|careful|deep) "
    r"(?:model|brain|mode)"))
# Code: making or changing it. The nouns are ones that mean code and little else.
_CODE = re.compile(
    _named(r"write|rewrite|draft|create|make|build|generate|produce|design|implement|code|"
           r"program|develop|add|fix|debug|refactor|optimi[sz]e|improve|clean up|finish|"
           r"complete|extend|convert|port|update|change|modify|edit|revise|review|document")
    + _SOON
    + _named(r"code|functions?|scripts?|module|component|endpoint|sql|regex|regular expression|"
             r"algorithm|unit tests?|test cases?|bugs?|html|css|python|javascript|typescript|"
             r"c\+\+|c#|rust|golang|powershell|bash|macro|vba|react|program|web ?app|website|"
             r"web ?page|landing page|api|dockerfile|json|yaml|docstrings?|formula|"
             r"error handling|type hints?"))
# Drawing, as a verb: always the careful kind of work.
# ("tl draw", "draw.io" and "the draw page" are places to go, not things to draw.)
_DRAW = re.compile(_named(
    r"(?<!tl )(?<!t l )draw(?!\.io)(?! (?:page|app|site|tab|window|website|board|dot)\b)|"
    r"redraw|sketch|doodle|illustrate|paint (?:me |us )?(?:a|an|some)"))
# Something new to look at, asked for with any making verb.
_ART = re.compile(
    _named(r"make|create|generate|produce|design|build|give me|i need|i want|i'd like")
    + r"[^.?!]{0,40}?" + _named(r"a|an|some|another|new")
    + r"[^.?!]{0,40}?"
    + _named(r"drawing|picture|sketch|painting|illustration|portrait|logo|icon|diagram|"
             r"flow ?chart|wireframe|mock-?up|mind ?map|org chart|floor ?plan|comic|cartoon|"
             r"poster|infographic|storyboard"))
# Writing with some length or weight to it. (A short email or message is not this.)
_WRITE = re.compile(
    _named(r"write|draft|compose|rewrite|proofread|polish|revise|translate")
    + _SOON
    + _named(r"essay|article|blog ?post|report|proposal|cover letter|letter|story|poem|speech|"
             r"toast|documentation|readme|spec|specification|design doc|memo|paper|newsletter|"
             r"press release|outline|resume|résumé|cv|bio|biography|job description|"
             r"product description|presentation|pitch|paragraphs?|chapter|lesson plan|"
             r"business plan|project plan|policy|statement|summary|analysis|comparison|"
             r"study guide|tutorial|guide|faq|long|detailed|thorough|formal|professional|"
             r"careful|thoughtful|persuasive|well[- ]written"))
# Working something out.
_THINK = re.compile(_named(
    r"analy[sz]e|debug|troubleshoot|refactor|critique|proofread|solve|figure out why|"
    r"work out why|code review"))
# A drawing or a piece of writing asked for in detail, whatever the verb.
_DETAILED = re.compile(
    _named(r"detailed|intricate|realistic|elaborate|high[- ]quality|polished|"
           r"professional[- ]looking|in (?:great |more |full )?detail"))
_MAKING = re.compile(_named(
    r"write|draft|compose|create|make|build|generate|produce|design|draw|sketch|paint|add|"
    r"give me|i need|i want"))
# Plainly getting somewhere, not making something: never the careful engine's job
# just because careful work came before it.
_NAVIGATION = re.compile(
    r"^(?:(?:please|can you|could you|would you|hey|okay|ok|now|then|and|just|also|yeah|"
    r"(?:hey |a |the )?free ?(?:fall|ball|book|call|paul|fell|full))[ ,.]+)*"
    + _named(r"open|close|go (?:to|back|forward)|switch|scroll|click|press|play|pause|"
             r"search|look up|minimi[sz]e|maximi[sz]e|refresh|reload|mute|unmute|launch|"
             r"quit|new tab|save|send|copy|undo|redo|run|what time|what's the time"))


def needs_depth(text: str) -> bool:
    """Do these words plainly ask for careful work? Errs towards no: a wrong yes makes
    an everyday request slow, while a wrong no is caught by the quick model, which can
    hand the request over once it has seen it."""
    said = " ".join(str(text).lower().split())
    if not said:
        return False
    if (_ASKED.search(said) or _CODE.search(said) or _DRAW.search(said) or _ART.search(said)
            or _WRITE.search(said) or _THINK.search(said)):
        return True
    return bool(_DETAILED.search(said) and _MAKING.search(said))


def visual(text: str) -> bool:
    """Is this about drawing something?"""
    said = " ".join(str(text).lower().split())
    return bool(_DRAW.search(said) or _ART.search(said))


def insisted(text: str) -> bool:
    """Did they ask, in so many words, for the most careful work there is?"""
    return bool(_ASKED.search(" ".join(str(text).lower().split())))


def careful(connection: str, text: str) -> Engine:
    """The careful engine for work described by ``text``: the quick-writing one for a
    drawing (unless they insisted on the best), the most capable for everything else."""
    if visual(text) and not insisted(text) and connection in DEEP_VISUAL:
        return DEEP_VISUAL[connection]
    return deep(connection)


# Asked to be quick about it: never the careful engine, whatever the work.
_HURRY = re.compile(_named(
    r"as (?:fast|quick|quickly|soon) as (?:you can|possible|you possibly can)|quickly|"
    r"real quick|really quick|hurry(?: up)?|asap|speed ?run|fast|faster|right now"))
# Done step by step on screen, in real time: a game, a form, an order. The quick
# engine's work even when each step takes thought; the careful one spends ten seconds
# and more on every move (a game of chess took five and a half minutes, 2026-12-17).
_LIVE = re.compile(_named(
    r"play(?:ing)?|game|chess|checkers|sudoku|wordle|solitaire|minesweeper|puzzle|"
    r"your (?:move|turn)|make a move|keep (?:playing|going)|next move"))


def hurry(text: str) -> bool:
    """Did they ask for it to be done fast?"""
    return bool(_HURRY.search(" ".join(str(text).lower().split())))


def live(text: str) -> bool:
    """Is this something done move by move on screen (a game, say)?"""
    return bool(_LIVE.search(" ".join(str(text).lower().split())))


def stays_quick(text: str) -> str:
    """Why this request may not be handed to the careful engine, in words the quick
    model is given; "" if it may be."""
    if hurry(text):
        return "the user asked for this to be done fast"
    if live(text) and not needs_depth(text):
        return ("this is done step by step on screen (a game or the like), which is your "
                "work however much thought a step takes")
    return ""


def navigation(text: str) -> bool:
    """Is this plainly a request to get somewhere or press something?"""
    return bool(_NAVIGATION.match(" ".join(str(text).lower().split())))


def pick(connection: str, text: str, allowed: bool = True,
         since_deep: float | None = None, last: Engine | None = None) -> Engine:
    """The engine for a request. ``allowed``: the user's setting for careful work.
    ``since_deep``: seconds since a careful request last finished, if one has, and
    ``last`` the engine that did it (what follows stays with that one)."""
    if not allowed or hurry(text):
        return best(connection)
    if needs_depth(text):
        return careful(connection, text)
    if live(text):
        return best(connection)
    if since_deep is not None and since_deep < STICKY_SECONDS and not navigation(text):
        return last if last is not None and last.deep else deep(connection)
    return best(connection)
