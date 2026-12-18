"""Time in a 3D scene: eases, keyframes, and the frames of a clip.

Everything that moves in a scene is computed here, in Python, for every
frame, before the page draws anything: the page is given each frame's
numbers and only draws them. So a frame is a function of its number, the
same on every run, and the moves are tested without a browser.
"""

import math
from collections.abc import Callable, Sequence


def num(value, where: str, low: float | None = None, high: float | None = None) -> float:
    """A finite number within its range, or a ValueError naming ``where``:
    the one check every number of a scene takes."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{where}: a number is expected, got {value!r}")
    if (low is not None and value < low) or (high is not None and value > high):
        raise ValueError(f"{where}: {value:g} is outside {low:g} to {high:g}")
    return float(value)


def _out(fn: Callable[[float], float]) -> Callable[[float], float]:
    return lambda u: 1.0 - fn(1.0 - u)


def _in_out(fn: Callable[[float], float]) -> Callable[[float], float]:
    return lambda u: fn(2 * u) / 2 if u < 0.5 else 1.0 - fn(2 - 2 * u) / 2


def _back(u: float) -> float:
    s = 1.70158
    return u * u * ((s + 1) * u - s)


def _expo(u: float) -> float:
    return 0.0 if u <= 0 else 2 ** (10 * u - 10)


_IN: dict[str, Callable[[float], float]] = {
    "Sine": lambda u: 1 - math.cos(u * math.pi / 2),
    "Quad": lambda u: u * u,
    "Cubic": lambda u: u ** 3,
    "Quart": lambda u: u ** 4,
    "Quint": lambda u: u ** 5,
    "Expo": _expo,
    "Circ": lambda u: 1 - math.sqrt(max(0.0, 1 - u * u)),
    "Back": _back,
}

EASES: dict[str, Callable[[float], float]] = {"linear": lambda u: u, "hold": lambda u: 0.0}
for _name, _fn in _IN.items():
    EASES["in" + _name] = _fn
    EASES["out" + _name] = _out(_fn)
    EASES["inOut" + _name] = _in_out(_fn)


def ease(name: str | None, where: str) -> Callable[[float], float]:
    """The ease by its name; ``inOutSine`` when none is given."""
    fn = EASES.get(name or "inOutSine")
    if fn is None:
        raise ValueError(f"{where}: no ease '{name}'. The eases: {', '.join(EASES)}")
    return fn


def progress(t: float, start: float, end: float, fn: Callable[[float], float]) -> float:
    """The eased share of a move from ``start`` to ``end`` seconds at ``t``:
    0 before it, 1 after it."""
    if end <= start:
        return 1.0 if t >= start else 0.0
    u = min(1.0, max(0.0, (t - start) / (end - start)))
    return fn(u)


def lerp(a, b, u: float):
    """A number or a list of numbers between ``a`` and ``b``."""
    if isinstance(a, (list, tuple)):
        return [x + (y - x) * u for x, y in zip(a, b)]
    return a + (b - a) * u


def at(keys: Sequence[tuple[float, object]], t: float, fn: Callable[[float], float]):
    """The value of keyframes ``[(time, value), ...]`` (sorted by time) at
    ``t``: held before the first and after the last, eased between two. A
    value that is not a number (a material's name) is a step: a pair
    ``(a, b, share)`` that says how far from ``a`` to ``b`` the frame is."""
    if t <= keys[0][0]:
        return _value(keys[0][1], keys[0][1], 0.0)
    for (t0, v0), (t1, v1) in zip(keys, keys[1:]):
        if t <= t1:
            return _value(v0, v1, progress(t, t0, t1, fn))
    return _value(keys[-1][1], keys[-1][1], 0.0)


def _value(a, b, u: float):
    if isinstance(a, (int, float, list, tuple)) and not isinstance(a, bool):
        return lerp(a, b, u)
    # A step that has not begun or has ended is one value: written one way.
    if u <= 0:
        return (a, a, 0.0)
    if u >= 1:
        return (b, b, 0.0)
    return (a, b, u)


def frame_times(frames: int, fps: float) -> list[float]:
    return [n / fps for n in range(frames)]


class Noise:
    """Smooth, seeded noise of one channel: a sum of three sines whose
    frequencies and phases come from the seed. The same seed gives the same
    curve on every run; a curve of ``hz`` moves about that many times a
    second, between about -1 and 1."""

    def __init__(self, seed: int, channel: int, hz: float):
        state = (seed * 2654435761 + channel * 40503 + 12345) & 0xFFFFFFFF
        parts = []
        for k in range(3):
            state = (1103515245 * state + 12345) & 0x7FFFFFFF
            phase = state / 0x7FFFFFFF * 2 * math.pi
            state = (1103515245 * state + 12345) & 0x7FFFFFFF
            spread = 0.7 + 0.6 * state / 0x7FFFFFFF
            parts.append((hz * spread * (1.0 + 0.9 * k), phase, 1.0 / (1 + k)))
        self.parts = parts
        self.norm = sum(w for _, _, w in parts)

    def __call__(self, t: float) -> float:
        return sum(w * math.sin(2 * math.pi * f * t + p) for f, p, w in self.parts) / self.norm
