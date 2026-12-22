"""Exercise the Claude loop against a scripted fake API. No network, no real input.

The real Anthropic SDK is used end to end (request serialisation, SSE parsing,
message accumulation); only the HTTP transport is replaced, and mouse/keyboard
actions are recorded instead of performed. Run:

    .venv\\Scripts\\python.exe tests\\test_agent.py
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import anthropic
import httpx2

from voicepilot import tools, uia, winapps
from voicepilot import agent as agent_module
from voicepilot import router, strokes, turnlog
from voicepilot.agent import DEEP_PROMPT, PLAIN_PROMPT, SYSTEM_PROMPT, Agent, AgentError
from voicepilot import computer as computer_module
from voicepilot.computer import Computer, Stopped, ensure_dpi_aware, parse_combo
from voicepilot.config import Settings

ensure_dpi_aware()
# A request that cannot get through is normally tried again for a minute and a half.
# Here a failure is to be seen at once, except in the checks of the trying-again itself.
agent_module.RECONNECT_SECONDS = 0.0
# The timing log these runs write goes to a folder of their own.
turnlog.PATH = pathlib.Path(tempfile.mkdtemp(prefix="vp-test-")) / "turns.jsonl"


# --------------------------------------------------------------- fake server

def sse(blocks: list[dict], stop_reason: str = "tool_use", stop_details: dict | None = None,
        cached: int = 5000) -> bytes:
    """One streamed reply. ``cached``: how much conversation the server says it read."""
    events: list[dict] = [{
        "type": "message_start",
        "message": {"id": "msg_test", "type": "message", "role": "assistant",
                    "model": "claude-opus-5-5", "content": [], "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1200, "output_tokens": 1,
                              "cache_creation_input_tokens": 300,
                              "cache_read_input_tokens": cached}},
    }]
    for index, block in enumerate(blocks):
        kind = block["type"]
        if kind == "thinking":
            start = {"type": "thinking", "thinking": "", "signature": ""}
            deltas = [{"type": "signature_delta", "signature": block["signature"]}]
        elif kind == "text":
            start = {"type": "text", "text": ""}
            half = len(block["text"]) // 2
            deltas = [{"type": "text_delta", "text": block["text"][:half]},
                      {"type": "text_delta", "text": block["text"][half:]}]
        else:
            start = {k: v for k, v in block.items() if k != "input"}
            start["input"] = {}
            raw = block.get("raw") or json.dumps(block["input"])
            start.pop("raw", None)
            half = len(raw) // 2
            deltas = [{"type": "input_json_delta", "partial_json": raw[:half]},
                      {"type": "input_json_delta", "partial_json": raw[half:]}]
        events.append({"type": "content_block_start", "index": index, "content_block": start})
        events += [{"type": "content_block_delta", "index": index, "delta": d} for d in deltas]
        events.append({"type": "content_block_stop", "index": index})
    delta: dict = {"stop_reason": stop_reason, "stop_sequence": None}
    if stop_details:
        delta["stop_details"] = stop_details
    events.append({"type": "message_delta", "delta": delta, "usage": {"output_tokens": 40}})
    events.append({"type": "message_stop"})
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def member(call_id: str, tool: str, /, **inp) -> dict:
    return {"type": "tool_use", "id": call_id, "name": tool, "toolset_name": "computer",
            "input": inp}


def custom(call_id: str, tool: str, /, **inp) -> dict:
    return {"type": "tool_use", "id": call_id, "name": tool, "input": inp}


class FakeAPI:
    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.requests: list[dict] = []
        self.headers: list[dict] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        self.headers.append(dict(request.headers))
        step = self.script.pop(0)
        if callable(step):
            step = step(self.requests[-1])
        if isinstance(step, tuple):
            status, body = step
            return httpx2.Response(status, json=body, request=request)
        return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                               content=step, request=request)

    def client(self) -> anthropic.Anthropic:
        return anthropic.Anthropic(api_key="test-key", max_retries=0,
                                   http_client=httpx2.Client(
                                       transport=httpx2.MockTransport(self.handler)))


class DryComputer(Computer):
    """Sees the real screen but only records what it would have done to it."""

    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.did: list[tuple] = []
        self.stop_on_type = False

    def _click(self, down, up, count, coordinate, text):
        if coordinate is not None:
            self.to_screen(coordinate)
        self.did.append(("click", count, coordinate))
        return "OK"

    def mouse_move(self, coordinate):
        self.to_screen(coordinate)
        self.did.append(("move", coordinate))
        return "OK"

    def type(self, text):
        if self.stop_on_type:
            self.stop_event.set()
            raise Stopped()
        self.did.append(("type", text))
        return "OK"

    def key(self, text, repeat=1):
        for part in text.split():
            parse_combo(part)
        self.did.append(("key", text))
        return "OK"

    def scroll(self, scroll_direction, scroll_amount, coordinate=None, text=None):
        self.did.append(("scroll", scroll_direction, scroll_amount))
        return "OK"

    def paste_text(self, text):
        self.did.append(("paste", text))
        return "OK"

    def draw_paths(self, paths):
        self.did.append(("draw", [len(path) for path in paths]))
        self.drawn = paths
        return "OK"

    def release_all(self):
        pass


class Harness:
    def __init__(self, script, **settings) -> None:
        self.api = FakeAPI(script)
        self.settings = Settings(**settings)
        self.computer = DryComputer()
        self.asked: list[tuple[str, str]] = []
        self.answer = True
        self.status: list[str] = []
        self.opened: list[tuple] = []
        self.agent = Agent(self.settings, self.computer, self._confirm, self.status.append,
                           client=self.api.client())
        self.agent.executor.list_controls = False      # the controls list has its own test
        self.agent.executor.watch_pages = False        # nor is the real browser watched
        self.agent.executor.bind_actions = False       # nor the real windows (own test)
        self.agent._front = lambda: (1, "A window")    # ... nor which window is in front
        winapps.open_url = lambda url, browser=None: (self.opened.append(("url", url, browser))
                                                       or f"Opened {url}.")
        winapps.open_app = lambda name, new_instance=False: (self.opened.append(("app", name))
                                                             or f"Started {name}.")
        winapps.focus_window = lambda title: f"Switched to {title!r}."
        uia.focused_is_password = lambda timeout=0.6: False
        uia.element_at = lambda x, y, timeout=0.5: None

    def _confirm(self, action: str, details: str) -> bool:
        self.asked.append((action, details))
        return self.answer

    def run(self, text: str, typed: bool = False, partial: bool = False) -> str:
        return self.agent.run(text, threading.Event(), typed, partial=partial)


def tool_results(request: dict) -> list[dict]:
    last = request["messages"][-1]
    assert last["role"] == "user"
    return [b for b in last["content"] if b["type"] == "tool_result"]


def has_image(result: dict) -> bool:
    return isinstance(result["content"], list) and any(b["type"] == "image" for b in result["content"])


passed = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if not condition:
        raise AssertionError(f"FAILED: {name} {detail}")
    passed += 1
    print(f"  ok  {name}")


# -------------------------------------------------------------------- scenarios

def test_happy_path() -> None:
    print("multi-step request")
    h = Harness([
        sse([{"type": "thinking", "signature": "sig-one"},
             custom("toolu_1", "open_app", name="Chrome")]),
        sse([member("toolu_2", "left_click", coordinate=[400, 300]),
             member("toolu_3", "type", text="Hi Dana,\nSee you Friday."),
             member("toolu_4", "key", text="Tab")]),
        sse([{"type": "text", "text": "Your draft to Dana is ready in Gmail."}], "end_turn"),
    ])
    started = time.perf_counter()
    reply = h.run("draft an email saying see you friday")
    elapsed = time.perf_counter() - started
    r1, r2, r3 = h.api.requests
    check("reply returned", reply == "Your draft to Dana is ready in Gmail.", reply)
    check("three requests", len(h.api.requests) == 3)
    check("app opened", h.opened == [("app", "Chrome")], str(h.opened))
    check("actions ran in order", h.computer.did == [
        ("click", 1, [400, 300]), ("type", "Hi Dana,\nSee you Friday."), ("key", "Tab")],
          str(h.computer.did))

    check("model and effort", r1["model"] == "claude-opus-5-5"
          and r1["output_config"] == {"effort": "low"})
    check("no thinking or sampling params", not ({"thinking", "temperature", "top_p", "tool_choice"} & set(r1)))
    check("system prompt constant, and cached on its own for the next session",
          r1["system"] == r2["system"] == r3["system"]
          == [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}])
    check("tools constant", r1["tools"] == r2["tools"] == r3["tools"])
    check("toolset entry has only a type", r1["tools"][0] == {"type": "computer_toolset_20260801"})
    check("custom tools stream eagerly", all(t.get("eager_input_streaming") is True
                                             for t in r1["tools"][1:]) and len(r1["tools"]) == 16)
    check("clicking by name and searching the page are offered",
          {"click_named", "find"} <= {t.get("name") for t in r1["tools"]}
          and "click_named" in SYSTEM_PROMPT and "Never scroll to look for a control"
          in SYSTEM_PROMPT)
    check("no tool opens pre-filled links", all(t.get("name") != "open_url" for t in r1["tools"]))
    check("prompt says to click and type, not use pre-filled links",
          "Never build a link with the content already filled in" in SYSTEM_PROMPT
          and "view=cm" not in SYSTEM_PROMPT and "mailto:ADDRESS" not in SYSTEM_PROMPT)
    check("auto caching on", r1["cache_control"] == {"type": "ephemeral"})
    check("fallbacks on", r1["fallbacks"] == "default"
          and "server-side-fallback-2026-07-01" in h.api.headers[0].get("anthropic-beta", ""))
    check("streaming", r1["stream"] is True and r1["max_tokens"] == 16000)

    first = r1["messages"][0]["content"]
    check("first turn: text then screenshot", [b["type"] for b in first] == ["text", "image"])
    check("request wrapped in tags", "<voice_request>\ndraft an email saying see you friday\n"
          "</voice_request>" in first[0]["text"] and "<context>" in first[0]["text"])
    check("screenshot is jpeg base64", first[1]["source"]["media_type"] == "image/jpeg"
          and len(first[1]["source"]["data"]) > 1000)

    check("history is append-only (2)", r2["messages"][:1] == r1["messages"])
    check("history is append-only (3)", r3["messages"][:3] == r2["messages"])
    echoed = r2["messages"][1]["content"]
    check("thinking block returned unchanged", echoed[0]["type"] == "thinking"
          and echoed[0]["signature"] == "sig-one", str(echoed[0]))
    check("tool call returned unchanged", echoed[1]["type"] == "tool_use"
          and echoed[1]["id"] == "toolu_1" and echoed[1]["input"] == {"name": "Chrome"})

    (res1,) = tool_results(r2)
    check("custom result has no toolset_name", "toolset_name" not in res1 and "is_error" not in res1)
    check("screenshot attached after open_app", has_image(res1))
    res = tool_results(r3)
    check("one result per call", [r["tool_use_id"] for r in res] == ["toolu_2", "toolu_3", "toolu_4"])
    check("member results echo the toolset", all(r["toolset_name"] == "computer" for r in res))
    check("screenshot only on the last result", [has_image(r) for r in res] == [False, False, True])
    echoed2 = r3["messages"][3]["content"]
    check("member calls keep toolset_name on replay",
          all(b.get("toolset_name") == "computer" for b in echoed2), str(echoed2))
    check("status captions", h.status[:3] == ["Thinking", "Opening Chrome", "Thinking"],
          str(h.status))
    print(f"      (3 steps with 2 settle waits took {elapsed:.1f}s; about ${h.agent.spent:.3f})")


def test_failure_stops_batch() -> None:
    print("a failed action stops the rest of the turn")
    h = Harness([
        sse([member("toolu_1", "left_click", coordinate=[99999, 5]),
             member("toolu_2", "type", text="never typed"),
             custom("toolu_3", "open_app", name="notepad")]),
        sse([{"type": "text", "text": "That spot is off screen."}], "end_turn"),
    ])
    h.run("click over there")
    res = tool_results(h.api.requests[1])
    check("first is the error", res[0]["is_error"] is True and "outside" in res[0]["content"])
    check("rest not executed, exact wording",
          all(r["is_error"] is True and r["content"] == tools.NOT_EXECUTED for r in res[1:]))
    check("skipped custom call has no toolset_name", "toolset_name" not in res[2]
          and res[1]["toolset_name"] == "computer")
    check("nothing was done", h.computer.did == [] and h.opened == [])
    check("no screenshot on failure", not any(has_image(r) for r in res))


def test_stop_midway_then_continue() -> None:
    print("stopping part-way keeps the conversation usable")
    _stop_midway(stream=False)
    # With actions streamed, the typing starts while the reply is still arriving, so
    # stopping cuts that reply off: it cannot be kept, but the next request is told.
    h = Harness([
        sse([member("toolu_1", "left_click", coordinate=[50, 50]),
             member("toolu_2", "type", text="half"),
             member("toolu_3", "key", text="Return")]),
        sse([{"type": "text", "text": "Okay, picking up from there."}], "end_turn"),
    ])
    h.computer.stop_on_type = True
    try:
        h.run("type something")
        raise AssertionError("expected Stopped")
    except Stopped:
        pass
    check("streamed: click ran, later calls did not", h.computer.did == [("click", 1, [50, 50])])
    check("streamed: the cut-off turn is not kept", h.agent.messages == [])
    h.computer.stop_on_type = False
    reply = h.run("carry on")
    r2 = h.api.requests[1]
    check("streamed: the next request goes through", reply == "Okay, picking up from there."
          and [m["role"] for m in r2["messages"]] == ["user"])
    check("streamed: and is told the last one was stopped part-way",
          "stopped your previous task" in r2["messages"][0]["content"][0]["text"])


def _stop_midway(stream: bool) -> None:
    h = Harness([
        sse([member("toolu_1", "left_click", coordinate=[50, 50]),
             member("toolu_2", "type", text="half"),
             member("toolu_3", "key", text="Return")]),
        sse([{"type": "text", "text": "Okay, picking up from there."}], "end_turn"),
    ])
    h.agent.stream_actions = stream
    h.computer.stop_on_type = True
    try:
        h.run("type something")
        raise AssertionError("expected Stopped")
    except Stopped:
        pass
    check("click ran, later calls did not", h.computer.did == [("click", 1, [50, 50])])
    check("history ends with complete results", h.agent.messages[-1]["role"] == "user"
          and len([b for b in h.agent.messages[-1]["content"] if b["type"] == "tool_result"]) == 3)
    h.computer.stop_on_type = False
    reply = h.run("carry on")
    r2 = h.api.requests[1]
    check("second request accepted", reply == "Okay, picking up from there.")
    check("roles alternate", [m["role"] for m in r2["messages"]] == ["user", "assistant", "user"])
    tail = r2["messages"][-1]["content"]
    check("results first, then the new request",
          [b["type"] for b in tail] == ["tool_result"] * 3 + ["text", "image"])
    check("results marked", tail[0].get("is_error") is None and tail[1]["is_error"] is True
          and tail[2]["content"] == tools.NOT_EXECUTED)
    check("model told about the interruption",
          "stopped your previous task" in tail[3]["text"] and "carry on" in tail[3]["text"])


def test_errors_roll_back() -> None:
    print("API errors are explained and leave no half-made request behind")
    bad_key = (401, {"type": "error", "error": {"type": "authentication_error",
                                                "message": "invalid x-api-key"}})
    h = Harness([bad_key, sse([{"type": "text", "text": "Hello."}], "end_turn")])
    try:
        h.run("hello")
        raise AssertionError("expected AgentError")
    except AgentError as err:
        check("bad key explained", "not accepted" in str(err) and err.needs_settings, str(err))
    check("request rolled back", h.agent.messages == [])
    check("works afterwards", h.run("hello again") == "Hello."
          and len(h.api.requests[1]["messages"]) == 1)

    no_credit = (400, {"type": "error", "error": {
        "type": "invalid_request_error",
        "message": "Your credit balance is too low to access the Anthropic API."}})
    h = Harness([no_credit])
    try:
        h.run("hello")
        raise AssertionError("expected AgentError")
    except AgentError as err:
        check("no credit explained", "out of credit" in str(err), str(err))

    overloaded = (529, {"type": "error", "error": {"type": "overloaded_error",
                                                   "message": "Overloaded"}})
    h = Harness([overloaded])
    try:
        h.run("hello")
        raise AssertionError("expected AgentError")
    except AgentError as err:
        check("overload explained", "trouble right now" in str(err), str(err))


def test_downgrade() -> None:
    print("an unsupported optional feature is dropped and the request retried")
    reject = (400, {"type": "error", "error": {"type": "invalid_request_error",
                                               "message": "fallbacks: not supported for this model"}})
    h = Harness([reject, sse([{"type": "text", "text": "Hi."}], "end_turn")])
    check("retried and answered", h.run("hi") == "Hi.")
    check("second attempt has no fallbacks", "fallbacks" not in h.api.requests[1]
          and "server-side-fallback" not in h.api.headers[1].get("anthropic-beta", ""))
    check("everything else unchanged", h.api.requests[1]["messages"] == h.api.requests[0]["messages"]
          and h.api.requests[1]["tools"] == h.api.requests[0]["tools"])


def test_refusal_and_truncation() -> None:
    print("refusals and cut-off replies never run tools")
    h = Harness([sse([member("toolu_1", "type", text="partial")], "refusal",
                     {"type": "refusal", "category": "cyber", "explanation": None})])
    try:
        h.run("do something odd")
        raise AssertionError("expected AgentError")
    except AgentError as err:
        check("refusal reported", "declined" in str(err))
    check("refused turn not executed or kept", h.computer.did == [] and h.agent.messages == [])

    h = Harness([sse([member("toolu_1", "type", text="cut")], "max_tokens")])
    try:
        h.run("write a lot")
        raise AssertionError("expected AgentError")
    except AgentError as err:
        check("truncation reported", "cut off" in str(err))
    check("truncated call not executed", h.computer.did == [] and h.agent.messages == [])


def test_guards() -> None:
    print("safety guards")
    # The model asks first; approval covers the click on Send without a second prompt.
    h = Harness([
        sse([custom("toolu_1", "confirm_with_user", action="Send this email to Dana",
                    details="Subject: Friday")]),
        sse([member("toolu_2", "left_click", coordinate=[300, 300])]),
        sse([{"type": "text", "text": "Sent."}], "end_turn"),
    ])
    uia.element_at = lambda x, y, timeout=0.5: {"type": "Button", "name": "Send"}
    h.run("send it")
    check("asked once, by the model", h.asked == [("Send this email to Dana", "Subject: Friday")])
    check("approved click went ahead", h.computer.did == [("click", 1, [300, 300])])
    check("approval text", tool_results(h.api.requests[1])[0]["content"] == "The user approved. Go ahead.")
    check("no screenshot after a prompt alone", not has_image(tool_results(h.api.requests[1])[0]))

    # The model does not ask: the app asks itself before a click on "Send".
    h = Harness([
        sse([member("toolu_1", "left_click", coordinate=[300, 300]),
             member("toolu_2", "key", text="Return")]),
        sse([{"type": "text", "text": "I left it unsent."}], "end_turn"),
    ])
    uia.element_at = lambda x, y, timeout=0.5: {"type": "Button", "name": "Send (Ctrl-Enter)"}
    h.answer = False
    h.run("send it")
    res = tool_results(h.api.requests[1])
    check("app asked before the risky click", len(h.asked) == 1 and "Send" in h.asked[0][0])
    check("declined click not performed", h.computer.did == [] and res[0]["is_error"] is True
          and "declined" in res[0]["content"] and res[1]["content"] == tools.NOT_EXECUTED)

    # Send shortcut without asking.
    h = Harness([sse([member("toolu_1", "key", text="ctrl+Return")]),
                 sse([{"type": "text", "text": "Sent."}], "end_turn")])
    h.run("send it")
    check("app asked before Ctrl+Enter", len(h.asked) == 1 and "Ctrl+Enter" in h.asked[0][0]
          and h.computer.did == [("key", "ctrl+Return")])

    # Password boxes are never typed into.
    h = Harness([sse([member("toolu_1", "type", text="hunter2")]),
                 sse([{"type": "text", "text": "Please type your password yourself."}], "end_turn")])
    uia.focused_is_password = lambda timeout=0.6: True
    h.run("log me in")
    res = tool_results(h.api.requests[1])
    check("password box refused", h.computer.did == [] and res[0]["is_error"] is True
          and "password" in res[0]["content"])

    # Malformed input to a custom tool is reported, not run.
    h = Harness([sse([custom("toolu_1", "open_app", name=5)]),
                 sse([{"type": "text", "text": "Sorry."}], "end_turn")])
    h.run("open it")
    res = tool_results(h.api.requests[1])
    check("invalid input reported as INVALID_JSON", res[0]["is_error"] is True
          and "INVALID_JSON" in res[0]["content"] and h.opened == [])


def test_session_reset() -> None:
    print("an idle session restarts with a recap")
    h = Harness([sse([{"type": "text", "text": "Chrome is open."}], "end_turn"),
                 sse([{"type": "text", "text": "Gmail is open."}], "end_turn"),
                 sse([{"type": "text", "text": "Done."}], "end_turn")])
    h.run("open chrome")
    h.run("now go to gmail")
    check("same session grows", len(h.api.requests[1]["messages"]) == 3)
    h.agent._last_activity -= 10_000
    h.run("close it")
    r3 = h.api.requests[2]
    check("fresh session after idling", len(r3["messages"]) == 1)
    text = r3["messages"][0]["content"][0]["text"]
    check("recap carried over", 'The user asked: "open chrome" -> Chrome is open.' in text
          and "now go to gmail" in text, text)
    h.agent.reset()
    check("new conversation clears everything", h.agent.messages == [] and h.agent._exchanges == [])


def test_small_conversations() -> None:
    print("conversations are kept small")
    # A request that left the session large: the next one starts afresh with a recap.
    h = Harness([sse([{"type": "text", "text": "Chrome is open."}], "end_turn", cached=4000),
                 sse([{"type": "text", "text": "Gmail is open."}], "end_turn", cached=45_000),
                 sse([{"type": "text", "text": "Done."}], "end_turn", cached=3000)])
    h.run("open chrome")
    h.run("now go to gmail")
    check("a small session carries on", len(h.api.requests[1]["messages"]) == 3)
    h.run("close it")
    r3 = h.api.requests[2]
    text = r3["messages"][0]["content"][0]["text"]
    check("a large one is replaced at the next request, with a recap",
          len(r3["messages"]) == 1 and 'The user asked: "now go to gmail" -> Gmail is open.'
          in text and "close it" in text, text[:300])

    # A long task: part-way through, the conversation restarts from a list of steps.
    h = Harness([
        sse([{"type": "text", "text": "Opening it."},
             member("toolu_1", "left_click", coordinate=[400, 300])], cached=4000),
        sse([member("toolu_2", "type", text="hello"),
             member("toolu_3", "left_click", coordinate=[99999, 5])], cached=70_000),
        sse([member("toolu_4", "key", text="Tab")], cached=3000),
        sse([{"type": "text", "text": "All done."}], "end_turn", cached=6000)])
    h.agent._exchanges.append(("open the form", "The form is open."))
    h.agent.executor.post_update("<voice_request_update>\nfill in the form and add my name"
                                 "\n</voice_request_update>")
    reply = h.run("fill in the form")
    r2, r3, r4 = h.api.requests[1:4]
    check("the task still finishes", reply == "All done." and h.computer.did == [
        ("click", 1, [400, 300]), ("type", "hello"), ("key", "Tab")], str(h.computer.did))
    check("below the limit the conversation only grows", len(r2["messages"]) == 3)
    check("above it, the next step starts a new conversation", len(r3["messages"]) == 1
          and r3["messages"][0]["role"] == "user")
    first = r3["messages"][0]["content"]
    text = first[0]["text"]
    check("it restates the request and what the user said since",
          "<voice_request>\nfill in the form\n</voice_request>" in text
          and "fill in the form and add my name" in text, text[:400])
    check("it lists the steps already done, with how each went",
          "1. You said: Opening it." in text and '2. left_click {"coordinate": [400, 300]} -> OK'
          in text and '3. type {"text": "hello"} -> OK' in text
          and "4. left_click" in text and "FAILED" in text.split("4. left_click")[1]
          and "do not repeat them" in text, text[-700:])
    check("it carries the earlier requests as a recap",
          'The user asked: "open the form" -> The form is open.' in text)
    check("and shows the screen as it is now", [b["type"] for b in first] == ["text", "image"])
    check("nothing of the old transcript is replayed",
          "toolu_1" not in json.dumps(r3["messages"])
          and "tool_result" not in json.dumps(r3["messages"]))
    check("the new conversation then grows as usual", len(r4["messages"]) == 3
          and tool_results(r4)[0]["tool_use_id"] == "toolu_4")
    check("the size of each request is noted for the log", h.agent._sent[0] >= 1
          and h.agent._sent[1] > 0)


def test_always_on() -> None:
    print("requests heard by the always-on microphone")
    from voicepilot import wake

    h = Harness([sse([{"type": "text", "text": "[not for me]"}], "end_turn"),
                 sse([{"type": "text", "text": "Notepad is open."}], "end_turn"),
                 sse([{"type": "text", "text": "Typed."}], "end_turn")], listen_mode="always")
    reply = h.run("again this morning")
    first = h.api.requests[0]["messages"][0]["content"][0]["text"]
    check("Claude is told the request was overheard, not asked for with a key",
          "Picked up by the always-on microphone" in first)
    check("and how to say it was not a request", "reply with exactly [not for me]"
          in SYSTEM_PROMPT and SYSTEM_PROMPT.startswith("You are Freefall"))
    check("its answer comes back recognisable", wake.not_for_me(reply))
    h.run("open notepad")
    check("background talk is not kept as history",
          h.agent._exchanges == [("open notepad", "Notepad is open.")])
    h.run("type hello", typed=True)
    typed = h.api.requests[2]["messages"][-1]["content"][0]["text"]
    check("a typed request is never treated as overheard",
          "always-on microphone" not in typed and "typed rather than spoken" in typed)
    h = Harness([sse([{"type": "text", "text": "Done."}], "end_turn")], listen_mode="hold")
    h.run("open notepad")
    held = h.api.requests[0]["messages"][0]["content"][0]["text"]
    check("nor is one spoken while holding the talk key", "always-on microphone" not in held)


def test_click_named() -> None:
    print("clicking by name")
    real = (uia.snapshot, uia.reveal, uia.state, uia.activate, tools.user32.GetForegroundWindow)
    m = None

    def control(ref, kind, name, y, off=False, state="", enabled=True):
        left, top = m.left + 100, m.top + y
        return {"ref": ref, "type": kind, "name": name, "value": "", "enabled": enabled,
                "focused": False, "offscreen": off, "state": state, "area": 4000,
                "rect": (left, top, left + 200, top + 20), "center": (left + 100, top + 10)}

    try:
        h = Harness([
            sse([custom("toolu_1", "click_named", names=["Brown Rice", "corn", "Add to cart"])]),
            sse([custom("toolu_2", "click_named", names=["Tzatziki", "BBQ Chips", "Checkout"]),
                 member("toolu_3", "type", text="never typed")]),
            sse([custom("toolu_4", "find", query="chips")]),
            sse([custom("toolu_5", "click_named", names=["Send order"])]),
            sse([{"type": "text", "text": "Added, without chips."}], "end_turn")])
        tools.user32.GetForegroundWindow = lambda: 4242
        m = h.computer._pick_monitor()  # (with no real active window: the pointer's display)
        page = [control("e1", "CheckBox", "Brown Rice", 100, state="not checked"),
                control("e2", "CheckBox", "Corn", 5000, off=True, state="not checked"),
                control("e3", "Button", "Tzatziki", 5200, off=True, state="off"),
                control("e4", "Button", "Classic Pita Chips", 5400, off=True),
                control("e5", "Button", "Add to cart", 300),
                control("e6", "Button", "Send order", 340)]
        clicked: list[tuple] = []
        revealed: list[str] = []
        uia.snapshot = lambda hwnd, include_text=False, timeout=2.0, whole_window=False: {
            "items": [dict(item) for item in page], "dialog": "Greens + Grains Bowl"}

        def reveal(ref, timeout=2.5):
            revealed.append(ref)
            item = next(i for i in page if i["ref"] == ref)
            return {"point": (m.left + 200, m.top + 110), "rect": item["rect"], "covered": False,
                    "offscreen": False, "name": item["name"], "type": item["type"]}

        uia.reveal = reveal
        uia.state = lambda ref, timeout=0.6: {"e1": "checked", "e2": "checked", "e3": "on"}.get(ref, "")
        uia.activate = lambda ref, timeout=2.0: ""
        h.computer.click_point = lambda sx, sy: clicked.append((sx - m.left, sy - m.top)) or "OK"
        h.answer = False
        reply = h.run("add a bowl with brown rice, corn and tzatziki, and barbecue chips")
        r2, r3, r4, r5 = h.api.requests[1:5]
        (first,) = tool_results(r2)
        report = first["content"][0]["text"]
        check("one call clicks every name, in order, in view or not",
              revealed[:3] == ["e1", "e2", "e5"] and len(clicked) == 4, str(revealed))
        check("the report says what each click did",
              report == 'Clicked CheckBox "Brown Rice" (now checked).\n'
                        'Clicked CheckBox "Corn" (now checked).\nClicked Button "Add to cart".',
              report)
        check("and the new screen comes back with it", has_image(first))
        second, third = tool_results(r3)
        report = second["content"][0]["text"]
        check("a missing name stops the call there and says what was and was not done",
              'Clicked Button "Tzatziki" (now on).' in report
              and 'Found no control called "BBQ Chips"' in report
              and '"Classic Pita Chips"' in report and 'Not attempted: "Checkout"' in report
              and "is_error" not in second, report)
        check("the screen still comes back, and nothing after it runs",
              has_image(second) and third["is_error"] is True
              and third["content"] == tools.NOT_EXECUTED and h.computer.did == [])
        (found,) = tool_results(r4)
        check("find lists what matches, with refs, and owes no screenshot",
              found["content"].startswith('1 match(es) for "chips" in the open dialog')
              and 'e4 Button "Classic Pita Chips" out of view' in found["content"]
              and not has_image(found), str(found["content"]))
        (sent,) = tool_results(r5)
        check("a Send button clicked by name asks first; No leaves it unclicked",
              h.asked == [("Click “Send order”", "")] or (len(h.asked) == 1
                                                           and "Send order" in h.asked[0][0]))
        check("and tells Claude so", sent["is_error"] is True and "declined" in sent["content"]
              and len(clicked) == 4 and reply == "Added, without chips.")
    finally:
        (uia.snapshot, uia.reveal, uia.state, uia.activate,
         tools.user32.GetForegroundWindow) = real


def test_typed_and_no_screenshot() -> None:
    print("typed requests and the no-screenshot setting")
    h = Harness([sse([{"type": "text", "text": "Hi."}], "end_turn")], attach_screenshot=False)
    h.run("say <b>hi</b>", typed=True)
    r = h.api.requests[0]
    content = r["messages"][0]["content"]
    check("text only", [b["type"] for b in content] == ["text"])
    check("typed note and brackets neutralised", "typed rather than spoken" in content[0]["text"]
          and "say (b)hi(/b)" in content[0]["text"])
    check("the measured fastest: Opus 5.5, effort low, fast mode",
          r["model"] == "claude-opus-5-5" and r["output_config"] == {"effort": "low"}
          and r["speed"] == "fast")


def test_streamed_actions() -> None:
    print("actions run as soon as the model moves past them")
    # The second call's input is garbled. The first had already been carried out while
    # the reply was still arriving, so the turn cannot simply be asked for again.
    h = Harness([sse([member("toolu_1", "left_click", coordinate=[100, 100]),
                      {**member("toolu_2", "type", text="x"), "raw": '{"text": nope}'}]),
                 sse([member("toolu_3", "type", text="x")]),
                 sse([{"type": "text", "text": "Clicked and typed."}], "end_turn")])
    reply = h.run("click and type")
    again = h.api.requests[1]["messages"]
    body = again[0]["content"][0]["text"]
    check("a turn that breaks off after acting is carried on, not started again",
          reply == "Clicked and typed." and len(h.api.requests) == 3
          and h.computer.did == [("click", 1, [100, 100]), ("type", "x")], str(h.computer.did))
    check("from the request, what was done and the screen as it now is",
          len(again) == 1 and "click and type" in body and "<progress>" in body
          and "left_click" in body and "do not repeat" in body
          and any(block["type"] == "image" for block in again[0]["content"]), body[-300:])
    broken = Harness([sse([member(f"toolu_{n}", "left_click", coordinate=[100, 100]),
                           {**member(f"toolu_x{n}", "type", text="x"), "raw": '{"text": nope}'}])
                      for n in range(5)])
    try:
        broken.run("click and type")
        raise AssertionError("expected AgentError")
    except AgentError as err:
        check("but not for ever", "keeps breaking off" in str(err)
              and len(broken.api.requests) == agent_module.BREAKS_ALLOWED + 1, str(err))
    check("each time, the first action had run before the reply broke off",
          broken.computer.did == [("click", 1, [100, 100])] * (agent_module.BREAKS_ALLOWED + 1),
          str(broken.computer.did))

    # Input the SDK reads leniently but that is not valid JSON is refused, not run.
    h = Harness([sse([member("toolu_1", "left_click", coordinate=[100, 100]),
                      {**member("toolu_2", "type", text="x"), "raw": '{"text": "x"}}}'}]),
                 sse([{"type": "text", "text": "Sorry."}], "end_turn")])
    h.run("click and type")
    res = tool_results(h.api.requests[1])
    check("trailing garbage is refused as invalid input",
          h.computer.did == [("click", 1, [100, 100])] and res[1]["is_error"] is True
          and "INVALID_JSON" in res[1]["content"])

    # A last input that was cut off still parses (leniently) as a smaller one: never run it.
    h = Harness([sse([member("toolu_1", "left_click", coordinate=[100, 100]),
                      {**member("toolu_2", "type", text="x"), "raw": '{"text": "hello wor'}]),
                 sse([{"type": "text", "text": "Sorry."}], "end_turn")])
    h.run("type hello world")
    res = tool_results(h.api.requests[1])
    check("an input that is not complete JSON is refused, not typed",
          h.computer.did == [("click", 1, [100, 100])] and res[1]["is_error"] is True
          and "INVALID_JSON" in res[1]["content"], str(res))

    # Same results either way: streaming only changes when actions start.
    for stream in (True, False):
        h = Harness([sse([member("toolu_1", "left_click", coordinate=[10, 10]),
                          member("toolu_2", "type", text="hi"),
                          member("toolu_3", "key", text="Return")]),
                     sse([{"type": "text", "text": "Done."}], "end_turn")])
        h.agent.stream_actions = stream
        h.run("say hi")
        res = tool_results(h.api.requests[1])
        check(f"streaming {'on' if stream else 'off'}: every action once, in order, "
              "one screenshot at the end",
              h.computer.did == [("click", 1, [10, 10]), ("type", "hi"), ("key", "Return")]
              and [r["tool_use_id"] for r in res] == ["toolu_1", "toolu_2", "toolu_3"]
              and [has_image(r) for r in res] == [False, False, True])


def test_words_while_working() -> None:
    print("words the user says while it works")
    h = Harness([sse([member("toolu_1", "left_click", coordinate=[10, 10])]),
                 sse([{"type": "text", "text": "Done."}], "end_turn")])
    h.agent.executor.post_update("<voice_request_update>\nopen chrome and go to gmail\n"
                                 "</voice_request_update>")
    h.run("open chrome", partial=True)
    first = h.api.requests[0]["messages"][0]["content"][0]["text"]
    check("a request started mid-sentence says so", "still speaking" in first, first)
    (res,) = tool_results(h.api.requests[1])
    texts = [b.get("text", "") for b in res["content"] if b["type"] == "text"]
    check("newer words ride along with the next results",
          any("open chrome and go to gmail" in t for t in texts), str(texts))
    check("and are delivered once", h.agent.executor.take_update() is None)


def names_of(request: dict) -> list[str]:
    return [tool.get("name", tool.get("type")) for tool in request["tools"]]


def test_routing() -> None:
    print("the quick engine for everyday requests")
    h = Harness([sse([{"type": "text", "text": "Chrome is open."}], "end_turn"),
                 sse([{"type": "text", "text": "It says hi."}], "end_turn")])
    h.run("open chrome")
    h.run("summarize this page for me")
    models = [r["model"] for r in h.api.requests]
    check("everyday requests on the quick model, in one conversation",
          models == ["claude-opus-5-5"] * 2 and len(h.api.requests[1]["messages"]) == 3,
          str(models))
    check("fast mode is priced at twice the rate", h.agent.spent > 0)
    check("the quick model may hand a request over",
          "hand_over" in names_of(h.api.requests[0]) and "hand_over" in SYSTEM_PROMPT)

    print("the careful engine for code, drawings and writing")
    check("the words that ask for careful work", all(router.needs_depth(said) for said in (
        "write a python function that parses a csv file", "draw a detailed picture of a cat",
        "fix the bug in this function", "write a cover letter for this job",
        "make me a logo for the bakery", "think hard about this", "refactor this",
        "open tldraw and draw a dragon", "add error handling to the script")))
    check("and the everyday ones that do not", not any(router.needs_depth(said) for said in (
        "open chrome", "go to gmail", "summarize this page for me", "make the picture bigger",
        "draft an email to Dana saying I'll be late", "open the drawing", "open tldraw",
        "order me a bowl from cava", "change the payment method", "send it", "")))
    h = Harness([sse([{"type": "text", "text": "Written."}], "end_turn"),
                 sse([{"type": "text", "text": "Added."}], "end_turn"),
                 sse([{"type": "text", "text": "Chrome is open."}], "end_turn")])
    h.run("write a python function that parses a csv file")
    first = h.api.requests[0]
    check("code goes to the most capable model, at high effort, without fast mode",
          first["model"] == "claude-fable-5-2" and first["output_config"] == {"effort": "high"}
          and "speed" not in first and first["max_tokens"] == 32000, str(first["model"]))
    check("with instructions that put quality first",
          first["system"][0]["text"] == DEEP_PROMPT and "Careful work" in DEEP_PROMPT
          and "Finish fast" not in DEEP_PROMPT and "Speed matters more" not in DEEP_PROMPT
          and "[[" not in DEEP_PROMPT and "Safety:" in DEEP_PROMPT)
    check("and the tools for it, but no one to hand over to",
          {"paste_text", "draw_strokes"} <= set(names_of(first))
          and "hand_over" not in names_of(first))
    check("it says it is thinking carefully", "Thinking carefully" in h.status)
    h.run("now add a docstring")
    second = h.api.requests[1]
    check("what is said next stays with it, in the same conversation",
          second["model"] == "claude-fable-5-2" and len(second["messages"]) == 3)
    h.run("open chrome")
    third = h.api.requests[2]
    check("but plain navigation goes back to the quick model, in a fresh conversation",
          third["model"] == "claude-opus-5-5" and third.get("speed") == "fast"
          and len(third["messages"]) == 1
          and "parses a csv file" in third["messages"][0]["content"][0]["text"])

    # Handed over by the quick model, part-way.
    h = Harness([sse([custom("toolu_1", "open_app", name="Notepad"),
                      custom("toolu_2", "hand_over", reason="write the poem"),
                      member("toolu_3", "type", text="roses are red")]),
                 sse([custom("toolu_4", "paste_text", text="A poem.\nIn two lines.")]),
                 sse([{"type": "text", "text": "It is in Notepad."}], "end_turn")])
    reply = h.run("put something nice in notepad for my mum")
    quick, careful = h.api.requests[0], h.api.requests[1]
    body = careful["messages"][0]["content"][0]["text"]
    check("the quick model can hand a request over", quick["model"] == "claude-opus-5-5"
          and careful["model"] == "claude-fable-5-2" and reply == "It is in Notepad.")
    check("nothing after the hand-over in its turn is carried out",
          ("type", "roses are red") not in h.computer.did and h.opened == [("app", "Notepad")])
    check("the careful model starts from the request, what was done and the screen",
          len(careful["messages"]) == 1 and "for my mum" in body and "<progress>" in body
          and "open_app" in body and any(b["type"] == "image"
                                         for b in careful["messages"][0]["content"]), body[-400:])
    check("pasting puts text in at once", ("paste", "A poem.\nIn two lines.") in h.computer.did)
    (pasted,) = tool_results(h.api.requests[2])
    check("and says how much", "Pasted 21 characters (2 lines)" in str(pasted["content"]),
          str(pasted["content"])[:200])

    # The rest of a sentence turns out to need care.
    h = Harness([sse([custom("toolu_1", "open_app", name="Notepad")]),
                 sse([{"type": "text", "text": "Done."}], "end_turn")])
    h.agent.executor.post_update(
        "<voice_request_update>\nThe user has finished speaking. Everything they have said so "
        "far, which is now the full request:\nopen notepad and write a python function that "
        "sorts a list\n</voice_request_update>")
    h.run("open notepad", partial=True)
    check("words that arrive while it works can move the request to the careful model",
          [r["model"] for r in h.api.requests] == ["claude-opus-5-5", "claude-fable-5-2"]
          and "sorts a list" in h.api.requests[1]["messages"][0]["content"][0]["text"])

    # Careful work that runs long is told so, once.
    h = Harness([sse([member("toolu_1", "left_click", coordinate=[10, 10])]),
                 sse([member("toolu_2", "left_click", coordinate=[20, 20])]),
                 sse([{"type": "text", "text": "Drawn."}], "end_turn")])
    real_nudge, agent_module.DEEP_NUDGE_SECONDS = agent_module.DEEP_NUDGE_SECONDS, 0.0
    try:
        h.run("draw a cat")
    finally:
        agent_module.DEEP_NUDGE_SECONDS = real_nudge
    notes = [sum("<app_note>" in block.get("text", "") for message in request["messages"]
                 if message["role"] == "user" for block in message["content"]
                 if block.get("type") == "text") for request in h.api.requests]
    check("careful work that runs long is told how long the user has waited, once",
          notes == [0, 1, 1] and "<app_note>" in DEEP_PROMPT, str(notes))
    h = Harness([sse([member("toolu_1", "left_click", coordinate=[10, 10])]),
                 sse([{"type": "text", "text": "Done."}], "end_turn")])
    agent_module.DEEP_NUDGE_SECONDS = 0.0
    try:
        h.run("open chrome")
    finally:
        agent_module.DEEP_NUDGE_SECONDS = real_nudge
    check("everyday requests never are",
          "<app_note>" not in json.dumps(h.api.requests[1]["messages"]))

    # Switched off in Settings.
    h = Harness([sse([{"type": "text", "text": "Written."}], "end_turn")], deep_work=False)
    h.run("write a python function that parses a csv file")
    only = h.api.requests[0]
    check("switched off, everything stays on the quick model, with no hand-over",
          only["model"] == "claude-opus-5-5" and "hand_over" not in names_of(only)
          and only["system"][0]["text"] == PLAIN_PROMPT and "hand_over" not in PLAIN_PROMPT)

    # A key that may not use the most capable model.
    missing = (404, {"type": "error", "error": {"type": "not_found_error",
                                                "message": "model: claude-fable-5-2"}})
    h = Harness([missing, sse([{"type": "text", "text": "Written."}], "end_turn"),
                 sse([{"type": "text", "text": "Again."}], "end_turn")])
    reply = h.run("write a python function that parses a csv file")
    check("when the key may not use it, careful work falls back to the next best",
          reply == "Written." and [r["model"] for r in h.api.requests]
          == ["claude-fable-5-2", "claude-opus-5-5"]
          and h.api.requests[1]["output_config"] == {"effort": "high"}
          and "speed" not in h.api.requests[1])
    h.run("refactor it")
    check("and remembers that", h.api.requests[2]["model"] == "claude-opus-5-5"
          and h.api.requests[2]["output_config"] == {"effort": "high"})

    # Drawings: mostly output, so the careful engine that writes fastest.
    h = Harness([sse([{"type": "text", "text": "Drawn."}], "end_turn"),
                 sse([{"type": "text", "text": "Bigger."}], "end_turn"),
                 sse([{"type": "text", "text": "Written."}], "end_turn"),
                 sse([{"type": "text", "text": "Drawn again."}], "end_turn")])
    h.run("draw a detailed picture of a cat")
    first = h.api.requests[0]
    check("a drawing goes to the careful engine that writes fastest: high effort, fast mode",
          first["model"] == "claude-opus-5-5" and first["output_config"] == {"effort": "high"}
          and first.get("speed") == "fast" and first["max_tokens"] == 32000
          and first["system"][0]["text"] == DEEP_PROMPT and "hand_over" not in names_of(first))
    h.run("make the ears bigger")
    second = h.api.requests[1]
    check("what is said next about it stays there, in the same conversation",
          second["model"] == "claude-opus-5-5" and second["output_config"] == {"effort": "high"}
          and len(second["messages"]) == 3)
    h.run("now write a python function that counts the strokes")
    third = h.api.requests[2]
    check("code after a drawing moves to the most capable model, in a fresh conversation",
          third["model"] == "claude-fable-5-2" and "speed" not in third
          and len(third["messages"]) == 1)
    h.run("take your time and draw a detailed picture of a dog")
    check("asked to take its time, a drawing gets the most capable model too",
          h.api.requests[3]["model"] == "claude-fable-5-2"
          and h.api.requests[3]["output_config"] == {"effort": "high"})
    h = Harness([sse([custom("toolu_1", "hand_over", reason="draw the bakery logo")]),
                 sse([{"type": "text", "text": "Drawn."}], "end_turn")])
    h.run("our bakery needs something for the sign")
    check("a drawing handed over by the quick model goes the same way",
          [r["model"] for r in h.api.requests] == ["claude-opus-5-5"] * 2
          and h.api.requests[0]["output_config"] == {"effort": "low"}
          and h.api.requests[1]["output_config"] == {"effort": "high"}
          and h.api.requests[1].get("speed") == "fast"
          and h.api.requests[1]["system"][0]["text"] == DEEP_PROMPT)
    # From a real afternoon's use.
    check("the name of a drawing app is not a request to draw",
          not router.needs_depth("Can you open up a TL draw?")
          and not router.needs_depth("go to draw.io") and not router.needs_depth("open the draw page")
          and router.needs_depth("open tl draw and draw a cat") and router.needs_depth("redraw it"))
    check("a misheard name in front does not hide plain navigation",
          router.navigation("A free Book open chess.com")
          and router.navigation("Hey Freefall, open chrome")
          and not router.navigation("yeah, start this and go against master"))
    h = Harness([sse([{"type": "text", "text": f"Reply {n}."}], "end_turn") for n in range(5)])
    h.agent._front = lambda: (7, "tldraw - Google Chrome")
    h.run("draw a cat")
    started = h.agent._deep_at
    h.run("make the ears bigger")
    h.run("and the tail longer")
    check("what follows careful work stays careful, in the same window",
          [r["output_config"]["effort"] for r in h.api.requests] == ["high"] * 3)
    check("but does not renew the three minutes: a run of it comes to an end",
          h.agent._deep_at == started)
    h.agent._front = lambda: (7, "DoorDash Food Delivery - Google Chrome")
    h.run("pick the first one")
    check("and in another window or tab, the next request is an everyday one",
          h.api.requests[3]["output_config"] == {"effort": "low"})
    h.agent._front = lambda: (7, "tldraw • - Google Chrome")
    h.agent._deep_at = time.monotonic() - router.STICKY_SECONDS - 1
    h.run("make it smile")
    check("as it is once the three minutes are up",
          h.api.requests[4]["output_config"] == {"effort": "low"})

    # A game is played by the quick model, and "fast" means fast (from the same log).
    check("a game, or anything asked for fast, is the quick engine's",
          router.pick("api", "Play this game of chess as fast as you can.") == router.best("api")
          and router.pick("api", "Keep playing the game until the game ends") == router.best("api")
          and router.pick("api", "write a python function quickly") == router.best("api")
          and router.pick("api", "write a game in python") == router.deep("api")
          and router.pick("api", "play chess", True, 10, router.deep("api")) == router.best("api"))
    h = Harness([sse([custom("toolu_1", "hand_over", reason="play the chess game move by move")]),
                 sse([{"type": "text", "text": "Your move."}], "end_turn")])
    reply = h.run("Play this game of chess as fast as you can.")
    first, second = h.api.requests
    said = first["messages"][0]["content"][0]["text"]
    check("such a request says it is to stay with the quick model",
          "This request stays with you" in said and "Do not call hand_over" in said, said[-300:])
    (refused,) = tool_results(second)
    check("and a hand-over tried all the same is turned down, and it carries on itself",
          "Not handed over" in str(refused["content"]) and not refused.get("is_error")
          and [r["model"] for r in h.api.requests] == ["claude-opus-5-5"] * 2
          and second["output_config"] == {"effort": "low"} and reply == "Your move."
          and len(second["messages"]) == 3)

    # One conversation, one set of instructions and tools. (From a real refusal: "open
    # LinkedIn" began a conversation, "...Mini Sudoku and solve it as fast as you can"
    # arrived in it, and the API refused every request that followed.)
    h = Harness([sse([{"type": "text", "text": f"Reply {n}."}], "end_turn") for n in range(4)])
    for request in ("open linkedin in chrome", "go to mini sudoku and solve it as fast as you can",
                    "draft a short note", "solve this as fast as possible"):
        h.run(request)
    check("whatever is asked, a conversation keeps the instructions and tools it began with",
          all(r["system"] == h.api.requests[0]["system"] and r["tools"] == h.api.requests[0]["tools"]
              for r in h.api.requests) and len(h.api.requests[3]["messages"]) == 7
          and "hand_over" in names_of(h.api.requests[1]))
    h = Harness([sse([member("toolu_1", "left_click", coordinate=[10, 10])]),
                 sse([{"type": "text", "text": "Done."}], "end_turn")])
    h.agent.executor.post_update(
        "<voice_request_update>\nThe user has finished speaking. Everything they have said so "
        "far, which is now the full request:\nopen linkedin and go to mini sudoku and solve it "
        "as fast as you can\n</voice_request_update>")
    h.run("open linkedin", partial=True)
    check("nor do words that arrive part-way change them",
          h.api.requests[1]["system"] == h.api.requests[0]["system"]
          and h.api.requests[1]["tools"] == h.api.requests[0]["tools"]
          and h.agent.executor.keep_here != "")
    h = Harness([sse([{"type": "text", "text": "One."}], "end_turn"),
                 sse([{"type": "text", "text": "Two."}], "end_turn")])
    h.run("open chrome")
    h.settings.deep_work = False
    h.run("open edge")
    check("a setting that changes them begins a new conversation instead",
          len(h.api.requests[1]["messages"]) == 1
          and h.api.requests[1]["system"][0]["text"] == PLAIN_PROMPT
          and "open chrome" in h.api.requests[1]["messages"][0]["content"][0]["text"])
    changed = (400, {"type": "error", "error": {
        "type": "invalid_request_error",
        "message": "messages.1.content.0: Invalid `signature` in `thinking` block. The block is "
                   "bound to a different conversation. Remove the block, or set "
                   "`thinking.block_binding.prefix_mismatch_behavior` to \"drop_block\"."}})
    h = Harness([sse([{"type": "text", "text": "One."}], "end_turn"), changed,
                 sse([{"type": "text", "text": "Solved."}], "end_turn")])
    h.run("open linkedin")
    reply = h.run("solve it")
    retry = h.api.requests[2]["messages"]
    check("and if the API still refuses a conversation as changed, it is begun again from "
          "the request, not given up on",
          reply == "Solved." and len(retry) == 1 and "solve it" in retry[0]["content"][0]["text"]
          and "open linkedin" in retry[0]["content"][0]["text"], str(retry)[:300])
    h = Harness([changed] * 4)
    try:
        h.run("solve it")
        raise AssertionError("expected AgentError")
    except AgentError as err:
        check("(a few times at most)", len(h.api.requests) == 3 and "rejected" in str(err), str(err))
    check("the quick model is told games are its own", "chess included" in SYSTEM_PROMPT
          and "ten times as long" in SYSTEM_PROMPT)

    # Every step sends every screenshot again: a long task's conversation is kept short.
    turns = [sse([member(f"toolu_{n}", "left_click", coordinate=[10, 10])]) for n in range(14)]
    h = Harness(turns + [sse([{"type": "text", "text": "Done."}], "end_turn")])
    h.run("keep clicking")
    pictures = [sum(1 for m in r["messages"] for b in (m["content"] if isinstance(m["content"], list) else [])
                    for part in ([b] + (b.get("content") if isinstance(b.get("content"), list) else []))
                    if isinstance(part, dict) and part.get("type") == "image")
                for r in h.api.requests]
    check("a long task never sends more than a dozen screenshots in one request",
          max(pictures) <= agent_module.REBASE_AT_PICTURES + 1 and min(pictures[5:]) <= 2,
          str(pictures))
    with settings_for(agent_module, SLOW_FIRST_WORD=0.0):
        h = Harness(turns + [sse([{"type": "text", "text": "Done."}], "end_turn")])
        h.run("keep clicking")
    pictures = [sum(1 for m in r["messages"] for b in (m["content"] if isinstance(m["content"], list) else [])
                    for part in ([b] + (b.get("content") if isinstance(b.get("content"), list) else []))
                    if isinstance(part, dict) and part.get("type") == "image")
                for r in h.api.requests]
    check("and far fewer when answers are slow to start, as on a slow connection",
          max(pictures) <= agent_module.SLOW_LINK_PICTURES + 1, str(pictures))

    check("the engines for careful work, by connection and kind",
          router.careful("api", "draw a cat") == router.DEEP_VISUAL["api"]
          and router.careful("api", "write a function") == router.deep("api")
          and router.careful("plan", "draw a cat") == router.deep("plan")
          and router.careful("api", "think hard and draw a cat") == router.deep("api"))


class settings_for:
    """Module settings changed for the length of a ``with``."""

    def __init__(self, module, **values) -> None:
        self.module, self.values, self.before = module, values, {}

    def __enter__(self):
        for name, value in self.values.items():
            self.before[name] = getattr(self.module, name)
            setattr(self.module, name, value)

    def __exit__(self, *exc) -> None:
        for name, value in self.before.items():
            setattr(self.module, name, value)


def test_bad_connection() -> None:
    print("a bad connection is waited out")
    busy = (529, {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
    limited = (429, {"type": "error", "error": {"type": "rate_limit_error",
                                                "message": "fast mode is over its limit"}})

    def dropped(_request):
        raise httpx2.ConnectError("no route to host")

    quick = settings_for(agent_module, RECONNECT_SECONDS=30.0, RETRY_WAITS=(0.01,) * 4)
    h = Harness([dropped, busy, dropped, sse([{"type": "text", "text": "Hi."}], "end_turn")])
    with quick:
        reply = h.run("hi")
    check("no connection, then Claude overloaded: the request is sent again until it gets through",
          reply == "Hi." and len(h.api.requests) == 4, f"{reply} {len(h.api.requests)}")
    check("and the same request each time",
          all(r["messages"] == h.api.requests[0]["messages"] for r in h.api.requests))
    check("the user is told what it is doing meanwhile",
          "Reconnecting" in h.status and "Claude is busy, trying again" in h.status,
          str(h.status))
    h = Harness([limited, limited, sse([{"type": "text", "text": "Hi."}], "end_turn"),
                 sse([{"type": "text", "text": "Again."}], "end_turn")])
    with quick:
        h.run("hi")
        h.run("again")
    check("over fast mode's limit, it carries on at ordinary speed for a while",
          [r.get("speed") for r in h.api.requests] == ["fast", "fast", None, None],
          str([r.get("speed") for r in h.api.requests]))
    h = Harness([dropped] * 40)
    try:
        with settings_for(agent_module, RECONNECT_SECONDS=0.15, RETRY_WAITS=(0.03,) * 4):
            h.run("hi")
        raise AssertionError("expected AgentError")
    except AgentError as err:
        check("it gives up in the end, and says why", "Could not reach Claude" in str(err)
              and 3 <= len(h.api.requests) <= 12, f"{err} {len(h.api.requests)}")
    check("leaving the conversation as it was", h.agent.messages == [])

    h = Harness([])

    def stop_then_drop(_request):
        h.agent._stop.set()
        raise httpx2.ConnectError("no route to host")

    h.api.script = [stop_then_drop]
    try:
        with quick:
            h.run("hi")
        raise AssertionError("expected Stopped")
    except Stopped:
        check("stopping works while it waits to try again", len(h.api.requests) == 1)
    spend = (429, {"type": "error", "error": {"type": "rate_limit_error",
                                              "message": "enforced spend limit reached"}})
    h = Harness([spend])
    try:
        with quick:
            h.run("hi")
        raise AssertionError("expected AgentError")
    except AgentError:
        check("a spending limit is not something to wait out", len(h.api.requests) == 1)


def test_slow_pages() -> None:
    print("a page is used as soon as it can be")
    from PIL import Image
    statuses: list[str] = []
    comp = DryComputer()
    ex = tools.Executor(comp, lambda action, details: True, statuses.append)
    ex.list_controls = False
    import numpy as np
    plain = np.full((54, 96), 250, dtype=np.int16)          # a page with nothing on it
    splash = plain.copy()
    splash[25:29, 46:50] = 60                               # ... with a logo and nothing else
    full = plain.copy()
    full[8:40, 10:80] = 90                                  # ... with something to see
    shown = [full]
    ex._page_view = lambda: shown[0]
    new = {"known": True, "loading": True, "committed": False, "error": False, "controls": 0,
           "page": ()}
    arriving = dict(new, committed=True, page=(2,))         # begun, nothing to click yet
    usable = dict(arriving, controls=9)                     # still loading, but usable
    loaded = dict(usable, loading=False)
    failed = dict(loaded, error=True, controls=2)
    old = dict(loaded, page=(1,))                           # the page that was there before

    def play(*states):
        left = list(states)
        ex.page_state = lambda light=False: left.pop(0) if len(left) > 1 else left[0]

    def timed(**how):
        began = time.perf_counter()
        note = ex.wait_for_page(**how)
        return note, time.perf_counter() - began

    fast = settings_for(tools, PAGE_BLANK=0.3, PAGE_PATIENCE=1.2, PAGE_TURN=0.8,
                        PAGE_ERROR_WAITS=(0.05, 0.05))
    with fast:
        play(None)
        check("a window that is not a browser is not waited on", ex.wait_for_page(True) == "")
        play(usable)
        note, took = timed(may_reload=True)
        check("a page with things to click is used at once, however long the rest of it takes",
              note == "" and not comp.did and took < 0.1, f"{note!r} {took:.2f}s")
        shown[0] = plain
        play(new, new, new, new, usable)
        note, took = timed(may_reload=True)
        check("a page of which nothing has arrived is waited for, until it can be used",
              note == "" and not comp.did and 0.3 < took < 1.2, f"{note!r} {took:.2f}s")
        shown[0] = splash
        play(*[dict(arriving, loading=False)] * 5, usable)
        note, took = timed(may_reload=True)
        check("a logo on an empty page is not a page, even if it says it has loaded",
              note == "" and 0.4 < took < 1.2 and not comp.did, f"{note!r} {took:.2f}s")
        shown[0] = full
        play(dict(arriving, loading=False))
        note, took = timed()
        check("one that shows plenty but lists no controls (a picture, a game) is soon used",
              note == "" and took < 0.8, f"{note!r} {took:.2f}s")
        with settings_for(tools, PAGE_PATIENCE=5.0):
            play(new)
            note, took = timed()
        check("as is one the browser will not own up to, once it can be seen",
              note == "" and 0.8 < took < 2.8, f"{note!r} {took:.2f}s")
        shown[0] = splash
        play(dict(arriving, loading=False, controls=1))
        note, took = timed()
        check("and a small, plain page that has loaded", note == "" and took < 1.1,
              f"{note!r} {took:.2f}s")

        play(dict(old, loading=True), dict(old, loading=True), dict(old, loading=True), usable)
        note, took = timed(before=old)
        check("after a link is pressed, the old page is not mistaken for the new one",
              note == "" and took > 0.3, f"{note!r} {took:.2f}s")
        play(dict(old, loading=True))
        note, took = timed(before=dict(old, loading=True))
        check("on a page that is always loading, a press that opens nothing is not waited on",
              note == "" and took < 0.1, f"{note!r} {took:.2f}s")
        note, took = timed(before=old)
        check("a next page that does not come: the model is told what it is looking at",
              "still on its way" in note and 0.7 < took < 1.4, f"{note!r} {took:.2f}s")

        shown[0] = plain
        play(arriving)
        note = ex.wait_for_page(may_reload=True)
        check("a page that arrives blank and stays blank is reloaded, once",
              comp.did == [("key", "F5")], str(comp.did))
        check("and if there is still nothing, the model is told to wait, not to give up",
              "next to nothing of the page" in note and "a reload" in note
              and "rather than giving up" in note, note)
        comp.did.clear()
        note = ex.wait_for_page(may_reload=False)
        check("a page reached by submitting something is never reloaded",
              not comp.did and "next to nothing of the page" in note, f"{comp.did} {note}")
        ex.page_state = lambda light=False: usable if comp.did else arriving
        note = ex.wait_for_page(may_reload=True)
        check("a reload that brings the page is simply carried on from",
              comp.did == [("key", "F5")] and note == "", f"{comp.did} {note!r}")
        comp.did.clear()
        play(new)
        note, took = timed(may_reload=True)
        check("nothing at all arriving is given a few seconds, and never a reload",
              not comp.did and "next to nothing of the page" in note
              and tools.PAGE_PATIENCE <= took < tools.PAGE_PATIENCE + 1, note)

        ex.page_state = lambda light=False: loaded if comp.did else failed
        note = ex.wait_for_page(may_reload=True)
        check("the browser's could-not-load page is tried again",
              comp.did == [("key", "F5")] and note == "", f"{comp.did} {note}")
        comp.did.clear()
        play(failed)
        note = ex.wait_for_page(may_reload=True)
        check("a few times, and then the model is told the connection may be down",
              comp.did == [("key", "F5")] * 2 and "could-not-load page" in note
              and "before telling the user" in note, f"{comp.did} {note}")
        comp.did.clear()
        note = ex.wait_for_page(may_reload=False)
        check("(not after a form was submitted)", not comp.did and "could-not-load" in note)
    check("the user sees what it is waiting for", "Reloading the page" in statuses
          and "Trying the page again" in statuses, str(statuses))

    # What never stops moving is not waited for (stillness.py).
    comp.active_area = lambda: (0, 0, 960, 540)
    started = time.perf_counter()

    def advert(img, t):
        for n in range(3):
            x = int((((t + 0.8 * n) / 2.4) % 1) * 108) - 12
            img.paste(60 + 40 * n, (max(x, 0), 2, max(min(x + 11, 96), 1), 9))
        return img

    comp.peek = lambda size=(96, 54), area=None: advert(
        Image.new("L", size, 240), time.perf_counter() - started)

    def settled(*args, **more) -> float:
        began = time.perf_counter()
        ex.settle(*args, **more)
        return time.perf_counter() - began

    first = settled(3.0, still_for=0.2, new_page=True)
    again = settled(3.0, still_for=0.2, new_page=True)
    check("a moving advert is learnt about, and then left out",
          first < 1.6 and again < 0.8, f"first {first:.2f}s, again {again:.2f}s")
    drawing = time.perf_counter()

    def with_page(size=(96, 54), area=None):
        now = time.perf_counter()
        img = advert(Image.new("L", size, 240), now - started)
        for n in range(5):                      # a page drawn below it over 0.6 s
            if now - drawing > n * 0.15:
                img.paste(90 + 20 * n, (8, 16 + n * 7, 80, 21 + n * 7))
        return img

    comp.peek = with_page
    took = settled(3.0, still_for=0.2, new_page=True)
    check("while a page being drawn behind it still is waited for", 0.6 < took < 1.6, f"{took:.2f}s")
    comp.peek = lambda size=(96, 54), area=None: Image.new("L", size, 128)
    check("a still window is passed at once", settled(tools.SETTLE) < 0.3)

    # A wait the model asks for: for something to happen.
    frames = {"at": 0.0}

    def screen(size=(96, 54), area=None):
        shade = 128
        if frames["at"] and time.perf_counter() >= frames["at"]:
            shade = 40                  # the other side has moved: part of the screen differs
        img = Image.new("L", size, 128)
        img.paste(shade, (10, 10, 20, 16))
        return img

    comp.peek = screen
    ex.page_state = lambda light=False: None
    began = time.perf_counter()
    said = ex._smart_wait(1.0)
    check("on a screen where nothing happens, a wait runs its length and says so",
          0.95 < time.perf_counter() - began < 1.5 and "nothing on the screen changed" in said,
          f"{time.perf_counter() - began:.2f}s {said}")
    frames["at"] = time.perf_counter() + 0.5
    began = time.perf_counter()
    said = ex._smart_wait(5.0)
    took = time.perf_counter() - began
    check("when something does (the opponent moves), it returns as soon as that has settled",
          0.7 < took < 1.6 and "the screen changed" in said, f"{took:.2f}s {said}")
    shown[0] = splash
    frames["at"] = time.perf_counter() + 0.3
    ready_at = time.perf_counter() + 1.5
    ex.page_state = lambda light=False: usable if time.perf_counter() > ready_at else arriving

    def loading_page(size=(96, 54), area=None):
        img = screen(size, area)
        if time.perf_counter() > ready_at:
            img.paste(90, (30, 20, 80, 50))
        return img

    comp.peek = loading_page
    began = time.perf_counter()
    said = ex._smart_wait(6.0)
    took = time.perf_counter() - began
    check("and in a browser, not at the splash screen but at the page", 1.5 < took < 2.6
          and "the screen changed" in said, f"{took:.2f}s {said}")

    # Which pages may be loaded again: those that were opened, not those sent to.
    def asked(*steps) -> str:
        h = Harness([sse(list(steps)), sse([{"type": "text", "text": "Done."}], "end_turn")])
        real_begin = h.agent.executor.begin
        batches = []

        def begin():
            batches.append(real_begin())
            return batches[-1]

        h.agent.executor.begin = begin
        h.agent.stream_actions = False
        h.run("go")
        return batches[-1].asked_by

    check("an address typed into the address bar may be loaded again",
          asked(member("t1", "key", text="ctrl+l"), member("t2", "type", text="example.com\n"))
          == "open"
          and asked(member("t1", "key", text="ctrl+t"), member("t2", "type", text="example.com"),
                    member("t3", "key", text="Return")) == "open")
    check("Return anywhere else may have sent a form: not that",
          asked(member("t1", "left_click", coordinate=[50, 50]),
                member("t2", "type", text="42 High Street"),
                member("t3", "key", text="Return")) == "form")
    check("opening an app is safe to wait on and reload",
          asked(custom("t1", "open_app", name="Chrome")) == "open")

    # The words the model is given.
    check("the model is told to use a page as soon as it can, and never to report loading",
          all(phrase in SYSTEM_PROMPT and phrase in DEEP_PROMPT for phrase in (
              "A page does not have to finish loading to be used", "many sites never finish",
              "is never a reply", "Slow is not stuck", "Never hold a key down to pass the time")))
    check("and to ask, not stop, when a site's terms are in the way",
          "confirm_with_user (\"Accept" in SYSTEM_PROMPT and "do not stop the task" in SYSTEM_PROMPT)
    check("and no longer told never to wait",
          "Never add wait or screenshot actions" not in SYSTEM_PROMPT)


def test_by_ref() -> None:
    print("press and set_text (the parts that need no real window)")
    controls = {
        "e1": {"name": "Next", "type": "Button"},
        "e2": {"name": "Send", "type": "Button"},
        "e3": {"name": "Bold", "type": "Button"},
        "e4": {"name": "Subject", "type": "Edit", "takes_value": True, "role": "textbox"},
        "e5": {"name": "PIN", "type": "Edit", "takes_value": True, "protected": True},
        "e6": {"name": "Body", "type": "Edit", "takes_value": True, "role": "textbox",
               "multiline": True},
        "e7": {"name": "Old button", "type": "Button"},
        "e8": {"name": "Save", "type": "Button"},
        "e9": {"name": "Total", "type": "Edit", "takes_value": True, "read_only": True}}
    done: list[tuple] = []
    values: dict[str, str] = {}

    def describe(ref, timeout=0.8):
        if ref not in controls:
            raise uia.ControlGone("gone")
        return {"enabled": True, "protected": False, "takes_value": False, "read_only": False,
                "role": "", "editable": True, "multiline": False, "value": values.get(ref, ""),
                **controls[ref]}

    def press(ref, timeout=2.0):
        if ref == "e8":
            raise uia.MaybeDone("the program did not answer in time")
        done.append(("press", ref))
        return "" if ref == "e7" else "toggle" if ref == "e3" else "invoke"

    def set_value(ref, text, timeout=2.0):
        done.append(("set", ref, text))
        values[ref] = text
        return text

    names = ("describe", "press", "set_value", "focus", "reveal", "state", "read_value")
    real = {name: getattr(uia, name) for name in names}
    uia.describe, uia.press, uia.set_value = describe, press, set_value
    uia.focus = lambda ref, timeout=1.0: done.append(("focus", ref)) or True
    uia.reveal = lambda ref, timeout=2.5: {"point": (40, 50), "covered": False}
    uia.state = lambda ref, timeout=0.6: "off" if ref == "e3" else ""
    uia.read_value = lambda ref, expected="", timeout=0.8: expected
    try:
        def go(*steps, answer=True):
            done.clear()
            h = Harness([sse(list(steps)), sse([{"type": "text", "text": "Done."}], "end_turn")])
            h.answer = answer
            h.computer.point_at = lambda x, y: done.append(("point", x, y))
            h.computer.click_point = lambda x, y: done.append(("mouse", x, y)) or "OK"
            h.agent.stream_actions = False
            h.run("go")
            results = tool_results(h.api.requests[1])
            return h, [(r["content"] if isinstance(r["content"], str) else r["content"][0]["text"],
                        bool(r.get("is_error"))) for r in results]

        _h, said = go(custom("t1", "press", ref="e1"))
        check("press: the pointer goes there first, then the control itself is pressed",
              done == [("point", 40, 50), ("press", "e1")] and "Pressed Button" in said[0][0], str(done))
        _h, said = go(custom("t1", "press", ref="e7"))
        check("one with no way to press it is clicked with the mouse",
              done[-2:] == [("press", "e7"), ("mouse", 40, 50)], str(done))
        _h, said = go(custom("t1", "press", ref="e8"))
        check("one that may have been pressed is not pressed again another way",
              ("mouse", 40, 50) not in done and "has not answered" in said[0][0]
              and not said[0][1], str(said))
        _h, said = go(custom("t1", "press", ref="e3"))
        check("nor is a toggle that does not seem to move", done.count(("press", "e3")) == 1
              and ("mouse", 40, 50) not in done and "still reads off" in said[0][0], str(said))
        h, said = go(custom("t1", "press", ref="e2"), answer=False)
        check("a Send button asks first, and a no means it is not pressed",
              h.asked and "Send" in h.asked[0][0] and ("press", "e2") not in done
              and said[0][1] and "declined" in said[0][0], str(said))
        h, said = go(custom("t1", "press", ref="e2"))
        check("and a yes means it is", ("press", "e2") in done and not said[0][1])
        _h, said = go(custom("t1", "press", ref="e77"), custom("t2", "press", ref="e1"))
        check("a ref from a page that has gone is refused, and what follows is not done",
              said[0][1] and "not there any more" in said[0][0] and said[1][1]
              and ("press", "e1") not in done, str(said))

        _h, said = go(custom("t1", "set_text", ref="e4", text="Friday"))
        check("set_text: the field is given the keyboard and its text, and says what it reads",
              done == [("point", 40, 50), ("focus", "e4"), ("set", "e4", "Friday")]
              and "now reads: Friday" in said[0][0], f"{done} {said}")
        h, said = go(custom("t1", "set_text", ref="e6", text="Dear all,\nsee you there."))
        check("a rich text editor is filled in with the keyboard, line ends pasted",
              not any(step[0] == "set" for step in done)
              and ("key", "ctrl+a") in h.computer.did
              and ("paste", "Dear all,\nsee you there.") in h.computer.did, str(h.computer.did))
        h, said = go(custom("t1", "set_text", ref="e5", text="1234"))
        check("a password box is refused", said[0][1] and "password" in said[0][0].lower()
              and not any(step[0] == "set" for step in done) and not h.computer.did)
        _h, said = go(custom("t1", "set_text", ref="e9", text="1"))
        check("and a read-only field", said[0][1] and "read-only" in said[0][0])
        uia.set_value = lambda ref, text, timeout=2.0: "Friday 12"
        _h, said = go(custom("t1", "set_text", ref="e4", text="Friday 12th of June"))
        check("a field that made something else of it: said, not typed again",
              "not exactly what was given" in said[0][0] and ("mouse", 40, 50) not in done, str(said))
    finally:
        for name, value in real.items():
            setattr(uia, name, value)
    check("the model is told to use refs first, and points only for what has none",
          all(phrase in SYSTEM_PROMPT and phrase in DEEP_PROMPT for phrase in (
              "use its ref: press for buttons", "set_text to fill in a field",
              "Click a point only for what is not in the list")))


def test_bound_to_the_screen() -> None:
    print("actions belong to the screen they were decided on")
    one, two = (11, (0, 0, 900, 600)), (22, (100, 100, 700, 500))
    done = [{"type": "text", "text": "Done."}]
    real = (uia.where, uia.reveal, winapps.places, tools.window_title)
    winapps.places = lambda: {}
    tools.window_title = lambda hwnd: {11: "First", 22: "Second"}.get(hwnd, "")

    def go(*steps, fronts, controls=(), seen=None):
        """Run one turn. ``fronts``: the window in front each time it is asked for (the
        last one stays)."""
        h = Harness([sse(list(steps)), sse(done, "end_turn")])
        ex = h.agent.executor
        ex.bind_actions = True
        h.agent.stream_actions = False
        left = list(fronts)
        ex.front = lambda: left.pop(0) if len(left) > 1 else left[0]
        winapps.places = lambda: dict(seen or {})
        if controls:
            ex.control_at = lambda x, y: controls[0]
        h.run("go")
        results = tool_results(h.api.requests[1])
        said = [r["content"] if isinstance(r["content"], str) else r["content"][0]["text"]
                for r in results]
        return h, results, said

    click = member("t1", "left_click", coordinate=[10, 10])
    typing = member("t2", "type", text="hello")
    try:
        h, results, said = go(click, typing, fronts=[one])
        check("on the same screen everything is done", len(h.computer.did) >= 2
              and not any("Not done" in text for text in said), str(h.computer.did))
        h, results, said = go(click, typing, fronts=[one, two])
        check("another window has come to the front: the click is not made",
              h.computer.did == [] and "the screen changed" in said[0] and "'Second'" in said[0],
              f"{h.computer.did} {said}")
        check("nothing after it either", results[1]["is_error"] and "hello" not in str(h.computer.did))
        check("and the model is shown the screen as it is now", has_image(results[0]))
        h, _r, said = go(typing, fronts=[one, two])
        check("typing does not go to a window that was not there", h.computer.did == []
              and "Not done" in said[0])
        h, _r, said = go(click, fronts=[one, (11, (50, 0, 950, 600))])
        check("a window that has moved: the click is not made", h.computer.did == []
              and "moved or changed size" in said[0], str(said))
        h, _r, said = go(custom("t1", "open_app", name="notepad"), typing, fronts=[one, two])
        check("opening a program and typing into it, in one turn, is fine",
              "hello" in str(h.computer.did) and "Not done" not in str(said), f"{h.computer.did} {said}")
        h, _r, said = go(custom("t1", "open_app", name="notepad"),
                         member("t2", "left_click", coordinate=[5, 5]), fronts=[one, two])
        check("clicking a point in it is not: nobody has seen it yet",
              "'click'" not in str(h.computer.did) and "Not done" in said[1], f"{h.computer.did} {said}")
        h, _r, said = go(click, member("t2", "left_click", coordinate=[300, 300]),
                         fronts=[one, one, two], seen={11: one[1], 22: two[1]})
        check("a second window that was in the picture can be clicked on and then in",
              "Not done" not in str(said) and len(h.computer.did) >= 2, f"{h.computer.did} {said}")
        h, _r, said = go(click, typing, fronts=[None])
        check("with nothing to go by (one of our own windows is in front) nothing is refused",
              "Not done" not in str(said))

        # The page moved under the point.
        delete = {"name": "Delete", "type": "Button", "ref": "e5"}
        uia.where = lambda ref, timeout=0.5: (0, 0, 40, 40)
        h, _r, said = go(click, fronts=[one], controls=[delete])
        check("a control that is still under the point is clicked there",
              "had moved" not in said[0] and "'click'" in str(h.computer.did), str(said))
        uia.where = lambda ref, timeout=0.5: (0, 300, 40, 340)
        uia.reveal = lambda ref, timeout=2.5: {"point": (20, 320)}
        h, _r, said = go(click, fronts=[one], controls=[delete])
        check("one that has moved is clicked where it is now, though another of the same "
              "name may be under the point", "had moved" in said[0]
              and "[10, 10]" not in str(h.computer.did), f"{said} {h.computer.did}")

        def gone(ref, timeout=0.5):
            raise uia.ControlGone("gone")

        uia.where = gone
        there = [{"name": "Buy now", "type": "Button"}]
        original = go

        def with_there(found):
            h = Harness([sse([click, typing]), sse(done, "end_turn")])
            uia.element_at = lambda x, y, timeout=0.5: found
            ex = h.agent.executor
            ex.bind_actions, h.agent.stream_actions = True, False
            ex.front, ex.control_at = (lambda: one), (lambda x, y: delete)
            h.run("go")
            return h, tool_results(h.api.requests[1])

        h, results = with_there(there[0])
        check("one that has gone, with something else in its place: not clicked",
              h.computer.did == [] and "not at that point any more" in str(results[0]["content"]),
              str(h.computer.did))
        h, results = with_there({"name": "Delete", "type": "Button"})
        check("one that the page has made anew in the same place is clicked",
              "'click'" in str(h.computer.did))
        send = {"name": "Send", "type": "Button", "ref": "e6"}
        uia.where = lambda ref, timeout=0.5: (0, 300, 40, 340)
        h, _r, said = go(click, fronts=[one], controls=[send])
        check("a Send button that has moved still asks first",
              h.asked and "Send" in h.asked[0][0], str(h.asked))
    finally:
        uia.where, uia.reveal, winapps.places, tools.window_title = real


def test_beside_notifications() -> None:
    print("the corner where Windows shows notifications")
    comp = Computer()
    m = comp._pick_monitor()
    edge = m.left + m.width
    kept = comp.beside_notifications((m.left, 0, edge, 500))
    check("is left out when looking whether a page is empty",
          kept[:2] == (m.left, 0) and kept[3] == 500 and kept[2] <= edge - 390, str(kept))
    check("a window that does not reach it is seen whole",
          comp.beside_notifications((m.left, 0, m.left + 400, 500)) == (m.left, 0, m.left + 400, 500))
    kept = comp.beside_notifications((edge - 300, 0, edge, 500))
    check("and one that is all there keeps half", kept[2] - kept[0] == 150, str(kept))


def test_points_as_text() -> None:
    print("a click point written as text")
    read = tools._read_points
    check("two numbers in brackets are read as the point they are",
          read({"coordinate": "[720, 313]"}) == {"coordinate": [720.0, 313.0]}
          and read({"start_coordinate": " [ 1.5,2 ] "}) == {"start_coordinate": [1.5, 2.0]})
    check("a proper point is left alone", read({"coordinate": [7, 3]}) == {"coordinate": [7, 3]})
    odd = ("[720]", "720, 313", "[720, 313, 4]", "[720, x]", "e12", "")
    check("anything less plain is not guessed at",
          all(read({"coordinate": text}) == {"coordinate": text} for text in odd))
    h = Harness([sse([member("t1", "left_click", coordinate="[10, 20]")]),
                 sse([{"type": "text", "text": "Done."}], "end_turn")])
    h.run("click it")
    check("and the click is made", not tool_results(h.api.requests[1])[0].get("is_error"))


def test_which_are_listed() -> None:
    print("a page with more controls than the list has room for")
    pick = tools._which_to_list
    check("all of them when there is room", pick(5, [2], 60) == [0, 1, 2, 3, 4])
    chosen = pick(240, [3, 100, 236, 237], 60)
    check("otherwise as many as there is room for, in the page's order",
          len(chosen) == 60 and chosen == sorted(set(chosen)))
    check("with every field to fill in", {3, 100, 236, 237} <= set(chosen))
    check("what was added last (a message being written)", {238, 239} <= set(chosen))
    check("and the beginning", {0, 1, 2} <= set(chosen))
    check("a page of nothing but fields still fits", len(pick(200, list(range(200)), 60)) == 60)


def test_timing_log() -> None:
    print("one line of timing per turn")
    turnlog.PATH.unlink(missing_ok=True)
    h = Harness([sse([member("toolu_1", "left_click", coordinate=[10, 10]),
                      member("toolu_2", "type", text="my secret plan")]),
                 sse([custom("toolu_3", "find", query="")]),
                 sse([{"type": "text", "text": "All done."}], "end_turn")])
    h.run("write down my secret plan")
    raw = turnlog.PATH.read_text(encoding="utf-8")
    lines = [json.loads(line) for line in raw.splitlines()]
    check("a line for every turn, the last one included",
          [line["turn"] for line in lines] == [1, 2, 3]
          and all(line["kind"] == "turn" and line["request"] == 1 for line in lines))
    first = lines[0]
    check("with where its time went", all(isinstance(first[part], (int, float)) for part in (
        "whole_s", "model_s", "first_word_s", "actions_s", "between_s", "settle_s", "page_s",
        "screenshot_s")) and first["whole_s"] >= first["model_s"], str(first))
    check("which tools ran and whether they worked",
          [(a["tool"], a["ok"]) for a in first["actions"]] == [("left_click", True), ("type", True)]
          and lines[1]["actions"][0]["ok"] is False)
    check("the tokens and the cost", first["tokens"] == {
        "new": 1200, "cache_write": 300, "cache_read": 5000, "out": 40} and first["cost"] > 0)
    check("and nothing of what was said or typed", "secret" not in raw and "All done" not in raw)
    real, turnlog.PATH = turnlog.PATH, pathlib.Path("Z:/nowhere/at all/turns.jsonl")
    try:
        turnlog.write("turn", x=1)
        check("a log that cannot be written stops nothing", True)
    finally:
        turnlog.PATH = real


def test_drawing() -> None:
    print("drawing with strokes")
    lines = strokes.expand([{"points": [[100, 100], [200, 100], [200, 200]]},
                            {"points": [[100, 100], [200, 100], [200, 200]], "smooth": False,
                             "closed": True},
                            {"ellipse": [300, 300, 50, 30]},
                            {"ellipse": [300, 300, 50, 50], "start": 0, "end": 90},
                            [[5, 5], [9, 9]]])
    curve, square, oval, arc, bare = lines

    def gaps(path):
        return [((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5 for a, b in zip(path, path[1:])]

    check("a few points become a closely spaced line through every one of them",
          max(gaps(curve)) < 6 and all(min(((x - px) ** 2 + (y - py) ** 2) ** 0.5
                                           for x, y in curve) < 0.01
                                       for px, py in ((100, 100), (200, 100), (200, 200))))
    check("a smooth stroke rounds its corner, a plain one keeps it",
          any(y < 99.5 or x > 200.5 for x, y in curve)
          and all(y >= 100 and x <= 200 for x, y in square))
    check("a closed stroke comes back to its start", square[0] == square[-1])
    check("an ellipse is drawn all the way round",
          abs(oval[0][0] - oval[-1][0]) < 0.01 and abs(oval[0][1] - oval[-1][1]) < 0.01
          and max(x for x, _ in oval) > 349 and min(x for x, _ in oval) < 251
          and max(y for _, y in oval) > 329)
    check("an arc runs from its start angle to its end angle (90 is down the screen)",
          arc[0] == (350.0, 300.0) and abs(arc[-1][0] - 300) < 0.01 and abs(arc[-1][1] - 350) < 0.01)
    check("a bare list of points is a stroke too", bare[0] == (5.0, 5.0) and bare[-1] == (9.0, 9.0))
    for bad, why in (([], "non-empty"), ([{"points": []}], "points"),
                     ([{"ellipse": [1, 2, 3]}], "ellipse"), ([{"points": [[1, "a"]]}], "number"),
                     ([{"points": [[0, 0], [1e9, 0]]}], "outside"),
                     ([{"points": [[0, 0], [19000, 0]] * 900}], "too much")):
        try:
            strokes.expand(bad)
            refused = ""
        except ValueError as err:
            refused = str(err)
        check(f"refused, with the reason: {why}", why in refused, refused)

    h = Harness([sse([custom("toolu_1", "draw_strokes",
                             strokes=[{"points": [[100, 100], [200, 150], [300, 100]]},
                                      {"ellipse": [200, 200, 40, 40]},
                                      {"points": [[50, 50]]}])]),
                 sse([custom("toolu_2", "draw_strokes", strokes=[{"points": [[10, 10], [99999, 5]]}])]),
                 sse([custom("toolu_3", "draw_strokes", strokes="a cat")]),
                 sse([{"type": "text", "text": "Drawn."}], "end_turn")])
    h.run("draw a cat")
    (result,) = tool_results(h.api.requests[1])
    drawn = h.computer.drawn
    m = h.computer.monitor
    check("the model's strokes reach the pen as lines of screen points, in order",
          h.computer.did[0][0] == "draw" and len(drawn) == 3 and len(drawn[0]) > 20
          and len(drawn[1]) > 20 and len(drawn[2]) == 1
          and all(m.contains(x, y) for path in drawn for x, y in path))
    check("and it is told what was drawn, with the screen after",
          "Drew 3 strokes" in str(result["content"]) and has_image(result))
    (outside,) = tool_results(h.api.requests[2])
    check("a stroke that leaves the screenshot is refused, and nothing is drawn",
          outside.get("is_error") and "outside" in str(outside["content"])
          and len([d for d in h.computer.did if d[0] == "draw"]) == 1)
    (nonsense,) = tool_results(h.api.requests[3])
    check("as is input that is not strokes at all", nonsense.get("is_error"))

    # The pen itself: where the mouse goes, without a real mouse.
    comp = Computer()
    moves: list[tuple[int, int]] = []
    presses: list[str] = []
    real = (computer_module._send, computer_module.cursor_pos, Computer._move_to,
            Computer._glide_to, computer_module.modifiers_held)
    computer_module._send = lambda inputs: presses.extend(
        "down" if i.mi.dwFlags & 0x0002 else "up" if i.mi.dwFlags & 0x0004 else "other"
        for i in inputs)
    computer_module.cursor_pos = lambda: moves[-1] if moves else (0, 0)

    def move(self, sx, sy):
        moves.append((sx, sy))
        self._agent_cursor = (sx, sy)

    Computer._move_to = move
    Computer._glide_to = move
    comp.modifier_wait = 0.0
    computer_module.modifiers_held = lambda: False
    try:
        began = time.perf_counter()
        comp.draw_paths([[(100, 100), (400, 100), (400, 300)], [(50, 50)]])
        took = time.perf_counter() - began
    finally:
        (computer_module._send, computer_module.cursor_pos, Computer._move_to,
         Computer._glide_to, computer_module.modifiers_held) = real
    steps = [((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5 for a, b in zip(moves, moves[1:])]
    check("the pen presses once per stroke", presses == ["down", "up", "down", "up"], str(presses))
    check("moves in small steps through every point",
          (400, 100) in moves and (400, 300) in moves and moves[-1] == (50, 50)
          and sorted(steps)[-2] <= 6, str(sorted(steps)[-3:]))
    check("at a steady, visible speed", 0.2 < took < 1.5, f"{took:.2f}s")

    # Words that arrive as it finishes: it carries on, no new request needed.
    h = Harness([sse([{"type": "text", "text": "Chrome is open."}], "end_turn"),
                 sse([{"type": "text", "text": "Gmail is open too."}], "end_turn")])
    h.agent.executor.list_controls = False
    real_send = h.agent._send

    def send(client):
        result = real_send(client)
        if len(h.api.requests) == 1:
            h.agent.executor.post_update("<voice_request_update>and gmail</voice_request_update>")
        return result

    h.agent._send = send
    reply = h.run("open chrome")
    second = h.api.requests[1]["messages"]
    check("newer words that arrive as it finishes are carried on in the same request",
          reply == "Gmail is open too." and second[-1]["role"] == "user"
          and "and gmail" in second[-1]["content"][0]["text"])


def test_pasting() -> None:
    print("pasting text")
    from voicepilot import clipboard
    h = Harness([sse([custom("toolu_1", "paste_text", text="x = 1")]),
                 sse([{"type": "text", "text": "Stopped."}], "end_turn")])
    uia.focused_is_password = lambda timeout=0.6: True
    h.run("paste the secret")
    (result,) = tool_results(h.api.requests[1])
    check("never into a password box", result.get("is_error")
          and "password" in str(result["content"]) and not h.computer.did)

    # The clipboard is borrowed, and given back.
    held = {"text": "the user's own copy", "busy": False}
    seen: list[str] = []
    real = (clipboard.snapshot, clipboard.set_text, clipboard.restore, computer_module._send,
            computer_module.modifiers_held)
    clipboard.snapshot = lambda: [(13, held["text"])]
    clipboard.set_text = lambda text: held.__setitem__("text", text)
    clipboard.restore = lambda saved: held.__setitem__("text", saved[0][1]) or True
    keys: list[tuple[int, bool]] = []

    def send(inputs):
        for i in inputs:
            keys.append((i.ki.wVk, bool(i.ki.dwFlags & 0x0002)))
            if i.ki.wVk == 0x56 and not i.ki.dwFlags & 0x0002:
                seen.append(held["text"])       # what the app would paste at that moment

    computer_module._send = send
    computer_module.modifiers_held = lambda: False
    comp = Computer()
    try:
        comp.paste_text("def f():\n    return 1\n")
    finally:
        (clipboard.snapshot, clipboard.set_text, clipboard.restore, computer_module._send,
         computer_module.modifiers_held) = real
    check("Ctrl+V is pressed while the text is on the clipboard",
          seen == ["def f():\n    return 1\n"]
          and keys == [(0x11, False), (0x56, False), (0x56, True), (0x11, True)], str(keys))
    check("and the user's own clipboard is put back", held["text"] == "the user's own copy")


def test_controls_listed() -> None:
    print("the controls list goes with each screenshot")
    h = Harness([sse([member("toolu_1", "left_click", coordinate=[10, 10])]),
                 sse([{"type": "text", "text": "Done."}], "end_turn")])
    h.agent.executor.list_controls = True
    m = h.computer._pick_monitor()
    centre = (m.left + m.width // 2, m.top + m.height // 2)
    box = (centre[0] - 40, centre[1] - 10, centre[0] + 40, centre[1] + 10)

    def control(ref, kind, name, off=False, state="", area=1600):
        return {"ref": ref, "type": kind, "name": name, "value": "", "center": centre,
                "rect": box, "offscreen": off, "state": state, "enabled": True,
                "focused": False, "area": area}

    real = uia.snapshot
    uia.snapshot = lambda hwnd, include_text=False, timeout=2.0, whole_window=False: {
        "dialog": "", "items": [control("e1", "Button", "Compose"),
                                control("e2", "CheckBox", "Starred", state="checked", area=400),
                                control("e3", "Link", "Older messages", off=True),
                                control("e4", "Link", "Privacy", off=True)]}
    # (Windows has no window in front while the PC is locked, and then nothing is listed.)
    real_front = tools.user32.GetForegroundWindow
    tools.user32.GetForegroundWindow = lambda: real_front() or tools.user32.GetDesktopWindow()
    try:
        h.run("compose")
    finally:
        uia.snapshot = real
        tools.user32.GetForegroundWindow = real_front
    first = h.api.requests[0]["messages"][0]["content"]
    check("opening turn: text, screenshot, controls",
          [b["type"] for b in first] == ["text", "image", "text"]
          and 'e1 Button "Compose" at [' in first[2]["text"], str(first[-1])[:200])
    (res,) = tool_results(h.api.requests[1])
    check("and after actions too", 'e1 Button "Compose" at [' in res["content"][-1]["text"])
    listing = first[2]["text"]
    check("a control's setting is shown", 'CheckBox "Starred" (checked) at [' in listing)
    check("controls out of view are named, with their refs and without a point",
          listing.splitlines()[-1] == 'Out of view, further up or down (press scrolls to them): '
                                      'e3 "Older messages"; e4 "Privacy"', listing)
    check("a click on a checkbox is known not to open a page",
          h.agent.executor.kind_at(*centre) == "CheckBox")


if __name__ == "__main__":
    real = (winapps.open_url, winapps.open_app, winapps.focus_window,
            uia.focused_is_password, uia.element_at)
    try:
        for test in (test_happy_path, test_failure_stops_batch, test_stop_midway_then_continue,
                     test_errors_roll_back, test_downgrade, test_refusal_and_truncation,
                     test_guards, test_session_reset, test_small_conversations,
                     test_always_on, test_click_named, test_typed_and_no_screenshot,
                     test_streamed_actions, test_words_while_working, test_routing,
                     test_bad_connection, test_slow_pages, test_by_ref,
                     test_bound_to_the_screen, test_beside_notifications,
                     test_points_as_text, test_which_are_listed, test_timing_log,
                     test_drawing, test_pasting,
                     test_controls_listed):
            test()
    finally:
        (winapps.open_url, winapps.open_app, winapps.focus_window,
         uia.focused_is_password, uia.element_at) = real
    print(f"\nALL PASSED ({passed} checks)")
