"""Has the screen stopped changing? Told apart from: is something on it always moving?

After an action the assistant waits for the window to be drawn before it looks. Asking
"has the picture stopped changing" is right for a menu or a page, and wrong for a page
with a video, a moving advert or a spinner on it: that never stops, and every step used
to wait its full three seconds (measured on tests\\pages\\wizard.html, 2026-12-21).

So the window is watched in blocks. A block that keeps on changing is restless, and
from then on it is left out: the window is still when everything else in it is. Which
blocks are restless is remembered from one step to the next in the same window, so
the advert that was learnt about once is not waited for again.
"""
from __future__ import annotations

import numpy as np

COLUMNS, ROWS = 16, 9            # blocks across and down the window
SENSITIVE = 14                   # a sample point has changed if it differs by more than this
POINTS = 2                       # a block has changed if this many of its points have
LEARN_CHANGES = 3                # changes that make a block restless ...
LEARN_SECONDS = 0.25             # ... if they are spread over at least this long
FORGET_SECONDS = 0.7             # a restless block that has rested for this long is ordinary again


class Stillness:
    def __init__(self) -> None:
        self._key: object = None
        self._restless = np.zeros((ROWS, COLUMNS), dtype=bool)
        self._suspect = np.zeros((ROWS, COLUMNS), dtype=bool)
        self._count = np.zeros((ROWS, COLUMNS), dtype=int)
        self._first = np.zeros((ROWS, COLUMNS))
        self._rested = np.zeros((ROWS, COLUMNS))
        self._at = 0.0
        self._previous: np.ndarray | None = None
        self._learn = LEARN_SECONDS

    @property
    def restless(self) -> int:
        """How many blocks are being left out."""
        return int(self._restless.sum())

    def begin(self, key: object, new_page: bool = False) -> None:
        """Start watching the window ``key``. ``new_page``: what was done may have
        replaced its contents, so what was restless before must show it still is (one
        more change will do), and learning takes longer, because a page being drawn
        also changes the same place several times over."""
        if key != self._key:
            self._key = key
            self._restless[:] = False
            self._suspect[:] = False
        elif new_page:
            self._suspect = self._suspect | self._restless
            self._restless = np.zeros_like(self._restless)
        self._count[:] = 0
        self._previous = None
        self._rested[:] = np.where(self._restless | self._suspect, self._rested, 0.0)
        self._learn = LEARN_SECONDS * (2.6 if new_page else 1.0)

    def moved(self, frame, now: float) -> bool:
        """Has anything changed since the last frame, other than what never rests?"""
        view = np.asarray(frame, dtype=np.int16)
        previous, self._previous = self._previous, view
        if previous is None or previous.shape != view.shape:
            return True                 # nothing to compare with yet
        points = np.abs(view - previous) > SENSITIVE
        rows, cols = points.shape
        high, wide = rows // ROWS, cols // COLUMNS
        blocks = points[: high * ROWS, : wide * COLUMNS].reshape(ROWS, high, COLUMNS, wide)
        changed = blocks.sum(axis=(1, 3)) >= POINTS
        # (Watched time only: between two watches nobody was looking.)
        self._rested = np.where(changed, 0.0, self._rested + min(max(now - self._at, 0.0), 0.2))
        self._at = now
        rested = self._rested >= FORGET_SECONDS
        self._restless &= ~rested
        self._suspect &= ~rested
        if not changed.any():
            return False
        self._first = np.where(changed & (self._count == 0), now, self._first)
        self._count = self._count + changed
        kept_on = (self._count >= LEARN_CHANGES) & (now - self._first >= self._learn)
        self._restless |= kept_on | (changed & self._suspect)
        # What moves, moves about: a block that changes again and again next to a restless
        # one is part of it. (Once is not enough: a chess piece moved beside a ticking
        # clock is exactly what was being waited for.)
        near = self._restless.copy()
        near[1:] |= self._restless[:-1]
        near[:-1] |= self._restless[1:]
        near[:, 1:] |= self._restless[:, :-1]
        near[:, :-1] |= self._restless[:, 1:]
        self._restless |= changed & near & (self._count >= 2)
        return bool((changed & ~self._restless).any())
