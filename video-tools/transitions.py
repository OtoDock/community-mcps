"""Transition presets: styled hard cuts and moving joins.

Two families:
- CUT presets (PRESETS): edge treatments around a genuine HARD CUT — a
  preset of duration D puts ~D/2 of styling on the outgoing tail and ~D/2
  on the incoming head, injected into the CLIP chains (where t is
  clip-local) as enable-windowed filters and zoompan/rotate expressions.
  The fold still concats; the timeline math is untouched.
- XFADE presets (XFADE_PRESETS): an xfade core carries real motion or a
  reveal (normal overlap semantics — the timeline shortens by D), with
  optional edge treatments on top (the whips add directional blur so the
  slide reads as a camera whip that CONTINUES across the join).

Pure string builders; the compiler owns placement (after the grade,
before the format tail).
"""

import math

from fftools import _f

PRESETS = ("whip_pan", "zoom_punch", "flash_cut", "glitch", "spin", "shake",
           "zoom_out", "zoom_in")

# Overlapping presets (normal xfade timeline semantics — the clips overlap
# by D). The whips are a structural strip join with their own motion blur
# (``STRIPS``). luma_wipe is a structural maskedmerge join built by the
# compiler: the incoming scene grows through the OUTGOING frame's brightest
# shapes. (An xfade custom expression cannot do it: per-plane exprs can't
# key chroma on luma, and per-channel RGB thresholds separate on saturated
# areas → purple/orange casts. The maskedmerge mask converts gray→gbrp, so
# every channel wipes together.)
XFADE_PRESETS = ("whip_left", "whip_right", "luma_wipe", "defocus")
# defocus: a crossfade while the outgoing shot blurs out and the incoming one
# comes into focus, the blur stepped over the whole overlap.
DEFOCUS_STEPS = 6


def is_preset(name) -> bool:
    """Cut-based presets: zero timeline overlap (the fold concats)."""
    return isinstance(name, str) and name in PRESETS


def is_xfade_preset(name) -> bool:
    """Overlapping presets: xfade timeline semantics + optional edge fx."""
    return isinstance(name, str) and name in XFADE_PRESETS


def needs_rgb(ttype) -> bool:
    """The joins that blend on full-size planes, which the memory estimate
    holds as such: the strips (whips, slides), the wipes and zoomin in planar
    4:4:4, luma_wipe in planar RGB."""
    return is_strip(ttype) or ttype in WIPES or ttype in ("luma_wipe", "zoomin")


# Strip joins: the two overlap pieces side by side (or one above the other)
# as one strip, a crop sliding one frame along it on an ease that starts and
# ends at rest, and a motion blur on the result as long as the strip travels
# over each frame times the shutter (so it peaks where the move is fastest and
# is gone at rest). The compiler builds them structurally
# (``compiler._fold_strip``) in planar 4:4:4. A whip is a camera whip: a heavy
# blur. ffmpeg's own slides move at one speed with no blur and a hard seam;
# here the same names are a push, eased, with a light blur.
#   name: (axis, the next shot comes from the far end, shutter)
# whip_left pans the camera left: the content slides right and the next shot
# comes in from the left (whip_right mirrors). slideleft moves the content
# left (the next shot comes in from the right), as ffmpeg's does.
WHIP_SHUTTER = 1.0
SLIDE_SHUTTER = 0.5
STRIPS = {
    "whip_right": ("x", True, WHIP_SHUTTER), "whip_left": ("x", False, WHIP_SHUTTER),
    "slideleft": ("x", True, SLIDE_SHUTTER), "slideright": ("x", False, SLIDE_SHUTTER),
    "slideup": ("y", True, SLIDE_SHUTTER), "slidedown": ("y", False, SLIDE_SHUTTER),
}
# ffmpeg's dblur: a radius r spreads an edge over 3.27 r (10 to 90%); a box
# blur of length L over 0.8 L. So a box of L pixels is a radius of 0.245 L.
DBLUR_PER_PIXEL = 0.245


def is_strip(name) -> bool:
    return isinstance(name, str) and name in STRIPS


def strip_ease(q: float) -> float:
    """The strip's position (0 to 1) at progress ``q`` (0 to 1): in-out
    cubic, slow, fast, slow, three times the mean speed at the middle.
    ``_ease_expr`` computes the same in the crop."""
    q = min(1.0, max(0.0, q))
    return 4 * q ** 3 if q < 0.5 else 1 - (2 - 2 * q) ** 3 / 2


def _ease_expr(q: str) -> str:
    return f"if(lt({q},0.5),4*pow({q},3),1-pow(2-2*{q},3)/2)"


def strip_layout(name: str) -> tuple[str, bool]:
    """(``hstack`` or ``vstack``, the incoming piece first)."""
    axis, far, _ = STRIPS[name]
    return ("hstack" if axis == "x" else "vstack"), not far


def strip_crop(name: str, tdur: float, w: int, h: int) -> str:
    """The crop over the strip. ``t`` is the overlap's own time from 0:
    frame k of n shows progress k/n, as xfade's does."""
    axis, far, _ = STRIPS[name]
    e = _ease_expr(f"clip(t/{_f(tdur)},0,1)")
    size = w if axis == "x" else h
    pos = f"{size}*{e}" if far else f"{size}-{size}*{e}"
    return (f"crop=w={w}:h={h}:x='{pos}':y=0" if axis == "x"
            else f"crop=w={w}:h={h}:x=0:y='{pos}'")


def strip_blur(name: str, tdur: float, w: int, h: int, fps: float) -> list[str]:
    """One directional blur a frame of the overlap (``t`` from 0), as long
    as the strip travels over that frame (centred on it) times the shutter."""
    axis, _, shutter = STRIPS[name]
    size = w if axis == "x" else h
    n = max(1, round(tdur * fps))
    out = []
    for k in range(n):
        travel = size * (strip_ease((k + 0.5) / n) - strip_ease((k - 0.5) / n))
        r = round(DBLUR_PER_PIXEL * shutter * travel * 2) / 2
        if r < 1:
            continue
        out.append(f"dblur=angle={0 if axis == 'x' else 90}:radius={_f(r)}"
                   f":enable='between(t,{_f(round((k - 0.5) / fps, 6))},{_f(round((k + 0.5) / fps, 6))})'")
    return out


# zoomin: ffmpeg's own zooms into the centre pixel of the outgoing shot, so
# its middle frames are one flat colour. Ours pushes the outgoing shot in to
# ZOOM_DISSOLVE times, speeding up, with a blur that grows with the push,
# while the next shot fades in over it (``compiler._fold_zoom_dissolve``).
ZOOM_DISSOLVE = 1.6


def zoom_dissolve_filters(tdur: float, w: int, h: int, fps: float) -> list[str]:
    """The outgoing overlap piece pushing in: zoompan on an eased-in zoom
    (``on`` counts its frames from 0), and a stepped blur that grows with it."""
    n = max(1, round(tdur * fps))
    q = f"min(on/{n},1)"
    z = f"1+{_f(ZOOM_DISSOLVE - 1)}*{q}*{q}"
    return [_zoompan(z, w, h, fps),
            *_blur_steps([(tdur * 0.4, tdur * 0.6, 1.5), (tdur * 0.6, tdur * 0.8, 3),
                          (tdur * 0.8, tdur + 1.0 / fps, 5)])]


# The wipes: ffmpeg's own move a hard edge at one speed. Ours ease it as the
# slides do and soften it over WIPE_SOFT of the frame, starting and ending
# with the edge just off the frame so the first and last frames are one shot
# each. name: (axis, the next shot appears at the far end, i.e. right or
# bottom). They run in planar 4:4:4: the expression reads X against W, and a
# 4:2:0 frame's colour planes are half as wide (``needs_rgb``).
WIPES = {"wipeleft": ("x", True), "wiperight": ("x", False),
         "wipeup": ("y", True), "wipedown": ("y", False)}
WIPE_SOFT = 0.06


def _wipe_expr(name: str) -> str:
    axis, far = WIPES[name]
    pos, size = ("X", "W") if axis == "x" else ("Y", "H")
    e = _ease_expr("(1-P)")
    band = f"({size}*{WIPE_SOFT})"
    if far:     # the next shot from the far end: the edge travels from there
        edge = f"(({size}+{band})*(1-{e})-{band}/2)"
        mix = f"clip(({pos}-{edge})/{band}+0.5,0,1)"
    else:
        edge = f"(({size}+{band})*{e}-{band}/2)"
        mix = f"clip(({edge}-{pos})/{band}+0.5,0,1)"
    return f"A*(1-{mix})+B*{mix}"


# Our names whose ffmpeg xfade differs: ``dissolve`` is the crossfade people
# mean by the word, and ffmpeg's own ``dissolve`` (random pixels switching)
# is ``pixel_dissolve``.
XFADE_NAMES = {"dissolve": "fade", "pixel_dissolve": "dissolve", "defocus": "fade"}


# A dip to a colour: the outgoing shot fades to it over the first half and
# the next shot fades up from it over the second, each half eased. ffmpeg's
# own fadeblack and fadewhite reach the colour within the first fifth (a
# frame or two, a cut to black) and spend the rest fading the next shot in.
# The colour by plane on the timeline's limited-range YUV.
DIPS = {"fadeblack": (16, 128), "fadewhite": (235, 128)}


def _dip_expr(name: str) -> str:
    luma, chroma = DIPS[name]
    c = f"if(eq(PLANE,0),{luma},{chroma})"
    q = "(1-P)"
    down = f"(2*{q})*(2*{q})*(3-4*{q})"                       # smoothstep(2q)
    up = f"(2*{q}-1)*(2*{q}-1)*(3-2*(2*{q}-1))"               # smoothstep(2q-1)
    return f"if(lt({q},0.5),A+({c}-A)*{down},{c}+(B-{c})*{up})"


def xfade_option(ttype: str, tdur: float, offset: float) -> str:
    """The fold's xfade filter string for a transition type: plain xfade
    names pass through, ours by ``XFADE_NAMES``, the dips as ``_dip_expr``.
    (The strips and luma_wipe never reach here: the compiler builds them
    structurally.)"""
    if ttype in DIPS:
        return (f"xfade=transition=custom:expr='{_dip_expr(ttype)}'"
                f":duration={_f(tdur)}:offset={_f(offset)}")
    if ttype in WIPES:
        return (f"xfade=transition=custom:expr='{_wipe_expr(ttype)}'"
                f":duration={_f(tdur)}:offset={_f(offset)}")
    return (f"xfade=transition={XFADE_NAMES.get(ttype, ttype)}:duration={_f(tdur)}"
            f":offset={_f(offset)}")


def luma_wipe_mask_geq(tdur: float) -> str:
    """Animated wipe map from the outgoing overlap's luma (gray stream):
    progress Pr descends a brightness threshold, softness 6, with a bias
    ramp that delays onset slightly and guarantees full completion at
    Pr=1 (383 > 255 + softness margin — near-black pixels must switch
    too, or the wipe never finishes)."""
    pr = f"clip(T/{_f(tdur)},0,1)"
    return (f"geq='clip((p(X,Y)-255*(1-{pr}))*6+383*{pr}-128,0,255)'")


def _zoompan(z_expr: str, w: int, h: int, fps: float,
             x_extra: str = "", y_extra: str = "") -> str:
    x = f"(iw-iw/zoom)/2{x_extra}"
    y = f"(ih-ih/zoom)/2{y_extra}"
    return (f"zoompan=z='{z_expr}':x='{x}':y='{y}'"
            f":d=1:s={w}x{h}:fps={_f(fps)}")


def _mirror_zoom(z_expr: str, w: int, h: int, fps: float) -> list[str]:
    """The Kolder-zoom canvas: 2×2 mirror tile (Premiere's Motion Tile
    with Mirror Edges — pad then fillborders=mirror) so zooming below
    full frame reveals mirrored surroundings instead of black, then an
    animated zoompan on the tile. z=2 shows exactly the original frame;
    z=1 pulls back to 50% inside the mirrors. Costs 4× pixels for the
    clip that carries it — keep such clips short."""
    return [f"pad={2 * w}:{2 * h}:{w // 2}:{h // 2}:color=black",
            f"fillborders=left={w // 2}:right={w // 2}"
            f":top={h // 2}:bottom={h // 2}:mode=mirror",
            _zoompan(z_expr, w, h, fps)]


# spin turns the frame by up to this many radians either side of the cut.
SPIN_ANGLE = 0.6


def _turned(angle: str, w: int, h: int, window: str) -> list[str]:
    """Turn the frame by ``angle`` (an expression of t) inside ``window``
    with mirrored surroundings, never black corners: pad by the margin a
    turn of SPIN_ANGLE needs (about twice the pixels), mirror the frame into
    it and turn only inside the window, then crop the frame back."""
    import math
    c, s = math.cos(SPIN_ANGLE), math.sin(SPIN_ANGLE)
    mx = 2 * math.ceil((w * c + h * s - w) / 4) + 2
    my = 2 * math.ceil((w * s + h * c - h) / 4) + 2
    return [f"pad={w + 2 * mx}:{h + 2 * my}:{mx}:{my}:color=black",
            f"fillborders=left={mx}:right={mx}:top={my}:bottom={my}:mode=mirror"
            f":enable='{window}'",
            f"rotate=a='{angle}':c=black:enable='{window}'",
            f"crop={w}:{h}:{mx}:{my}"]


# whip_pan: around a hard cut the picture travels PAN_TRAVEL of its width on
# each side, the outgoing shot speeding up into the cut, the incoming one
# slowing from the same speed, through mirrored surroundings; the blur is as
# long as the travel over each frame (WHIP_SHUTTER).
PAN_TRAVEL = 0.5


def _panned(w: int, h: int, fps: float, half: float, t0: float, *,
            arriving: bool) -> list[str]:
    """A sideways whip on one side of a cut, the content moving left (the
    camera pans right), in ``[t0, t0 + half]`` of the clip's own time: the
    frame padded by the travel and mirrored into it, a crop sliding over it,
    a blur a frame. Leaving, the crop speeds up from rest (q²); arriving, it
    slows to rest (1-(1-q)²): the speed is the same either side of the cut."""
    travel = 2 * math.ceil(PAN_TRAVEL * w / 2)
    q = f"clip((t-{_f(t0)})/{_f(half)},0,1)"
    pos = (f"{travel}-{travel}*(1-{q})*(1-{q})" if arriving
           else f"{travel}+{travel}*{q}*{q}")
    window = f"between(t,{_f(t0)},{_f(t0 + half)})"
    out = [f"pad={w + 2 * travel}:{h}:{travel}:0:color=black",
           f"fillborders=left={travel}:right={travel}:mode=mirror:enable='{window}'",
           f"crop={w}:{h}:x='if({window},{pos},{travel})':y=0"]
    # One blur a frame of the clip's own grid inside the window, as long as
    # the crop moves over that frame (its speed there, 2·travel·q/half or
    # 2·travel·(1-q)/half a second); windows of half a frame either side, so
    # no frame falls in two.
    for m in range(math.ceil(t0 * fps - 1e-6), math.floor((t0 + half) * fps + 1e-6) + 1):
        q = min(1.0, max(0.0, (m / fps - t0) / half))
        speed = 2 * travel * ((1 - q) if arriving else q) / half
        r = round(DBLUR_PER_PIXEL * WHIP_SHUTTER * speed / fps * 2) / 2
        if r >= 1:
            out.append(f"dblur=angle=0:radius={_f(r)}"
                       f":enable='between(t,{_f(round((m - 0.5) / fps, 6))},"
                       f"{_f(round((m + 0.5) / fps, 6))})'")
    return out


def _eased(q_expr: str) -> str:
    """Store smoothstep(clip(q)) in ld(0): slow → fast → slow. For ramps
    that live entirely inside ONE window (the whip). Callers append the
    formula reading ld(0)."""
    return f"st(0,{q_expr});st(0,ld(0)*ld(0)*(3-2*ld(0)))"


def _ease_in(q_expr: str) -> str:
    """Accelerate: slow → max AT the window end. The outgoing side of a
    split ramp — max speed lands exactly on the cut."""
    return f"st(0,{q_expr});st(0,ld(0)*ld(0))"


def _ease_out(q_expr: str) -> str:
    """Decelerate: max at the window start → rest. The incoming side of a
    split ramp — together with _ease_in the speed is one continuous bell
    across the cut, not fast-STOP-fast (the visible 'bump' when
    both sides run full smoothstep)."""
    return f"st(0,{q_expr});st(0,1-(1-ld(0))*(1-ld(0)))"


# Zoom timing split: the MIRRORED phase is the giveaway,
# so it gets less of the duration than the clean phase. zoom_in mirrors on
# the incoming side (head short); zoom_out mirrors on the outgoing (tail
# short). (tail_frac, head_frac) of the transition duration.
_ZOOM_FRACS = {"zoom_in": (0.6, 0.4), "zoom_out": (0.4, 0.6)}


def _blur_steps(windows: list[tuple[float, float, float]]) -> list[str]:
    return [f"gblur=sigma={_f(s)}:enable='between(t,{_f(a)},{_f(b)})'"
            for a, b, s in windows]


def _flash_sign(opts: dict | None) -> float:
    """flash_cut / zoom_punch dip color: black (default, brightness dips
    negative) or white (the classic pop) via transition_in {flash: ...}."""
    return 1.0 if (opts or {}).get("flash") == "white" else -1.0


def _defocus(d: float, h: int, *, rising: bool, t0: float) -> list[str]:
    """A blur stepped over the overlap ``[t0, t0 + d]``, eased: rising on the
    outgoing clip, falling on the incoming one, to a sigma of 2% of the
    frame's height."""
    peak = max(1.0, 0.02 * h)
    step = d / DEFOCUS_STEPS
    out = []
    for i in range(DEFOCUS_STEPS):
        k = (i + 1) / DEFOCUS_STEPS if rising else (DEFOCUS_STEPS - i) / DEFOCUS_STEPS
        out.append(f"gblur=sigma={_f(round(peak * k * k, 2))}"
                   f":enable='between(t,{_f(t0 + i * step)},{_f(t0 + (i + 1) * step)})'")
    return out


def head_filters(preset: str, d: float, w: int, h: int, fps: float,
                 opts: dict | None = None) -> list[str]:
    """Treatment on the INCOMING clip, clip-local window starting at t=0."""
    half = max(d / 2.0, 1.0 / fps)
    t = f"(on/{_f(fps)})"
    if preset == "flash_cut":
        f1 = max(1.5 / fps, 0.03)
        s = _flash_sign(opts)
        return [f"eq=brightness={_f(0.9 * s)}:enable='lt(t,{_f(f1)})'",
                f"eq=brightness={_f(0.45 * s)}"
                f":enable='between(t,{_f(f1)},{_f(2 * f1)})'"]
    if preset in ("whip_left", "whip_right"):
        return []  # the move and its blur are the join's own (STRIPS)
    if preset == "whip_pan":
        return _panned(w, h, fps, half, 0.0, arriving=True)
    if preset == "luma_wipe":
        return []  # the reveal is entirely in the xfade core
    if preset == "defocus":
        return _defocus(d, h, rising=False, t0=0.0)
    if preset == "zoom_punch":
        z = f"if(lt({t},{_f(half)}),1+0.25*pow(1-{t}/{_f(half)},2),1)"
        return [_zoompan(z, w, h, fps),
                f"eq=brightness={_f(0.5 * _flash_sign(opts))}"
                f":enable='lt(t,{_f(1.5 / fps)})'"]
    if preset == "glitch":
        s = d / 3.0
        return [
            f"rgbashift=rh={round(w * 0.006)}:bv=-{round(w * 0.006)}"
            f":enable='lt(t,{_f(s)})'",
            f"rgbashift=rh=-{round(w * 0.008)}:gv={round(w * 0.005)}"
            f":enable='between(t,{_f(s)},{_f(2 * s)})'",
            f"rgbashift=rh={round(w * 0.003)}:bh=-{round(w * 0.003)}"
            f":enable='between(t,{_f(2 * s)},{_f(d)})'",
            f"noise=alls=30:allf=t+u:enable='lt(t,{_f(d)})'",
        ]
    if preset == "spin":
        a = f"if(lt(t,{_f(half)}),pow(1-t/{_f(half)},2)*{_f(SPIN_ANGLE)},0)"
        return (_turned(a, w, h, f"lte(t,{_f(half)})")
                + [f"gblur=sigma=9:enable='lt(t,{_f(half * 0.6)})'",
                   f"gblur=sigma=3:enable='between(t,{_f(half * 0.6)},{_f(half)})'"])
    if preset == "shake":
        # Impact shake: zoom + offset decay smoothly to exactly 1.0/0 — no
        # pop when the effect ends. Deterministic (incommensurate sines).
        k = 6.0 / half
        amp = w * 0.012
        z = f"1+0.06*exp(-{t}*{_f(k)})"
        jx = f"+{_f(amp)}*sin(on*2.9)*exp(-{t}*{_f(k)})/zoom"
        jy = f"+{_f(amp * 0.7)}*cos(on*3.7)*exp(-{t}*{_f(k)})/zoom"
        return [_zoompan(z, w, h, fps, x_extra=jx, y_extra=jy)]
    if preset in ("zoom_out", "zoom_in"):
        # Incoming side continues the SAME motion direction, DECELERATING
        # from the cut (max speed at the join — the outgoing side
        # accelerates into it) and settles at rest (z=2 = exact frame).
        win = max(d * _ZOOM_FRACS[preset][1], 1.0 / fps)
        e = _ease_out(f"clip({t}/{_f(win)},0,1)")
        z = (f"{e};1+ld(0)" if preset == "zoom_in"     # 1 → 2: keep pushing
             else f"{e};6-4*ld(0)")                     # 6 → 2: keep pulling
        step = win / 3.0
        return (_mirror_zoom(z, w, h, fps)
                + _blur_steps([(0, step, 12), (step, 2 * step, 6),
                               (2 * step, 3 * step, 2)]))
    raise ValueError(f"unknown transition preset '{preset}'")


def tail_filters(preset: str, d: float, w: int, h: int, fps: float,
                 clip_dur: float, opts: dict | None = None) -> list[str]:
    """Treatment on the OUTGOING clip, clip-local window ending at the cut
    (t = clip_dur)."""
    half = max(d / 2.0, 1.0 / fps)
    t0 = max(0.0, clip_dur - half)
    t = f"(on/{_f(fps)})"
    if preset == "flash_cut":
        f1 = max(1.5 / fps, 0.03)
        s = _flash_sign(opts)
        return [f"eq=brightness={_f(0.35 * s)}"
                f":enable='gte(t,{_f(clip_dur - f1)})'"]
    if preset in ("whip_left", "whip_right"):
        return []
    if preset == "whip_pan":
        return _panned(w, h, fps, half, t0, arriving=False)
    if preset == "luma_wipe":
        return []
    if preset == "defocus":
        return _defocus(d, h, rising=True, t0=max(0.0, clip_dur - d))
    if preset == "zoom_punch":
        z = f"if(gte({t},{_f(t0)}),1+0.18*pow(({t}-{_f(t0)})/{_f(half)},2),1)"
        return [_zoompan(z, w, h, fps)]
    if preset == "glitch":
        f2 = 2.5 / fps
        return [f"rgbashift=rh={round(w * 0.004)}:bv=-{round(w * 0.003)}"
                f":enable='gte(t,{_f(clip_dur - f2)})'"]
    if preset == "spin":
        a = f"if(gte(t,{_f(t0)}),-pow((t-{_f(t0)})/{_f(half)},2)*{_f(SPIN_ANGLE)},0)"
        return (_turned(a, w, h, f"gte(t,{_f(t0)})")
                + [f"gblur=sigma=3:enable='between(t,{_f(t0)},{_f(t0 + half * 0.4)})'",
                   f"gblur=sigma=9:enable='gte(t,{_f(t0 + half * 0.4)})'"])
    if preset == "shake":
        return []  # impact shake lives entirely on the incoming side
    if preset in ("zoom_out", "zoom_in"):
        # Outgoing side: leave FROM rest, ACCELERATING so max speed lands
        # exactly on the cut (the incoming side decelerates from it).
        win = max(d * _ZOOM_FRACS[preset][0], 1.0 / fps)
        tz = max(0.0, clip_dur - win)
        e = _ease_in(f"clip(({t}-{_f(tz)})/{_f(win)},0,1)")
        z = (f"{e};2-ld(0)" if preset == "zoom_out"    # 2 → 1: pull back
             else f"{e};2+4*ld(0)")                     # 2 → 6: punch in
        step = win / 3.0
        return (_mirror_zoom(z, w, h, fps)
                + _blur_steps([(tz, tz + step, 2), (tz + step, tz + 2 * step, 6),
                               (tz + 2 * step, clip_dur, 12)]))
    raise ValueError(f"unknown transition preset '{preset}'")
