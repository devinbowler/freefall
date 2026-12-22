"""Pen strokes for the drawing tool: what the model asks for, turned into the closely
spaced points a held-down mouse button is dragged through.

The model describes a stroke sparsely (a few points along a curve, or an ellipse by
its centre and radii) and this fills in the line between, so a drawing with dozens
of smooth strokes costs it a few hundred numbers rather than many thousands.
"""
from __future__ import annotations

import math

Point = tuple[float, float]

MAX_STROKES = 400            # in one call
MAX_POINTS = 2000            # given for one stroke
MAX_LENGTH = 150_000.0       # pixels of line in one call (about a minute and a half of pen)
SPACING = 4.0                # pixels between the points of the line produced
FARTHEST = 20_000            # no coordinate or radius is larger than this


def _number(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"expected a number, got {value!r}")
    if abs(value) > FARTHEST:
        raise ValueError(f"{value!r} is far outside any screenshot")
    return float(value)


def _length(points: list[Point]) -> float:
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(points, points[1:]))


def _not_too_long(length: float) -> None:
    """Checked before a line is filled in, so a wild number cannot ask for millions
    of points."""
    if length > MAX_LENGTH:
        raise ValueError("that is too much line for one call; draw it in two or more calls")


def _point(value) -> Point:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"a point must be [x, y], got {value!r}")
    return _number(value[0]), _number(value[1])


def _dense(points: list[Point]) -> list[Point]:
    """Straight lines through ``points``, with a point every SPACING pixels."""
    out = [points[0]]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        steps = max(1, int(math.hypot(x1 - x0, y1 - y0) / SPACING))
        out.extend((x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps)
                   for i in range(1, steps + 1))
    return out


def _spline(points: list[Point], closed: bool) -> list[Point]:
    """A smooth curve through every point (centripetal Catmull-Rom, which does not
    overshoot or loop between unevenly spaced points the way the plain kind does)."""
    count = len(points)
    if count < 3:
        return _dense(points)

    def at(index: int) -> Point:
        if closed:
            return points[index % count]
        if index < 0:               # mirror the neighbour, so the ends leave straight
            return (2 * points[0][0] - points[1][0], 2 * points[0][1] - points[1][1])
        if index >= count:
            return (2 * points[-1][0] - points[-2][0], 2 * points[-1][1] - points[-2][1])
        return points[index]

    def knot(t: float, a: Point, b: Point) -> float:
        return t + max(math.hypot(b[0] - a[0], b[1] - a[1]), 1e-6) ** 0.5

    def mix(a: Point, b: Point, ta: float, tb: float, t: float) -> Point:
        w = (t - ta) / (tb - ta)
        return a[0] + (b[0] - a[0]) * w, a[1] + (b[1] - a[1]) * w

    out = [points[0]]
    for index in range(count if closed else count - 1):
        p0, p1, p2, p3 = at(index - 1), at(index), at(index + 1), at(index + 2)
        t0 = 0.0
        t1 = knot(t0, p0, p1)
        t2 = knot(t1, p1, p2)
        t3 = knot(t2, p2, p3)
        steps = max(2, int(math.hypot(p2[0] - p1[0], p2[1] - p1[1]) / SPACING))
        for step in range(1, steps + 1):
            t = t1 + (t2 - t1) * step / steps
            a1 = mix(p0, p1, t0, t1, t)
            a2 = mix(p1, p2, t1, t2, t)
            a3 = mix(p2, p3, t2, t3, t)
            b1 = mix(a1, a2, t0, t2, t)
            b2 = mix(a2, a3, t1, t3, t)
            out.append(mix(b1, b2, t1, t2, t))
    return out


def _ellipse(spec, rotation, start, end) -> list[Point]:
    if not isinstance(spec, (list, tuple)) or len(spec) != 4:
        raise ValueError(f"an ellipse must be [cx, cy, rx, ry], got {spec!r}")
    cx, cy, rx, ry = (_number(value) for value in spec)
    rx, ry = abs(rx), abs(ry)
    if rx < 0.5 and ry < 0.5:
        return [(cx, cy)]
    _not_too_long(2 * math.pi * max(rx, ry))
    turn = math.radians(_number(rotation)) if rotation is not None else 0.0
    whole = start is None and end is None
    a0 = math.radians(_number(start)) if start is not None else 0.0
    a1 = math.radians(_number(end)) if end is not None else a0 + 2 * math.pi
    if whole:
        a1 = a0 + 2 * math.pi
    sweep = a1 - a0
    if abs(sweep) > 2 * math.pi:
        sweep = math.copysign(2 * math.pi, sweep)
    around = abs(sweep) * max(rx, ry)
    steps = max(8, int(around / SPACING))
    cos_t, sin_t = math.cos(turn), math.sin(turn)
    out: list[Point] = []
    for step in range(steps + 1):
        angle = a0 + sweep * step / steps
        x, y = rx * math.cos(angle), ry * math.sin(angle)      # y grows downwards on screen
        out.append((cx + x * cos_t - y * sin_t, cy + x * sin_t + y * cos_t))
    return out


def expand(strokes) -> list[list[Point]]:
    """Each stroke as the line of points to drag through, in the coordinates given.
    Raises ValueError, in words the model can act on, for input that makes no sense."""
    if not isinstance(strokes, list) or not strokes:
        raise ValueError("`strokes` must be a non-empty list of strokes")
    if len(strokes) > MAX_STROKES:
        raise ValueError(f"at most {MAX_STROKES} strokes in one call; send the rest in another")
    paths: list[list[Point]] = []
    total = 0.0
    for number, stroke in enumerate(strokes, 1):
        try:
            if isinstance(stroke, list):            # a bare list of points
                stroke = {"points": stroke}
            if not isinstance(stroke, dict):
                raise ValueError('a stroke is {"points": [[x, y], ...]} or '
                                 '{"ellipse": [cx, cy, rx, ry]}')
            if stroke.get("ellipse") is not None:
                path = _ellipse(stroke["ellipse"], stroke.get("rotation"),
                                stroke.get("start"), stroke.get("end"))
            else:
                given = stroke.get("points")
                if not isinstance(given, list) or not given:
                    raise ValueError("it needs `points` or `ellipse`")
                if len(given) > MAX_POINTS:
                    raise ValueError(f"at most {MAX_POINTS} points in one stroke")
                points = [_point(value) for value in given]
                closed = bool(stroke.get("closed")) and len(points) > 2
                _not_too_long(total + _length(points + [points[0]] if closed else points))
                smooth = stroke.get("smooth")
                if smooth is None:
                    smooth = True
                if smooth and len(points) > 2:
                    path = _spline(points, closed)
                else:
                    path = _dense(points + [points[0]] if closed else points)
        except ValueError as err:
            if "too much line" in str(err):
                raise
            raise ValueError(f"stroke {number}: {err}") from None
        total += _length(path)
        _not_too_long(total)
        paths.append(path)
    return paths
