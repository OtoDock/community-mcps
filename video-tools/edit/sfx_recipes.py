"""The built-in edit sounds, made by recipe.

Every sound is computed here from fixed numbers and a fixed seed, so a build
makes the same sound every time and no audio file is kept in the
repository. The image's build runs ``build('/app/sounds')``, which writes
one 48 kHz stereo WAV per sound and the ``index.json`` ``edit/sfx.py`` reads
(each sound's kind, its anchor and its length).

Seven kinds, whoosh, riser, swish, hit, click, pop and shutter, each with
one to three sounds (a name's letter is the sound's own, so a kind may skip
one). A recipe gives the raw
sound and where its hit is; ``finish`` then gives every sound the same
care: no DC, a few ms of fade at both ends, one loudness for all (the
loudest tenth of a second, K-weighted, at ``LOUDNESS``), and a true peak
under its kind's ceiling.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass

import numpy as np
from scipy import signal

SR = 48000
# The loudest 100 ms of every sound, K-weighted as loudness meters weigh it
# (BS.1770's curve), in LUFS. A sound whose true peak would pass its kind's
# ceiling at that loudness is turned down to the ceiling instead: a click
# is over in a few ms and never fills a tenth of a second.
LOUDNESS = -10.0
CEILING_DBTP = {"whoosh": -1.0, "riser": -1.0, "hit": -1.0, "swish": -3.0, "shutter": -3.0,
                "pop": -4.0, "click": -6.0}
KINDS = tuple(CEILING_DBTP)
_FADE_IN_S = {"hit": 0.001, "click": 0.001, "pop": 0.001, "shutter": 0.001}
_FADE_OUT_S = 0.006


@dataclass(frozen=True)
class Sound:
    name: str
    kind: str
    what: str
    samples: np.ndarray      # (n, 2) float64, -1..1
    anchor: float            # seconds: the hit, or a riser's end

    @property
    def duration(self) -> float:
        return len(self.samples) / SR


# --- the parts every recipe is made of -----------------------------------------


def _t(seconds: float) -> np.ndarray:
    return np.arange(int(round(seconds * SR))) / SR


def _noise(n: int, seed: int) -> np.ndarray:
    """White noise from a named seed. The generator's raw doubles are used,
    never a distribution method: those are the numbers that stay the same."""
    return np.random.Generator(np.random.PCG64(seed)).random(n) * 2.0 - 1.0


def _shaped_noise(n: int, seed: int, mask) -> np.ndarray:
    """Noise whose spectrum is shaped over time: ``mask(freqs, places)``
    answers a gain for every frequency (rows) at every moment (columns,
    places 0..1)."""
    pad = 1024
    freqs, times, spectrum = signal.stft(_noise(n + 2 * pad, seed), SR, nperseg=1024, noverlap=768)
    places = np.clip((times * SR - pad) / max(1, n - 1), 0.0, 1.0)
    _, shaped = signal.istft(spectrum * mask(freqs[:, None], places[None, :]), SR, nperseg=1024, noverlap=768)
    return shaped[pad:pad + n]


def _band(centre_points, width_oct: float):
    """A band of ``width_oct`` octaves whose centre moves through the points."""
    def mask(freqs, places):
        centre = np.exp(np.interp(places, [p for p, _ in centre_points], np.log([v for _, v in centre_points])))
        return np.exp(-0.5 * (np.log2(np.maximum(freqs, 1.0) / centre) / width_oct) ** 2)
    return mask


def _lowpass_rising(cut_points, order: int = 6):
    def mask(freqs, places):
        cut = np.exp(np.interp(places, [p for p, _ in cut_points], np.log([v for _, v in cut_points])))
        return 1.0 / np.sqrt(1.0 + (freqs / cut) ** (2 * order))
    return mask


def _swell(n: int, peak: float, rise: float = 2.0, fall: float = 2.0) -> np.ndarray:
    """An envelope that rises to 1 at ``peak`` (0..1 of the length) and
    falls after it; a higher power is a later, steeper rise or fall."""
    where = np.linspace(0.0, 1.0, n)
    up = np.clip(where / max(peak, 1e-6), 0.0, 1.0) ** rise
    down = np.clip((1.0 - where) / max(1.0 - peak, 1e-6), 0.0, 1.0) ** fall
    return np.where(where <= peak, np.sin(up * np.pi / 2) ** 2, np.sin(down * np.pi / 2) ** 2)


def _pan(mono: np.ndarray, start: float, end: float) -> np.ndarray:
    """A mono sound passing from ``start`` to ``end`` (-1 left, 1 right) at
    equal power."""
    angle = (np.linspace(start, end, len(mono)) + 1.0) * np.pi / 4
    return np.stack([mono * np.cos(angle), mono * np.sin(angle)], axis=1)


def _wide(left: np.ndarray, right: np.ndarray, width: float) -> np.ndarray:
    """Two takes of one recipe as a stereo pair, ``width`` 0 (mono) to 1."""
    mid, side = (left + right) / 2, (left - right) / 2
    return np.stack([mid + width * side, mid - width * side], axis=1)


def _filter(x: np.ndarray, kind: str, hz, order: int = 2) -> np.ndarray:
    return signal.sosfilt(signal.butter(order, hz, kind, fs=SR, output="sos"), x)


def _damped(n: int, hz: float, tau: float, start: float = 0.0, phase: float = 0.0) -> np.ndarray:
    """A sine that starts at ``start`` seconds and dies away over ``tau``."""
    t = np.arange(n) / SR - start
    on = t >= 0
    return np.where(on, np.sin(2 * np.pi * hz * np.maximum(t, 0) + phase) * np.exp(-np.maximum(t, 0) / tau), 0.0)


def _burst(n: int, seed: int, band: tuple[float, float], tau: float, start: float = 0.0) -> np.ndarray:
    """A short burst of band noise from ``start``, dying away over ``tau``."""
    t = np.arange(n) / SR - start
    shaped = _filter(_noise(n, seed), "bandpass", band, 2)
    return np.where(t >= 0, shaped * np.exp(-np.maximum(t, 0) / tau), 0.0)


def _glide(n: int, start_hz: float, end_hz: float, tau: float) -> np.ndarray:
    """The phase of a tone whose pitch settles from ``start_hz`` to
    ``end_hz`` over ``tau`` seconds."""
    t = np.arange(n) / SR
    return 2 * np.pi * np.cumsum(end_hz + (start_hz - end_hz) * np.exp(-t / tau)) / SR


# --- the recipes ----------------------------------------------------------------


def _whoosh(seconds, seed, centre, width, peak, pan):
    n = len(_t(seconds))
    air = _shaped_noise(n, seed, _band(centre, width)) * _swell(n, peak, 1.6, 1.4)
    return _pan(air, *pan), peak * seconds


def _riser(seconds, seed, cut, bright=0.0, power=2.4):
    n = len(_t(seconds))
    grow = np.linspace(0.0, 1.0, n) ** power
    left = _shaped_noise(n, seed, _lowpass_rising(cut))
    right = _shaped_noise(n, seed + 1, _lowpass_rising(cut))
    if bright:
        left = left + bright * _shaped_noise(n, seed + 2, _band([(0, 5000), (1, 11000)], 0.6))
        right = right + bright * _shaped_noise(n, seed + 3, _band([(0, 5000), (1, 11000)], 0.6))
    return _wide(left, right, 0.9) * grow[:, None], seconds - _FADE_OUT_S


def _hit(seconds, seed, start_hz, end_hz, pitch_tau, body_tau, crack, slap, tail, drive, partials=()):
    """A low body whose pitch drops, a bright crack, a slap in the middle of
    the spectrum (what a phone's speaker plays of a hit) and a noise tail."""
    n = len(_t(seconds))
    at = 0.003
    t = np.arange(n) / SR - at
    on = t >= 0
    body = np.where(on, np.sin(_glide(n, start_hz, end_hz, pitch_tau) - 2 * np.pi * end_hz * at)
                    * np.exp(-np.maximum(t, 0) / body_tau), 0.0)
    snap = crack[0] * _burst(n, seed, crack[1], crack[2], at) + slap[0] * _burst(n, seed + 5, slap[1], slap[2], at)
    ring = sum(level * _damped(n, hz, tau, at) for hz, tau, level in partials) if partials else 0.0
    # Only the body is driven: the crack and the slap sit beside it at their own level.
    mono = np.tanh(drive * body) / np.tanh(drive) + snap + ring
    left = mono + tail[0] * _filter(_burst(n, seed + 1, (40, 900), tail[1], at), "lowpass", tail[2], 2)
    right = mono + tail[0] * _filter(_burst(n, seed + 2, (40, 900), tail[1], at), "lowpass", tail[2], 2)
    return np.stack([left, right], axis=1), at


def _click(seconds, seed, tones, tick):
    n = len(_t(seconds))
    at = 0.002
    mono = sum(level * _damped(n, hz, tau, at, np.pi / 2) for hz, tau, level in tones)
    mono = mono + tick[0] * _burst(n, seed, tick[1], tick[2], at)
    return np.stack([mono, mono], axis=1), at


def _pop(seconds, start_hz, end_hz, glide_tau, decay, air=0.0, seed=0):
    n = len(_t(seconds))
    at = 0.002
    t = np.arange(n) / SR - at
    phase = _glide(n, start_hz, end_hz, glide_tau)
    body = np.where(t >= 0, (np.sin(phase) + 0.25 * np.sin(2 * phase)) * np.exp(-np.maximum(t, 0) / decay)
                    * (1.0 - np.exp(-np.maximum(t, 0) / 0.0012)), 0.0)
    if air:
        body = body + air * _burst(n, seed, (2500, 9000), 0.004, at)
    return np.stack([body, body], axis=1), at + 0.004


def _shutter(seconds, seed, gap, thunk_hz, weight, bright):
    n = len(_t(seconds))
    first = 0.004

    def clack(start, s, gain):
        return gain * (bright * _burst(n, s, (1800, 7500), 0.0045, start)
                       + weight * _damped(n, thunk_hz, 0.022, start)
                       + 0.35 * _damped(n, 2300, 0.009, start) + 0.2 * _damped(n, 3700, 0.006, start))
    whirr = 0.05 * _filter(_noise(n, seed + 9), "bandpass", (700, 2600), 2)
    between = ((np.arange(n) / SR > first) & (np.arange(n) / SR < first + gap)).astype(float)
    mono = clack(first, seed, 1.0) + clack(first + gap, seed + 1, 0.8) + whirr * between
    left = mono + 0.3 * clack(first, seed + 2, 1.0)
    right = mono + 0.3 * clack(first + gap, seed + 3, 0.8)
    return np.stack([left, right], axis=1), first


RECIPES = (
    ("whoosh-a", "whoosh", "a middle whoosh, left to right, 0.6 s",
     lambda: _whoosh(0.6, 101, [(0, 500), (0.45, 2500), (1, 700)], 0.8, 0.45, (-0.8, 0.8))),
    ("riser-a", "riser", "a short lift of opening noise, 1 s",
     lambda: _riser(1.0, 201, [(0, 300), (1, 9000)])),
    ("riser-d", "riser", "a bright swell, like a cymbal played backwards, 1.5 s",
     lambda: _riser(1.5, 204, [(0, 2500), (1, 14000)], bright=1.2, power=3.2)),
    ("swish-b", "swish", "a softer, wider swish, right to left, 0.3 s",
     lambda: _whoosh(0.3, 302, [(0, 2000), (0.5, 6000), (1, 2500)], 0.9, 0.5, (0.5, -0.5))),
    ("hit-a", "hit", "a deep thud, 0.8 s",
     lambda: _hit(0.8, 401, 110, 42, 0.05, 0.26, (0.5, (1500, 5000), 0.006), (4.0, (150, 900), 0.045),
                  (0.25, 0.25, 300), 1.6)),
    ("hit-b", "hit", "a cinema boom with a long tail, 1.6 s",
     lambda: _hit(1.6, 402, 85, 32, 0.08, 0.55, (1.0, (2500, 9000), 0.008), (4.5, (120, 1400), 0.09),
                  (0.6, 0.7, 220), 2.6)),
    ("hit-d", "hit", "a metal slam that rings, 0.9 s",
     lambda: _hit(0.9, 404, 140, 52, 0.04, 0.2, (1.2, (2000, 9000), 0.006), (1.4, (300, 2500), 0.03),
                  (0.2, 0.2, 350), 1.5,
                  partials=[(523, 0.30, 0.7), (1187, 0.22, 0.6), (1873, 0.15, 0.45), (2954, 0.09, 0.3)])),
    ("click-a", "click", "a soft tick, 40 ms",
     lambda: _click(0.04, 501, [(2200, 0.003, 1.0)], tick=(0.2, (3000, 9000), 0.001))),
    ("pop-a", "pop", "a bubble pop, 120 ms",
     lambda: _pop(0.12, 280, 900, 0.018, 0.025)),
    ("pop-b", "pop", "a small, high pop, 90 ms",
     lambda: _pop(0.09, 500, 1500, 0.012, 0.016, air=0.15, seed=602)),
    ("shutter-a", "shutter", "a camera shutter, two clicks 70 ms apart",
     lambda: _shutter(0.22, 701, 0.07, 190, 0.3, 1.6)),
)
# For a special moment: a call names them, and their kind alone never picks them.
BY_NAME = frozenset({"hit-b", "hit-d"})


# --- the same care for every sound ------------------------------------------------

# BS.1770's K-weighting at 48 kHz: a high shelf, then a high-pass.
_K_SHELF = ([1.53512485958697, -2.69169618940638, 1.19839281085285], [1.0, -1.69065929318241, 0.73248077421585])
_K_HIGHPASS = ([1.0, -2.0, 1.0], [1.0, -1.99004745483398, 0.99007225036621])


def loudest_tenth(samples: np.ndarray) -> float:
    """The loudness of the loudest 100 ms of a stereo sound, K-weighted, in
    LUFS (a sound shorter than that is measured whole, over 100 ms)."""
    weighted = signal.lfilter(*_K_HIGHPASS, signal.lfilter(*_K_SHELF, samples, axis=0), axis=0)
    power = np.sum(weighted ** 2, axis=1)
    window = int(0.1 * SR)
    if len(power) <= window:
        mean = power.sum() / window
    else:
        running = np.cumsum(np.concatenate([[0.0], power]))
        mean = (running[window:] - running[:-window]).max() / window
    return float(-0.691 + 10 * np.log10(mean + 1e-12))


def true_peak_db(samples: np.ndarray) -> float:
    """The peak between the samples too (four times oversampled), in dBTP."""
    return float(20 * np.log10(np.abs(signal.resample_poly(samples, 4, 1, axis=0)).max() + 1e-12))


def finish(kind: str, raw: np.ndarray) -> np.ndarray:
    """A recipe's raw sound made ready: no DC, faded at both ends, at the
    set's one loudness, under its kind's ceiling."""
    out = raw - raw.mean(axis=0)
    fade_in = int(_FADE_IN_S.get(kind, 0.004) * SR)
    fade_out = int(_FADE_OUT_S * SR)
    out[:fade_in] *= (np.sin(np.linspace(0, np.pi / 2, fade_in)) ** 2)[:, None]
    out[-fade_out:] *= (np.cos(np.linspace(0, np.pi / 2, fade_out)) ** 2)[:, None]
    out -= out.mean(axis=0) * np.hanning(len(out))[:, None]
    out *= 10 ** ((LOUDNESS - loudest_tenth(out)) / 20)
    over = true_peak_db(out) - CEILING_DBTP[kind]
    if over > 0:
        out *= 10 ** (-(over + 0.05) / 20)
    return out


def make() -> list[Sound]:
    """Every sound of the set, in the order of ``RECIPES``."""
    sounds = []
    for name, kind, what, recipe in RECIPES:
        raw, anchor = recipe()
        sounds.append(Sound(name, kind, what, finish(kind, np.asarray(raw, dtype=np.float64)), round(float(anchor), 4)))
    return sounds


def pcm16(samples: np.ndarray) -> np.ndarray:
    return np.round(np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")


def build(folder: str) -> list[Sound]:
    """Write the set to ``folder``: ``<name>.wav`` for each sound (48 kHz,
    stereo, 16 bit) and ``index.json``. The image's build runs it."""
    import soundfile as sf

    os.makedirs(folder, exist_ok=True)
    sounds = make()
    for sound in sounds:
        sf.write(os.path.join(folder, sound.name + ".wav"), pcm16(sound.samples), SR, subtype="PCM_16")
    index = {"made_by": "edit/sfx_recipes.py", "loudest_tenth_lufs": LOUDNESS, "ceiling_dbtp": CEILING_DBTP,
             "sounds": [{"name": s.name, "file": s.name + ".wav", "kind": s.kind, "anchor": s.anchor,
                         "duration": round(s.duration, 4), "what": s.what, "by_name": s.name in BY_NAME}
                        for s in sounds]}
    with open(os.path.join(folder, "index.json"), "w", encoding="utf-8") as fh:
        json.dump(index, fh, indent=1)
        fh.write("\n")
    return sounds
