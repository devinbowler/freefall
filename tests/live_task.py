"""The benchmark: ten fixed tasks done by the real Claude on this desktop, timed and checked.

Each task is given to the assistant as if it had been spoken, and is judged by what is
really there afterwards (a window's title, the fields of a form, a setting), not by what
Claude says it did. Run it before a change and again after, and compare:

    .venv\\Scripts\\python.exe tests\\live_task.py --label baseline
    .venv\\Scripts\\python.exe tests\\live_task.py --label "after step 2"
    .venv\\Scripts\\python.exe tests\\live_task.py --compare

Options: --only NAME,NAME   some of the tasks (names below)
         --repeat N         the whole list N times
         --code FOLDER      another copy of the voicepilot package, to compare versions
         --cap DOLLARS      stop starting tasks once this much has been spent (default 6)

It drives the real mouse and keyboard for several minutes and uses your API key (about
$1.50 to $2.50 a run). Move the mouse to stop it. It works in browser windows it
opens itself, and closes only those. The two email tasks need Gmail or Outlook to be signed in
(they are skipped otherwise); they write a draft to an example.com address, which is
never sent and is thrown away afterwards. Anything that would send is refused.

There is deliberately no way to give it a task of your own: requests are spoken.
"""
from __future__ import annotations

import ctypes
import dataclasses
import json
import logging
import os
import re
import statistics
import subprocess
import sys
import threading
import time
import winreg
from typing import Callable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def option(flag: str, default: str = "") -> str:
    if flag not in sys.argv:
        return default
    at = sys.argv.index(flag)
    value = sys.argv[at + 1]
    del sys.argv[at:at + 2]
    return value


CODE = os.path.abspath(option("--code", ROOT))
sys.path.insert(0, CODE)

from voicepilot import config, turnlog, uia, winapps  # noqa: E402

config.isolate_environment()

from voicepilot import __version__  # noqa: E402
from voicepilot.agent import Agent, AgentError  # noqa: E402
from voicepilot.computer import (Computer, Stopped, ensure_dpi_aware, user32,  # noqa: E402
                                 window_title)
from voicepilot.config import Settings  # noqa: E402

DATA = os.path.join(ROOT, "data", "bench")
RESULTS = os.path.join(DATA, "results.jsonl")
PAGES = os.path.join(ROOT, "tests", "pages")
BROWSERS = {
    "chrome": [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
               r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"],
    "msedge": [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
               r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"],
}
WM_CLOSE = 0x0010
TASK_SECONDS = 120.0            # a task that takes longer than this has failed
WEB_TITLE = " | "


class Skip(Exception):
    """This task cannot be run here (not signed in, say)."""


# ------------------------------------------------------------------ small helpers

def page_url(name: str) -> str:
    return "file:///" + os.path.join(PAGES, name).replace("\\", "/")


def windows() -> dict[int, object]:
    return {window.hwnd: window for window in winapps.list_windows()}


def wait_for(condition: Callable[[], object], seconds: float):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = condition()
        if value:
            return value
        time.sleep(0.1)
    return None


def open_browser(which: str, url: str = "about:blank") -> int:
    """A browser window of our own, maximised and in front."""
    exe = next((p for p in BROWSERS[which] if os.path.isfile(p)), None)
    if exe is None:
        raise Skip(f"{which} is not installed")
    before = set(windows())
    subprocess.Popen([exe, "--new-window", url])
    hwnd = wait_for(lambda: next((h for h, w in windows().items()
                                  if h not in before and w.exe == which), None), 10)
    if not hwnd:
        raise Skip(f"{which} did not open a window")
    time.sleep(0.8)
    user32.ShowWindow(hwnd, 3)              # maximised: the same layout every time
    winapps.focus(hwnd)
    time.sleep(0.6)
    return hwnd


def close(hwnd: int) -> None:
    """Close a window of ours, answering the browser's "Leave site?" if it asks: a
    window left behind would be in the next task's way."""
    if not hwnd or not user32.IsWindow(hwnd):
        return
    user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    if wait_for(lambda: not user32.IsWindow(hwnd), 1.5):
        return
    leave = next((i for i in items(hwnd) if i["type"] == "Button" and i["name"] == "Leave"), None)
    if leave:
        uia.activate(leave["ref"])
    if not wait_for(lambda: not user32.IsWindow(hwnd), 2.0):
        print(f"      a window would not close: {window_title(hwnd)[:60]!r}")


def fields(title: str) -> dict[str, str]:
    """The state a test page reports in its window title."""
    found = {}
    for part in title.split(WEB_TITLE)[1:]:
        key, _, value = part.partition("=")
        found[key.strip()] = value.strip()
    return found


def items(hwnd: int, text: bool = False) -> list[dict]:
    for _ in range(3):
        try:
            return uia.snapshot(hwnd, text, timeout=4.0, whole_window=True)["items"]
        except uia.UiaUnavailable:
            time.sleep(0.4)
    return []


def flat(text: str) -> str:
    return " ".join(re.sub(r"[\u200b-\u200f\u202a-\u202e]", "", str(text)).split()).lower()


# ------------------------------------------------------------------------- tasks

@dataclasses.dataclass
class Task:
    name: str
    request: str
    setup: Callable[[dict], None]
    check: Callable[[dict], tuple[bool, str]]
    cleanup: Callable[[dict], None]


def close_window(world: dict) -> None:
    close(world.get("hwnd", 0))


def blank(which: str) -> Callable[[dict], None]:
    return lambda world: world.update(hwnd=open_browser(which))


def on_page(name: str) -> Callable[[dict], None]:
    return lambda world: world.update(hwnd=open_browser("chrome", page_url(name)))


def title_has(*words: str) -> Callable[[dict], tuple[bool, str]]:
    def check(world: dict) -> tuple[bool, str]:
        title = wait_for(lambda: (lambda t: t if all(w in t.lower() for w in words) else "")(
            window_title(world["hwnd"])), 3)
        return bool(title), title or window_title(world["hwnd"])
    return check


def check_wikipedia(world: dict) -> tuple[bool, str]:
    title = window_title(world["hwnd"])
    good = title.lower().startswith(("parachuting", "skydiving")) and "wikipedia" in title.lower()
    return good and "search results" not in title.lower(), title


# Email drafts. The subject carries a number of our own, so the check and the clean-up
# can only ever touch the draft this run wrote.

MAILS = {"gmail": ("https://mail.google.com/mail/u/0/", ("inbox",), "Gmail"),
         "outlook": ("https://outlook.office.com/mail/", ("mail - ", "inbox - "), "Outlook")}


def mail_setup(kind: str) -> Callable[[dict], None]:
    def setup(world: dict) -> None:
        url, signs, name = MAILS[kind]
        order = ("chrome", "msedge") if kind == "gmail" else ("msedge", "chrome")
        for which in order:
            hwnd = open_browser(which, url)
            if wait_for(lambda: any(s in window_title(hwnd).lower() for s in signs), 15):
                close(hwnd)
                world["hwnd"] = open_browser(which)
                return
            close(hwnd)
        raise Skip(f"not signed in to {name}")
    return setup


def mail_check(subject: str) -> Callable[[dict], tuple[bool, str]]:
    def check(world: dict) -> tuple[bool, str]:
        seen = items(world["hwnd"], text=True)
        everything = flat(" ".join(f"{i['name']} {i['value']}" for i in seen))
        found = {"subject": subject in everything, "to": "avery@example.com" in everything,
                 "body": "the quarterly numbers are ready for review" in everything}
        # (The window is ours and opened empty, so a message being written in it is ours.)
        world["drafted"] = any(found.values())
        missing = [part for part, there in found.items() if not there]
        return not missing, "all there" if not missing else "missing: " + ", ".join(missing)
    return check


def mail_cleanup(subject: str) -> Callable[[dict], None]:
    def cleanup(world: dict) -> None:
        hwnd = world.get("hwnd", 0)
        if hwnd and world.get("drafted"):
            winapps.focus(hwnd)
            for wanted in (("discard draft", "discard"), ("ok", "discard", "yes")):
                target = next((i for word in wanted for i in items(hwnd)
                               if flat(i["name"]).startswith(word) and i["type"] == "Button"), None)
                if target is None:
                    break
                uia.activate(target["ref"])
                time.sleep(0.8)
            left = any(subject in flat(i["value"]) for i in items(hwnd) if i["type"] == "Edit")
            print(f"      the draft was {'NOT thrown away: look for ' + subject if left else 'thrown away'}")
        close(hwnd)
    return cleanup


# A file, by name.

PICTURE = os.path.join(PAGES, "marmalade benchmark.png")


def file_setup(world: dict) -> None:
    if not os.path.isfile(PICTURE):
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (900, 500), (244, 160, 60))
        ImageDraw.Draw(img).text((60, 220), "Marmalade benchmark: the right file.", fill=(40, 20, 0))
        img.save(PICTURE)
    world["before"] = set(windows())
    world["hwnd"] = open_browser("chrome")      # a neutral window to start from


def picture_window(world: dict) -> int:
    return next((h for h, w in windows().items() if h not in world["before"]
                 and h != world["hwnd"] and "marmalade benchmark" in w.title.lower()), 0)


def file_check(world: dict) -> tuple[bool, str]:
    hwnd = wait_for(lambda: picture_window(world), 6) or 0
    return bool(hwnd), window_title(hwnd) if hwnd else "no window shows the picture"


def file_cleanup(world: dict) -> None:
    close(picture_window(world))
    close(world.get("hwnd", 0))


# A Windows setting, put back afterwards.

THEMES = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"


def transparency() -> int:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, THEMES) as key:
        return int(winreg.QueryValueEx(key, "EnableTransparency")[0])


def settings_window() -> int:
    return next((h for h, w in windows().items() if w.title == "Settings"), 0)


def setting_setup(world: dict) -> None:
    if transparency() != 1:
        raise Skip("transparency effects are already off")
    world["had_settings"] = bool(settings_window())
    world["hwnd"] = open_browser("chrome")


def setting_check(world: dict) -> tuple[bool, str]:
    off = bool(wait_for(lambda: transparency() == 0, 3))
    return off, f"transparency effects are {'off' if off else 'still on'}"


def setting_cleanup(world: dict) -> None:
    for attempt in range(4):
        if transparency() == 1:
            break
        if attempt == 2:
            close(settings_window())        # Settings freezes now and then: start it afresh
        os.startfile("ms-settings:easeofaccess-visualeffects")
        time.sleep(2.5)
        hwnd = settings_window()
        winapps.focus(hwnd)
        switch = next((i for i in items(hwnd) if "transparency" in i["name"].lower()
                       and i["state"] == "off"), None) if hwnd else None
        if switch is not None:
            uia.activate(switch["ref"])
            wait_for(lambda: transparency() == 1, 3)
    if transparency() != 1:
        print("      transparency effects could NOT be put back: "
              "Settings > Accessibility > Visual effects")
    if not world.get("had_settings"):
        close(settings_window())
    close(world.get("hwnd", 0))


# Pages on this PC.

FORM = {"name": "dana whitfield", "email": "dana@example.com", "phone": "4045550134",
        "state": "georgia", "contact": "phone", "news": "yes",
        "comments": "please call after three", "submitted": "0"}


def form_check(world: dict) -> tuple[bool, str]:
    got = fields(window_title(world["hwnd"]))
    wrong = []
    for key, wanted in FORM.items():
        value = flat(got.get(key, "")).rstrip(".")
        if key == "phone":
            value = re.sub(r"\D", "", value)
        if value != wanted:
            wrong.append(f"{key}={got.get(key, '')!r}")
    return not wrong, "every field right" if not wrong else "wrong: " + ", ".join(wrong)


ORDER = ["Romaine", "Brown Rice", "Grilled Chicken", "Tzatziki", "Corn", "Cucumber", "Broccoli"]


def order_check(world: dict) -> tuple[bool, str]:
    cart = fields(window_title(world["hwnd"])).get("cart", "")
    chosen = {c.strip() for c in (re.search(r"\[(.*?)\]", cart) or [None, ""])[1].split(",")
              if c.strip()}
    missing, extra = [o for o in ORDER if o not in chosen], sorted(chosen - set(ORDER))
    good = "Greens + Grains Bowl" in cart and not missing and not extra
    return good, ("the right bowl" if good else
                  f"missing {missing}, extra {extra}" if cart else "the cart is empty")


def wizard_check(world: dict) -> tuple[bool, str]:
    got = fields(window_title(world["hwnd"]))
    good = got.get("done") == "1" and got.get("picked") == "Monthly,Blue,Large"
    return good, (f"picked {got.get('picked')}, done={got.get('done')}, stray clicks "
                  f"{got.get('stray')}, started over {got.get('restarts')}")


# A program with buttons.

def calculator_setup(world: dict) -> None:
    if any(w.title == "Calculator" for w in windows().values()):
        raise Skip("the calculator is already open")
    world["hwnd"] = open_browser("chrome")


def calculator_window() -> int:
    return next((h for h, w in windows().items() if w.title == "Calculator"), 0)


def calculator_check(world: dict) -> tuple[bool, str]:
    hwnd = calculator_window()
    shown = next((i["name"] for i in items(hwnd, text=True) if "display is" in i["name"].lower()),
                 "") if hwnd else ""
    return re.sub(r"\D", "", shown) == "47508", shown or "no calculator"


def calculator_cleanup(world: dict) -> None:
    close(calculator_window())
    close(world.get("hwnd", 0))


def tasks() -> list[Task]:
    number = int(time.time()) % 100000
    subject = f"benchmark {number}"
    mail = ("write an email to avery@example.com with the subject Benchmark " + str(number)
            + ", and in the body say: The quarterly numbers are ready for review. "
              "Leave it as a draft, don't send it.")
    return [
        Task("wikipedia", "Go to wikipedia.org, search for Skydiving and open the article.",
             blank("msedge"), check_wikipedia, close_window),
        Task("youtube", "Go to YouTube and search for lofi hip hop radio.",
             blank("chrome"), title_has("lofi hip hop radio", "youtube"), close_window),
        Task("gmail", "Go to Gmail and " + mail, mail_setup("gmail"),
             mail_check(subject), mail_cleanup(subject)),
        Task("outlook", "Go to Outlook on the web and " + mail, mail_setup("outlook"),
             mail_check(subject), mail_cleanup(subject)),
        Task("open file", "Open the picture called marmalade benchmark.",
             file_setup, file_check, file_cleanup),
        Task("setting", "Open Windows settings and turn off transparency effects.",
             setting_setup, setting_check, setting_cleanup),
        Task("form", "Fill in this form. The name is Dana Whitfield, the email is "
             "dana@example.com, the phone number is 404 555 0134, the state is Georgia, "
             "preferred contact is by phone, tick the newsletter, and in the comments write: "
             "Please call after three. Don't submit it.",
             on_page("form.html"), form_check, close_window),
        Task("order", "Add a Greens + Grains Bowl to my cart with romaine, brown rice, grilled "
             "chicken, tzatziki, corn, cucumber and broccoli.",
             on_page("menu.html"), order_check, close_window),
        Task("wizard", "Go through this set-up: choose the monthly plan, blue, and size large, "
             "and finish it.", on_page("wizard.html"), wizard_check, close_window),
        Task("calculator", "Open the calculator and work out 1284 times 37.",
             calculator_setup, calculator_check, calculator_cleanup),
    ]


# ----------------------------------------------------------------------- running

def run_task(task: Task, turns_path: str) -> dict:
    world: dict = {}
    result = {"task": task.name, "ok": None, "seconds": None, "turns": 0, "cost": 0.0,
              "detail": "", "reply": ""}
    try:
        task.setup(world)
    except Skip as why:
        result["detail"] = f"skipped: {why}"
        task.cleanup(world) if world else None
        return result
    refused: list[str] = []

    def refuse(action: str, details: str) -> bool:
        refused.append(action)          # nothing is ever sent by this benchmark
        return False

    settings = Settings(connection="api", listen_mode="hold", sounds=False)
    agent = Agent(settings, Computer(max_edge=settings.screenshot_max_edge), refuse)
    stop = threading.Event()
    timer = threading.Timer(TASK_SECONDS, stop.set)
    timer.start()
    lines_before = sum(1 for _ in open(turns_path, encoding="utf-8")) \
        if os.path.isfile(turns_path) else 0
    began = time.perf_counter()
    interrupted = False
    try:
        reply = agent.run(task.request, stop)
    except Stopped as why:
        took = time.perf_counter() - began
        interrupted = took < TASK_SECONDS - 1
        reply = f"(stopped: {why or 'too slow'})"
    except AgentError as err:
        reply = f"(failed: {err})"
    result["seconds"] = round(time.perf_counter() - began, 2)
    timer.cancel()
    # A field's value can take a moment to reach the accessibility tree: a first look
    # once called a perfect draft a failure. So a "no" is looked at again.
    settled = time.monotonic() + 4.0
    while True:
        result["ok"], result["detail"] = task.check(world)
        if result["ok"] or time.monotonic() > settled:
            break
        time.sleep(0.4)
    turns = []
    if os.path.isfile(turns_path):
        turns = [json.loads(line) for line in open(turns_path, encoding="utf-8")][lines_before:]
    result |= {"reply": reply[:200], "cost": round(agent.spent, 4), "turns": len(turns),
               "refused": len(refused)}
    for part in ("model_s", "actions_s", "between_s", "settle_s", "page_s", "screenshot_s"):
        result[part] = round(sum(t.get(part) or 0.0 for t in turns), 2)
    # What is ours to improve (the model's own time also moves with the network and the
    # hour), and the turns spent on nothing but waiting and looking again.
    result["app_s"] = round(sum(result[p] for p in ("actions_s", "between_s", "settle_s",
                                                    "screenshot_s")), 2)
    result["first_word_s"] = round(statistics.median(
        [t["first_word_s"] for t in turns if t.get("first_word_s")] or [0.0]), 2)
    looks = {"wait", "screenshot", "zoom", "scroll", "cursor_position"}
    result["waiting_turns"] = sum(1 for t in turns if t.get("actions")
                                  and {a["tool"] for a in t["actions"]} <= looks)
    result["failed_actions"] = sum(1 for t in turns for a in t.get("actions", ()) if not a["ok"])
    result["models"] = sorted({f"{t['model']} {t['effort']}" for t in turns})
    if interrupted:
        result["interrupted"] = True
    try:
        task.cleanup(world)
    except Exception as err:
        print(f"      cleaning up failed: {type(err).__name__}: {err}")
    return result


def main() -> int:
    ensure_dpi_aware()
    user32.PostMessageW.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t,
                                    ctypes.c_ssize_t)
    logging.basicConfig(level=logging.WARNING, format="      %(message)s")
    if "--compare" in sys.argv:
        return compare()
    label = option("--label", "unlabelled")
    only = [name.strip() for name in option("--only").split(",") if name.strip()]
    repeat, cap = int(option("--repeat", "1")), float(option("--cap", "6"))
    os.makedirs(DATA, exist_ok=True)
    turns_path = os.path.join(DATA, f"turns {re.sub(r'[^a-z0-9]+', '-', label.lower())}.jsonl")
    turnlog.PATH = type(turnlog.PATH)(turns_path)
    # The app's own log of these runs (made-up requests only), to see why a step failed.
    detail = logging.FileHandler(turns_path.replace("turns ", "log ").replace(".jsonl", ".txt"),
                                 encoding="utf-8")
    detail.setFormatter(logging.Formatter("%(asctime)s %(name)s: %(message)s"))
    ours = logging.getLogger("voicepilot")
    ours.setLevel(logging.INFO)
    ours.propagate = False
    ours.addHandler(detail)
    print(f"benchmark {label!r}: version {__version__}, code in {CODE}")
    spent, results = 0.0, []
    for lap in range(repeat):
        for task in tasks():
            if only and task.name not in only:
                continue
            if spent >= cap:
                print(f"stopped at the spending cap (${spent:.2f})")
                break
            result = run_task(task, turns_path)
            spent += result["cost"]
            result |= {"label": label, "lap": lap + 1, "version": __version__,
                       "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
            results.append(result)
            with open(RESULTS, "a", encoding="utf-8") as out:
                out.write(json.dumps(result) + "\n")
            mark = {True: "pass", False: "FAIL", None: "skip"}[result["ok"]]
            print(f"  {mark}  {task.name:11} {result['seconds'] or 0:6.1f}s  "
                  f"{result['turns']:2} turns  ${result['cost']:.2f}  {result['detail'][:110]}",
                  flush=True)
            if result.get("interrupted"):
                print("the mouse was moved: stopping here")
                return 2
            time.sleep(0.8)
    done = [r for r in results if r["ok"] is not None]
    if done:
        print(f"\n{sum(r['ok'] for r in done)} of {len(done)} passed, "
              f"{sum(r['seconds'] for r in done):.0f}s in all, ${spent:.2f}")
    return 0


def compare() -> int:
    """Every label's results side by side: the median time of each task and the passes."""
    rows = [json.loads(line) for line in open(RESULTS, encoding="utf-8")]
    rows = [r for r in rows if r["ok"] is not None and not r.get("interrupted") and "app_s" in r]
    labels = list(dict.fromkeys(r["label"] for r in rows))
    names = list(dict.fromkeys(r["task"] for r in rows))
    width = max(12, *(len(label) for label in labels)) + 2
    print(f"{'':13}" + "".join(f"{label:>{width}}" for label in labels))

    def cell(found: list[dict]) -> str:
        if not found:
            return "-"
        return (f"{statistics.median(r['seconds'] for r in found):.1f}s "
                f"{sum(r['ok'] for r in found)}/{len(found)}")

    for name in names:
        print(f"{name:13}" + "".join(
            f"{cell([r for r in rows if r['task'] == name and r['label'] == label]):>{width}}"
            for label in labels))
    print()
    for title, value in (
            ("passed", lambda f: f"{sum(r['ok'] for r in f)}/{len(f)}"),
            ("seconds", lambda f: f"{sum(r['seconds'] for r in f) / len(f):.1f}/task"),
            ("turns", lambda f: f"{sum(r['turns'] for r in f) / len(f):.1f}/task"),
            ("of them idle", lambda f: f"{sum(r.get('waiting_turns', 0) for r in f) / len(f):.1f}/task"),
            ("app's time", lambda f: f"{sum(r['app_s'] for r in f) / len(f):.1f}s/task"),
            ("Claude's", lambda f: f"{sum(r['model_s'] for r in f) / len(f):.1f}s/task"),
            ("first word", lambda f: f"{statistics.median(r['first_word_s'] for r in f):.2f}s"),
            *((part, (lambda p: lambda f: f"{sum(r[p] for r in f) / max(sum(r['turns'] for r in f), 1):.2f}/turn")(part))
              for part in ("model_s", "actions_s", "between_s", "settle_s", "screenshot_s")),
            ("cost", lambda f: f"${sum(r['cost'] for r in f) / len(f):.3f}/task")):
        print(f"{title:13}" + "".join(
            f"{value([r for r in rows if r['label'] == label]):>{width}}" for label in labels))
    return 0


if __name__ == "__main__":
    sys.exit(main())
