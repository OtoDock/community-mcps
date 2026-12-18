"""The DJ moves' sound, by numbers: full scale, equal power, the length to
the sample, the beat, the echoes' timing and the rewind's aliasing."""

import numpy as np
import pytest
from scipy import signal

from edit import djmoves_dsp as dsp

SR = dsp.SR


def _pink(seconds: float, seed: int, level: float = 0.1) -> np.ndarray:
    white = np.random.default_rng(seed).standard_normal((int(seconds * SR), 2))
    pink = signal.lfilter([0.049922035, -0.095993537, 0.050612699, -0.004408786],
                          [1, -2.494956002, 2.017265875, -0.522189400], white, axis=0)
    return pink / np.sqrt(np.mean(pink ** 2)) * level


def _join(a: np.ndarray, b: np.ndarray, *, a_at: int | None = None, b_at: int | None = None,
          period: int | None = None, beats=(), bars=(), b_bars=(), lo=None, hi=None, overlap=0) -> dsp.Join:
    a_at = len(a) // 2 if a_at is None else a_at
    b_at = len(b) // 2 if b_at is None else b_at
    return dsp.Join(a=a, a_at=a_at, b=b, b_at=b_at, lo=-a_at if lo is None else lo,
                    hi=len(b) - b_at if hi is None else hi, overlap=overlap, beats=list(beats),
                    bars=list(bars), period=period, b_bars=list(b_bars))


def _timeline(join: dsp.Join, move: dsp.Move) -> tuple[np.ndarray, int]:
    """The sound as it plays at a cut: the outgoing clip, the region, the
    incoming clip; and the join's index in it."""
    before = join.a[:join.a_at + move.start]
    after = join.b[join.b_at + move.end:]
    return np.concatenate([before, move.a_part + move.b_part, after]), len(before) - move.start


def _db(x: np.ndarray) -> float:
    return 10 * np.log10(np.mean(x) + 1e-15)


@pytest.mark.parametrize("kind", sorted(dsp.MOVES))
@pytest.mark.parametrize("same", [False, True])
def test_no_move_passes_the_louder_clips_peak(kind, same):
    a = _pink(4, 1)
    a *= 0.98 / np.max(np.abs(a))
    b = a.copy() if same else _pink(4, 2) * (0.98 / np.max(np.abs(_pink(4, 2))))
    join = _join(a, b, period=SR // 2)
    move = dsp.run(kind, join, int(0.8 * SR) if kind != "echo_out" else 4 * (SR // 2))
    total = move.a_part + move.b_part
    assert np.max(np.abs(total)) <= dsp.ceiling(join, move) + 1e-9
    assert np.max(np.abs(total)) <= 0.98 + 1e-9


def test_the_guard_turns_down_only_what_passes_the_peak_and_never_pumps():
    a = _pink(4, 3, 0.05)
    a[2 * SR - 3000] = [0.9, -0.9]
    join = _join(a, _pink(4, 4, 0.05))
    region = a[2 * SR - 19200:2 * SR + 19200]
    loud = dsp.Move(-19200, region * 1.5, np.zeros_like(region))
    held = dsp.guarded(join, loud)
    total = held.a_part + held.b_part
    assert dsp.ceiling(join, loud) == pytest.approx(0.9)
    assert np.max(np.abs(total)) <= 0.9 + 1e-9
    far = slice(0, 19200 - 3000 - dsp.samples(0.011))
    assert np.allclose(held.a_part[far], loud.a_part[far])
    gain = held.a_part[:, 0] / np.where(loud.a_part[:, 0] == 0, 1, loud.a_part[:, 0])
    assert np.max(np.abs(np.diff(gain[19200 - 3000 - 400:19200 - 3000 + 400]))) < 0.01


@pytest.mark.parametrize("levels", [(0.1, 0.1), (0.05, 0.2)])
def test_the_swap_holds_the_join_within_a_db_of_equal_power(levels):
    a, b = _pink(4, 4, levels[0]), _pink(4, 5, levels[1])
    join = _join(a, b)
    move = dsp.run("filter_swap", join, int(0.8 * SR))
    out, at = _timeline(join, move)
    level = dsp._k_level(out)
    la, lb = np.mean(dsp._k_level(a)[SR // 4:]), np.mean(dsp._k_level(b)[SR // 4:])
    step = SR // 20
    for start in range(at + move.start, at + move.end - step, step):
        u = (start + step / 2 - (at + move.start)) / len(move.a_part)
        line = np.cos(np.pi / 2 * u) ** 2 * la + np.sin(np.pi / 2 * u) ** 2 * lb
        assert abs(_db(level[start:start + step]) - 10 * np.log10(line)) <= 1.0, start - at


def test_a_rewind_hands_over_at_equal_power():
    a, b = np.full((4 * SR, 2), 0.5), np.full((4 * SR, 2), 0.5)
    move = dsp.rewind(_join(a, b), int(0.6 * SR))
    hand = dsp.samples(dsp.HANDOVER_S)
    span = -move.start
    out = move.a_part[span:span + hand, 0] / (0.5 * dsp.REWIND_END_GAIN)
    into = move.b_part[span:span + hand, 0] / 0.5
    assert np.allclose(out ** 2 + into ** 2, 1.0, atol=1e-6)
    assert np.allclose(move.a_part[span - 1, 0], 0.5 * dsp.REWIND_END_GAIN, rtol=1e-3)


@pytest.mark.parametrize("kind, seconds, start, end", [
    ("rewind", 0.6, -28800, 1440),
    ("power_down", 0.6, -28800, 1440),
    ("filter_swap", 0.8, -19200, 19200),
    ("power_down", 0.25, -12000, 1440),
])
def test_a_move_is_its_length_to_the_sample(kind, seconds, start, end):
    a, b = _pink(4, 6), _pink(4, 7)
    join = _join(a, b)
    move = dsp.run(kind, join, int(round(seconds * SR)))
    assert (move.start, move.end) == (start, end)
    out, at = _timeline(join, move)
    assert np.array_equal(out[:at + start], a[:join.a_at + start])
    assert np.array_equal(out[at + end:], b[join.b_at + end:])
    assert np.allclose(out[at + start], a[join.a_at + start], atol=1e-9)
    assert np.allclose(out[at + end - 1], b[join.b_at + end - 1], rtol=1e-2, atol=1e-6)


def test_an_echo_rings_for_its_length_to_the_sample():
    a, b = _pink(4, 8), _pink(6, 9)
    period = SR // 2
    move = dsp.run("echo_out", _join(a, b, b_at=SR, period=period), 4 * period)
    assert move.end == 4 * period
    assert move.start == -int(dsp.ECHO_SEND_BEATS * period)


def test_a_swap_with_no_sound_before_the_cut_runs_after_it():
    a, b = _pink(4, 10), _pink(4, 11)
    move = dsp.run("filter_swap", _join(a, b, b_at=0), int(0.8 * SR))
    assert (move.start, move.end, move.note) == (0, 38400, "")


def test_a_swap_with_no_sound_beyond_the_cut_runs_back_to_back():
    a, b = _pink(4, 12), _pink(4, 13)
    move = dsp.run("filter_swap", _join(a, b, a_at=len(a), b_at=0), int(0.8 * SR))
    assert (move.start, move.end) == (-19200, 19200)
    assert "back to back" in move.note
    assert not np.any(move.a_part[19200:]) and not np.any(move.b_part[:19200])


@pytest.mark.parametrize("kind, length, beats, start", [
    ("rewind", 28800, [-28000 + k * 24000 for k in range(-3, 4)], -28000),
    ("power_down", 28800, [-30000 + k * 24000 for k in range(-3, 4)], -30000),
    ("filter_swap", 38400, [-18000 + k * 24000 for k in range(-3, 4)], -18000),
    ("rewind", 28800, [-60000, -5000], -28800),
])
def test_a_move_starts_on_the_nearest_beat_within_half_a_beat(kind, length, beats, start):
    a, b = _pink(4, 14), _pink(4, 15)
    period = 24000
    move = dsp.run(kind, _join(a, b, period=period, beats=beats), length)
    assert move.start == start
    if kind == "filter_swap":
        assert move.end == -start


def test_an_echo_ends_on_the_beat():
    a, b = _pink(4, 16), _pink(6, 17)
    period = 24000
    beats = [95000 + k * period for k in range(-6, 2)]
    move = dsp.run("echo_out", _join(a, b, b_at=SR, period=period, beats=beats), 4 * period)
    assert move.end == 95000


def test_echoes_come_one_beat_apart_5_db_down_on_alternate_sides():
    period = SR // 2
    a = np.zeros((4 * SR, 2))
    at = 2 * SR
    burst = int(0.3 * SR)
    tone = 0.5 * np.sin(2 * np.pi * 1000 * np.arange(960) / SR) * np.hanning(960)
    a[at - burst:at - burst + 960] = tone[:, None]
    b = np.zeros((6 * SR, 2))
    move = dsp.run("echo_out", _join(a, b, a_at=at, b_at=SR, period=period), 6 * period)
    wet = move.a_part[-move.start:]
    levels, sides = [], []
    for k in range(1, 4):
        place = k * period - burst
        window = wet[place - 100:place + 1100]
        levels.append(10 * np.log10(np.sum(window ** 2)))
        sides.append(int(np.argmax(np.sum(window ** 2, axis=0))))
        envelope = np.abs(signal.hilbert(window[:, sides[-1]]))
        assert abs(int(np.argmax(envelope)) - 100 - 480) <= 24
    assert sides == [0, 1, 0]
    for louder, quieter in zip(levels, levels[1:]):
        assert abs((quieter - louder) - dsp.ECHO_STEP_DB) <= 0.5
    assert np.max(np.abs(wet[:period - burst - 200])) < 1e-3


def test_the_incoming_sound_waits_under_the_echoes_until_its_downbeat():
    period = 24000
    a, b = _pink(4, 18), np.full((6 * SR, 2), 0.25)
    for b_bars, bars, back in (([36000], [60000], 36000), ([], [60000], 60000), ([], [], 2 * period)):
        move = dsp.run("echo_out", _join(a, b, b_at=SR, period=period, b_bars=b_bars, bars=bars),
                       4 * period)
        gain = move.b_part[-move.start:, 0] / 0.25
        entry, rise = dsp.samples(dsp.ECHO_ENTRY_S), dsp.samples(dsp.ECHO_RISE_S)
        assert np.allclose(gain[entry:back - rise], 10 ** (dsp.ECHO_DUCK_DB / 20))
        assert np.allclose(gain[back:], 1.0)
        assert gain[0] == 0.0


def test_a_fast_rewind_reads_no_alias():
    t = np.arange(4 * SR) / SR
    tone = 0.5 * np.sin(2 * np.pi * 15000 * t)
    a = np.stack([tone, tone], axis=1)
    move = dsp.run("rewind", _join(a, np.zeros_like(a)), int(0.6 * SR))
    span = -move.start
    fast = move.a_part[span - SR // 20:span]
    gain = dsp.REWIND_END_GAIN
    assert np.sqrt(np.mean(fast ** 2)) < 0.01 * 0.5 * gain
    slow = move.a_part[:SR // 200]
    assert np.sqrt(np.mean(slow ** 2)) > 0.3


def test_a_rewind_short_of_sound_turns_back_slower_and_says_so():
    a, b = _pink(1.0, 19), _pink(4, 20)
    move = dsp.run("rewind", _join(a, b, a_at=int(0.8 * SR)), int(0.6 * SR))
    assert move.note.startswith("turned back at ")
    assert move.start == -28800


def test_a_power_down_stops_in_silence_with_no_offset():
    a = 0.3 + _pink(4, 21, 0.05)
    move = dsp.run("power_down", _join(a, _pink(4, 22)), int(0.6 * SR))
    span = -move.start
    last = move.a_part[span - SR // 20:span]
    assert abs(float(np.mean(last))) < 0.01
    assert np.all(move.a_part[span - 1] == 0.0)
    assert not np.any(move.a_part[span:])


def test_each_echo_starts_exactly_one_beat_after_the_last():
    period = SR // 2
    a = np.zeros((4 * SR, 2))
    at, click = 2 * SR, int(0.2 * SR)
    a[at - click] = [0.5, 0.5]
    move = dsp.run("echo_out", _join(a, np.zeros((6 * SR, 2)), a_at=at, b_at=SR, period=period), 6 * period)
    wet = move.a_part[-move.start:]
    for k in range(1, 5):
        onset = k * period - click
        first, before = np.max(np.abs(wet[onset])), np.max(np.abs(wet[onset - 1]))
        assert first > 0 and first > 1e3 * before, k
