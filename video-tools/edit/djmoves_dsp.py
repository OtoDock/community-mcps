"""The sound of a DJ move at a join, in numpy: the four moves ``djmoves``
runs on two clips' sound.

A join is the two clips' sound, each as its clip plays it (its gain, its
audio chain, its speed), with what its source holds beyond the clip where it
has any. Every offset counts samples from the join J: where the outgoing
clip's sound ends at a cut, the middle of the overlap under a transition. A
move gives the region it changes and, over that region, the sound each
clip's material makes there; outside it both clips play as they are. At the
region's edges each part is its clip's own sound, so nothing jumps.

- **filter swap**: the outgoing sound sinks under a closing low-pass while
  the incoming one rises out of an opening high-pass, crossed at equal power.
  Each sweep blends a bank of fixed filters a quarter octave apart, so no
  filter is retuned while it runs. The join's loudness is held on the
  equal-power line, within ``SWAP_HOLD_DB``.
- **rewind**: the outgoing sound turns and plays backwards from where the
  move starts, speeding up to ``REWIND_TOP_SPEED``. Each speed reads a copy
  low-passed under its new Nyquist, so the fast end does not alias.
- **power-down**: the outgoing sound slows to a stop like a turntable switched
  off, a high-pass taking the stopped record's offset out.
- **echo-out**: the outgoing sound flows into a feedback delay one beat
  long, the send opening over half a beat and full over the last beat
  before the join; at the join the dry sound stops
  and the echoes ring on, each one beat after the last, 5 dB quieter, thinner
  and on the other side. The incoming sound waits under them, 20 dB down,
  and comes up on the next downbeat.

The incoming clip comes in at the join over ``HANDOVER_S`` at equal power
after a rewind or a power-down. Every region then passes a peak guard: it
never peaks above the louder of the two clips' own sound there, so it stays
within full scale when they do.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache

import numpy as np
from scipy import ndimage, signal

SR = 48000
HANDOVER_S = 0.03
SWAP_LOW_PASS = (16000.0, 180.0)
SWAP_HIGH_PASS = (2500.0, 30.0)
# Filters in each sweep's bank, a quarter octave apart over the low-pass's range.
SWAP_BANK = 24
SWAP_HOLD_DB = 3.0
# A swap with less sound than this on both sides of the cut runs back to back.
SWAP_MIN_OVERLAP_S = 0.1
_LEVEL_WINDOW_S = 0.05
REWIND_TOP_SPEED = 5.0
REWIND_TURN_S = 0.015
REWIND_END_GAIN = 0.2
# The read speeds a rewind has a low-passed copy for.
_REWIND_SPEEDS = (1.0, 1.5, 2.0, 3.0, 4.0, 6.0)
POWER_DOWN_CURVE = 1.3
POWER_DOWN_END_GAIN = 0.6
POWER_DOWN_FADE_S = 0.02
POWER_DOWN_HIGH_PASS = 30.0
ECHO_SEND_BEATS = 1.5
ECHO_FIRST_DB = -3.0
ECHO_STEP_DB = -5.0
ECHO_WIDTH = 0.35
ECHO_BAND = (160.0, 3200.0)
ECHO_DRY_FADE_S = 0.015
ECHO_TAIL_FADE = 0.35
ECHO_DUCK_DB = -20.0
ECHO_RISE_S = 0.015
ECHO_ENTRY_S = 0.01
# BS.1770's K-weighting at 48 kHz, as the edit sounds are measured.
_K_SHELF = ([1.53512485958697, -2.69169618940638, 1.19839281085285], [1.0, -1.69065929318241, 0.73248077421585])
_K_HIGHPASS = ([1.0, -2.0, 1.0], [1.0, -1.99004745483398, 0.99007225036621])


def samples(seconds: float) -> int:
    return int(round(seconds * SR))


@dataclass
class Join:
    """Two clips' sound at a join. ``a`` and ``b`` are ``(n, 2)`` float
    arrays, ``a_at`` and ``b_at`` J's index in each. A region stays within
    ``[lo, hi)``: the outgoing clip's span before J and the incoming clip's
    after it, less what a move at their other end takes. ``beats`` and
    ``bars`` are the grid's offsets from J, ``period`` its beat in samples;
    ``b_bars`` the incoming clip's own downbeats."""
    a: np.ndarray
    a_at: int
    b: np.ndarray
    b_at: int
    lo: int
    hi: int
    overlap: int = 0
    beats: list = field(default_factory=list)
    bars: list = field(default_factory=list)
    period: int | None = None
    b_bars: list = field(default_factory=list)

    @property
    def b_from(self) -> int:
        """Where the incoming clip's own span starts."""
        return -(self.overlap // 2)

    @property
    def a_until(self) -> int:
        """Where the outgoing clip's own span ends."""
        return self.overlap - self.overlap // 2

    def a_seg(self, start: int, end: int) -> np.ndarray:
        return _seg(self.a, self.a_at, start, end)

    def b_seg(self, start: int, end: int) -> np.ndarray:
        return _seg(self.b, self.b_at, start, end)


@dataclass
class Move:
    """The region ``[start, start + len)`` a move changes, and the sound of
    each clip's material over it."""
    start: int
    a_part: np.ndarray
    b_part: np.ndarray
    note: str = ""

    @property
    def end(self) -> int:
        return self.start + len(self.a_part)


def _seg(x: np.ndarray, at: int, start: int, end: int) -> np.ndarray:
    """``x`` from ``start`` to ``end`` around ``at``, silence where it has none."""
    out = np.zeros((max(0, end - start), 2))
    i0 = at + start
    j0, j1 = max(i0, 0), min(at + end, len(x))
    if j1 > j0:
        out[j0 - i0:j1 - i0] = x[j0:j1]
    return out


def land(join: Join, offset: int) -> int:
    """``offset`` moved onto the grid's nearest beat within half a beat; as
    it was without a grid."""
    if not join.beats or not join.period:
        return offset
    nearest = min(join.beats, key=lambda b: abs(b - offset))
    return int(nearest) if abs(nearest - offset) <= join.period / 2 else offset


def _ramp(n: int) -> np.ndarray:
    """0 at the first sample, 1 at the last."""
    return np.arange(n) / max(1, n - 1)


def _blend(bank: list[np.ndarray], place: np.ndarray) -> np.ndarray:
    """Each sample from the bank's two entries around ``place`` (0 to
    len(bank) - 1), mixed by how near each is."""
    low = np.clip(np.floor(place).astype(int), 0, len(bank) - 1)
    high = np.minimum(low + 1, len(bank) - 1)
    frac = (place - low)[:, None]
    stack = np.stack(bank)
    rows = np.arange(len(place))
    return stack[low, rows] * (1 - frac) + stack[high, rows] * frac


@lru_cache(maxsize=256)
def _sos(kind: str, hz: float, order: int = 2):
    return signal.butter(order, hz, btype=kind, fs=SR, output="sos")


def _filtered(x: np.ndarray, warm: np.ndarray, sos) -> np.ndarray:
    """``x`` through ``sos``, the filter warmed on ``warm`` (what plays
    before it), as it would run through both."""
    both = np.concatenate([warm, x]) if len(warm) else x
    return signal.sosfilt(sos, both, axis=0)[len(warm):]


def _k_level(x: np.ndarray) -> np.ndarray:
    """Short-term K-weighted power, ``_LEVEL_WINDOW_S`` wide."""
    weighted = signal.lfilter(*_K_HIGHPASS, signal.lfilter(*_K_SHELF, x, axis=0), axis=0)
    power = np.sum(weighted ** 2, axis=1)
    return ndimage.uniform_filter1d(power, size=samples(_LEVEL_WINDOW_S), mode="nearest") + 1e-12


def _taper(n: int, part: float = 0.1) -> np.ndarray:
    """1 inside, falling to 0 at both ends over ``part`` of ``n``."""
    edge = max(1, int(n * part))
    out = np.ones(n)
    rise = np.sin(np.pi / 2 * np.arange(edge) / edge) ** 2
    out[:edge] = rise
    out[n - edge:] = np.minimum(out[n - edge:], rise[::-1])
    return out


def _read(x: np.ndarray, pos: np.ndarray) -> np.ndarray:
    """``x`` at fractional positions, cubic (Catmull-Rom): exact on whole
    ones. Positions past the ends hold the end."""
    if len(x) < 4:
        return np.zeros((len(pos), 2))
    pos = np.clip(pos, 1.0, len(x) - 3.0)
    i = np.floor(pos).astype(int)
    f = (pos - i)[:, None]
    p0, p1, p2, p3 = x[i - 1], x[i], x[i + 1], x[i + 2]
    return p1 + 0.5 * f * (p2 - p0 + f * (2 * p0 - 5 * p1 + 4 * p2 - p3 + f * (3 * (p1 - p2) + p3 - p0)))


def _entry(n: int, start: int, length: int) -> np.ndarray:
    """The incoming sound's gain: 0 before ``start``, rising at equal power
    over ``length``, then 1."""
    gain = np.zeros(n)
    t = np.arange(n) - start
    inside = (t >= 0) & (t < length)
    gain[inside] = np.sin(np.pi / 2 * t[inside] / length)
    gain[t >= length] = 1.0
    return gain


# --- the moves ------------------------------------------------------------------


def filter_swap(join: Join, length: int) -> Move:
    start = land(join, -(length // 2))
    pre, post = -start, -start
    if not join.beats:
        pre, post = length // 2, length - length // 2
    b_room = min(join.b_at, -join.lo)
    a_room = min(len(join.a) - join.a_at, join.hi)
    pre, post = max(pre, -join.b_from), max(post, join.a_until)
    if pre > b_room:
        post, pre = post + pre - b_room, b_room
    if post > a_room:
        pre, post = min(b_room, pre + post - a_room), a_room
    pre, post = max(0, min(pre, -join.lo)), max(0, min(post, join.hi))
    note = ""
    if pre + post < max(samples(SWAP_MIN_OVERLAP_S), 1) and not join.overlap:
        return _swap_back_to_back(join, length)
    if pre + post < length:
        note = (f"ran {(pre + post) / SR:.2f} s of {length / SR:.2f}: the clips have no more sound "
                "beyond the cut")
    n = pre + post
    u = _ramp(n)
    a_in, b_in = join.a_seg(-pre, post), join.b_seg(-pre, post)
    warm = samples(0.05)
    a_bank = [a_in] + [_filtered(a_in, join.a_seg(-pre - warm, -pre), _sos("lowpass", f))
                       for f in np.geomspace(*SWAP_LOW_PASS, SWAP_BANK)]
    b_bank = [_filtered(b_in, join.b_seg(-pre - warm, -pre), _sos("highpass", f))
              for f in np.geomspace(*SWAP_HIGH_PASS, SWAP_BANK)] + [b_in]
    ga, gb = np.cos(np.pi / 2 * u)[:, None], np.sin(np.pi / 2 * u)[:, None]
    a_part = _blend(a_bank, u * SWAP_BANK) * ga
    b_part = _blend(b_bank, u * SWAP_BANK) * gb
    target = ga[:, 0] ** 2 * _k_level(a_in) + gb[:, 0] ** 2 * _k_level(b_in)
    hold = np.sqrt(target / _k_level(a_part + b_part))
    limit = 10 ** (SWAP_HOLD_DB / 20)
    hold = np.clip(hold, 1 / limit, limit)
    hold = ndimage.uniform_filter1d(hold, size=samples(0.03), mode="nearest")
    hold = (1 + (hold - 1) * _taper(n))[:, None]
    return Move(-pre, a_part * hold, b_part * hold, note)


def _swap_back_to_back(join: Join, length: int) -> Move:
    """A swap at a cut with no sound past it on either side: the outgoing
    sound sinks under the low-pass up to the cut, the incoming one rises
    out of the high-pass from it."""
    half = max(1, length // 2)
    pre, post = min(half, -join.lo), min(half, join.hi)
    edge = samples(0.01)
    a_in, b_in = join.a_seg(-pre, 0), join.b_seg(0, post)
    ua, ub = _ramp(pre), _ramp(post)
    a_bank = [a_in] + [_filtered(a_in, join.a_seg(-pre - samples(0.05), -pre), _sos("lowpass", f))
                       for f in np.geomspace(*SWAP_LOW_PASS, SWAP_BANK)]
    b_bank = [_filtered(b_in, np.zeros((0, 2)), _sos("highpass", f))
              for f in np.geomspace(*SWAP_HIGH_PASS, SWAP_BANK)] + [b_in]
    a_out = _blend(a_bank, ua * SWAP_BANK) * (1 - _entry(pre, pre - edge, edge))[:, None]
    b_out = _blend(b_bank, ub * SWAP_BANK) * _entry(post, 0, edge)[:, None]
    a_part = np.concatenate([a_out, np.zeros((post, 2))])
    b_part = np.concatenate([np.zeros((pre, 2)), b_out])
    return Move(-pre, a_part, b_part, "ran back to back: neither clip has sound beyond the cut")


def _handover(join: Join, length: int, *, shortest: int) -> tuple[int, int]:
    """A rewind's or a power-down's start, landed, at least ``shortest``
    before the join where the clip allows, and the region's end."""
    start = max(join.lo, min(land(join, -length), -shortest))
    end = min(join.hi, max(samples(HANDOVER_S), join.a_until))
    return start, max(end, 1)


def rewind(join: Join, length: int) -> Move:
    turn = samples(REWIND_TURN_S)
    start, end = _handover(join, length, shortest=2 * turn)
    span = -start
    n = end - start
    k = min(turn, span)
    t = np.arange(n, dtype=float)
    top = REWIND_TOP_SPEED

    def velocity(top: float) -> np.ndarray:
        v = np.empty(n)
        v[:k] = np.cos(np.pi * t[:k] / k)
        rest = np.arange(span - k)
        v[k:span] = -(1 + (top - 1) * rest / max(1, span - k - 1))
        v[span:] = -top
        return v

    begin = join.a_at + start
    v = velocity(top)
    pos = begin + np.concatenate([[0.0], np.cumsum(v[:-1])])
    note = ""
    while pos.min() < 2 and top > 1.0:
        top = max(1.0, top - 0.25)
        v = velocity(top)
        pos = begin + np.concatenate([[0.0], np.cumsum(v[:-1])])
    if top < REWIND_TOP_SPEED:
        note = f"turned back at {top:g}x: the clip has no more sound before it"
    lo_i = max(0, int(np.floor(pos.min())) - 4)
    hi_i = min(len(join.a), int(np.ceil(pos.max())) + 4)
    window = join.a[lo_i:hi_i]
    warm = join.a[max(0, lo_i - 1024):lo_i]
    copies = [window]
    for speed in _REWIND_SPEEDS[1:]:
        both = np.concatenate([warm, window])
        copies.append(signal.sosfiltfilt(_sos("lowpass", 0.45 * SR / speed, 6), both, axis=0)[len(warm):])
    local = pos - lo_i
    reads = [_read(c, local) for c in copies]
    place = np.interp(np.abs(v), _REWIND_SPEEDS, np.arange(len(_REWIND_SPEEDS)))
    out = _blend(reads, place)
    gain = np.empty(n)
    gain[:span] = 1 - (1 - REWIND_END_GAIN) * t[:span] / max(1, span)
    hand = samples(HANDOVER_S)
    after = np.arange(n - span)
    gain[span:] = REWIND_END_GAIN * np.where(after < hand, np.cos(np.pi / 2 * after / hand), 0.0)
    b_part = join.b_seg(start, end) * _entry(n, span, hand)[:, None]
    return Move(start, out * gain[:, None], b_part, note)


def power_down(join: Join, length: int) -> Move:
    start, end = _handover(join, length, shortest=samples(0.05))
    span = -start
    n = end - start
    t = np.arange(n, dtype=float)
    v = np.zeros(n)
    v[:span] = (1 - t[:span] / span) ** POWER_DOWN_CURVE
    pos = join.a_at + start + np.concatenate([[0.0], np.cumsum(v[:-1])])
    lo_i = max(0, join.a_at + start - 4)
    hi_i = min(len(join.a), join.a_at + 4)
    raw = _read(join.a[lo_i:hi_i], pos - lo_i)
    clean = signal.sosfiltfilt(_sos("highpass", POWER_DOWN_HIGH_PASS), raw, axis=0)
    mix = np.clip(t / span, 0, 1)[:, None]
    out = raw * (1 - mix) + clean * mix
    gain = np.zeros(n)
    gain[:span] = 1 - (1 - POWER_DOWN_END_GAIN) * t[:span] / span
    fade = min(samples(POWER_DOWN_FADE_S), span)
    gain[span - fade:span] *= np.sin(np.pi / 2 * np.arange(fade - 1, -1, -1) / fade)
    b_part = join.b_seg(start, end) * _entry(n, span, samples(HANDOVER_S))[:, None]
    return Move(start, out * gain[:, None], b_part)


def downbeat_after(join: Join) -> int:
    """Where the incoming sound comes back after an echo-out: its own next
    downbeat at least half a beat after the join, else the grid's, else
    the second beat after the join."""
    period = join.period or samples(0.5)
    for grid in (join.b_bars, join.bars):
        later = [b for b in grid if b >= period // 2]
        if later:
            return int(min(later))
    later = [b for b in join.beats if b >= period]
    return int(min(later)) if later else 2 * period


def echo_out(join: Join, length: int) -> Move:
    period = join.period or samples(0.5)
    tail = max(1, min(land(join, length), join.hi))
    tail = max(tail, min(join.hi, join.a_until))
    send = max(1, min(int(round(ECHO_SEND_BEATS * period)), -join.lo, join.a_at))
    start = min(-send, join.b_from)
    n = tail - start
    lead = -start
    dry = np.zeros((n, 2))
    dry[:lead] = join.a_seg(start, 0)
    fade = min(samples(ECHO_DRY_FADE_S), lead)
    dry[lead - fade:lead] *= np.cos(np.pi / 2 * np.arange(1, fade + 1) / fade)[:, None]
    feed = np.zeros(n)
    ramp = np.zeros(n)
    opening = max(1, send - min(period, send))
    ramp[lead - send:lead - send + opening] = np.sin(np.pi / 2 * np.arange(opening) / opening) ** 2
    ramp[lead - send + opening:lead] = 1.0
    feed[:] = np.mean(dry, axis=1) * ramp
    band = np.concatenate([_sos("highpass", ECHO_BAND[0]), _sos("lowpass", ECHO_BAND[1])])
    loud = 10 ** (ECHO_FIRST_DB / 20) * np.sqrt(2 / (1 + ECHO_WIDTH ** 2))
    step = 10 ** (ECHO_STEP_DB / 20)
    wet = np.zeros((n, 2))
    echo, k = feed, 1
    while k * period < n:
        echo = signal.sosfilt(band, echo)
        pan = np.array([1.0, ECHO_WIDTH]) if k % 2 else np.array([ECHO_WIDTH, 1.0])
        wet[k * period:] += (echo[:n - k * period] * loud * step ** (k - 1))[:, None] * pan
        k += 1
    fall = max(1, int(tail * ECHO_TAIL_FADE))
    wet[n - fall:] *= (np.cos(np.pi / 2 * np.arange(1, fall + 1) / fall) ** 2)[:, None]
    back = min(downbeat_after(join), tail)
    duck = np.full(n, 10 ** (ECHO_DUCK_DB / 20))
    t = np.arange(n) - lead
    entry = samples(ECHO_ENTRY_S)
    head = t - join.b_from
    duck[head < 0] = 0.0
    rising = (head >= 0) & (head < entry)
    duck[rising] *= np.sin(np.pi / 2 * head[rising] / entry)
    rise = samples(ECHO_RISE_S)
    up = (t >= back - rise) & (t < back)
    duck[up] = duck[up] + (1 - duck[up]) * np.sin(np.pi / 2 * (t[up] - back + rise) / rise)
    duck[t >= back] = 1.0
    b_part = join.b_seg(start, tail) * duck[:, None]
    return Move(start, dry + wet, b_part)


MOVES = {"filter_swap": filter_swap, "rewind": rewind, "power_down": power_down, "echo_out": echo_out}


# --- the guard -----------------------------------------------------------------


def ceiling(join: Join, move: Move) -> float:
    """The louder peak of the two clips' own sound over the move's region."""
    a = join.a_seg(move.start, min(move.end, join.a_until))
    b = join.b_seg(max(move.start, join.b_from), move.end)
    return max(float(np.max(np.abs(a), initial=0.0)), float(np.max(np.abs(b), initial=0.0)))


def guarded(join: Join, move: Move) -> Move:
    """The move turned down where it would peak above ``ceiling``: the
    least gain any sample within 5 ms needs, smoothed over 5 ms, so no
    sample passes it and nothing pumps."""
    top = ceiling(join, move)
    peak = np.max(np.abs(move.a_part + move.b_part), axis=1)
    if top <= 0 or len(peak) == 0 or peak.max() <= top:
        return move
    need = np.minimum(1.0, top / np.maximum(peak, 1e-12))
    reach = samples(0.005)
    gain = ndimage.minimum_filter1d(need, size=2 * reach + 1, mode="nearest")
    gain = np.minimum(ndimage.uniform_filter1d(gain, size=reach, mode="nearest"), need)[:, None]
    return Move(move.start, move.a_part * gain, move.b_part * gain, move.note)


def run(kind: str, join: Join, length: int) -> Move:
    return guarded(join, MOVES[kind](join, length))
