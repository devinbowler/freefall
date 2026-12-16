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
"""
from __future__ import annotations

import dataclasses


@dataclasses.dataclass(frozen=True)
class Engine:
    model: str
    effort: str
    fast: bool


ENGINES = {
    "api": Engine("claude-opus-5-5", "low", fast=True),
    "plan": Engine("claude-haiku-5-5", "low", fast=False),
}


def best(connection: str) -> Engine:
    """The model, effort and speed for a connection ("api" or "plan")."""
    return ENGINES.get(connection, ENGINES["api"])
