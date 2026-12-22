"""Careful work, with the real Claude and your API key, on a made-up drawing app.

Nothing on the real desktop is touched: the "screen" Claude sees is a picture of a
simple sketching app kept in memory, and its pen strokes are drawn onto that picture.
So this shows what the careful engine actually produces, how long it takes and what
it costs, without taking over the mouse.

    .venv\\Scripts\\python.exe tests\\live_deep.py draw ["what to draw"] [--quick]
        [--engine MODEL:EFFORT[:fast]] [--cap DOLLARS] [--out NAME]
    .venv\\Scripts\\python.exe tests\\live_deep.py handover

draw      one drawing request, start to finish; the picture is saved to
          data\\live_draw.png. --quick does it with the everyday engine instead, to compare.
          --engine tries another model or effort as the careful engine; --cap stops the
          run once it has cost that much; --out names the picture.
handover  three requests whose wording does not give them away, to see whether the
          quick model passes the right ones on. Each is stopped at that decision.

A drawing costs about a dollar of API use and takes a minute or more (up to two
dollars and five minutes with --engine claude-fable-5-2:high); the hand-over check
about twenty cents.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from PIL import Image, ImageDraw  # noqa: E402

from voicepilot import config, router, uia, winapps  # noqa: E402

config.isolate_environment()

from voicepilot.agent import Agent, AgentError  # noqa: E402
from voicepilot.computer import Computer, Monitor, Stopped  # noqa: E402
from voicepilot.config import DATA_DIR, Settings  # noqa: E402

WIDTH, HEIGHT, BAR = 1280, 720, 52
COLOURS = [("Black", (25, 25, 25)), ("Grey", (130, 130, 130)), ("Brown", (133, 87, 48)),
           ("Red", (214, 48, 49)), ("Orange", (240, 140, 40)), ("Yellow", (247, 204, 46)),
           ("Green", (46, 160, 90)), ("Blue", (40, 110, 220)), ("Pink", (240, 140, 170)),
           ("White", (255, 255, 255))]
WIDTHS = [("Fine", 2), ("Medium", 5), ("Bold", 11)]


class Sketchpad(Computer):
    """A drawing app that exists only as a picture: a toolbar of colours and pen
    widths over a white canvas. Clicks on the toolbar pick them; strokes draw."""

    def __init__(self) -> None:
        super().__init__(detect_takeover=False)
        self.canvas = Image.new("RGB", (WIDTH, HEIGHT - BAR), (255, 255, 255))
        self.undo: list[Image.Image] = []
        self.colour, self.width = COLOURS[0][1], WIDTHS[0][1]
        self.buttons: list[tuple[tuple[int, int, int, int], str, object]] = []
        self.strokes = self.calls = 0
        self.did: list[str] = []
        x = 12
        for name, rgb in COLOURS:
            self.buttons.append(((x, 10, x + 32, 42), "colour", (name, rgb)))
            x += 40
        x += 30
        for name, width in WIDTHS:
            self.buttons.append(((x, 10, x + 78, 42), "width", (name, width)))
            x += 86

    def _screen(self) -> Image.Image:
        img = Image.new("RGB", (WIDTH, HEIGHT), (238, 240, 243))
        draw = ImageDraw.Draw(img)
        for (x0, y0, x1, y1), kind, value in self.buttons:
            if kind == "colour":
                chosen = value[1] == self.colour
                draw.rectangle((x0, y0, x1, y1), fill=value[1],
                               outline=(20, 90, 220) if chosen else (150, 150, 150),
                               width=3 if chosen else 1)
            else:
                chosen = value[1] == self.width
                draw.rectangle((x0, y0, x1, y1), fill=(210, 225, 250) if chosen else (255, 255, 255),
                               outline=(20, 90, 220) if chosen else (150, 150, 150),
                               width=2 if chosen else 1)
                draw.text((x0 + 8, y0 + 10), value[0], fill=(30, 30, 30))
        draw.text((WIDTH - 250, 20), "Sketchpad: pen selected. Ctrl+Z undoes.", fill=(90, 90, 90))
        img.paste(self.canvas, (0, BAR))
        return img

    def capture(self):
        self._monitor = Monitor(1, 0, 0, WIDTH, HEIGHT)
        self._scale, self._shot_size = 1.0, (WIDTH, HEIGHT)
        return self._screen(), (f"Screenshot {WIDTH}x{HEIGHT} of display 1 of 1. Active window: "
                                "'Untitled - Sketchpad'.")

    def peek(self, size=(96, 54), area=None):
        return Image.new("L", size, 128)

    def zoom(self, region):
        from voicepilot.computer import image_block
        x0, y0, x1, y1 = (int(v) for v in region)
        crop = self._screen().crop((x0, y0, x1, y1))
        scale = min(4.0, 1200 / max(crop.size))
        return [image_block(crop.resize((int(crop.width * scale), int(crop.height * scale)))),
                {"type": "text", "text": "Zoomed view."}]

    def _click(self, down, up, count, coordinate, text, screen=None):
        if coordinate is None:
            return "OK"
        x, y = self.to_screen(coordinate)
        for (x0, y0, x1, y1), kind, value in self.buttons:
            if x0 <= x <= x1 and y0 <= y <= y1:
                if kind == "colour":
                    self.colour = value[1]
                else:
                    self.width = value[1]
                self.did.append(f"picked {value[0]}")
                return "OK"
        if y > BAR:
            self._ink([[(x, y), (x, y)]])
        return "OK"

    def _ink(self, paths) -> None:
        self.undo.append(self.canvas.copy())
        del self.undo[:-30]
        draw = ImageDraw.Draw(self.canvas)
        r = self.width / 2
        for path in paths:
            points = [(x, y - BAR) for x, y in path]
            if len(points) > 1:
                draw.line(points, fill=self.colour, width=self.width, joint="curve")
            for x, y in (points[0], points[-1]):
                draw.ellipse((x - r, y - r, x + r, y + r), fill=self.colour)
            self.strokes += 1

    def draw_paths(self, paths):
        self.calls += 1
        self._ink(paths)
        self.did.append(f"drew {len(paths)} stroke(s)")
        return "OK"

    def left_click_drag(self, start_coordinate, coordinate, text=None):
        self._ink([[self.to_screen(start_coordinate), self.to_screen(coordinate)]])
        return "OK"

    def key(self, text, repeat=1):
        if "ctrl+z" in str(text).lower().replace(" ", "") and self.undo:
            for _ in range(max(1, int(repeat or 1))):
                if self.undo:
                    self.canvas = self.undo.pop()
            self.did.append("undid")
        return "OK"

    def mouse_move(self, coordinate):
        return "OK"

    def type(self, text):
        self.did.append(f"typed {text!r}")
        return "OK"

    def paste_text(self, text):
        self.did.append(f"pasted {len(text)} characters")
        return "OK"

    def scroll(self, scroll_direction, scroll_amount, coordinate=None, text=None):
        return "OK"

    def release_all(self):
        pass


class Turns(logging.Handler):
    """Counts the times Claude was asked and the time it took to answer."""

    def __init__(self) -> None:
        super().__init__()
        self.turns: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if message.startswith("step:") or message.startswith("turn "):
            self.turns.append(message)


def make(deep_work: bool, engine: router.Engine | None = None,
         steps: int = 8) -> tuple[Agent, Sketchpad, Turns]:
    winapps.describe_windows = lambda limit=12: '1. "Untitled - Sketchpad" (sketchpad.exe) [active]'
    uia.focused_is_password = lambda timeout=0.6: False
    uia.element_at = lambda x, y, timeout=0.5: None
    settings = Settings(listen_mode="hold", deep_work=deep_work, max_steps=steps, sounds=False)
    pad = Sketchpad()
    status: list[str] = []
    agent = Agent(settings, pad, lambda action, details: False, status.append)
    agent.executor.list_controls = False        # the made-up app has no real window
    agent.executor.watch_pages = False
    if engine is not None:
        agent._deep_engine = engine
    turns = Turns()
    logging.getLogger("voicepilot.agent").addHandler(turns)
    logging.getLogger("voicepilot.agent").setLevel(logging.INFO)
    return agent, pad, turns


def draw(request: str, quick: bool, engine: router.Engine | None = None,
         cap: float = 0.0, name: str = "") -> None:
    agent, pad, turns = make(deep_work=not quick, engine=engine, steps=14 if cap else 8)
    stop = threading.Event()
    if cap:
        real_account = agent._account

        def account(response) -> None:
            real_account(response)
            if agent.spent > cap:
                stop.set()                      # enough spent: end the run here

        agent._account = account
    began = time.perf_counter()
    try:
        reply = agent.run(request, stop, typed=True)
    except (AgentError, Stopped) as err:
        reply = f"(did not finish: {err or 'stopped at the spending cap'})"
    took = time.perf_counter() - began
    out = DATA_DIR / (name or ("live_draw_quick.png" if quick else "live_draw.png"))
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    pad._screen().save(out)
    asked = sum(1 for line in turns.turns if line.startswith("step:"))
    print(f"request:  {request}")
    print(f"engine:   {agent.engine.model}, {agent.engine.effort} effort"
          + (", fast mode" if agent.engine.fast else ""))
    print(f"reply:    {reply}")
    print(f"took:     {took:.0f}s, Claude asked {asked} time(s)")
    print(f"drew:     {pad.strokes} strokes in {pad.calls} call(s); {', '.join(pad.did)}")
    print(f"cost:     about ${agent.spent:.2f}")
    for line in turns.turns:
        print("          " + line[:150])
    print(f"picture:  {out}")


def handover() -> None:
    cases = [("I need a little program that renames my photos by the date they were taken", True),
             ("can you come up with a toast for my sister's wedding and put it in here", True),
             ("pick the blue colour", False)]
    spent = 0.0
    right = 0
    for request, expected in cases:
        if router.needs_depth(request):
            print(f"(the wording alone already sends this to the careful engine: {request})")
        agent, pad, _turns = make(deep_work=True)
        stop = threading.Event()
        handed: list[str] = []
        real_use = agent._use

        def use(engine, why, real_use=real_use, handed=handed, stop=stop):
            real_use(engine, why)
            if engine.deep:
                handed.append(why)
                stop.set()                      # the decision is all this check is after

        agent._use = use
        began = time.perf_counter()
        try:
            agent.run(request, stop, typed=True)
        except (Stopped, AgentError):
            pass
        got = bool(handed)
        right += got == expected
        spent += agent.spent
        print(f"{'ok ' if got == expected else 'NOT'} {'handed over' if got else 'kept':11} "
              f"in {time.perf_counter() - began:.1f}s: {request}"
              + (f"   [{handed[0]}]" if handed else ""))
    print(f"\n{right} of {len(cases)} as expected; about ${spent:.2f} of API use")


def option(args: list[str], flag: str) -> str:
    if flag not in args:
        return ""
    at = args.index(flag)
    value = args[at + 1]
    del args[at:at + 2]
    return value


if __name__ == "__main__":
    args = sys.argv[1:]
    quick = "--quick" in args
    args = [a for a in args if a != "--quick"]
    chosen, cap, name = option(args, "--engine"), option(args, "--cap"), option(args, "--out")
    engine = None
    if chosen:
        parts = chosen.split(":")
        engine = router.Engine(parts[0], parts[1], fast="fast" in parts[2:], deep=True)
    mode = args[0] if args else "draw"
    if mode == "handover":
        handover()
    else:
        draw(args[1] if len(args) > 1 else
             "Draw a detailed picture of a cat sitting on a windowsill, with the moon outside.",
             quick, engine, float(cap or 0), name)
