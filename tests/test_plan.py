"""Check the Claude-plan connection with a stand-in for Claude Code.

Nothing here talks to Claude or touches the desktop: the "screen" is a made-up picture
and clicks and typing are only recorded. The one real thing it starts is the Claude Code
program itself, twice, to ask for its version and to confirm it accepts Voice Pilot's
tools and nothing else; that uses no plan usage and needs no sign-in. Run:

    .venv\\Scripts\\python.exe tests\\test_plan.py
"""
from __future__ import annotations

import tempfile
import pathlib
import asyncio
import base64
import io
import json
import os
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import jsonschema
from PIL import Image

from voicepilot import account, config, plan_agent, tools, uia, winapps

config.isolate_environment()

from voicepilot.agent import AgentError
from voicepilot.computer import Computer, Stopped, shot_size
from voicepilot.config import Settings
from voicepilot import turnlog
from voicepilot.plan_agent import (ALLOWED_TOOLS, PLAN_DEEP_PROMPT, PLAN_PROMPT, TOOL_SPECS,
                                   PlanAgent, make_agent, tool_specs)

passed = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if not condition:
        raise AssertionError(f"FAILED: {name} {detail}")
    passed += 1
    print(f"  ok  {name}")


# ------------------------------------------------------------ stand-ins

class PretendComputer(Computer):
    """A fixed grey 1920x1080 "screen"; input is only written down."""

    def __init__(self) -> None:
        super().__init__(detect_takeover=False)
        self.did: list[tuple] = []
        self.shots = 0

    def capture(self):
        m = self._pick_monitor()
        size = shot_size(1920, 1080, self.max_edge)
        self._monitor, self._scale, self._shot_size = m, size[0] / m.width, size
        self.shots += 1
        return Image.new("RGB", size, (200, 204, 210)), f"Screenshot {size[0]}x{size[1]}."

    def peek(self, size=(96, 54), area=None):
        return Image.new("L", size, 128)

    def _click(self, down, up, count, coordinate, text):
        if coordinate is not None:
            self.to_screen(coordinate)
        self.did.append(("click", count, list(coordinate) if coordinate else None))
        return "OK"

    def mouse_move(self, coordinate):
        self.to_screen(coordinate)
        self.did.append(("move", list(coordinate)))
        return "OK"

    def type(self, text):
        self.did.append(("type", text))
        return "OK"

    def key(self, text, repeat=1):
        self.did.append(("key", text))
        return "OK"

    def scroll(self, scroll_direction, scroll_amount, coordinate=None, text=None):
        self.did.append(("scroll", scroll_direction, scroll_amount))
        return "OK"

    def paste_text(self, text):
        self.did.append(("paste", text))
        return "OK"

    def draw_paths(self, paths):
        self.did.append(("draw", len(paths)))
        return "OK"

    def release_all(self):
        pass


# The agent tells message kinds apart by class name, as the SDK's own classes are named.

class TextBlock:
    def __init__(self, text: str) -> None:
        self.text = text


class AssistantMessage:
    def __init__(self, text: str, error: str | None = None) -> None:
        self.content = [TextBlock(text)] if text else []
        self.error = error
        self.parent_tool_use_id = None


class ResultMessage:
    def __init__(self, result: str = "", subtype: str = "success", is_error: bool = False,
                 cost: float = 0.0, status: int | None = None, errors=None) -> None:
        self.result, self.subtype, self.is_error = result, subtype, is_error
        self.total_cost_usd, self.api_error_status, self.errors = cost, status, errors
        self.num_turns, self.duration_ms = 1, 10


class RateLimitInfo:
    def __init__(self, resets_at: int) -> None:
        self.resets_at = resets_at


class RateLimitEvent:
    def __init__(self, resets_at: int) -> None:
        self.rate_limit_info = RateLimitInfo(resets_at)


turnlog.PATH = pathlib.Path(tempfile.mkdtemp(prefix="vp-test-")) / "turns.jsonl"
SCHEMAS = {name: schema for name, _description, schema in tool_specs(True)}


class FakeClaudeCode:
    """Plays one scripted turn per request, calling tools the way Claude Code does."""

    def __init__(self, harness: "Harness", agent: PlanAgent, signature: tuple) -> None:
        self.harness = harness
        self.signature = signature
        self.tools = {tool.name: tool for tool in agent._sdk_tools(signature[3])}
        self.sent: list[dict] = []
        self.results: list[dict] = []
        self.interrupted = asyncio.Event()
        self.interrupts = 0
        self.closed = False

    async def query(self, stream) -> None:
        async for message in stream:
            self.sent.append(message)

    async def call(self, name: str, args: dict) -> dict:
        try:                                       # the SDK checks arguments first
            jsonschema.validate(instance=args, schema=SCHEMAS[name])
        except jsonschema.ValidationError as err:
            result = {"content": [{"type": "text", "text": f"Input validation error: "
                                                             f"{err.message}"}], "is_error": True}
        else:
            result = await self.tools[name].handler(args)
        self.results.append(result)
        return result

    async def receive_response(self):
        for step in self.harness.scripts.pop(0):
            kind = step[0]
            if self.interrupted.is_set():
                break
            if kind == "say":
                yield AssistantMessage(step[1], *step[2:])
            elif kind == "tool":
                await self.call(step[1], step[2])
            elif kind == "together":               # several tool calls in one model turn
                await asyncio.gather(*(self.call(name, args) for name, args in step[1]))
            elif kind == "limit":
                yield RateLimitEvent(step[1])
            elif kind == "raise":
                raise step[1]
            elif kind == "deaf":                   # ignores every request to stop
                await asyncio.sleep(3600)
            elif kind == "result":
                yield step[1]
                return
        if self.interrupted.is_set():
            self.interrupted.clear()
            yield ResultMessage(subtype="error_during_execution", is_error=True)

    async def interrupt(self) -> None:
        self.interrupts += 1
        self.interrupted.set()

    async def disconnect(self) -> None:
        self.closed = True


class Harness:
    def __init__(self, **settings) -> None:
        self.settings = Settings(**settings)
        self.computer = PretendComputer()
        self.asked: list[tuple[str, str]] = []
        self.answer = True
        self.status: list[str] = []
        self.opened: list[tuple] = []
        self.clients: list[FakeClaudeCode] = []
        self.scripts: list[list] = []
        self.agent = PlanAgent(self.settings, self.computer, self._confirm, self.status.append,
                               connect=self._connect)
        self.agent.executor.list_controls = False      # read real windows only on purpose
        self.agent.executor.watch_pages = False
        winapps.open_url = lambda url, browser=None: (self.opened.append(("url", url, browser))
                                                       or f"Opened {url}.")
        winapps.open_app = lambda name, new_instance=False: (self.opened.append(("app", name))
                                                             or f"Started {name}.")
        winapps.focus_window = lambda title: f"Switched to {title!r}."
        winapps.describe_windows = lambda limit=12: "1. Notepad [active]"
        uia.focused_is_password = lambda timeout=0.6: False
        uia.element_at = lambda x, y, timeout=0.5: None

    async def _connect(self, agent: PlanAgent, signature: tuple) -> FakeClaudeCode:
        self.clients.append(FakeClaudeCode(self, agent, signature))
        return self.clients[-1]

    def _confirm(self, action: str, details: str) -> bool:
        self.asked.append((action, details))
        return self.answer

    def run(self, text: str, *steps, typed: bool = False,
            stop: threading.Event | None = None) -> str:
        self.scripts.append(list(steps))
        return self.agent.run(text, stop or threading.Event(), typed)

    @property
    def client(self) -> FakeClaudeCode:
        return self.clients[-1]

    def request_text(self, index: int = -1) -> str:
        return self.client.sent[index]["message"]["content"][0]["text"]


def done(text: str = "Done.", **more) -> tuple:
    return ("result", ResultMessage(text, **more))


def texts(result: dict) -> str:
    return "\n".join(block["text"] for block in result["content"] if block["type"] == "text")


def images(result: dict) -> list[dict]:
    return [block for block in result["content"] if block["type"] == "image"]


# ------------------------------------------------------------------- scenarios

def test_requests() -> None:
    print("a request, start to finish")
    h = Harness()
    reply = h.run("open chrome and go to <b>gmail</b>",
                  ("tool", "open_app", {"name": "Chrome"}),
                  ("say", "Opening Chrome."),
                  ("tool", "computer", {"actions": [
                      {"action": "left_click", "coordinate": [640, 360]},
                      {"action": "type", "text": "hello"},
                      {"action": "key", "text": "Return"}]}),
                  done("Gmail is open."))
    check("the reply comes back", reply == "Gmail is open.")
    message = h.client.sent[0]
    check("the request is sent as one user message",
          len(h.client.sent) == 1 and message["type"] == "user"
          and message["message"]["role"] == "user" and message["parent_tool_use_id"] is None)
    blocks = message["message"]["content"]
    body = blocks[0]["text"]
    check("what was said is wrapped, with angle brackets neutralised",
          "<voice_request>\nopen chrome and go to (b)gmail(/b)\n</voice_request>" in body)
    check("it says what is open and what the picture is",
          "Open windows, front to back:\n1. Notepad [active]" in body and "Screenshot " in body)
    check("the opening screenshot is attached as a PNG",
          blocks[1]["type"] == "image" and blocks[1]["source"]["media_type"] == "image/jpeg")
    width, height = Image.open(io.BytesIO(base64.b64decode(blocks[1]["source"]["data"]))).size
    check("screenshots stay within the size Claude reads without shrinking",
          max(width, height) <= plan_agent.PLAN_MAX_EDGE and (width, height) == h.computer._shot_size,
          f"{width}x{height}")
    check("the app was opened", h.opened == [("app", "Chrome")])
    check("the steps ran in order",
          h.computer.did == [("click", 1, [640, 360]), ("type", "hello"), ("key", "Return")])
    first, second = h.client.results
    check("opening an app returns text and the new screen",
          "Started Chrome." in texts(first) and len(images(first)) == 1
          and not first["is_error"])
    check("a list of steps is answered step by step, with one picture after the last",
          texts(second).startswith("1. left_click: ") and "2. type: " in texts(second)
          and "3. key: " in texts(second) and len(images(second)) == 1
          and "Screen after these actions" in texts(second))
    picture = images(second)[0]
    check("pictures are in the form Claude Code expects",
          set(picture) == {"type", "data", "mimeType"} and picture["mimeType"] == "image/jpeg"
          and Image.open(io.BytesIO(base64.b64decode(picture["data"]))).size == (width, height))
    check("the caption followed along",
          h.status[0] == "Thinking" and "Opening Chrome" in " ".join(h.status)
          and "Clicking" in h.status and "Typing" in " ".join(h.status), str(h.status))
    check("usage is counted in commands", h.agent.commands == 1
          and h.agent.usage_note() == "On your Claude plan · 1 command since launch")

    # A second request goes to the same session, without the conversation being resent.
    reply = h.run("now archive it", ("say", "Archived."), ("result", ResultMessage("")), typed=True)
    check("the last thing Claude said is the reply when the result is empty", reply == "Archived.")
    check("the same session is reused", len(h.clients) == 1 and len(h.client.sent) == 2)
    check("a typed request is marked as typed",
          "This request was typed rather than spoken." in h.request_text())
    h.run("look", ("tool", "computer", {"actions": [{"action": "screenshot"}]}), done())
    shot = h.client.results[-1]
    check("a single screenshot step returns exactly one picture, unnumbered",
          len(images(shot)) == 1 and not texts(shot).startswith("1."), texts(shot))
    h.agent.close()
    check("closing ends the session", h.client.closed)


def test_tool_input() -> None:
    print("tool input")
    h = Harness()
    h.run("try things",
          ("tool", "computer", {"actions": []}),
          ("tool", "computer", {"actions": [{"coordinate": [1, 2]}]}),
          ("tool", "computer", {"actions": [{"action": "fly"}]}),
          ("tool", "computer", {"actions": [{"action": "left_click", "coordinate": [640]}]}),
          ("tool", "computer", {"actions": [{"action": "left_click", "coordinate": [99999, 5]},
                                            {"action": "type", "text": "never"}]}),
          ("tool", "computer", {"actions": [{"action": "scroll", "coordinate": [640, 360]}]}),
          ("tool", "open_app", {"name": 5}),
          done())
    r = h.client.results
    check("an empty list of steps is refused", r[0]["is_error"] and "validation" in texts(r[0]))
    check("a step with no action is refused", r[1]["is_error"])
    check("an unknown action is refused", r[2]["is_error"])
    check("a half coordinate is refused", r[3]["is_error"])
    check("a click outside the picture fails, and the steps after it are skipped",
          r[4]["is_error"] and "outside" in texts(r[4]) and tools.NOT_EXECUTED in texts(r[4])
          and not images(r[4]))
    check("a step missing its details is explained", r[5]["is_error"]
          and "scroll_direction" in texts(r[5]))
    check("an app name that is not text is refused", r[6]["is_error"] and h.opened == [])
    check("none of that touched the PC", h.computer.did == [])

    # Called without going through the SDK's own checks, bad input still cannot crash it.
    for bad in ({"actions": "click"}, {"actions": [5]}, {}, None, {"actions": [{"action": 5}]}):
        result = h.agent.call_tool("computer", bad)
        check(f"malformed input {str(bad)[:24]!r} is answered, not raised",
              result["is_error"] and "actions" in texts(result))
    one = h.agent.call_tool("computer", {"actions": {"action": "mouse_move",
                                                     "coordinate": [10, 10]}})
    check("a single step given without a list still works",
          not one["is_error"] and h.computer.did == [("move", [10, 10])])
    h.agent.close()


def test_guards() -> None:
    print("safety guards")
    h = Harness()
    uia.element_at = lambda x, y, timeout=0.5: {"type": "Button", "name": "Send (Ctrl-Enter)"}
    h.answer = False
    h.run("send it",
          ("tool", "computer", {"actions": [{"action": "left_click", "coordinate": [300, 300]},
                                            {"action": "key", "text": "Return"}]}),
          done("I left it unsent."))
    result = h.client.results[0]
    check("the app asks before a click on Send", len(h.asked) == 1 and "Send" in h.asked[0][0])
    check("a declined click is not performed, nor the steps after it",
          h.computer.did == [] and result["is_error"] and "declined" in texts(result)
          and tools.NOT_EXECUTED in texts(result))

    h = Harness()
    h.run("send it",
          ("tool", "confirm_with_user", {"action": "Send this email to Dana",
                                         "details": "Subject: Friday"}),
          ("tool", "computer", {"actions": [{"action": "left_click", "coordinate": [300, 300]}]}),
          done("Sent."))
    uia.element_at = lambda x, y, timeout=0.5: {"type": "Button", "name": "Send"}
    check("when Claude asks first, the approved click is not asked about twice",
          h.asked == [("Send this email to Dana", "Subject: Friday")]
          and h.computer.did == [("click", 1, [300, 300])]
          and "approved" in texts(h.client.results[0]))

    h = Harness()
    h.run("send it", ("tool", "computer", {"actions": [{"action": "key", "text": "ctrl+Return"}]}),
          done("Sent."))
    check("the app asks before Ctrl+Enter", len(h.asked) == 1 and "Ctrl+Enter" in h.asked[0][0]
          and h.computer.did == [("key", "ctrl+Return")])

    h = Harness()
    uia.focused_is_password = lambda timeout=0.6: True
    h.run("log me in", ("tool", "computer", {"actions": [{"action": "type", "text": "hunter2"}]}),
          done("Please type your password yourself."))
    result = h.client.results[0]
    check("a password box is never typed into",
          h.computer.did == [] and result["is_error"] and "password" in texts(result))
    uia.focused_is_password = lambda timeout=0.6: False

    # Two tool calls from one model turn must not interleave on the real keyboard.
    h = Harness()
    order: list[str] = []
    real_type = h.computer.type

    def slow_type(text):
        order.append(f"start {text}")
        time.sleep(0.15)
        order.append(f"end {text}")
        return real_type(text)

    h.computer.type = slow_type
    h.run("type both",
          ("together", [("computer", {"actions": [{"action": "type", "text": "one"}]}),
                        ("computer", {"actions": [{"action": "type", "text": "two"}]})]),
          done())
    check("simultaneous tool calls run one after another",
          order == ["start one", "end one", "start two", "end two"], str(order))
    h.agent.close()


def test_stopping() -> None:
    print("stopping")
    h = Harness()
    # A wait now ends once the screen is still; stand in a truly long action for it.
    h.agent.executor._smart_wait = lambda duration: h.computer.sleep(float(duration)) or "OK"
    stop = threading.Event()
    threading.Timer(0.8, stop.set).start()
    started = time.perf_counter()
    try:
        h.run("wait a long time",
              ("tool", "computer", {"actions": [{"action": "wait", "duration": 30},
                                                {"action": "type", "text": "never"}]}),
              ("say", "finished"), done("finished"), stop=stop)
        stopped = False
    except Stopped:
        stopped = True
    took = time.perf_counter() - started
    check("Esc during an action stops within a moment", stopped and took < 2.5, f"{took:.2f}s")
    check("Claude Code was told to stop, once", h.client.interrupts == 1)
    check("the steps after the stop did not run", h.computer.did == []
          and tools.NOT_EXECUTED in texts(h.client.results[0]))
    check("the session survives a stop", len(h.clients) == 1 and not h.client.closed)
    reply = h.run("carry on", done("OK."))
    check("the next request works and knows the last one was stopped",
          reply == "OK." and "The user stopped your previous task before it finished."
          in h.request_text())
    h.run("again", done("OK."))
    check("and that note is given only once", "stopped your previous task" not in h.request_text())

    # Stopped before Claude has answered at all.
    stop = threading.Event()
    stop.set()
    try:
        h.run("too late", done("never"), stop=stop)
        stopped = False
    except Stopped:
        stopped = True
    check("a request stopped before it starts is never sent", stopped and len(h.client.sent) == 3)
    h.scripts.clear()

    # Moving the mouse mid-task stops with the reason.
    def takeover(text):
        raise Stopped("you moved the mouse")

    h.computer.type = takeover
    try:
        h.run("type", ("tool", "computer", {"actions": [{"action": "type", "text": "x"}]}),
              done("typed"))
        reason = None
    except Stopped as err:
        reason = str(err)
    check("taking the mouse back stops with the reason", reason == "you moved the mouse")
    del h.computer.type

    # Claude Code ignores the request to stop: the session is abandoned and replaced.
    plan_agent.STOP_GRACE_SECONDS = 0.5
    stop = threading.Event()
    threading.Timer(0.2, stop.set).start()
    started = time.perf_counter()
    try:
        h.run("hang", ("deaf",), stop=stop)
        stopped = False
    except Stopped:
        stopped = True
    took = time.perf_counter() - started
    deaf = h.client
    check("a session that will not stop is abandoned", stopped and 0.6 < took < 3.0, f"{took:.2f}s")
    reply = h.run("fresh start", done("Hello again."))
    check("and replaced by a new one", reply == "Hello again." and len(h.clients) == 2
          and deaf.closed)
    plan_agent.STOP_GRACE_SECONDS = 8.0

    # interrupt() from the app, while nothing is running, does nothing.
    h.agent.interrupt()
    time.sleep(0.1)
    check("interrupting an idle session is harmless", h.client.interrupts == 0)
    h.agent.close()


def expect_error(h: Harness, *steps) -> AgentError:
    try:
        h.run("do it", *steps)
    except AgentError as err:
        return err
    raise AssertionError("FAILED: expected an error")


def test_errors() -> None:
    print("when things go wrong")
    h = Harness()
    account.remember(account.Status(signed_in=True, plan="Team"))
    expired = ("Failed to authenticate: this login reached its time limit and cannot be "
               "renewed. Run `claude auth login` to sign in again")
    err = expect_error(h, ("say", "", "authentication_failed"),
                       ("result", ResultMessage(expired, is_error=True)))
    check("an expired sign-in asks you to sign in again, and opens Settings",
          "sign-in needs renewing" in str(err) and err.needs_settings)
    check("the remembered sign-in state is dropped", account.cached() is None)
    h.run("after signing in", done("OK."))
    check("a new sign-in gets a new Claude Code process", len(h.clients) == 2 and h.clients[0].closed)
    err = expect_error(h, ("say", "", "authentication_failed"), ("result", ResultMessage(expired)))
    check("the same failure is caught even if Claude Code calls the turn a success",
          "sign-in needs renewing" in str(err))
    err = expect_error(h, ("result", ResultMessage("Not logged in · Please run /login",
                                                   is_error=True)))
    check("being signed out is recognised from the message alone",
          "sign-in needs renewing" in str(err) and err.needs_settings)

    tomorrow = int(time.time()) + 26 * 3600
    err = expect_error(h, ("limit", tomorrow), ("say", "", "rate_limit"),
                       ("result", ResultMessage("Claude usage limit reached.", is_error=True,
                                                status=429)))
    check("hitting the plan's limit is explained, with when it resets",
          "usage limit" in str(err) and "It resets at" in str(err) and " on " in str(err)
          and not err.needs_settings, str(err))
    err = expect_error(h, ("result", ResultMessage("", "error_max_turns", True)))
    check("running out of steps is explained",
          f"{h.settings.max_steps} steps" in str(err) and "keep going" in str(err))
    err = expect_error(h, ("say", "", "server_error"),
                       ("result", ResultMessage("API Error: 529 overloaded", is_error=True,
                                                status=529)))
    check("trouble at Claude's end is explained", "having trouble" in str(err))
    err = expect_error(h, ("say", "", "billing_error"),
                       ("result", ResultMessage("Billing issue", is_error=True, status=402)))
    check("a billing problem is explained", "billing" in str(err))
    err = expect_error(h, ("result", ResultMessage("The model claude-x is not available on your "
                                                   "plan", is_error=True, status=404)))
    check("an unavailable model points to Settings", "not available on your Claude plan"
          in str(err) and err.needs_settings)
    err = expect_error(h, ("result", ResultMessage("Something odd happened", is_error=True)))
    check("anything else is quoted briefly", "Something odd happened" in str(err))
    err = expect_error(h)
    check("silence from Claude Code is reported", "stopped answering" in str(err))

    before = len(h.clients)
    err = expect_error(h, ("raise", ConnectionError("pipe closed")))
    check("a crashed session is reported", "Lost the connection" in str(err) and h.client.closed)
    reply = h.run("again", done("Back."))
    check("and a new one is started for the next request",
          reply == "Back." and len(h.clients) == before + 1)
    check("failed requests are not counted as commands", h.agent.commands == 2)
    check("what would have been API cost is tracked across sessions", h.agent.spent == 0.0)
    h.run("cost", ("result", ResultMessage("Done.", cost=0.5)))
    h.agent.reset()
    h.run("cost", ("result", ResultMessage("Done.", cost=0.25)))
    check("the notional cost adds up across sessions", abs(h.agent.spent - 0.75) < 1e-9)
    h.agent.close()

    # Claude Code cannot be started at all.
    async def broken(agent, signature):
        raise AgentError("Claude Code could not start. The details are in the log.")

    agent = PlanAgent(Settings(), PretendComputer(), lambda a, d: True, connect=broken)
    try:
        agent.run("hello", threading.Event())
        message = ""
    except AgentError as error:
        message = str(error)
    check("a failed start is reported in plain words", "could not start" in message)
    agent.close()


def test_by_name() -> None:
    print("clicking by name, through Claude Code")
    h = Harness()
    real = (uia.snapshot, uia.reveal, uia.state, uia.activate, tools.user32.GetForegroundWindow)
    tools.user32.GetForegroundWindow = lambda: 4242
    m = h.computer._pick_monitor()      # (with no real active window: the pointer's display)

    def control(ref, kind, name, y, off=False, state=""):
        left, top = m.left + 100, m.top + y
        return {"ref": ref, "type": kind, "name": name, "value": "", "enabled": True,
                "focused": False, "offscreen": off, "state": state, "area": 4000,
                "rect": (left, top, left + 200, top + 20), "center": (left + 100, top + 10)}

    page = [control("e1", "CheckBox", "Brown Rice", 100, state="not checked"),
            control("e2", "CheckBox", "Corn", 5000, off=True, state="not checked"),
            control("e3", "Button", "Add to cart", 300)]
    clicked: list[tuple] = []
    uia.snapshot = lambda hwnd, include_text=False, timeout=2.0, whole_window=False: {
        "items": [dict(item) for item in page], "dialog": "Bowl"}
    uia.reveal = lambda ref, timeout=2.5: {"point": (m.left + 200, m.top + 110), "covered": False,
                                           "offscreen": False, "rect": (0, 0, 1, 1), "name": "",
                                           "type": ""}
    uia.state = lambda ref, timeout=0.6: "checked" if ref in ("e1", "e2") else ""
    uia.activate = lambda ref, timeout=2.0: ""
    h.computer.click_point = lambda sx, sy: clicked.append((sx, sy)) or "OK"
    try:
        h.run("a bowl with brown rice and corn",
              ("tool", "click_named", {"names": ["Brown Rice", "Corn", "Add to cart"]}),
              ("tool", "click_named", {"names": ["Corn", "Pickles", "Add to cart"]}),
              ("tool", "find", {"query": "rice"}),
              ("tool", "click_named", {"names": []}),
              ("tool", "click_named", {"names": "Corn"}),
              done("Added."))
        first, second, found, empty, not_a_list = h.client.results
        check("one call clicks them all and returns the report with the new screen",
              texts(first).startswith('Clicked CheckBox "Brown Rice" (now checked).\n'
                                      'Clicked CheckBox "Corn" (now checked).\n'
                                      'Clicked Button "Add to cart".')
              and len(images(first)) == 1 and not first["is_error"], texts(first))
        check("a missing name is reported, not raised, and the screen still comes back",
              'Found no control called "Pickles"' in texts(second)
              and 'Not attempted: "Add to cart"' in texts(second) and not second["is_error"]
              and len(images(second)) == 1 and len(clicked) == 4, texts(second))
        check("find answers in text alone", 'e1 CheckBox "Brown Rice" (not checked) at ['
              in texts(found) and not images(found), texts(found))
        check("an empty or malformed list of names is refused",
              empty["is_error"] and not_a_list["is_error"] and len(clicked) == 4)
        check("the screenshots sent this session are counted", h.agent._pictures == 3)
    finally:
        (uia.snapshot, uia.reveal, uia.state, uia.activate,
         tools.user32.GetForegroundWindow) = real
        h.agent.close()


def test_sessions() -> None:
    print("sessions")
    h = Harness(session_idle_seconds=1)
    h.agent.prewarm()
    deadline = time.monotonic() + 3
    while not h.clients and time.monotonic() < deadline:
        time.sleep(0.02)
    check("warming up starts Claude Code before the first request", len(h.clients) == 1
          and h.client.signature[:2] == ("haiku", "low"))
    h.run("open notepad", done("Notepad is open."))
    check("the first request uses the warmed-up session", len(h.clients) == 1)

    time.sleep(1.6)                                    # quiet for longer than the idle limit
    check("an idle session is replaced in the background, ready for the next request",
          len(h.clients) == 2 and h.clients[0].closed and not h.clients[1].sent)
    h.run("type hello", done("Typed."))
    check("the new session is told what happened earlier",
          len(h.clients) == 2 and "Earlier in this session" in h.request_text()
          and 'The user asked: "open notepad" -> Notepad is open.' in h.request_text())
    h.run("more", done("OK."))
    check("the recap is given once", "Earlier in this session" not in h.request_text())

    h.settings.session_idle_seconds = 270

    h.agent.reset()
    deadline = time.monotonic() + 3
    while len(h.clients) < 3 and time.monotonic() < deadline:
        time.sleep(0.02)
    h.run("who am i", done("OK."))
    check("New conversation starts clean, with no recap",
          len(h.clients) == 3 and h.clients[1].closed
          and "Earlier in this session" not in h.request_text())
    h.agent.close()
    check("closing ends Claude Code", h.client.closed)
    h.agent.prewarm()
    time.sleep(0.2)
    check("nothing restarts after closing", len(h.clients) == 3)

    # A request that leaves the session full of screenshots: it is swapped for a fresh
    # one soon after the request ends, so the next request is not slowed by it.
    plan_agent.SWAP_AFTER_SECONDS = 0.3
    h = Harness()
    look = ("tool", "computer", {"actions": [{"action": "mouse_move", "coordinate": [50, 50]}]})
    h.run("a long task", *([look] * 9), done("Finished the long task."))
    check("a long task stays in one session while it runs",
          len(h.clients) == 1 and h.agent._pictures == 10)
    time.sleep(0.9)
    check("then the large session is replaced in the background",
          len(h.clients) == 2 and h.clients[0].closed and h.agent._pictures == 0)
    h.run("and now this", done("OK."))
    check("and the next request starts in the fresh one, with a recap",
          len(h.clients) == 2 and 'The user asked: "a long task" -> Finished the long task.'
          in h.request_text())
    h.run("small", done("OK."))
    time.sleep(0.6)
    check("a small session is left alone", len(h.clients) == 2)
    plan_agent.SWAP_AFTER_SECONDS = 2.5
    h.agent.close()


def test_setup() -> None:
    print("what Claude Code is given")
    names = [name for name, _description, _schema in TOOL_SPECS]
    check("fifteen tools: the computer and fourteen helpers, none that opens pre-filled links",
          names == ["computer", "open_app", "find_files", "open_path", "list_windows", "focus_window",
                    "press", "set_text", "click_named", "find", "paste_text", "draw_strokes", "read_ui",
                    "switch_display", "confirm_with_user"])
    check("and one more for the quick model: handing careful work over",
          [name for name, _d, _s in tool_specs(True)] == names + ["hand_over"]
          and "hand_over" in PLAN_PROMPT and "hand_over" not in PLAN_DEEP_PROMPT
          and "Careful work" in PLAN_DEEP_PROMPT and "[[" not in PLAN_DEEP_PROMPT)
    check("only those tools are allowed", ALLOWED_TOOLS == [f"mcp__pc__{name}" for name in names])
    for name, description, schema in TOOL_SPECS:
        jsonschema.Draft202012Validator.check_schema(schema)
        check(f"{name} has a description and a well-formed schema",
              len(description) > 30 and schema["type"] == "object" and "properties" in schema)
    actions = SCHEMAS["computer"]["properties"]["actions"]["items"]["properties"]["action"]["enum"]
    check("every computer action is offered", actions == list(Computer.MEMBERS))
    check("the prompt explains batching and keeps the safety rules",
          "[[" not in PLAN_PROMPT and "single call" in PLAN_PROMPT
          and "confirm_with_user" in PLAN_PROMPT and "password" in PLAN_PROMPT.lower())
    check("the engine follows the connection setting",
          make_agent(Settings(connection="plan"), PretendComputer(), lambda a, d: True).kind
          == "plan"
          and make_agent(Settings(connection="api"), PretendComputer(), lambda a, d: True).kind
          == "api")
    saved = Settings(connection="carrier pigeon", theme="neon")
    saved.validate()
    check("unknown settings fall back to the plan and the system look",
          saved.connection == "plan" and saved.theme == "system")


def test_routing() -> None:
    print("one model for everything on a plan")
    h = Harness()
    h.run("open chrome", done("Chrome is open."))
    h.run("summarize this page", done("It says hi."))
    check("the measured fastest on a plan (Haiku 5.5, effort low), one session",
          len(h.clients) == 1 and h.client.signature == ("haiku", "low", False, True),
          str(h.client.signature))
    h.agent.close()

    print("careful work on a plan")
    h = Harness()
    h.run("write a python function that parses a csv file", done("Written."))
    check("code goes to the most capable model a plan offers, at high effort",
          h.client.signature == ("opus", "high", True, False), str(h.client.signature))
    check("which cannot hand over again", "hand_over" not in h.client.tools
          and "paste_text" in h.client.tools and "draw_strokes" in h.client.tools)
    h.run("now add a docstring", done("Added."))
    check("what is said next stays with it, in the same session", len(h.clients) == 1)
    h.run("open chrome", done("Chrome is open."))
    check("plain navigation goes back to the quick model",
          len(h.clients) == 2 and h.client.signature == ("haiku", "low", False, True)
          and "parses a csv file" in h.request_text())
    h.agent.close()

    h = Harness()
    h.scripts.append([("tool", "open_app", {"name": "Notepad"}),
                      ("tool", "hand_over", {"reason": "write the poem"}), done("Over to it.")])
    reply = h.run("put something nice in notepad for my mum",
                  ("tool", "paste_text", {"text": "A poem."}), done("It is in Notepad."))
    check("the quick model can hand a request over to the careful one",
          reply == "It is in Notepad." and len(h.clients) == 2
          and h.clients[0].signature == ("haiku", "low", False, True)
          and h.client.signature == ("opus", "high", True, False), str(h.client.signature))
    check("which is told the request again, and that it was passed on",
          "for my mum" in h.request_text() and "passed it to you" in h.request_text(),
          h.request_text()[-300:])
    check("and pastes its work in", ("paste", "A poem.") in h.computer.did, str(h.computer.did))
    h.agent.close()

    h = Harness()
    h.run("draw a detailed picture of a cat", done("Drawn."))
    check("a plan has no fast mode, so drawings use its one careful engine",
          h.client.signature == ("opus", "high", True, False), str(h.client.signature))
    h.agent.close()

    h = Harness(deep_work=False)
    h.run("write a python function that parses a csv file", done("Written."))
    check("switched off, everything stays on the quick model, with no hand-over",
          h.client.signature == ("haiku", "low", False, False)
          and "hand_over" not in h.client.tools)
    h.agent.close()


def test_account() -> None:
    print("sign-in")

    def status(**fields) -> account.Status:
        return account.parse_status(json.dumps(fields))

    s = status(loggedIn=True, authMethod="claude.ai", subscriptionType="team", email="a@b.org")
    check("a plan sign-in is recognised", s.signed_in and s.plan == "Team"
          and s.summary == "Signed in · Claude Team plan")
    check("signed out is recognised", not status(loggedIn=False, authMethod="none").signed_in
          and status(loggedIn=False).summary == "Not signed in")
    s = status(loggedIn=True, authMethod="claude.ai", loginExpiresAt="2020-01-01T00:00:00Z")
    check("an expired sign-in does not count", not s.signed_in and "expired" in s.summary)
    s = status(loggedIn=True, authMethod="claude.ai", loginExpiresAt="2999-01-01T00:00:00Z")
    check("a sign-in with time left counts", s.signed_in)
    s = status(loggedIn=True, authMethod="api_key")
    check("an API key inside Claude Code is not mistaken for a plan", not s.signed_in
          and "API key" in s.summary)
    check("unreadable output is handled", not account.parse_status("oops").signed_in
          and not account.parse_status("[1]").signed_in)

    cli = account.cli_path()
    check("Claude Code is installed with the SDK", cli is not None and cli.is_file())
    line = account.sign_in_command(cli, "--version", keep_open=False)
    out = subprocess.run(line, capture_output=True, text=True, timeout=60,
                         creationflags=subprocess.CREATE_NO_WINDOW)
    check("the sign-in window's command line reaches Claude Code",
          out.returncode == 0 and "Claude Code" in out.stdout, out.stdout + out.stderr)
    check("and it waits for a key afterwards, so the outcome can be read",
          account.sign_in_command(cli, "auth", "login").endswith('auth login & echo. & pause"'))

    # Console hiding applies to Claude Code only.
    seen: list[tuple[str, int]] = []
    real_init = subprocess.Popen.__init__

    def spy(self, args, *rest, **kwargs):
        program = args if isinstance(args, str) else args[0]
        seen.append((os.path.basename(str(program)), kwargs.get("creationflags") or 0))
        raise OSError("not started in this test")

    subprocess.Popen.__init__ = spy
    try:
        account.hide_console()
        account.hide_console()                         # asking twice must not double up
        for args, flags in (([str(cli), "x"], 0), (["explorer.exe", "x"], 0),
                            ([str(cli), "x"], subprocess.CREATE_NEW_CONSOLE)):
            try:
                subprocess.Popen(args, creationflags=flags)
            except OSError:
                pass
    finally:
        subprocess.Popen.__init__ = real_init
        subprocess.Popen._voicepilot = False
    check("Claude Code is started without a console window",
          seen[0] == ("claude.exe", subprocess.CREATE_NO_WINDOW))
    check("other programs are started as usual", seen[1] == ("explorer.exe", 0))
    check("the sign-in window is still allowed to show",
          seen[2] == ("claude.exe", subprocess.CREATE_NEW_CONSOLE))


def test_environment() -> None:
    print("environment")
    code = ("import os, sys; sys.path.insert(0, '.'); from voicepilot import config; "
            "config.isolate_environment(); import json; "
            "print(json.dumps({'env': sorted(k for k in os.environ if 'CLAUDE' in k or "
            "'ANTHROPIC' in k), 'kept': sorted(config.env_credentials()), "
            "'has': config.has_api_credentials()}))")

    def child(**extra) -> dict:
        env = {k: v for k, v in os.environ.items() if "CLAUDE" not in k and "ANTHROPIC" not in k}
        env.update(extra)
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             env=env, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW,
                             cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        return json.loads(out.stdout)

    plain = child(CLAUDE_CONFIG_DIR="C:/somewhere", ANTHROPIC_BASE_URL="https://corp.example")
    check("a normal start keeps the user's own Claude settings",
          plain["env"] == ["ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR"])
    keyed = child(ANTHROPIC_API_KEY="sk-ant-test-not-real")
    check("an API key in the environment cannot override a plan sign-in",
          keyed["env"] == [] and keyed["kept"] == ["ANTHROPIC_API_KEY"] and keyed["has"])
    nested = child(CLAUDECODE="1", CLAUDE_CODE_ENTRYPOINT="x", CLAUDE_CODE_SESSION_ID="y",
                   ANTHROPIC_BASE_URL="http://127.0.0.1:1", CLAUDE_AGENT_SDK_VERSION="0",
                   CLAUDE_PID="7", CLAUDE_CONFIG_DIR="C:/somewhere")
    check("started from inside another Claude Code session, its private settings are dropped",
          nested["env"] == ["CLAUDE_CONFIG_DIR"], str(nested["env"]))


def test_real_claude_code() -> None:
    print("the real Claude Code (no request is sent, so no plan usage)")
    account.hide_console()
    agent = PlanAgent(Settings(), PretendComputer(), lambda a, d: False)
    started = time.perf_counter()
    client = agent._submit(agent._prepare()).result(timeout=120)
    print(f"      started in {time.perf_counter() - started:.1f}s")
    servers: list[dict] = []
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        servers = agent._submit(client.get_mcp_status()).result(timeout=30)["mcpServers"]
        if servers and servers[0].get("status") != "pending":
            break
        time.sleep(0.5)
    check("it starts, and connects to Voice Pilot's tools",
          len(servers) == 1 and servers[0]["name"] == "pc" and servers[0]["status"] == "connected",
          str(servers)[:300])
    check("it sees exactly its sixteen tools",
          [tool["name"] for tool in servers[0]["tools"]]
          == [name for name, _d, _s in tool_specs(True)])
    info = agent._submit(client.get_server_info()).result(timeout=30) or {}
    check("anything not on the list is refused rather than asked about",
          info.get("current_permission_mode") == "dontAsk", str(info.get("current_permission_mode")))
    print(f"      Claude Code {info.get('claude_code_version')}")
    agent.close()
    check("it shuts down when asked", agent._client is None)


if __name__ == "__main__":
    real = (winapps.open_url, winapps.open_app, winapps.focus_window, winapps.describe_windows,
            uia.focused_is_password, uia.element_at)
    try:
        test_setup()
        test_requests()
        test_tool_input()
        test_guards()
        test_by_name()
        test_stopping()
        test_errors()
        test_sessions()
        test_routing()
        test_account()
        test_environment()
    finally:
        (winapps.open_url, winapps.open_app, winapps.focus_window, winapps.describe_windows,
         uia.focused_is_password, uia.element_at) = real
    test_real_claude_code()
    print(f"\nALL PASSED ({passed} checks)")
