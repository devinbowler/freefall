"""Claude through the user's own Claude plan, with no API key.

Here the conversation is run by Claude Code (the copy that ships inside Anthropic's
Agent SDK), signed in with the user's Claude subscription. This module starts it,
hands it the PC-control tools, and turns one spoken request into one turn.

* Claude Code gets none of its own tools (no shell, no file access) and none of the
  user's plugins or connectors: only the tools defined here, which run inside this
  process and go through the same guards as the API connection.
* A session is kept warm between requests so a command does not wait for a program
  to start, and is replaced after a quiet spell so stale screenshots are not re-read.
* The SDK is asynchronous; it lives on its own thread with its own event loop, and
  :meth:`PlanAgent.run` is an ordinary blocking call for the worker thread.
"""
from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import dataclasses
import datetime as dt
import logging
import threading
import time
from typing import Callable

from . import account, router, turnlog, wake
from .agent import AgentError, build_prompt, request_text
from .computer import Computer, Stopped
from .config import DATA_DIR, Settings
from .tools import CUSTOM_TOOLS, HAND_OVER_TOOL, TOOLSET, Executor

log = logging.getLogger("voicepilot.plan")

SERVER = "pc"
# Claude Code's own names for the models offered in Settings.
MODEL_ALIASES = {"claude-opus-5-5": "opus", "claude-sonnet-5-5": "sonnet",
                 "claude-haiku-5-5": "haiku", "claude-fable-5-2": "fable"}
PLAN_MAX_EDGE = 1280             # longest screenshot edge sent on this connection
# Every step re-reads the whole session, so one that holds more screenshots than this
# is replaced (with a recap) once its request is finished.
KEEP_SESSION_PICTURES = 8
SWAP_AFTER_SECONDS = 2.5         # ... this long after, so words still being said join it
STOP_GRACE_SECONDS = 8.0         # how long a stopped turn gets to wind down
MAX_MESSAGE_BYTES = 64 * 1024 * 1024

_COMPUTER_DESCRIPTION = """\
Control the mouse and keyboard, and look at the screen. `actions` is a list of steps carried out in order; if one fails, the rest are skipped. Whenever the steps changed something, a screenshot taken after the last one is returned.

Each step is an object with an `action` and that action's fields:
- screenshot: look at the screen.
- left_click, right_click, middle_click, double_click, triple_click: `coordinate` [x, y]; optional `text` naming modifier keys to hold meanwhile, such as "ctrl" or "shift".
- mouse_move: `coordinate`.
- left_click_drag: `start_coordinate` and `coordinate`.
- left_mouse_down, left_mouse_up: press or release the left button where the pointer is.
- scroll: `coordinate`, `scroll_direction` (up, down, left or right) and `scroll_amount` (wheel notches; about 10 is a screenful). Scroll to read; to reach a control by name use click_named instead.
- type: `text` to type into whatever has the keyboard focus.
- key: `text` is a key or combination such as "Return", "Escape", "ctrl+s" or "alt+Tab"; several separated by spaces are pressed one after another; optional `repeat`.
- hold_key: `text` and `duration` in seconds.
- wait: `duration` in seconds.
- zoom: `region` [x0, y0, x1, y1] to see part of the screen enlarged.
- cursor_position: where the pointer is.

Coordinates are pixels in the most recent screenshot."""

_POINT = {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2}
_COMPUTER_SCHEMA = {
    "type": "object",
    "properties": {
        "actions": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": list(Computer.MEMBERS)},
                    "coordinate": _POINT,
                    "start_coordinate": _POINT,
                    "text": {"type": "string"},
                    "scroll_direction": {"type": "string",
                                         "enum": ["up", "down", "left", "right"]},
                    "scroll_amount": {"type": "integer"},
                    "duration": {"type": "number"},
                    "repeat": {"type": "integer"},
                    "region": {"type": "array", "items": {"type": "integer"},
                               "minItems": 4, "maxItems": 4},
                },
                "required": ["action"],
            },
        },
    },
    "required": ["actions"],
}

# (name, description, input schema) for every tool Claude Code is given.
TOOL_SPECS: list[tuple[str, str, dict]] = [
    ("computer", _COMPUTER_DESCRIPTION, _COMPUTER_SCHEMA),
    *[(tool["name"], tool["description"], tool["input_schema"]) for tool in CUSTOM_TOOLS],
]
ALLOWED_TOOLS = [f"mcp__{SERVER}__{name}" for name, _description, _schema in TOOL_SPECS]
# Given to the quick model only, when careful work may go to the more capable one.
HAND_OVER_SPEC = (HAND_OVER_TOOL["name"], HAND_OVER_TOOL["description"],
                  HAND_OVER_TOOL["input_schema"])


def tool_specs(hand_over: bool) -> list[tuple[str, str, dict]]:
    return [*TOOL_SPECS, HAND_OVER_SPEC] if hand_over else list(TOOL_SPECS)


_PLAN_LIST = ("The computer tool "
              "takes a list of actions and carries them out in order: put every step that does not "
              "depend on seeing the result of an earlier one into a single call (for example: click a "
              "field, type into it, press Return). One call with several actions beats several calls.")
_PLAN_SPEED = ("Be quick. The user is waiting and watching. Take the most direct route through "
               "what is on screen. " + _PLAN_LIST)
_PLAN_SCREEN = (
    "Coordinates are pixels in the most recent screenshot. Every call that changes the screen "
    "returns a fresh screenshot taken after it, so do not add a screenshot action to the end "
    "of a list, and do not add waits: the app waits for the screen to settle itself.")
PLAN_PROMPT = build_prompt(_PLAN_SPEED, _PLAN_SCREEN)
PLAN_PLAIN_PROMPT = build_prompt(_PLAN_SPEED, _PLAN_SCREEN, "plain")
PLAN_DEEP_PROMPT = build_prompt(
    "Move briskly through navigation: take the most direct route through what is on screen. "
    + _PLAN_LIST, _PLAN_SCREEN, "deep")


@dataclasses.dataclass
class _Call:
    """One tool call in the shape the executor expects."""
    id: str
    name: str
    input: dict
    toolset_name: str | None = None


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def to_mcp(calls: list[_Call], results: list[dict], numbered: bool) -> tuple[list[dict], bool]:
    """Executor results as MCP content blocks, plus whether any step failed."""
    blocks: list[dict] = []
    failed = False

    def add_text(text: str) -> None:
        if blocks and blocks[-1]["type"] == "text":
            blocks[-1]["text"] += "\n" + text
        else:
            blocks.append(_text(text))

    for index, (call, result) in enumerate(zip(calls, results), 1):
        failed = failed or bool(result.get("is_error"))
        prefix = f"{index}. {call.name}: " if numbered else ""
        content = result["content"]
        if isinstance(content, str):
            add_text(prefix + content)
            continue
        first = True
        for block in content:
            if block.get("type") == "text":
                add_text((prefix if first else "") + block["text"])
                first = False
            elif block.get("type") == "image":
                source = block["source"]
                blocks.append({"type": "image", "data": source["data"],
                               "mimeType": source["media_type"]})
        if first and prefix:
            add_text(prefix + "done")
    return blocks, failed


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class PlanAgent:
    """Claude through a Claude plan sign-in."""

    kind = "plan"

    def __init__(self, settings: Settings, computer: Computer,
                 confirm: Callable[[str, str], bool],
                 on_status: Callable[[str], None] | None = None,
                 connect=None) -> None:
        self.settings = settings
        self.computer = computer
        self.on_status = on_status or (lambda text: None)
        self.executor = Executor(computer, confirm, self.on_status)
        self._connect_override = connect          # tests supply a stand-in for Claude Code
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_lock = threading.Lock()
        self._conn_lock: asyncio.Lock | None = None
        self._tool_lock: asyncio.Lock | None = None
        self._client = None
        self._signature: tuple | None = None
        self.engine = router.best("plan")       # the measured fastest (see router.py)
        self._model = self.engine.model
        self._deep_at: float | None = None # when a careful request last finished
        self._deep_last: router.Engine | None = None
        self._deep_own = False             # is this request careful work in its own right?
        self._handed_back = 0.0            # when the last result went back, for the timing log
        self._used = False                 # has the current session seen a request?
        self._pictures = 0                 # screenshots the current session has been sent
        self.heard_as = ""                 # set by the app: how the microphone came by it
        self._fresh = False                # replace the session before the next request
        self._busy = False
        self._closed = False
        self._receiving = False
        self._interrupt_sent = False
        self._exchanges: list[tuple[str, str]] = []      # (request, outcome), newest last
        self._recap = ""
        self._interrupted = False
        self._last_activity = 0.0
        self._stop = threading.Event()
        self._tool_stop: Stopped | None = None
        self._stderr: collections.deque[str] = collections.deque(maxlen=12)
        self._limit = None                 # the latest usage-limit notice from Claude Code
        self._cost_done = 0.0
        self._cost_session = 0.0
        self.commands = 0

    # -- public --------------------------------------------------------------------

    @property
    def spent(self) -> float:
        """What this use would have cost at API prices (it is not billed that way)."""
        return self._cost_done + self._cost_session

    def usage_note(self) -> str:
        if not self.commands:
            return "Runs on your Claude plan"
        plural = "" if self.commands == 1 else "s"
        return f"On your Claude plan · {self.commands} command{plural} since launch"

    def prewarm(self) -> None:
        """Start Claude Code now, in the background, so the first request need not wait."""
        if not self._closed:
            self._submit(self._prepare()).add_done_callback(self._log_failure)

    def reset(self) -> None:
        """Forget the conversation entirely (the user chose "New conversation")."""
        self._exchanges = []
        self._recap = ""
        self._interrupted = False
        self._deep_at = None
        self._set_engine(router.best("plan"))
        self.computer.follow_active_window()
        self._fresh = True
        self.prewarm()

    def interrupt(self) -> None:
        """Cut short the turn in progress. Safe from any thread."""
        if self._loop is not None and self._busy:
            self._submit(self._interrupt())

    def close(self) -> None:
        """Shut Claude Code down. Called when the app quits or the connection changes."""
        self._closed = True
        loop = self._loop
        if loop is None:
            return
        try:
            self._submit(self._drop()).result(timeout=6)
        except Exception as err:
            log.info("closing the Claude Code session: %s", err)
        loop.call_soon_threadsafe(loop.stop)

    def run(self, text: str, stop_event: threading.Event, typed: bool = False,
            partial: bool = False, continuing: bool = False) -> str:
        """Carry out one request. Returns the reply to show the user.

        Raises Stopped if the user stops it, AgentError if it cannot be done.
        """
        settings = self.settings
        self._stop = stop_event
        comp = self.computer
        comp.stop_event = stop_event
        comp.detect_takeover = settings.stop_on_mouse_takeover
        comp.pace = settings.cursor_speed
        comp.max_edge = min(settings.screenshot_max_edge, PLAN_MAX_EDGE)
        self.executor.new_request()
        self._tool_stop = None
        self._interrupt_sent = False
        self._busy = True
        self._handed_back = time.perf_counter()
        try:
            since = None if self._deep_at is None else time.monotonic() - self._deep_at
            picked = router.pick("plan", text, settings.deep_work, since, self._deep_last)
            self._deep_own = bool(settings.deep_work) and router.needs_depth(text)
            self.executor.keep_here = router.stays_quick(text)
            if picked.deep or not continuing:   # the rest of a sentence stays where it began
                if picked != self.engine:
                    log.info("%s: %s at %s effort", "careful work" if picked.deep
                             else "an everyday request", picked.model, picked.effort)
                self._set_engine(picked)
            signature = self._signature_now()
            if self._used and not self._fresh and (
                    signature != self._signature
                    or (not continuing and time.monotonic() - self._last_activity
                        > settings.session_idle_seconds)):
                self._retire_session()      # a session is one model and one effort level
            self.on_status("Thinking")
            blocks = self._request_blocks(text, typed, partial)
            reply, result, error = self._wait(self._submit(self._turn(blocks)), stop_event)
            if self._handed_over():
                # The quick model passed it on: the same request, to the careful one.
                self._outcome(reply, result, error)
                self.on_status("Thinking carefully")
                blocks = self._request_blocks(text, typed, False)
                reply, result, error = self._wait(self._submit(self._turn(blocks)), stop_event)
            answer = self._outcome(reply, result, error)
        except Stopped:
            self._interrupted = True
            self._remember(text, "(stopped by the user before it finished)")
            raise
        except AgentError as err:
            self._remember(text, f"(did not finish: {err})")
            raise
        else:
            self.commands += 1
            if not wake.not_for_me(answer):       # background talk is not history
                self._remember(text, answer)
            return answer
        finally:
            self._busy = False
            comp.release_all()
            self._last_activity = stamp = time.monotonic()
            if self.engine.deep and self._deep_own:     # (see Agent.run)
                self._deep_at = stamp
                self._deep_last = self.engine
            self._watch_idle(stamp)

    # -- which engine --------------------------------------------------------------

    def _set_engine(self, engine: router.Engine) -> None:
        self.engine = engine
        self._model = engine.model

    def _signature_now(self) -> tuple:
        """What a session is made for: model, effort, whether it is the careful engine,
        and whether it may hand work over to one."""
        deep = self.engine.deep
        return (MODEL_ALIASES.get(self._model, self._model), self.engine.effort, deep,
                bool(self.settings.deep_work) and not deep)

    def _handed_over(self) -> bool:
        """Did the quick model just pass this request on? If so the careful engine is
        now set, and the session is to be replaced."""
        asked = self.executor.take_handover()
        if asked is None or self.engine.deep or not self.settings.deep_work:
            return False
        log.info("handed over (%s): %s", asked, router.deep("plan").model)
        self._deep_own = True
        self._set_engine(router.deep("plan"))
        self._retire_session()
        note = ("- The quicker model started on the request above and passed it to you: "
                "carry on from what the screen shows.")
        self._recap = f"{self._recap}\n{note}" if self._recap else note
        return True

    # -- one request ---------------------------------------------------------------

    def _heard(self, typed: bool) -> str:
        if typed:
            return ""
        return self.heard_as or ("name" if self.settings.listen_mode == "always" else "")

    def _request_blocks(self, text: str, typed: bool, partial: bool = False) -> list[dict]:
        body = request_text(text, typed, self._interrupted, self._recap, partial,
                            heard=self._heard(typed),
                            yours="" if self.engine.deep else self.executor.keep_here)
        self._interrupted = False
        self._recap = ""
        if not self.settings.attach_screenshot:
            return [_text(body)]
        try:
            blocks = self.executor.screen_blocks(body + "\n")
        except Stopped:
            raise
        except Exception as err:
            log.warning("could not take the opening screenshot: %s", err)
            return [_text(body)]
        self._pictures += 1
        return blocks

    def _wait(self, future: concurrent.futures.Future, stop_event: threading.Event):
        """Wait for the turn, stopping it if the user says so."""
        deadline: float | None = None
        while True:
            try:
                outcome = future.result(timeout=0.05)
            except concurrent.futures.TimeoutError:
                pass
            except concurrent.futures.CancelledError:
                raise Stopped(self._stop_reason()) from None
            except Stopped:
                raise
            except AgentError:
                if stop_event.is_set() or self._tool_stop is not None:
                    raise Stopped(self._stop_reason()) from None
                raise
            else:
                if stop_event.is_set() or self._tool_stop is not None:
                    raise Stopped(self._stop_reason())
                return outcome
            if stop_event.is_set() or self._tool_stop is not None:
                now = time.monotonic()
                if deadline is None:
                    deadline = now + STOP_GRACE_SECONDS
                    self._submit(self._interrupt())
                elif now > deadline:
                    # It would not wind down: abandon this session and start another.
                    log.warning("the stopped turn did not end; replacing the session")
                    future.cancel()
                    self._fresh = True
                    self._submit(self._drop())
                    raise Stopped(self._stop_reason())

    def _stop_reason(self) -> str:
        return str(self._tool_stop) if self._tool_stop is not None else ""

    async def _turn(self, blocks: list[dict]):
        client = await self._prepare()
        if self._stop.is_set():
            raise Stopped()
        self._used = True

        async def one_message():
            yield {"type": "user", "message": {"role": "user", "content": blocks},
                   "parent_tool_use_id": None}

        reply, result, error = "", None, None
        self._receiving = True
        try:
            await client.query(one_message())
            async for message in client.receive_response():
                kind = type(message).__name__
                if kind == "AssistantMessage":
                    if getattr(message, "parent_tool_use_id", None):
                        continue
                    error = getattr(message, "error", None) or error
                    said = " ".join(block.text.strip() for block in message.content
                                    if type(block).__name__ == "TextBlock" and block.text.strip())
                    if said:
                        reply = said
                elif kind == "RateLimitEvent":
                    self._limit = getattr(message, "rate_limit_info", None)
                elif kind == "ResultMessage":
                    result = message
        except (Stopped, AgentError, asyncio.CancelledError):
            raise
        except Exception as err:
            log.warning("the Claude Code session failed: %s: %s", type(err).__name__, err)
            await self._drop()
            if self._stop.is_set():
                raise Stopped() from None
            raise AgentError("Lost the connection to Claude. Please try again.") from None
        finally:
            self._receiving = False
        return reply, result, error

    async def _interrupt(self) -> None:
        client = self._client
        if client is None or not self._receiving or self._interrupt_sent:
            return
        self._interrupt_sent = True
        try:
            await client.interrupt()
        except Exception as err:
            log.info("interrupt: %s: %s", type(err).__name__, err)

    def _outcome(self, reply: str, result, error) -> str:
        if result is None:
            raise AgentError("Claude stopped answering. Please try again.")
        cost = getattr(result, "total_cost_usd", None)
        if cost:
            self._cost_session = float(cost)
        text = (getattr(result, "result", None) or "").strip()
        subtype = getattr(result, "subtype", "")
        log.info("turn: %s, %s model step(s), %.1fs", subtype, getattr(result, "num_turns", "?"),
                 (getattr(result, "duration_ms", 0) or 0) / 1000)
        if not getattr(result, "is_error", False) and subtype == "success" and not error:
            return text or reply or "Done."
        if subtype == "error_max_turns":
            raise AgentError(f"I stopped after {self.settings.max_steps} steps without "
                             "finishing. Say “keep going” to continue.")
        status = getattr(result, "api_error_status", None)
        details = " ".join([text, *(getattr(result, "errors", None) or [])])
        low = details.lower()
        log.warning("turn failed: subtype=%s status=%s error=%s %s", subtype, status, error,
                    _clip(details, 300))
        if (error == "authentication_failed" or status == 401 or "/login" in low
                or "not logged in" in low or "authentication" in low):
            account.forget()
            self._fresh = True              # a new sign-in needs a new Claude Code process
            raise AgentError("Your Claude sign-in needs renewing. Open Settings and sign in "
                             "again.", needs_settings=True)
        if (error == "rate_limit" or status == 429 or "usage limit" in low
                or "rate limit" in low):
            raise AgentError("You have reached your Claude plan's usage limit for now."
                             + self._reset_hint())
        if error == "billing_error" or status == 402:
            raise AgentError("Claude reports a billing problem with this account.")
        if error == "server_error" or (isinstance(status, int) and status >= 500):
            raise AgentError("Claude is having trouble right now. Try again in a moment.")
        if "model" in low and any(word in low for word in ("not available", "access",
                                                             "not found", "invalid")):
            raise AgentError("That model is not available on your Claude plan. Pick another "
                             "in Settings.", needs_settings=True)
        raise AgentError("Claude could not finish that"
                         + (f": {_clip(text, 140)}" if text else ". The details are in the log."))

    def _reset_hint(self) -> str:
        resets = getattr(self._limit, "resets_at", None)
        if not resets:
            return ""
        try:
            when = dt.datetime.fromtimestamp(int(resets))
        except (OverflowError, OSError, ValueError):
            return ""
        clock = when.strftime("%I:%M %p").lstrip("0")
        day = "" if when.date() == dt.date.today() else f" on {when.strftime('%A')}"
        return f" It resets at {clock}{day}."

    # -- tools ---------------------------------------------------------------------

    def call_tool(self, name: str, args: dict) -> dict:
        """Run one tool call from Claude Code. Blocking; returns an MCP result."""
        if self._stop.is_set():
            return {"content": [_text("Interrupted: the user stopped the assistant.")],
                    "is_error": True}
        if not isinstance(args, dict):
            args = {}
        if name == "computer":
            actions = args.get("actions")
            if isinstance(actions, dict):
                actions = [actions]
            if (not isinstance(actions, list) or not actions or not all(
                    isinstance(step, dict) and isinstance(step.get("action"), str)
                    for step in actions)):
                return {"content": [_text("`actions` must be a non-empty list of objects, each "
                                          "with an `action` name.")], "is_error": True}
            calls = [_Call(f"a{index}", step["action"],
                           {key: value for key, value in step.items() if key != "action"},
                           TOOLSET)
                     for index, step in enumerate(actions)]
        else:
            calls = [_Call("c0", name, dict(args))]
        # (Claude Code runs the conversation here, so of the model's side only the time
        # between handing back one result and being asked for the next is known.)
        asked = time.perf_counter()
        batch = self.executor.begin()
        results, stopped = batch.finish(calls)
        now = time.perf_counter()
        turnlog.write("turn", request=self.commands + 1, model=self._model,
                      effort=self.engine.effort, fast=False,
                      model_s=asked - self._handed_back if self._handed_back else None,
                      whole_s=now - (self._handed_back or asked),
                      actions_s=batch.timing["actions"] - batch.between,
                      between_s=batch.between, settle_s=batch.timing["settle"],
                      page_s=batch.page, screenshot_s=batch.timing["screen"],
                      actions=batch.steps,
                      controls=self.executor.controls_read if batch.timing["screen"] else {})
        self._handed_back = now
        if stopped is not None:
            self._tool_stop = stopped
        blocks, failed = to_mcp(calls, results, numbered=len(calls) > 1)
        self._pictures += sum(1 for block in blocks if block.get("type") == "image")
        if stopped is None:
            self.on_status("Thinking")
        return {"content": blocks, "is_error": failed}

    def _sdk_tools(self, hand_over: bool = False) -> list:
        from claude_agent_sdk import tool

        def handler(name: str):
            async def handle(args):
                async with self._tool_lock:           # one action at a time, in order
                    return await asyncio.to_thread(self.call_tool, name, args or {})
            return handle

        return [tool(name, description, schema)(handler(name))
                for name, description, schema in tool_specs(hand_over)]

    # -- the Claude Code session ---------------------------------------------------

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._loop_lock:
            if self._loop is not None:
                return self._loop
            ready = threading.Event()

            def main() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self._conn_lock = asyncio.Lock()
                self._tool_lock = asyncio.Lock()
                self._loop = loop
                ready.set()
                loop.run_forever()

            threading.Thread(target=main, name="claude-plan", daemon=True).start()
            ready.wait()
            return self._loop

    def _submit(self, coroutine) -> concurrent.futures.Future:
        return asyncio.run_coroutine_threadsafe(coroutine, self._ensure_loop())

    @staticmethod
    def _log_failure(future: concurrent.futures.Future) -> None:
        if not future.cancelled() and future.exception() is not None:
            log.info("could not prepare Claude Code: %s", future.exception())

    async def _prepare(self):
        """The session to use for the next request, starting one if need be."""
        async with self._conn_lock:
            signature = self._signature_now()
            if self._client is not None and not self._fresh and signature == self._signature:
                return self._client
            await self._drop()
            self._fresh = False
            started = time.perf_counter()
            self._client = await self._open(signature)
            self._signature = signature
            self._used = False
            log.info("Claude Code session ready in %.1fs (model %s, effort %s)",
                     time.perf_counter() - started, *signature[:2])
            return self._client

    async def _open(self, signature: tuple):
        if self._connect_override is not None:
            return await self._connect_override(self, signature)
        try:
            from claude_agent_sdk import (ClaudeAgentOptions, ClaudeSDKClient,
                                          CLINotFoundError, create_sdk_mcp_server)
        except ImportError:
            raise AgentError("The Claude plan connection is not installed. Switch to an API "
                             "key in Settings.", needs_settings=True) from None
        work = DATA_DIR / "plan"
        work.mkdir(parents=True, exist_ok=True)
        self._stderr.clear()
        cli = account.cli_path()
        options = ClaudeAgentOptions(
            cli_path=str(cli) if cli else None,
            system_prompt=(PLAN_DEEP_PROMPT if signature[2]
                           else PLAN_PROMPT if signature[3] else PLAN_PLAIN_PROMPT),
            model=signature[0],
            effort=signature[1],
            tools=[],                                   # none of Claude Code's own tools
            mcp_servers={SERVER: create_sdk_mcp_server(SERVER, "1.0.0",
                                                       tools=self._sdk_tools(signature[3]))},
            strict_mcp_config=True,                     # and none of the user's connectors
            allowed_tools=[f"mcp__{SERVER}__{name}"
                           for name, _description, _schema in tool_specs(signature[3])],
            permission_mode="dontAsk",                  # anything not listed is refused
            setting_sources=[],
            max_turns=self.settings.max_steps,
            cwd=str(work),
            env={"MAX_MCP_OUTPUT_TOKENS": "200000"},
            extra_args={"no-session-persistence": None},   # keep nothing on disk
            max_buffer_size=MAX_MESSAGE_BYTES,
            stderr=self._on_stderr,
        )
        client = ClaudeSDKClient(options)
        try:
            await client.connect()
        except CLINotFoundError:
            raise AgentError("Claude Code is missing from this install. Switch to an API key "
                             "in Settings.", needs_settings=True) from None
        except Exception as err:
            log.warning("Claude Code did not start: %s: %s | %s", type(err).__name__, err,
                        " | ".join(self._stderr))
            raise AgentError("Claude Code could not start. The details are in the "
                             "log.") from None
        return client

    def _on_stderr(self, line: str) -> None:
        line = line.strip()
        if line:
            self._stderr.append(line[:300])

    async def _drop(self) -> None:
        client, self._client = self._client, None
        self._signature = None
        if client is None:
            return
        self._pictures = 0          # the next session starts with none
        self._cost_done += self._cost_session
        self._cost_session = 0.0
        try:
            await asyncio.wait_for(client.disconnect(), 5)
        except Exception as err:
            log.info("disconnect: %s: %s", type(err).__name__, err)

    # -- memory across sessions ----------------------------------------------------

    def _remember(self, request: str, outcome: str) -> None:
        self._exchanges.append((request[:300], outcome[:300]))
        del self._exchanges[:-8]

    def _retire_session(self) -> None:
        """Mark the session for replacement, carrying a short recap into the next one."""
        if self._exchanges:
            self._recap = "\n".join(f'- The user asked: "{request}" -> {outcome}'
                                    for request, outcome in self._exchanges[-6:])
        self._fresh = True

    def _watch_idle(self, stamp: float) -> None:
        """After a quiet spell - or straight after a request that left the session
        large - swap in a fresh session, so it is ready and waiting for the next one."""
        loop = self._loop
        if loop is None or self._closed:
            return
        large = self._pictures > KEEP_SESSION_PICTURES

        def due() -> None:
            if (stamp == self._last_activity and not self._busy and self._used
                    and not self._closed):
                log.info("replacing the %s Claude Code session (%d screenshots)",
                         "large" if large else "idle", self._pictures)
                if not large:
                    # After a quiet spell the next request is most likely an everyday
                    # one: have the quick engine's session ready for it.
                    self._set_engine(router.best("plan"))
                self._retire_session()
                asyncio.ensure_future(self._prepare()).add_done_callback(
                    lambda task: task.cancelled() or task.exception())

        delay = SWAP_AFTER_SECONDS if large else self.settings.session_idle_seconds
        loop.call_soon_threadsafe(loop.call_later, delay, due)


def make_agent(settings: Settings, computer: Computer, confirm: Callable[[str, str], bool],
               on_status: Callable[[str], None] | None = None):
    """The agent for the connection chosen in Settings."""
    if settings.connection == "api":
        from .agent import Agent
        return Agent(settings, computer, confirm, on_status)
    return PlanAgent(settings, computer, confirm, on_status)
