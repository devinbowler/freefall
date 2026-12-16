"""Times a whole task done by the real Claude on this PC, model by model.

Runs one typed request through the API connection for each configuration and reports
how long it took end to end, with each turn's split (Claude thinking, actions,
waiting for the screen, screenshot). The task drives the real desktop. Run:

    .venv\\Scripts\\python.exe tests\\live_task.py "the request" [config ...]

configs: opus-fast, opus, sonnet, haiku (default: opus-fast sonnet haiku).
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from voicepilot.agent import Agent, AgentError
from voicepilot.computer import Computer, Stopped, ensure_dpi_aware
from voicepilot.config import Settings

CONFIGS = {
    "opus-fast": ("claude-opus-5-5", True),
    "opus": ("claude-opus-5-5", False),
    "sonnet": ("claude-sonnet-5-5", False),
    "haiku": ("claude-haiku-5-5", False),
}


def main() -> int:
    ensure_dpi_aware()
    logging.basicConfig(level=logging.INFO, format="      %(message)s")
    for name in ("httpx", "httpx2", "voicepilot.uia"):
        logging.getLogger(name).setLevel(logging.WARNING)
    request = sys.argv[1]
    names = sys.argv[2:] or ["opus-fast", "sonnet", "haiku"]
    results = []
    for name in names:
        model, fast = CONFIGS[name]
        settings = Settings(connection="api", model=model, fast_mode=fast, effort="low",
                            screenshot_max_edge=1280)
        agent = Agent(settings, Computer(max_edge=1280), lambda action, details: False)
        print(f"--- {name}")
        started = time.perf_counter()
        try:
            reply = agent.run(request, threading.Event(), typed=True)
        except (AgentError, Stopped) as err:
            reply = f"(failed: {err})"
        took = time.perf_counter() - started
        print(f"--- {name}: {took:.1f}s, about ${agent.spent:.3f}: {reply}")
        results.append((name, took, agent.spent, reply))
        time.sleep(2)
    print("\nsummary")
    for name, took, spent, reply in results:
        print(f"  {name:10} {took:5.1f}s  ${spent:.3f}  {reply[:90]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
