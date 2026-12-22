"""Who was that said to? The check behind follow-ups without the name.

After the user has spoken to the assistant by name, it stays attentive for a while,
so "now make the title bigger" needs no name. But the microphone hears the whole room,
and in that same while a coworker may walk up. So each thing heard then is put to a
small, fast model, together with the last exchanges and whatever else was just said,
with one question: was this meant for the assistant?

Only text goes to it (no audio, no screen), and only during that attentive while:
before the name is said, and once it has lapsed, nothing heard leaves this PC.
Uses the API key; without one there are no follow-ups and the name is always needed.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Callable

from .config import env_credentials, get_api_key

log = logging.getLogger("voicepilot.judge")

MODEL = "claude-haiku-5-5"
ATTENTIVE_SECONDS = 90.0     # how long after an exchange follow-ups need no name
MAX_REJECTIONS = 3           # this many things in a row not meant for it end that early
TIMEOUT_SECONDS = 5.0
_PRICE_IN, _PRICE_OUT = 0.10, 0.50      # $ per million tokens

SYSTEM = """\
You are the ears of Freefall, a voice assistant that operates one person's Windows PC for them. Its microphone is always on, so it hears everything said near the computer: what the user says to Freefall, but also the user talking to coworkers, on calls or to themselves, other people's voices, and video or music.

The user was talking to Freefall a moment ago; those exchanges are listed. Decide whether the LATEST thing heard was said to Freefall.

Said to Freefall: a request, instruction, question, correction or answer that continues the work on the computer. "Now make the title bigger." "Can you also add a chart?" "No, the other tab." "Scroll down." "Undo that." "Yes, send it." "What does that error mean?"

Not said to Freefall: talk to or from another person (greetings, small talk, news, plans, opinions, questions about someone's day or work, anything that reads like one side of a human conversation or like a reply to a person), thinking aloud, a phone or video call, media. A request addressed to a person ("Sam, can you send me that file?", "can you come by at three?") is not for Freefall even though it is a request. Neither is talk about Freefall ("it's this voice thing I built").

The text comes from speech recognition: expect mistakes, and it may stop mid-sentence when the person is still speaking.

Answer with exactly one word, YES or NO. If you cannot tell, answer NO."""


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def build_prompt(text: str, partial: bool, exchanges: list[tuple[float, str, str]],
                 heard: list[tuple[float, str, bool]]) -> str:
    """The question as the model reads it. ``exchanges``: (seconds ago, what the user
    asked, what the assistant answered); ``heard``: (seconds ago, text, was it taken as
    meant for the assistant) for what else was said since, oldest first."""
    lines = ["Recent exchanges with Freefall, oldest first:"]
    for ago, request, reply in exchanges[-4:]:
        lines.append(f'- {ago:.0f} s ago. User: "{_clip(request, 200)}" '
                     f'Freefall: "{_clip(reply, 160)}"')
    if not exchanges:
        lines.append("- (the user said Freefall's name a moment ago; nothing else yet)")
    if heard:
        lines.append("Heard since then, oldest first:")
        for ago, said, taken in heard[-6:]:
            who = "taken as said to Freefall" if taken else "not said to Freefall"
            lines.append(f'- {ago:.0f} s ago ({who}): "{_clip(said, 200)}"')
    lines.append("Latest, heard just now" + (" (the person is still speaking):" if partial
                                             else ":"))
    lines.append(f'"{_clip(text, 400)}"')
    lines.append("Was the latest said to Freefall? YES or NO.")
    return "\n".join(lines)


class Judge(threading.Thread):
    """Answers off the UI thread. ``on_verdict(token, verdict)``: True (meant for the
    assistant), False (not), or None when the check itself failed. Thread-safe to ask."""

    def __init__(self, on_verdict: Callable[[int, object], None], client=None) -> None:
        super().__init__(name="judge", daemon=True)
        self._on_verdict = on_verdict
        self._fixed_client = client
        self._client = None
        self._client_key: str | None = None
        self._asks: queue.Queue[tuple | None] = queue.Queue()
        self.spent = 0.0

    def available(self) -> bool:
        """Is there an API key to ask with?"""
        return (self._fixed_client is not None or bool(get_api_key())
                or bool(env_credentials().get("ANTHROPIC_API_KEY")))

    def warm(self) -> None:
        """Open the connection now (a free request), so the first judgement is not the
        one that waits for it."""
        self._asks.put(("warm", ""))

    def ask(self, token: int, text: str, partial: bool,
            exchanges: list[tuple[float, str, str]],
            heard: list[tuple[float, str, bool]]) -> None:
        self._asks.put((token, build_prompt(text, partial, exchanges, heard)))

    def close(self) -> None:
        self._asks.put(None)

    def run(self) -> None:
        while True:
            ask = self._asks.get()
            if ask is None:
                return
            token, prompt = ask
            if token == "warm":
                try:
                    self._get_client().models.retrieve(MODEL)
                except Exception as err:
                    log.info("could not warm the judge's connection: %s", type(err).__name__)
                continue
            verdict = None
            began = time.perf_counter()
            try:
                verdict = self.decide(prompt)
            except Exception as err:
                log.warning("could not judge a follow-up: %s: %s", type(err).__name__, err)
            else:
                log.info("follow-up judged %s in %.2fs", "for it" if verdict else "not for it",
                         time.perf_counter() - began)
            self._on_verdict(token, verdict)

    def _get_client(self):
        if self._fixed_client is not None:
            return self._fixed_client
        import anthropic

        key = get_api_key() or env_credentials().get("ANTHROPIC_API_KEY")
        if self._client is None or key != self._client_key:
            self._client = anthropic.Anthropic(api_key=key, max_retries=0,
                                               timeout=TIMEOUT_SECONDS)
            self._client_key = key
        return self._client

    def decide(self, prompt: str) -> bool:
        """One question, one word back. Blocking; raises if the request fails."""
        response = self._get_client().messages.create(
            model=MODEL,
            max_tokens=16,
            system=SYSTEM,
            messages=[{"role": "user", "content": prompt}],
            thinking={"type": "disabled"},          # a one-word answer needs none
            output_config={"effort": "low"},
        )
        usage = getattr(response, "usage", None)
        if usage is not None:
            self.spent += ((getattr(usage, "input_tokens", 0) or 0) * _PRICE_IN
                           + (getattr(usage, "output_tokens", 0) or 0) * _PRICE_OUT) / 1e6
        answer = "".join(block.text for block in response.content
                         if getattr(block, "type", "") == "text")
        return answer.strip().upper().startswith("YES")
