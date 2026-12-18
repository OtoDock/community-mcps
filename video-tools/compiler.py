"""Composition → ffmpeg filtergraph compiler.

Pure translation layer: takes a composition whose media/LUT/caption paths are
ALREADY resolved to container paths (the renderer does that), plus a probe
map, and emits a RenderPlan — input table, filtergraph text, and encode args.
No filesystem access, no subprocesses: fully unit-testable.

Graph shape:
  base track   → per-clip chains [vb0..] folded pairwise with xfade/concat
                 (+ matching audio chains folded with acrossfade/concat)
  overlays     → per-clip chains composited with overlay=…:enable=…
  captions     → ass=<generated file> on the composited video
  audio tracks → per-clip chains, optional sidechain ducking against the
                 base bus, amix, master gain, loudnorm (final renders)

Timeline math mirrors composition.compute_timeline: a transition of duration
D overlaps the incoming clip D seconds into its predecessor, so the xfade
`offset` is exactly the incoming clip's timeline start.
"""

from dataclasses import dataclass, field

import math
import audiofx as audiofx_mod
import captions as captions_mod
import color as color_mod
import composition as comp_mod
import edit
import slowmo as slowmo_mod
import speedramp as speedramp_mod
import stab as stab_mod
import transitions as transitions_mod
from edit.keyframes import keyframe_pos_points, piecewise, turn_filters, zoompan_filter
from edit.keyframes import moves as keyframe_moves
from edit import split as split_mod
from fftools import _f, atempo_chain, ff_color, render_threads

_AUDIO_NORM = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"

# The duck under a voice, measured on the tool's own render with the music
# 6 dB under the voice where nobody speaks: about 13 to 15 dB under the
# words, and held through the voice's phrase pauses (a release of 1 s) so
# the voice stands about 14 dB over the music there, as professionals mix
# it; the music comes back in the longer stretches with no speech. A low
# threshold and a gentle ratio keep the depth near that for quiet and loud
# voices alike.
_DUCK_DEFAULTS = {"threshold": 0.005, "ratio": 1.8, "attack": 20, "release": 1000}


@dataclass
class RenderPlan:
    inputs: list = field(default_factory=list)   # [(options list, path), ...]
    graph: str = ""
    video_label: str = ""
    audio_label: str = ""
    encode_args: list = field(default_factory=list)
    output_path: str = ""
    duration: float = 0.0
    canvas: tuple = (0, 0)
    fps: float = 30.0
    loudnorm: dict | None = None   # set when the renderer must run 2-pass


class _GraphBuilder:
    def __init__(self, media_info: dict | None = None, threads: int = 1):
        self.inputs: list[tuple[list[str], str]] = []
        self._media_index: dict[str, int] = {}
        self._media_info = media_info or {}
        self.chains: list[str] = []
        self._n = 0
        # Each input's decoder runs this many threads (``render_threads``).
        self._threads = ["-threads", str(threads)]

    def label(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}{self._n}"

    def media_input(self, path: str, seek: float = 0.0, own: bool = False) -> int:
        """Shared input for a media path (trim happens in-graph). Alpha WebM
        needs the libvpx decoder forced or transparency decodes as opaque
        black. ``seek`` emits an input-level `-ss` (decode-accurate: ffmpeg
        seeks to the prior keyframe and decodes forward) so a windowed
        sub-clip never decodes the whole source; the caller rebases its
        in-graph trims by the same amount. Inputs are shared per
        (path, seek) — two sub-clips of one source at different seeks stay
        distinct inputs. ``own``: an input of its own, shared with none."""
        key = (path, round(seek, 6), len(self.inputs) if own else None)
        if key not in self._media_index:
            opts: list[str] = list(self._threads)
            if seek > 0:
                opts += ["-ss", _f(seek)]
            alpha_codec = (self._media_info.get(path) or {}).get("alpha_codec")
            if alpha_codec:
                opts += ["-c:v", alpha_codec]
            self._media_index[key] = len(self.inputs)
            self.inputs.append((opts, path))
        return self._media_index[key]

    def still_input(self, path: str, duration: float) -> int:
        idx = len(self.inputs)
        self.inputs.append(([*self._threads, "-loop", "1", "-t", _f(duration)], path))
        return idx

    def chain(self, src: str, filters: list[str], out: str) -> str:
        flt = ",".join(f for f in filters if f)
        self.chains.append(f"[{src}]{flt}[{out}]")
        return out

    def chain2(self, a: str, b: str, filt: str, out: str) -> str:
        self.chains.append(f"[{a}][{b}]{filt}[{out}]")
        return out

    def source_chain(self, source_filter: str, filters: list[str], out: str) -> str:
        flt = ",".join([source_filter] + [f for f in filters if f])
        self.chains.append(f"{flt}[{out}]")
        return out

    def graph(self) -> str:
        return ";\n".join(self.chains)


_EFFECT_FILTERS = {
    "chromakey": lambda e: (
        f"chromakey=color={ff_color(e.get('color', '#00FF00'))}"
        f":similarity={_f(float(e.get('similarity', 0.1)))}"
        f":blend={_f(float(e.get('blend', 0.05)))}"),
    "colorkey": lambda e: (
        f"colorkey=color={ff_color(e.get('color', '#000000'))}"
        f":similarity={_f(float(e.get('similarity', 0.1)))}"
        f":blend={_f(float(e.get('blend', 0.05)))}"),
    "despill": lambda e: f"despill=type={_despill_channel(e)}",
}

DESPILL_CHANNELS = ("green", "blue")


def _despill_channel(e: dict) -> str:
    channel = e.get("channel", "green")
    if channel not in DESPILL_CHANNELS:
        raise ValueError(f"despill channel must be one of {DESPILL_CHANNELS}")
    return channel


def _effect_filters(effects: list | None) -> list[str]:
    return [_EFFECT_FILTERS[e["type"]](e) for e in (effects or [])]


def _fit_filters(fit: str, w: int, h: int, bg: str) -> list[str]:
    """Canvas fit — also the timeline's colour conversion point: the scale
    converts matrix/range into 709/limited for real (601-tagged SD, full-range
    phone clips, PNG stills), a bit-exact no-op for 709/limited sources. The
    head tag is what keeps an untagged HD source from being "converted"
    (swscale would otherwise read it as 601). A setparams pin cannot do
    this: it only relabels."""
    ocm = color_mod.OUTPUT_MATRIX_OPTS
    if fit == "contain":
        return [
            f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos:{ocm}",
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color={bg}",
        ]
    return [
        f"scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos:{ocm}",
        f"crop={w}:{h}",
    ]


def _zoom_filters(scale: float, px: float, py: float, w: int, h: int, bg: str) -> list[str]:
    """Static zoom/reposition applied after canvas fit. pos is the offset of
    the clip's center from the canvas center, in project pixels."""
    if scale == 1.0 and px == 0 and py == 0:
        return []
    sw = f"trunc(iw*{_f(scale)}/2)*2"
    sh = f"trunc(ih*{_f(scale)}/2)*2"
    out = [f"scale={sw}:{sh}:flags=lanczos"]
    if scale >= 1.0:
        out.append(f"crop={w}:{h}:(iw-{w})/2-({_f(px)}):(ih-{h})/2-({_f(py)})")
    else:
        out.append(f"pad={w}:{h}:(ow-iw)/2+({_f(px)}):(oh-ih)/2+({_f(py)}):color={bg}")
    return out


def _grade_parts(spec: dict | None,
                 luts: dict[str, str]) -> tuple[list[str], list[str], list[str], float]:
    """A grade's atoms by role: pre (the technical `convert`), creative (hand
    grade + LUT chain — what `strength` mixes), post (clarity → sharpness,
    after every LUT), and the mix strength."""
    if not spec:
        return [], [], [], 1.0
    creative = color_mod.to_filters(spec)
    for ref, strength in color_mod.lut_entries(spec):
        cube = luts.get(color_mod.lut_key(ref, strength))
        if not cube:
            raise comp_mod.CompositionError(f"unresolved LUT '{ref}'")
        creative.append(f"lut3d=file='{cube}'")
    return (color_mod.convert_filters(spec), creative,
            color_mod.sharpen_filters(spec), color_mod.grade_strength(spec))


def _head_tag(clip: dict, media_info: dict) -> str:
    """The colour declaration at a media chain's head (see color.head_tags):
    explicit `input`, the `convert` preset's implied source, or defaults for
    whatever the probe left unknown. Must precede any RGB conversion."""
    mi = media_info.get(clip.get("src")) or {}
    return color_mod.tag_filter(
        color_mod.head_tags(clip.get("color"), mi.get("color"), mi.get("height")))


def _graded_chain(g: _GraphBuilder, src: str, before: list[str],
                  spec: dict | None, luts: dict[str, str], after: list[str],
                  out: str, *, pix: str = "yuv420p",
                  pre_grade: list[str] | None = None,
                  source: str | None = None,
                  project: dict | None = None,
                  pins: list[str] | None = None) -> str:
    """Emit src → out with the grade in the middle. With `strength` < 1 the
    creative block is mixed against the ungraded frame: split → grade →
    blend (graded on the first input, opacity = strength), both branches
    pinned to `pix` so blend sees one format. Strength 1 is one flat chain,
    with no split and no blend. `source` names a source
    filter (fills) instead of an input label. `project` is the project's
    grade (color.project_grade), with its own strength, a footage clip's
    only: it comes after the clip's own grade and everything in `after`
    (its colour keys, finishing, transition effects) and before `pins`."""
    if project:
        mid = _graded_chain(g, src, before, spec, luts, after, g.label("vcg"), pix=pix,
                            pre_grade=pre_grade, source=source)
        return _graded_chain(g, mid, [], project, luts, pins or [], out, pix=pix)
    after = after + (pins or [])
    pre, creative, post, strength = _grade_parts(spec, luts)
    pre = pre + (pre_grade or [])

    def emit(label_src, filters, label_out):
        filters = [f for f in filters if f] or ["null"]
        if source is not None and label_src is None:
            return g.source_chain(source, filters, label_out)
        return g.chain(label_src, filters, label_out)

    start = None if source is not None else src
    if strength >= 1.0 or not creative:
        return emit(start, before + pre + creative + post + after, out)
    base = emit(start, before + pre, g.label("vg"))
    wet, dry = g.label("vgw"), g.label("vgd")
    g.chains.append(f"[{base}]split=2[{wet}][{dry}]")
    wet = g.chain(wet, creative + [f"format={pix}"], g.label("vgw"))
    dry = g.chain(dry, [f"format={pix}"], g.label("vgd"))
    mixed = g.chain2(wet, dry,
                     f"blend=all_mode=normal:all_opacity={_f(strength)}",
                     g.label("vgm"))
    return g.chain(mixed, [f for f in post + after if f] or ["null"], out)


def _stab_filters(clip: dict) -> list[str]:
    """vidstabtransform+unsharp for a clip the renderer pre-passed (`_stab`
    injected after its detect run). Must sit between setpts and fps: the
    .trf transform file indexes SOURCE frames — an fps resample before it
    would misalign every frame's correction."""
    st = clip.get("_stab")
    return stab_mod.transform_filters(st["trf"], st) if st else []


def _motion_blur_filters(clip: dict) -> list[str]:
    """Cinematic motion blur via temporal frame stacking (tmix). strength
    0–1 → 2–6 stacked frames. Real shutter-drag needs the frames to
    differ — strongest on high-fps sources and flow-interpolated slow
    motion; on duplicated frames it does nothing."""
    mb = clip.get("motion_blur")
    if not mb:
        return []
    strength = float(mb.get("strength", 0.5)) if isinstance(mb, dict) \
        else (0.5 if mb is True else float(mb))
    return [f"tmix=frames={2 + round(strength * 4)}"]


def _blend_interp_filter(clip: dict, media_info: dict, fps: float,
                         speed: float) -> list[str]:
    """Inline blend interpolation for slow motion — pure compiler territory
    (unlike flow, which needs the renderer's mezzanine pre-render). Only
    fires when the retimed native frames can't fill the timeline rate.
    Runs after the setpts stretch, so the synthesis target is simply the
    timeline fps."""
    if speed >= 1.0 or clip.get("interpolate") != "blend" or clip.get("_slomo"):
        return []
    src_fps = float((media_info.get(clip.get("src")) or {}).get("fps") or 0)
    if slowmo_mod.native_sufficient(src_fps, speed, fps):
        return []
    return [slowmo_mod.BLEND_CHAIN.format(fps=_f(fps))]


def _finish_filters(spec: dict) -> list[str]:
    """Filmic finishing (base clips + project): sharpen → grain → vignette.
    Values are taste-bounded 0–1 knobs, not raw ffmpeg params."""
    out: list[str] = []
    sharpen = spec.get("sharpen")
    if sharpen:
        amount = float(sharpen.get("amount", 0.5)) if isinstance(sharpen, dict) \
            else (0.5 if sharpen is True else float(sharpen))
        out.append(f"unsharp=5:5:{_f(0.3 + 1.0 * amount)}:5:5:0")
    grain = spec.get("grain")
    if grain:
        strength = float(grain.get("strength", 0.3)) if isinstance(grain, dict) \
            else (0.3 if grain is True else float(grain))
        # t+u: temporal + uniform — film-like live grain, not static dust.
        out.append(f"noise=alls={max(1, round(20 * strength))}:allf=t+u")
    vignette = spec.get("vignette")
    if vignette:
        strength = float(vignette.get("strength", 0.5)) if isinstance(vignette, dict) \
            else (0.5 if vignette is True else float(vignette))
        out.append(f"vignette=angle={_f(0.25 + 0.55 * strength)}")
    return out


def _letterbox_filters(proj: dict, w: int, h: int) -> list[str]:
    """project.letterbox: '2.39' → black bars over the composited frame
    (canvas size unchanged; captions render on top, over the bars)."""
    ratio = proj.get("letterbox")
    if not ratio:
        return []
    ratio = float(ratio)
    bar = int((h - w / ratio) / 2)
    if bar < 2:
        return []
    return [f"drawbox=x=0:y=0:w=iw:h={bar}:color=black:t=fill",
            f"drawbox=x=0:y=ih-{bar}:w=iw:h={bar}:color=black:t=fill"]


def _correct_filters(clip: dict) -> list[str]:
    """The clip's own correction (the renderer measured it into ``_correct``)
    before any match or look: after the HDR conversion, so it corrects the
    picture the timeline shows."""
    cube = (clip.get("_correct") or {}).get("cube")
    return [f"lut3d=file='{cube}'"] if cube else []


def _match_filters(clip: dict) -> list[str]:
    """Single-reference shot match: the renderer-generated LUT (`_match`
    with a tmp-staged cube) applies BEFORE any creative grade — normalize
    the shot to its neighbor first, style on top. Ramp mode is handled
    structurally in _base_video_chain."""
    m = clip.get("_match")
    if m and m.get("cube"):
        return [f"lut3d=file='{m['cube']}'"]
    return []


def _painted(clip: dict, cin: float, cout: float, seek: float):
    """``(path, in, out, seek)`` of the file a clip's video reads: its
    painted copy (``_inpaint``, which starts at the source second it was
    painted from) or its source."""
    paint = clip.get("_inpaint")
    if not paint:
        return clip["src"], cin, cout, seek
    shift = float(paint["start"])
    return paint["src"], cin - shift, cout - shift, max(0.0, seek - shift) if seek else 0.0


def clip_span(clip: dict, media_info: dict) -> tuple[float, float, float]:
    """(in, out, source_span) for a media clip, resolving a missing 'out'."""
    cin = float(clip.get("in", 0.0))
    cout = clip.get("out")
    if cout is None:
        cout = float(media_info[clip["src"]]["duration"])
    return cin, float(cout), float(cout) - cin


def _duration_pin(clip: dict, media_info: dict, fps: float) -> list[str]:
    """Pin a media clip chain to its COMPUTED duration (after the fps CFR
    conversion): clone-pad if short, trim if long. A trimmed span of a VFR
    source (phone/drone footage) decodes short of span/speed — the last
    frame's pts lands before 'out' — and slow motion divides the deficit
    by the speed. Without the pin the whole timeline drifts: xfade offsets
    fire late, preset windows mistime, and the (sample-exact) audio runs
    long against the video (measured: a 6-segment VFR ramp comes out
    0.8 s short of compute_timeline). The trailing fps= re-stamps the CFR
    rate metadata the trim clears — xfade rejects a rate-less input. The
    pin counts frames (``comp_mod.clip_frames``, the timeline's own rule),
    as fills and stills do: a pin by time rounds its own way, and a clip
    of 1.55 s at 30 fps comes out a frame longer than the timeline places it."""
    return ["tpad=stop=-1:stop_mode=clone",
            f"trim=end_frame={comp_mod.clip_frames(clip, media_info, fps)}",
            f"fps={_f(fps)}"]


def _preset_fx(base_clips: list, base_entries: list, i: int,
               w: int, h: int, fps: float) -> list[str]:
    """Wow-preset edge treatments for base clip i: head styling from its
    OWN transition_in, tail styling from the NEXT clip's. Cut presets keep
    the cut a cut (no overlap); xfade presets get their styling on top of
    the overlapping core."""
    def styled(tr):
        t = tr.get("type")
        return transitions_mod.is_preset(t) or transitions_mod.is_xfade_preset(t)

    def length(tr):
        # An overlapping preset styles the overlap the timeline placed (its
        # default 0.5 s, whole frames); a cut preset its own window.
        if transitions_mod.is_xfade_preset(tr.get("type")):
            return comp_mod.frames_for(comp_mod.transition_seconds(tr), fps) / fps
        return comp_mod.transition_seconds(tr)

    fx: list[str] = []
    tr = base_clips[i].get("transition_in") or {}
    if i > 0 and styled(tr):
        fx += transitions_mod.head_filters(tr["type"], length(tr), w, h, fps, tr)
    if i + 1 < len(base_clips):
        nxt = base_clips[i + 1].get("transition_in") or {}
        if styled(nxt):
            fx += transitions_mod.tail_filters(
                nxt["type"], length(nxt), w, h, fps,
                base_entries[i]["duration"], nxt)
    return fx


# The fade either side of a hard cut in the sound: long enough that the wave
# cannot jump (a click), short enough to be heard as nothing.
DECLICK_S = 0.006


def _hard_join(base_clips: list, i: int) -> bool:
    """Whether the sound of base clip i meets its predecessor's with no
    crossfade: a cut or a cut preset. The pieces of one speed ramp continue
    one source and are left alone, and so is a join a DJ move wrote."""
    if i <= 0 or i >= len(base_clips):
        return False
    if (base_clips[i].get("_join_audio") or {}).get("head"):
        # A DJ move wrote both sides of this join (edit.djmoves): its sound
        # crosses the cut, so a fade there would dip it.
        return False
    ramp = base_clips[i].get("_ramp")
    if ramp and ramp.get("seg", 0) > 0:
        return False
    tr = base_clips[i].get("transition_in") or {}
    kind = tr.get("type", "cut")
    return kind == "cut" or transitions_mod.is_preset(kind)


def _base_video_chain(g: _GraphBuilder, clip: dict, media_info: dict,
                      w: int, h: int, fps: float, bg: str,
                      luts: dict[str, str],
                      trans_fx: list[str] | None = None,
                      project: dict | None = None, canvas_scale: float = 1.0) -> str:
    kind = comp_mod.clip_source_kind(clip)
    speed = float(clip.get("speed", 1.0))
    tr = clip.get("transform") or {}
    kfs = tr.get("keyframes")
    if kfs:
        motion = (([zoompan_filter(kfs, w, h, fps)] if keyframe_moves(kfs) else [])
                  + turn_filters(kfs, w, h, ff_color(bg), fill=True))
    else:
        motion = _zoom_filters(float(tr.get("scale", 1.0)),
                               float((tr.get("pos") or [0, 0])[0]),
                               float((tr.get("pos") or [0, 0])[1]), w, h, bg)
    spec = clip.get("color")
    # The project's grade reaches footage only: a still, a fill or a clip the
    # tool made is a graphic and keeps its colours (color.is_footage). A split
    # hands it on to its cells, which are footage, never to its own fill.
    cells_grade = project
    project = project if color_mod.is_footage(clip, media_info) else None
    # settb=AVTB: every base clip leaves its chain on ONE explicit timebase.
    # Without it, a concat-produced fold accumulator can carry a different tb
    # than the next clip's chain, and feeding that pair into xfade makes
    # ffmpeg abort the whole graph with EINVAL (-22) — the "transition on the
    # last clip of a ≥3-clip track" failure. OUTPUT_PIN declares the frames
    # as the timeline's Rec.709/limited (metadata — the conversion happened
    # at the fit scale), so folds see uniform properties and the encoder
    # writes a truthful VUI + colr.
    after = (edit.video_filters("graded", clip, fps=fps)
             + _finish_filters(clip) + (trans_fx or []))
    pins = ["format=yuv420p", color_mod.OUTPUT_PIN, "setsar=1", "settb=AVTB"]
    out = g.label("vb")

    if clip.get("split"):
        picture = split_mod.composite(g, clip, media_info, w, h, fps, bg, luts, canvas_scale,
                                      project=cells_grade)
        return _graded_chain(g, picture, [], spec, luts, after, out, pins=pins)
    if kind == "fill":
        dur = float(clip["duration"])
        # color=…:d=X emits ceil(X·fps) frames while the media pin emits
        # round-half-away(X·fps) — for frac(d·fps) ∈ (0, 0.5) that is one
        # frame MORE per fill, and window_pruned's fill substitutions
        # would add the overshoot up until a window opens on bare
        # background frames (a black flash at the window's start). Over-generate
        # one frame, then pin to the exact media frame count; the source
        # runs at r=fps so end_frame counts project frames exactly, and the
        # trailing fps= re-stamps the rate metadata trim clears.
        # The source's own yuv420p output is a 601 conversion (measured),
        # which then plays back as 709 — generate in planar RGB and convert
        # through the explicit 709 matrix instead.
        src = (f"color=c={ff_color(clip['fill'])}:s={w}x{h}:r={_f(fps)}"
               f":d={_f(dur + 1.0 / fps)}")
        pin = ["format=gbrp", f"scale={color_mod.OUTPUT_MATRIX_OPTS}",
               f"trim=end_frame={comp_mod.frames_for(dur, fps)}",
               f"fps={_f(fps)}", "format=yuv420p"]
        return _graded_chain(g, "", pin, spec, luts, after, out, source=src, project=project, pins=pins)

    if kind == "image":
        dur = float(clip["duration"])
        idx = g.still_input(clip["image"], dur)
        # setpts BEFORE fps (matching the media branch): setpts clears the
        # stream's CFR metadata, and xfade rejects a non-constant-rate input
        # ("current rate of 1/0 is invalid") — an image clip on either side
        # of a transition would end the whole graph with EINVAL (-22).
        # The end_frame pin makes the count demuxer-independent: `-loop 1
        # -t D` happens to emit round(d·fps) on ffmpeg 7.x, but that is
        # image2 behavior, not a contract — pin it like fills and media.
        filters = ["setpts=PTS-STARTPTS", f"fps={_f(fps)}",
                   f"trim=end_frame={comp_mod.frames_for(dur, fps)}",
                   f"fps={_f(fps)}"]
        filters += _fit_filters(clip.get("fit", "cover"), w, h, bg)
        return _graded_chain(g, f"{idx}:v", filters + motion, spec, luts,
                             after, out, pre_grade=_correct_filters(clip), project=project, pins=pins)

    slomo = clip.get("_slomo")
    if slomo:
        # Renderer-built flow mezzanine: trim, speed, interpolation (and
        # stabilization, when present) are baked in — consume it plain.
        idx = g.media_input(slomo["src"])
        filters = ["setpts=PTS-STARTPTS"]
    else:
        cin, cout, _ = clip_span(clip, media_info)
        # A windowed sub-clip carries _seek (window_pruned): the input is
        # opened with -ss, so its timestamps are rebased — the trim must
        # subtract the same amount or it would skip past the whole piece.
        seek = float(clip.get("_seek", 0.0))
        src, cin, cout, seek = _painted(clip, cin, cout, seek)
        idx = g.media_input(src, seek=seek)
        filters = [f"trim=start={_f(cin - seek)}:end={_f(cout - seek)}"]
        if speed != 1.0:
            filters.append(f"setpts=(PTS-STARTPTS)/{_f(speed)}")
        else:
            filters.append("setpts=PTS-STARTPTS")
    # The colour declaration goes before anything that may convert to RGB
    # (stabilization's unsharp is YUV, but keep the contract simple: first).
    filters.append(_head_tag(clip, media_info))
    filters += edit.video_filters("source", clip, fps=fps)
    if not slomo:
        filters += _stab_filters(clip)
        filters += _blend_interp_filter(clip, media_info, fps, speed)
    filters.append(f"fps={_f(fps)}")
    filters += _duration_pin(clip, media_info, fps)
    filters += _motion_blur_filters(clip)
    filters += _fit_filters(clip.get("fit", "cover"), w, h, bg)

    m = clip.get("_match")
    if m and m.get("a"):
        # Ramped two-endpoint match (AI-bridge joins): dissolve between two
        # GRADES of the same footage — an invisible grade ramp; the cuts
        # themselves stay hard cuts, with no crossfade to hide them. T is
        # clip-local after setpts, so the blend weight runs 0→1 across the
        # clip's duration.
        pre = g.chain(f"{idx}:v", filters + motion + _correct_filters(clip), g.label("vpre"))
        s1, s2 = g.label("vma"), g.label("vmb")
        g.chains.append(f"[{pre}]split=2[{s1}][{s2}]")
        ga = g.chain(s1, [f"lut3d=file='{m['a']}'"], g.label("vga"))
        gb = g.chain(s2, [f"lut3d=file='{m['b']}'"], g.label("vgb"))
        mixed = g.chain2(
            ga, gb,
            f"blend=all_expr='A+(B-A)*min(T/{_f(float(m['duration']))},1)'",
            g.label("vmr"))
        return _graded_chain(g, mixed, [], spec, luts, after, out, project=project, pins=pins)
    return _graded_chain(g, f"{idx}:v", filters + motion, spec, luts, after,
                         out, pre_grade=_correct_filters(clip) + _match_filters(clip), project=project,
                         pins=pins)


def _base_audio_chain(g: _GraphBuilder, clip: dict, media_info: dict,
                      timeline_dur: float,
                      declick: tuple[bool, bool] = (False, False)) -> str:
    kind = comp_mod.clip_source_kind(clip)
    out = g.label("ab")
    has_audio = (kind == "media"
                 and media_info.get(clip.get("src"), {}).get("has_audio"))
    if not has_audio or clip.get("mute"):
        # _AUDIO_NORM + asettb: silence must be joinable with decoded audio
        # by both concat and acrossfade (same fmt/rate/layout AND timebase).
        return g.source_chain(
            "anullsrc=r=48000:cl=stereo",
            [f"atrim=0:{_f(timeline_dur)}", "asetpts=PTS-STARTPTS",
             _AUDIO_NORM, "asettb=AVTB"], out)

    # The time_range slice path compiles pruned comps with audio, so a
    # sub-clip's -ss rebase applies to its audio trim too (same shared
    # (path, seek) input as the video branch).
    seek = float(clip.get("_seek", 0.0))
    # The sound lasts what the picture does: the clip's whole frames as the
    # timeline placed it (``timeline_dur``), then padded or cut to that many
    # samples. Its own length (out - in) differs by up to half a frame, and
    # the difference added up over the cuts: 20 cuts of 1.55 s at 30 fps put
    # the sound 0.35 s late.
    samples = round(timeline_dur * 48000)
    joined = clip.get("_join_audio")
    if joined:
        # The clip's whole sound with its DJ moves in it (edit.djmoves),
        # written for the same frames.
        filters = ["asetpts=PTS-STARTPTS"]
        idx = g.media_input(joined["src"])
    else:
        filters = base_audio_filters(clip, media_info, seek=seek, timeline_dur=timeline_dur)
        idx = g.media_input(clip["src"], seek=seek)
    if declick[0]:
        filters.append(f"afade=t=in:d={_f(DECLICK_S)}")
    if declick[1]:
        filters.append(f"afade=t=out:st={_f(max(0.0, timeline_dur - DECLICK_S))}"
                       f":d={_f(DECLICK_S)}")
    filters.append(_AUDIO_NORM)
    filters += [f"apad=whole_len={samples}", f"atrim=end_sample={samples}", "asettb=AVTB"]
    return g.chain(f"{idx}:a", filters, out)


def _ramp_groups(base_clips: list) -> dict[int, int]:
    """``{first: last}`` for each run of two or more pieces of one speed ramp
    in a row (``speedramp.expand_clip``): the same source, each piece's
    ``in`` where the one before ended. A piece with a DJ move's own sound
    stays out (it plays its file)."""
    groups: dict[int, int] = {}
    i = 0
    while i < len(base_clips):
        first = base_clips[i]
        j = i
        while (first.get("_ramp") and not first.get("_join_audio") and j + 1 < len(base_clips)):
            here, nxt = base_clips[j], base_clips[j + 1]
            ramp, after = here.get("_ramp") or {}, nxt.get("_ramp") or {}
            if (not after or nxt.get("_join_audio") or nxt.get("src") != here.get("src")
                    or after.get("seg") != ramp.get("seg", -2) + 1
                    or abs(float(nxt.get("in", 0.0)) - float(here.get("out", -1.0))) > 1e-6):
                break
            j += 1
        if j > i:
            groups[i] = j
        i = j + 1
    return groups


def _ramp_audio_chain(g: _GraphBuilder, pieces: list[dict], media_info: dict,
                      durations: list[float], declick: tuple[bool, bool]) -> str:
    """One speed ramp's sound as one chain: the source read once over the
    pieces' whole frames, one ``atempo`` stepped to each piece's speed at the
    source time it starts (``asendcmd``), then padded once to the pieces'
    samples. Each piece padded or cut to its own frames left a gap or a cut
    mid-wave at every inner join (atempo does not give a short piece the
    samples asked): a click 27 to 30 times the sound's own steps."""
    first, last = pieces[0], pieces[-1]
    total = sum(durations)
    mi = media_info.get(first.get("src"), {})
    if not mi.get("has_audio") or first.get("mute"):
        return _base_audio_chain(g, {"fill": "black", "duration": total}, media_info, total)
    seek = float(first.get("_seek", 0.0))
    cin = float(first.get("in", 0.0))
    speeds = [float(p.get("speed", 1.0)) for p in pieces]
    reads = [d * s for d, s in zip(durations, speeds)]
    # atempo takes 0.5 to 100: a slower speed is several stages, each its root.
    stages = max(1, math.ceil(math.log(min(speeds)) / math.log(0.5))) if min(speeds) < 0.5 else 1
    commands, at = [], 0.0
    for k in range(1, len(pieces)):
        at += reads[k - 1]
        commands += [f"{_f(round(at, 6))} atempo@ramp{n} tempo {_f(round(speeds[k] ** (1 / stages), 6))}"
                     for n in range(stages)]
    filters = [f"atrim=start={_f(cin - seek)}:end={_f(cin - seek + sum(reads))}",
               "asetpts=PTS-STARTPTS"]
    if commands:
        filters.append(f"asendcmd=c='{';'.join(commands)}'")
    filters += [f"atempo@ramp{n}={_f(round(speeds[0] ** (1 / stages), 6))}" for n in range(stages)]
    filters += _gain_filters(first, first.get("volume_db"))
    filters += audiofx_mod.clip_chain(first.get("audio"))
    ends = {k: v for k, v in (("audio_fade_in", first.get("audio_fade_in")),
                              ("audio_fade_out", last.get("audio_fade_out"))) if v is not None}
    filters += _audio_fades(ends, total, "audio_fade_in", "audio_fade_out")
    if declick[0]:
        filters.append(f"afade=t=in:d={_f(DECLICK_S)}")
    if declick[1]:
        filters.append(f"afade=t=out:st={_f(max(0.0, total - DECLICK_S))}:d={_f(DECLICK_S)}")
    samples = round(total * 48000)
    filters += [_AUDIO_NORM, f"apad=whole_len={samples}", f"atrim=end_sample={samples}", "asettb=AVTB"]
    idx = g.media_input(first["src"], seek=seek)
    return g.chain(f"{idx}:a", filters, g.label("ab"))


def base_audio_filters(clip: dict, media_info: dict, seek: float = 0.0,
                       timeline_dur: float | None = None) -> list[str]:
    """A base clip's sound as it plays: its span, speed, gain, audio chain
    and fades, before the timeline's sample format. ``timeline_dur`` is the
    time the timeline gives the clip (its whole frames): the source is read
    for that long at the clip's speed. Without it, the clip's own span."""
    cin, cout, _ = clip_span(clip, media_info)
    speed = float(clip.get("speed", 1.0))
    played = (cout - cin) / speed if timeline_dur is None else timeline_dur
    filters = [f"atrim=start={_f(cin - seek)}:end={_f(cin - seek + played * speed)}",
               "asetpts=PTS-STARTPTS"]
    filters += atempo_chain(speed)
    filters += _gain_filters(clip, clip.get("volume_db"))
    filters += audiofx_mod.clip_chain(clip.get("audio"))
    filters += _audio_fades(clip, played, "audio_fade_in", "audio_fade_out")
    return filters


def _gain_filters(clip: dict, static) -> list[str]:
    """The clip's gain: a dB envelope when `gain_keyframes` are present
    (clip-local seconds after speed, linear in dB between points, held
    outside them — `eval=frame` re-evaluates once per audio frame, ~21 ms
    at 48 kHz, so sub-50 ms edges belong to the fades), else the static
    gain the caller resolved."""
    kfs = clip.get("gain_keyframes")
    if kfs:
        pts = [(float(kf["t"]), float(kf["gain_db"])) for kf in kfs]
        return [f"volume=volume='pow(10,({piecewise(pts, 't')})/20)':eval=frame"]
    if static:
        return [f"volume={_f(float(static))}dB"]
    return []


def _audio_fades(clip: dict, dur: float, key_in: str, key_out: str,
                 alias_in: str | None = None, alias_out: str | None = None) -> list[str]:
    fade_in = float(clip.get(key_in, clip.get(alias_in, 0.0) if alias_in else 0.0))
    fade_out = float(clip.get(key_out, clip.get(alias_out, 0.0) if alias_out else 0.0))
    out: list[str] = []
    if fade_in > 0:
        out.append(f"afade=t=in:st=0:d={_f(fade_in)}")
    if fade_out > 0:
        out.append(f"afade=t=out:st={_f(max(0.0, dur - fade_out))}:d={_f(fade_out)}")
    return out


def _fold_luma_wipe(g: _GraphBuilder, va: str, vb: str,
                    offset: float, tdur: float, fps: float) -> str:
    """Structural luma-wipe join: split the accumulator at the overlap,
    build an animated wipe map from the outgoing segment's own luma, and
    maskedmerge in gbrp (the gray mask replicates into every channel, so
    all three wipe together — no chroma casts), then reassemble with
    concat. Same timeline semantics as an xfade at (offset, tdur)."""
    # Every segment ends on an explicit format pin: format constraints
    # back-propagate through format-agnostic filters (split/trim/setpts),
    # and an unpinned graph lets the mask's gray requirement grayscale the
    # ENTIRE upstream timeline. extractplanes=y (not format=gray) taps the
    # luma without constraining its input.
    end = offset + tdur
    vaM, vaO = g.label("vw"), g.label("vw")
    g.chains.append(f"[{va}]split=2[{vaM}][{vaO}]")
    va_pre = g.chain(vaM, [f"trim=end={_f(offset)}", "setpts=PTS-STARTPTS",
                           "settb=AVTB", "format=yuv420p"], g.label("vw"))
    va_ov = g.chain(vaO, [f"trim=start={_f(offset)}:end={_f(end)}",
                          "setpts=PTS-STARTPTS", "settb=AVTB",
                          "format=yuv420p"], g.label("vw"))
    vbO, vbR = g.label("vw"), g.label("vw")
    g.chains.append(f"[{vb}]split=2[{vbO}][{vbR}]")
    vb_ov = g.chain(vbO, [f"trim=end={_f(tdur)}", "setpts=PTS-STARTPTS",
                          "settb=AVTB", "format=yuv420p"], g.label("vw"))
    vb_rest = g.chain(vbR, [f"trim=start={_f(tdur)}", "setpts=PTS-STARTPTS",
                            "settb=AVTB", "format=yuv420p"], g.label("vw"))
    m1, m2 = g.label("vw"), g.label("vw")
    g.chains.append(f"[{va_ov}]split=2[{m1}][{m2}]")
    mask = g.chain(m1, ["extractplanes=y",
                        transitions_mod.luma_wipe_mask_geq(tdur),
                        "format=gbrp"], g.label("vw"))
    base = g.chain(m2, ["format=gbrp"], g.label("vw"))
    over = g.chain(vb_ov, ["format=gbrp"], g.label("vw"))
    wipe = g.label("vw")
    g.chains.append(f"[{base}][{over}][{mask}]maskedmerge[{wipe}]")
    wiped = g.chain(wipe, ["format=yuv420p", "settb=AVTB"], g.label("vw"))
    out = g.label("vx")
    # fps= re-establishes CFR metadata: the trim/setpts segments clear it,
    # and a later xfade (a fadeblack after the wipe) rejects a non-CFR
    # accumulator with EINVAL (-22).
    g.chains.append(f"[{va_pre}][{wiped}][{vb_rest}]"
                    f"concat=n=3:v=1:a=0,fps={_f(fps)},settb=AVTB[{out}]")
    return out


def _fold_overlap(g: _GraphBuilder, va: str, vb: str, offset: float, tdur: float,
                  fps: float, join) -> str:
    """A join built from its two overlap pieces: the accumulator split at the
    overlap, ``join(outgoing, incoming) -> label`` makes the overlap's frames
    (planar 4:4:4 in, any format out), then the pieces are reassembled with
    concat as ``_fold_luma_wipe`` does. Same timeline semantics as an xfade
    at (offset, tdur)."""
    end = offset + tdur
    vaM, vaO = g.label("vh"), g.label("vh")
    g.chains.append(f"[{va}]split=2[{vaM}][{vaO}]")
    va_pre = g.chain(vaM, [f"trim=end={_f(offset)}", "setpts=PTS-STARTPTS",
                           "settb=AVTB", "format=yuv420p"], g.label("vh"))
    va_ov = g.chain(vaO, [f"trim=start={_f(offset)}:end={_f(end)}",
                          "setpts=PTS-STARTPTS", "settb=AVTB",
                          "format=yuv444p"], g.label("vh"))
    vbO, vbR = g.label("vh"), g.label("vh")
    g.chains.append(f"[{vb}]split=2[{vbO}][{vbR}]")
    vb_ov = g.chain(vbO, [f"trim=end={_f(tdur)}", "setpts=PTS-STARTPTS",
                          "settb=AVTB", "format=yuv444p"], g.label("vh"))
    vb_rest = g.chain(vbR, [f"trim=start={_f(tdur)}", "setpts=PTS-STARTPTS",
                            "settb=AVTB", "format=yuv420p"], g.label("vh"))
    joined = g.chain(join(va_ov, vb_ov), ["format=yuv420p", "settb=AVTB"], g.label("vh"))
    out = g.label("vx")
    # fps= re-establishes CFR metadata the trim/setpts segments clear (a later
    # xfade rejects a non-CFR accumulator, see _fold_luma_wipe).
    g.chains.append(f"[{va_pre}][{joined}][{vb_rest}]"
                    f"concat=n=3:v=1:a=0,fps={_f(fps)},settb=AVTB[{out}]")
    return out


def _fold_strip(g: _GraphBuilder, va: str, vb: str, offset: float, tdur: float,
                fps: float, w: int, h: int, name: str) -> str:
    """Strip join (whips, slides): the two overlap pieces side by side as one
    strip (planar 4:4:4, so every plane slides and blurs by the same
    pixels), a crop sliding one frame along it, the motion blur on the
    result."""
    def join(a_ov: str, b_ov: str) -> str:
        stack, incoming_first = transitions_mod.strip_layout(name)
        first, second = (b_ov, a_ov) if incoming_first else (a_ov, b_ov)
        strip = g.label("vh")
        g.chains.append(f"[{first}][{second}]{stack}=inputs=2[{strip}]")
        return g.chain(strip, [transitions_mod.strip_crop(name, tdur, w, h),
                               *transitions_mod.strip_blur(name, tdur, w, h, fps)],
                       g.label("vh"))
    return _fold_overlap(g, va, vb, offset, tdur, fps, join)


def _fold_zoom_dissolve(g: _GraphBuilder, va: str, vb: str, offset: float, tdur: float,
                        fps: float, w: int, h: int) -> str:
    """``zoomin``: the outgoing piece pushes in (``zoom_dissolve_filters``)
    while the incoming one fades in over it."""
    def join(a_ov: str, b_ov: str) -> str:
        # xfade takes only constant-rate inputs on one timebase: the trims
        # cleared the rate, zoompan writes its own timebase.
        zoomed = g.chain(a_ov, [*transitions_mod.zoom_dissolve_filters(tdur, w, h, fps),
                                f"fps={_f(fps)}", "settb=AVTB"], g.label("vh"))
        incoming = g.chain(b_ov, [f"fps={_f(fps)}", "settb=AVTB"], g.label("vh"))
        return g.chain2(zoomed, incoming,
                        f"xfade=transition=fade:duration={_f(tdur)}:offset=0",
                        g.label("vh"))
    return _fold_overlap(g, va, vb, offset, tdur, fps, join)


def _fold_base(g: _GraphBuilder, vlabels: list[str] | None,
               alabels: list[str] | None, timeline: list[dict],
               fps: float = 30.0, width: int = 0, height: int = 0,
               kept_whole: dict | None = None) -> tuple[str, str]:
    """Pairwise-fold the base clips. Either stream list may be None when the
    plan is video-only (frame extraction) or audio-only (loudnorm pass 1).

    Invariant: the accumulator is always on tb=AVTB. Per-clip chains end with
    settb/asettb, and each concat re-asserts it — concat may pick its own
    output timebase, and an off-timebase accumulator fed into a later
    xfade/acrossfade kills the whole graph with EINVAL (-22).

    Each concat truncates a 1/30 s frame to whole microseconds, so after a
    few cuts the frames sit early: an overlap's first frame went to the clip
    before it, and an overlay showed its frame before. ``fps=`` puts them
    back on the grid where it counts, before an overlap and at the fold's
    end, once each: one after every cut held frames of its own, and doubled
    the memory of a window of a hundred cuts."""
    v = vlabels[0] if vlabels else ""
    a = alabels[0] if alabels else ""
    count = len(vlabels or alabels or [])
    drifted = False
    for i in range(1, count):
        entry = timeline[i]
        trans = entry.get("transition")
        if trans and vlabels and drifted:
            v = g.chain(v, [f"fps={_f(fps)}", "settb=AVTB"], g.label("vx"))
            drifted = False
        if trans:
            ttype = trans.get("type", "fade")
            # The overlap the timeline placed (whole frames), so the picture
            # and the sound overlap by the same time and stay in sync.
            tdur = comp_mod.frames_for(comp_mod.transition_seconds(trans), fps) / fps
            if vlabels:
                if ttype == "luma_wipe":
                    v = _fold_luma_wipe(g, v, vlabels[i],
                                        entry["start"], tdur, fps)
                elif transitions_mod.is_strip(ttype):
                    v = _fold_strip(g, v, vlabels[i], entry["start"], tdur, fps,
                                    width, height, ttype)
                elif ttype == "zoomin":
                    v = _fold_zoom_dissolve(g, v, vlabels[i], entry["start"], tdur, fps,
                                            width, height)
                elif ttype in transitions_mod.WIPES:
                    # The wipe's expression reads X against W: every plane
                    # full-size. No shared splits here, so the format stops
                    # at the pinned clip chains.
                    va2 = g.chain(v, ["format=yuv444p"], g.label("vx"))
                    vb2 = g.chain(vlabels[i], ["format=yuv444p"], g.label("vx"))
                    mixed = g.chain2(va2, vb2,
                                     transitions_mod.xfade_option(ttype, tdur, entry["start"]),
                                     g.label("vx"))
                    v = g.chain(mixed, ["format=yuv420p", "settb=AVTB"], g.label("vx"))
                else:
                    v = g.chain2(v, vlabels[i],
                                 transitions_mod.xfade_option(
                                     ttype, tdur, entry["start"]),
                                 g.label("vx"))
            if alabels and alabels[i] is None:
                pass
            elif alabels and i in (kept_whole or {}):
                # Both sides were written for this overlap (edit.djmoves): they sum as they are.
                a = g.chain2(a, alabels[i], f"acrossfade=ns={kept_whole[i]}:c1=nofade:c2=nofade",
                             g.label("ax"))
            elif alabels:
                a = g.chain2(a, alabels[i],
                             f"acrossfade=d={_f(tdur)}:c1=tri:c2=tri", g.label("ax"))
        else:
            if vlabels:
                v = g.chain2(v, vlabels[i], "concat=n=2:v=1:a=0,settb=AVTB", g.label("vx"))
                drifted = True
            if alabels and alabels[i] is not None:
                a = g.chain2(a, alabels[i], "concat=n=2:v=0:a=1,asettb=AVTB",
                             g.label("ax"))
    if drifted:
        v = g.chain(v, [f"fps={_f(fps)}", "settb=AVTB"], g.label("vx"))
    return v, a


def overlay_window(start: float, end: float, fps: float) -> str:
    """The overlay filter's ``enable`` for a clip shown on the frames from
    its start up to its end, bounded half a frame either side: a frame's
    time read back in seconds (0.19999… for frame 6 at 30 fps, 10/30 under
    0.333333) never misses it. Every overlay of the timeline takes it."""
    half = 0.5 / fps
    return f"enable='between(t,{_f(round(start - half, 6))},{_f(round(end - half, 6))})'"


def _overlay_chain(g: _GraphBuilder, clip: dict, media_info: dict,
                   fps: float, luts: dict[str, str],
                   canvas_scale: float = 1.0,
                   project: dict | None = None) -> tuple[str, float, float, str, str]:
    """Prepare one overlay clip → (label, start, end, x_opt, y_opt).

    Filter order: the source as edited (inpaint's copy, delogo) → keying effects
    (native res) → scale → grade → the graded edits (color_keys) → alpha →
    mask (alphamerge, the mask scaled to the clip via scale2ref) → rotate
    (keyframes, then a static turn: the mask turns with the clip) →
    opacity → fades → timeline shift. Position comes back as ready overlay
    x=/y= option strings (single-quoted expressions when animated).

    ``canvas_scale``: overlay media is authored in project pixels, so a
    downscaled render canvas (preview / render_frames) must scale the
    overlay with it — positions alone are scaled by the caller.
    """
    kind = comp_mod.clip_source_kind(clip)
    # Whole frames, as the base clips: the overlay starts on the frame its
    # time names (half-away, ``frames_for``) and lasts its whole frames.
    start = comp_mod.frames_for(float(clip.get("start", 0.0)), fps) / fps
    speed = float(clip.get("speed", 1.0))
    tr = clip.get("transform") or {}
    scale = float(tr.get("scale", 1.0)) * canvas_scale
    opacity = float(tr.get("opacity", 1.0))
    rotate = float(tr.get("rotate", 0.0))
    kfs = tr.get("keyframes")
    fade_in = float(clip.get("fade_in", 0.0))
    fade_out = float(clip.get("fade_out", 0.0))

    if kind == "media":
        cin, cout, span = clip_span(clip, media_info)
        dur = comp_mod.clip_frames(clip, media_info, fps) / fps
        slomo = clip.get("_slomo")
        if slomo:
            idx = g.media_input(slomo["src"])
            src = f"{idx}:v"
            filters = ["setpts=PTS-STARTPTS", _head_tag(clip, media_info),
                       *edit.video_filters("source", clip, fps=fps)]
        else:
            # An overlay with ``_seek`` (a split screen's cell) opens its
            # own input from that second: a decoder another clip shares is
            # read at that clip's pace, and ffmpeg 7.0 stalls on it.
            own = clip.get("_seek") is not None
            path, pin, pout, seek = _painted(clip, cin, cout, float(clip.get("_seek") or 0.0))
            idx = g.media_input(path, seek=seek, own=own)
            src = f"{idx}:v"
            filters = [f"trim=start={_f(pin - seek)}:end={_f(pout - seek)}"]
            filters.append(f"setpts=(PTS-STARTPTS)/{_f(speed)}" if speed != 1.0
                           else "setpts=PTS-STARTPTS")
            filters.append(_head_tag(clip, media_info))
            filters += edit.video_filters("source", clip, fps=fps)
            filters += _stab_filters(clip)
            filters += _blend_interp_filter(clip, media_info, fps, speed)
        filters.append(f"fps={_f(fps)}")
        filters += _duration_pin(clip, media_info, fps)
    elif kind == "image":
        dur = comp_mod.clip_frames(clip, media_info, fps) / fps
        idx = g.still_input(clip["image"], dur)
        src = f"{idx}:v"
        filters = [f"fps={_f(fps)}", "setpts=PTS-STARTPTS"]
    else:
        raise comp_mod.CompositionError("fill clips are not valid overlays")

    filters += _effect_filters(clip.get("effects"))
    if scale != 1.0:
        filters.append(f"scale=trunc(iw*{_f(scale)}/2)*2:-2:flags=lanczos")
    def graded(src, filters, pre, creative, post, strength):
        if strength < 1.0 and creative:
            # Grade mix on an overlay: both branches in gbrap so the blend
            # keeps the alpha plane; the overlay converts rgba into the 709
            # main below.
            base = g.chain(src, [f for f in filters + pre if f] or ["null"],
                           g.label("ovg"))
            wet, dry = g.label("ovw"), g.label("ovd")
            g.chains.append(f"[{base}]split=2[{wet}][{dry}]")
            wet = g.chain(wet, creative + ["format=gbrap"], g.label("ovw"))
            dry = g.chain(dry, ["format=gbrap"], g.label("ovd"))
            src = g.chain2(wet, dry,
                           f"blend=all_mode=normal:all_opacity={_f(strength)}",
                           g.label("ovm"))
            return src, list(post)
        return src, filters + pre + creative + post

    pre, creative, post, strength = _grade_parts(clip.get("color"), luts)
    src, filters = graded(src, filters, pre + _correct_filters(clip), creative, post, strength)
    filters += edit.video_filters("graded", clip, fps=fps)
    if project and color_mod.is_footage(clip, media_info):
        # The project's grade, after the clip's own and its colour keys:
        # footage on top (a picture in picture, a keyed person) sits in the
        # graded picture.
        _, creative, post, strength = _grade_parts(project, luts)
        src, filters = graded(src, filters, [], creative, post, strength)
    filters.append("format=rgba")
    # The turn comes after the mask: a mask is in the overlay's own pixels
    # and turns with it.
    turn = turn_filters(kfs or [], 0, 0, "", fill=False)
    if rotate:
        turn.append(f"rotate=a={_f(rotate)}*PI/180:c=black@0:ow='hypot(iw,ih)':oh=ow")

    mask = clip.get("mask")
    if mask:
        pre = g.label("ovp")
        g.chain(src, filters, pre)
        mpre = g.label("mk")
        if mask.get("image"):
            midx = g.still_input(mask["image"], dur)
            g.chain(f"{midx}:v", [f"fps={_f(fps)}", "format=gray"], mpre)
        else:
            # A mask video from its second ``in`` (a drawn shape's from 0),
            # its last frame held to the clip's end.
            drawn = clip.get("_mask")
            if not drawn and not mask.get("video"):
                raise comp_mod.CompositionError("a shape mask is drawn by the render: render it")
            midx = g.media_input(drawn["src"] if drawn else mask["video"])
            m_in = 0.0 if drawn else float(mask.get("in", 0.0))
            g.chain(f"{midx}:v", [f"trim=start={_f(m_in)}", "setpts=PTS-STARTPTS",
                                  f"fps={_f(fps)}", f"tpad=stop_mode=clone:stop_duration={_f(dur)}",
                                  f"trim=end_frame={comp_mod.frames_for(dur, fps)}",
                                  "format=gray"], mpre)
        ms, ov2 = g.label("mks"), g.label("ovr")
        g.chains.append(f"[{mpre}][{pre}]scale2ref[{ms}][{ov2}]")
        merged = g.label("ovm")
        g.chain2(ov2, ms, "alphamerge", merged)
        src, filters = merged, []
    filters += turn

    post: list[str] = []
    if opacity < 1.0:
        post.append(f"colorchannelmixer=aa={_f(opacity)}")
    if fade_in > 0:
        post.append(f"fade=t=in:st=0:d={_f(fade_in)}:alpha=1")
    if fade_out > 0:
        post.append(f"fade=t=out:st={_f(max(0.0, dur - fade_out))}:d={_f(fade_out)}:alpha=1")
    # Into the timeline's YUV at 4:4:4 with its alpha, through the 709
    # matrix at limited range with exact chroma, so the composite blends in
    # YUV and the picture under an overlay never goes through RGB: ffmpeg
    # 7.1's overlay=format=auto sent the whole frame to RGB and back (1 to 2
    # levels everywhere, and a wrong matrix took pure green's Y from 172 to
    # 144). 4:4:4 keeps an overlay's 1 px positions, which 4:2:0 rounds to 2.
    post += [f"scale={color_mod.OUTPUT_MATRIX_OPTS}:flags=accurate_rnd+full_chroma_int", "format=yuva444p",
             color_mod.OUTPUT_PIN]
    # Shift into timeline time LAST so enable=/overlay see final PTS: on the
    # timeline's own timebase, a quarter frame early. The overlay shows the
    # newest of its frames at or before the main frame, and a main frame out
    # of an xfade can sit a microsecond short of k/fps (at 60 fps one frame
    # in three): exactly on time, the overlay would show its frame before.
    # The enable window decides the frames shown, and one held frame past the
    # end keeps the stream's end beyond the last of them. (``start/TB`` in the
    # overlay's 1/fps base truncated 5.9999… frames to 5.)
    post += ["tpad=stop=1:stop_mode=clone", "settb=AVTB",
             f"setpts=PTS+{max(0, math.floor((start - 0.25 / fps) * 1_000_000))}"]

    out = g.label("ov")
    g.chain(src, filters + post, out)

    pos_pts = keyframe_pos_points(kfs) if kfs else None
    if pos_pts:
        local = f"(t-{_f(start)})"
        x_opt = f"x='(W-w)/2+({piecewise(pos_pts[0], local)})'"
        y_opt = f"y='(H-h)/2+({piecewise(pos_pts[1], local)})'"
    else:
        pos = tr.get("pos") or [0, 0]
        x_opt = f"x=(W-w)/2+({_f(float(pos[0]))})"
        y_opt = f"y=(H-h)/2+({_f(float(pos[1]))})"
    return out, start, start + dur, x_opt, y_opt


def _audio_track_chain(g: _GraphBuilder, clip: dict, media_info: dict) -> tuple[str, dict | None]:
    start = float(clip.get("start", 0.0))
    cin = float(clip.get("in", 0.0))
    cout = clip.get("out")
    speed = float(clip.get("speed", 1.0))
    idx = g.media_input(clip["src"])

    filters = []
    if cin or cout is not None:
        end = f":end={_f(float(cout))}" if cout is not None else ""
        filters.append(f"atrim=start={_f(cin)}{end}")
    filters.append("asetpts=PTS-STARTPTS")
    filters += atempo_chain(speed)
    filters += _gain_filters(clip, clip.get("gain_db", clip.get("volume_db")))
    filters += audiofx_mod.clip_chain(clip.get("audio"))
    dur = ((float(cout) if cout is not None
            else float(media_info[clip["src"]]["duration"])) - cin) / speed
    filters += _audio_fades(clip, dur, "fade_in", "fade_out",
                            "audio_fade_in", "audio_fade_out")
    filters.append(_AUDIO_NORM)
    if start > 0:
        ms = int(round(start * 1000))
        filters.append(f"adelay={ms}:all=1")

    out = g.label("at")
    g.chain(f"{idx}:a", filters, out)

    duck = clip.get("duck")
    duck_opts = None
    if duck:
        duck_opts = dict(_DUCK_DEFAULTS)
        if isinstance(duck, dict):
            duck_opts.update({k: duck[k] for k in _DUCK_DEFAULTS if k in duck})
    return out, duck_opts


# A player's jump decodes from the keyframe before its target. The preview,
# which every player shows, keeps that within two seconds: about a sixth more
# bytes than the encoder's own 250 frames, and no slower to render. The final
# keeps the encoder's own spacing.
PREVIEW_KEYFRAME_S = 2.0


def compile_render(
    comp: dict,
    media_info: dict,
    *,
    mode: str = "final",
    output_path: str = "",
    canvas_scale: float = 1.0,
    time_range: tuple[float, float] | None = None,
    captions_ass: str | None = None,
    luts: dict[str, str] | None = None,
    streams: str = "av",
    crf: int | None = None,
    captions_fontsdir: str | None = None,
    decoder_threads: int | None = None,
) -> RenderPlan:
    """Compile a resolved composition into a RenderPlan.

    ``media_info``: path → {duration, has_audio, has_video} for every media
    path in the composition. ``captions_ass``: pre-generated ASS file path
    (the renderer builds it against the render canvas). ``luts``: lut
    reference (as written in the composition) → .cube file path.
    ``streams``: "av" full render, "v" video-only (frame extraction),
    "a" audio-only (the loudnorm measurement pass — skips all frame decode).
    ``crf``: override the mode's default x264 CRF (final 18, preview 27) —
    the size knob for web deliverables (e.g. 28 for a ≤20 MB site MP4).
    ``decoder_threads``: each input's decoder threads, below
    ``render_threads`` for a window that cannot split under its budget.
    """
    luts = luts or {}
    proj = comp["project"]
    w = int(round(int(proj["width"]) * canvas_scale / 2) * 2)
    h = int(round(int(proj["height"]) * canvas_scale / 2) * 2)
    fps = float(proj.get("fps", 30))
    bg = ff_color(proj.get("background", "#000000"))

    # Positions are authored in project pixels — scale them (static AND
    # keyframed) with the canvas.
    def scaled(comp_dict: dict) -> dict:
        if canvas_scale == 1.0:
            return comp_dict
        import copy as _copy
        out = _copy.deepcopy(comp_dict)
        for track in out.get("tracks", []):
            for clip in track.get("clips", []):
                tr = clip.get("transform") or {}
                pos = tr.get("pos")
                if pos:
                    tr["pos"] = [pos[0] * canvas_scale, pos[1] * canvas_scale]
                for kf in tr.get("keyframes") or []:
                    if isinstance(kf, dict) and kf.get("pos"):
                        kf["pos"] = [kf["pos"][0] * canvas_scale,
                                     kf["pos"][1] * canvas_scale]
        return out

    comp = scaled(comp)
    # No-op when the renderer already expanded (its pre-passes must see the
    # segments to route slow ones through the mezzanine) — running it here
    # too keeps the compiler self-sufficient for direct callers.
    comp = speedramp_mod.expand_composition(comp, media_info)
    timeline = comp_mod.compute_timeline(comp, media_info)
    base_entries = timeline["base"]

    threads = render_threads()
    g = _GraphBuilder(media_info, decoder_threads or threads)
    base_clips = comp_mod.base_track(comp)["clips"]

    want_v = "v" in streams
    want_a = "a" in streams

    vlabels = [] if want_v else None
    alabels = [] if want_a else None
    # The project's grade goes on each footage clip, base track and
    # overlays, never on the composite: graphics keep their colours.
    project = color_mod.project_grade(proj.get("color"))
    ramps = _ramp_groups(base_clips) if want_a else {}
    inside = {k for first, last in ramps.items() for k in range(first + 1, last + 1)}
    for i, clip in enumerate(base_clips):
        if want_v:
            fx = _preset_fx(base_clips, base_entries, i, w, h, fps)
            vlabels.append(_base_video_chain(g, clip, media_info, w, h, fps,
                                             bg, luts, trans_fx=fx, project=project,
                                             canvas_scale=canvas_scale))
        if want_a and i in inside:
            alabels.append(None)     # its sound is in the ramp's one chain
        elif want_a and i in ramps:
            last = ramps[i]
            alabels.append(_ramp_audio_chain(
                g, base_clips[i:last + 1], media_info,
                [e["duration"] for e in base_entries[i:last + 1]],
                (_hard_join(base_clips, i), _hard_join(base_clips, last + 1))))
        elif want_a:
            declick = (_hard_join(base_clips, i), _hard_join(base_clips, i + 1))
            alabels.append(split_mod.audio(g, clip, media_info, base_entries[i]["duration"], fps,
                                           declick=declick)
                           if clip.get("split") else
                           _base_audio_chain(g, clip, media_info,
                                             base_entries[i]["duration"], declick=declick))

    kept_whole = {i: c["_join_audio"]["overlap"] for i, c in enumerate(base_clips)
                  if (c.get("_join_audio") or {}).get("overlap")}
    v, a = _fold_base(g, vlabels, alabels, base_entries, fps=fps, width=w, height=h,
                      kept_whole=kept_whole)

    vout = ""
    if want_v:
        has_overlays = any(t.get("kind") == "overlay" and t.get("clips")
                           for t in comp.get("tracks", []))
        if time_range and has_overlays:
            # framesync (the overlay filter) forwards EOF downstream with a
            # status pts equal to the LAST main frame's pts, and the window
            # tail's fps re-stamp flushes only frames strictly below that
            # status — so the final timeline frame of a windowed/sliced
            # render would vanish whenever an overlay is still active at
            # stream end. One cloned pad frame on
            # the MAIN branch moves the status pts one frame past the end;
            # the window trim (end=t1, exclusive) never emits the clone.
            v = g.chain(v, ["tpad=stop=1:stop_mode=clone"], g.label("vpad"))
        if has_overlays:
            # The composite blends at 4:4:4: the chroma doubled up here and
            # averaged back down in the tail is the picture exactly (measured
            # on ffmpeg 7.0 and 7.1), where another pair of scalers is not.
            v = g.chain(v, ["scale=flags=neighbor", "format=yuv444p"], g.label("v444"))
        # Overlays composite in track order, then clip order (z-order).
        for track in comp.get("tracks", []):
            if track.get("kind") != "overlay":
                continue
            for clip in track.get("clips", []):
                if clip.get("split"):
                    v = split_mod.over(g, v, clip, media_info, w, h, fps, luts, canvas_scale,
                                       project=project)
                    continue
                ov, start, end, x_opt, y_opt = _overlay_chain(
                    g, clip, media_info, fps, luts, canvas_scale, project=project)
                v = g.chain2(
                    v, ov,
                    f"overlay={x_opt}:{y_opt}:{overlay_window(start, end, fps)}"
                    f":eof_action=pass:format=yuv444",
                    g.label("vc"))

        # Finishing, letterbox, captions, final pixel format, then the
        # timeline's colour pin for the encoder. Captions go AFTER the
        # letterbox so they can sit on the bars. The project's grade is not
        # here: it went on each footage clip above.
        tail: list[str] = []
        tail += _finish_filters(proj)
        tail += _letterbox_filters(proj, w, h)
        if captions_ass:
            tail.append(captions_mod.ass_filter(captions_ass, captions_fontsdir))
        if has_overlays:
            tail.append("scale=flags=area")
        tail += ["format=yuv420p", color_mod.OUTPUT_PIN]
        if time_range:
            # In whole frames, half-open: the composited stream starts at the
            # timeline's frame 0, so frame numbers are exact where seconds
            # can round onto the end frame.
            t0, t1 = time_range
            tail.append(f"trim=start_frame={round(t0 * fps)}:end_frame={round(t1 * fps)}")
            tail.append("setpts=PTS-STARTPTS")
            # trim clears the CFR rate metadata; without a re-pin the CLI
            # falls back to 25 fps at the sink and silently resamples the
            # slice (dropped frames, drifted duration — which breaks the windowed
            # render's frame-exact concat). The kept frames already sit on
            # the fps grid from 0, so this re-stamps without dup/drop.
            tail.append(f"fps={_f(fps)}")
        vout = g.label("vout")
        g.chain(v, tail, vout)

    # Audio tracks + ducking + mix. A muted clip plays nothing, as a muted
    # base clip does, so it keys no duck either.
    heard = [clip for track in comp.get("tracks", []) if track.get("kind") == "audio"
             for clip in track.get("clips", []) if not clip.get("mute")]
    track_labels: list[tuple[str, dict | None]] = []
    if want_a:
        track_labels = [_audio_track_chain(g, clip, media_info) for clip in heard]

    aout = ""
    loudnorm_cfg = None
    duck_count = sum(1 for _, opts in track_labels if opts)
    if want_a and duck_count:
        # The sidechain key is everything that is NOT ducked: the base bus
        # plus every non-ducked audio clip. Screen captures are often silent,
        # so a music bed with duck=true must dip under a voice-over clip, not
        # just under base-track audio. Each key source is split into a mix leg
        # and a key leg.
        mix_leg = g.label("am")
        base_key = g.label("sc")
        g.chains.append(f"[{a}]asplit=2[{mix_leg}][{base_key}]")
        a = mix_leg
        key_srcs = [base_key]
        # An edit sound (add_sound_design's "sfx" clips) never dips the music.
        sounds = [c.get("sfx") for c in heard]
        for i, (label, opts) in enumerate(track_labels):
            if opts or sounds[i]:
                continue
            clip_mix, clip_key = g.label("at"), g.label("sc")
            g.chains.append(f"[{label}]asplit=2[{clip_mix}][{clip_key}]")
            track_labels[i] = (clip_mix, None)
            key_srcs.append(clip_key)
        key_bus = key_srcs[0]
        if len(key_srcs) > 1:
            key_bus = g.label("sk")
            g.chains.append(
                "".join(f"[{s}]" for s in key_srcs)
                + f"amix=inputs={len(key_srcs)}:duration=first:normalize=0"
                + f"[{key_bus}]")
        legs = [key_bus]
        if duck_count > 1:
            legs = [g.label("sc") for _ in range(duck_count)]
            g.chains.append(
                f"[{key_bus}]asplit={duck_count}"
                + "".join(f"[{leg}]" for leg in legs))
        li = 0
        for i, (label, opts) in enumerate(track_labels):
            if not opts:
                continue
            out = g.label("ad")
            g.chain2(label, legs[li],
                     f"sidechaincompress=threshold={_f(opts['threshold'])}"
                     f":ratio={_f(opts['ratio'])}:attack={_f(opts['attack'])}"
                     f":release={_f(opts['release'])}", out)
            track_labels[i] = (out, None)
            li += 1

    if want_a:
        mix_inputs = [a] + [label for label, _ in track_labels]
        if len(mix_inputs) > 1:
            amixed = g.label("amix")
            g.chains.append(
                "".join(f"[{lab}]" for lab in mix_inputs)
                + f"amix=inputs={len(mix_inputs)}:duration=first:normalize=0[{amixed}]")
            a = amixed

        master = comp.get("audio_master") or {}
        atail: list[str] = []
        gain = master.get("gain_db")
        if gain:
            atail.append(f"volume={_f(float(gain))}dB")
        # Master sweetening before normalization: loudnorm must measure the
        # processed bus, and the limiter is the true-peak safety when
        # loudnorm is off.
        atail += audiofx_mod.master_chain(master)

        ln = master.get("loudnorm", True)
        if mode == "final" and ln:
            loudnorm_cfg = audiofx_mod.loudnorm_config(ln)
            # The renderer measures pass 1 and substitutes the mode's pass-2
            # chain (audiofx.loudnorm_pass2), which ends at 48 kHz: loudnorm
            # runs (and emits) 192 kHz even in linear mode, and left at that
            # the AAC encoder settles on 96 kHz. Previews skip loudnorm and
            # are 48 kHz as they are.
            atail.append("__LOUDNORM__")

        if time_range:
            t0, t1 = time_range
            atail.append(f"atrim=start={_f(t0)}:end={_f(t1)}")
            atail.append("asetpts=PTS-STARTPTS")
        aout = g.label("aout")
        g.chain(a, atail or ["anull"], aout)

    # ffmpeg copies the first input's tags to the output: a film that opens
    # on a clip the tool made (color.MADE_COMMENT) is footage, not made.
    encode = (["-metadata", "comment="] if streams != "a" else []) + (
        ["-c:v", "libx264", "-preset", "slow", "-crf", str(crf or 18),
         "-profile:v", "high", "-threads", str(threads),
         "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
        if mode == "final" else
        ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf or 27),
         "-g", str(max(1, round(PREVIEW_KEYFRAME_S * fps))), "-threads", str(threads),
         "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart"]
    )

    duration = timeline["duration"]
    if time_range:
        duration = max(0.0, min(duration, time_range[1]) - time_range[0])

    return RenderPlan(
        inputs=g.inputs,
        graph=g.graph(),
        video_label=vout,
        audio_label=aout,
        encode_args=encode,
        output_path=output_path,
        duration=duration,
        canvas=(w, h),
        fps=fps,
        loudnorm=loudnorm_cfg,
    )
