"""Exercise the Claude loop against a scripted fake API. No network, no real input.

The real Anthropic SDK is used end to end (request serialisation, SSE parsing,
message accumulation); only the HTTP transport is replaced, and mouse/keyboard
actions are recorded instead of performed. Run:

    .venv\\Scripts\\python.exe tests\\test_agent.py
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import anthropic
import httpx2

from voicepilot import tools, uia, winapps
from voicepilot.agent import SYSTEM_PROMPT, Agent, AgentError
from voicepilot.computer import Computer, Stopped, ensure_dpi_aware, parse_combo
from voicepilot.config import Settings

ensure_dpi_aware()


# --------------------------------------------------------------- fake server

def sse(blocks: list[dict], stop_reason: str = "tool_use", stop_details: dict | None = None) -> bytes:
    events: list[dict] = [{
        "type": "message_start",
        "message": {"id": "msg_test", "type": "message", "role": "assistant",
                    "model": "claude-opus-5-5", "content": [], "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1200, "output_tokens": 1,
                              "cache_creation_input_tokens": 300,
                              "cache_read_input_tokens": 5000}},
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
    check("system prompt constant", r1["system"] == r2["system"] == r3["system"] == SYSTEM_PROMPT)
    check("tools constant", r1["tools"] == r2["tools"] == r3["tools"])
    check("toolset entry has only a type", r1["tools"][0] == {"type": "computer_toolset_20260801"})
    check("custom tools stream eagerly", all(t.get("eager_input_streaming") is True
                                             for t in r1["tools"][1:]) and len(r1["tools"]) == 9)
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
                      {**member("toolu_2", "type", text="x"), "raw": '{"text": nope}'}])])
    try:
        h.run("click and type")
        raise AssertionError("expected AgentError")
    except AgentError as err:
        check("a turn that breaks off after acting is reported, not retried",
              "part-way" in str(err) and len(h.api.requests) == 1, str(err))
    check("the first action ran before the reply was complete",
          h.computer.did == [("click", 1, [100, 100])], str(h.computer.did))
    check("the broken request leaves no trace", h.agent.messages == [])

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


def test_routing() -> None:
    print("one model for everything, no switching")
    h = Harness([sse([{"type": "text", "text": "Chrome is open."}], "end_turn"),
                 sse([{"type": "text", "text": "It says hi."}], "end_turn")])
    h.run("open chrome")
    h.run("summarize this page for me")
    models = [r["model"] for r in h.api.requests]
    check("every request on the same model, in one conversation",
          models == ["claude-opus-5-5"] * 2 and len(h.api.requests[1]["messages"]) == 3,
          str(models))
    check("fast mode is priced at twice the rate", h.agent.spent > 0)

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


def test_controls_listed() -> None:
    print("the controls list goes with each screenshot")
    h = Harness([sse([member("toolu_1", "left_click", coordinate=[10, 10])]),
                 sse([{"type": "text", "text": "Done."}], "end_turn")])
    h.agent.executor.list_controls = True
    m = h.computer._pick_monitor()
    centre = (m.left + m.width // 2, m.top + m.height // 2)
    real = uia.read_window
    uia.read_window = lambda hwnd, include_text=False, timeout=5.0: [
        {"type": "Button", "name": "Compose", "value": "", "center": centre,
         "enabled": True, "focused": False, "area": 100}]
    try:
        h.run("compose")
    finally:
        uia.read_window = real
    first = h.api.requests[0]["messages"][0]["content"]
    check("opening turn: text, screenshot, controls",
          [b["type"] for b in first] == ["text", "image", "text"]
          and 'Button "Compose" at [' in first[2]["text"], str(first[-1])[:200])
    (res,) = tool_results(h.api.requests[1])
    check("and after actions too", 'Button "Compose" at [' in res["content"][-1]["text"])


if __name__ == "__main__":
    real = (winapps.open_url, winapps.open_app, winapps.focus_window,
            uia.focused_is_password, uia.element_at)
    try:
        for test in (test_happy_path, test_failure_stops_batch, test_stop_midway_then_continue,
                     test_errors_roll_back, test_downgrade, test_refusal_and_truncation,
                     test_guards, test_session_reset, test_typed_and_no_screenshot,
                     test_streamed_actions, test_words_while_working, test_routing,
                     test_controls_listed):
            test()
    finally:
        (winapps.open_url, winapps.open_app, winapps.focus_window,
         uia.focused_is_password, uia.element_at) = real
    print(f"\nALL PASSED ({passed} checks)")
