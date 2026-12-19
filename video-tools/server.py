"""Video-Tools MCP Server — agent-driven video editing on FFmpeg.

Dual transport: SSE at /sse (Claude CLI) + streamable HTTP at /mcp (Codex CLI).
The agent edits a declarative composition file (<name>.vproj.json) in the
workspace; this server analyzes media, compiles the composition to an ffmpeg
filtergraph, and renders web-safe MP4.

Modules: shared.py (session binding, paths), safe_fs.py (files opened
beneath the mount), fftools.py (ffmpeg layer and the memory gate),
composition.py (schema), edit/ (editing features, each with its clip keys
and ops), compiler.py (filtergraph), windows.py (the windows a render runs
in), renderer.py (orchestration), jobs.py (background renders and their
records), captions.py, color.py, colormatch.py, audiofx.py, stab.py,
slowmo.py, speedramp.py, transitions.py, track.py, reframe.py, cutout.py,
analysis.py, quickops.py (edit_video), project.py (composition handlers),
motion.py with motion_engine/ (pages, templates, the fast capture, checks
and 3D scenes) and ingest/ (import_media, log_footage, the network close).
A tool is a schema in TOOLS and a line in HANDLERS.
"""

import importlib
import json
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from mcp.server import Server
from mcp.server.sse import SseServerTransport
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import CallToolResult, TextContent, Tool
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

import edit
import fonts as fonts_mod
import shared
from shared import MCP_PORT, begin_call, fix_write_root, logger, set_request_context

_CLIP_SCHEMA_DOC = (
    "CLIP fields — base (video) track: exactly one of src (media path) / "
    "image (still path) / fill ('#hex' solid); in/out = source seconds (media; "
    "omit out to use the file end); duration = seconds (image/color); "
    "speed 0.1–4 with interpolate: flow|blend|duplicate for real slow "
    "motion (speed < 1) — flow = motion-compensated synthesis (best; slow "
    "first render, cached after), blend = fast motion-smear, duplicate = "
    "default frame repeat (judders unless the source is high-fps; 60/120 "
    "fps sources retime natively, no synthesis needed); speed_ramp: "
    "{from, to, curve: linear|ease_in|ease_out} or {points: [[t, speed], "
    "...]} (t in source seconds from the clip's in, straight lines between "
    "points: fast, slow on the hit, fast again) = SPEED RAMP (base media "
    "clips; replaces speed) — compiled as constant-speed segments over "
    "the source span, slow segments use interpolate like plain slow "
    "motion; the classic move is {from: 1, to: 0.25, curve: ease_out} + "
    "interpolate: flow + motion_blur, clip muted with music over it; "
    "fit: cover "
    "(default, fills canvas) | contain (pads with "
    "background); transform: {scale, pos: [x,y] offset of the clip CENTER "
    "from the canvas center in project px}; color grade: {exposure ±3 EV, "
    "brightness ±0.5, contrast 0.3–2, saturation 0–2.5, gamma 0.4–2.5, "
    "temperature 2000–12000 K, curves {all/r/g/b: [[x,y]…] or "
    "{preset: name}}, lut: a built-in look name or .cube path, OR a chain "
    "list applied in order — entries are strings or {lut, strength 0–1} "
    "(e.g. [\"sony-hlg-709.cube\", {lut: \"filmic\", strength: 0.6}]); "
    "strength 0–1 = mix of the whole creative grade (hand grade + LUTs) "
    "against the ungraded frame, the NLE-style intensity control; "
    "clarity 0–1 (contrast-adaptive sharpen, halo-free) and sharpness 0–1 "
    "(classic unsharp) run AFTER the LUTs at the render resolution; "
    "correct: true | false | 0–1 = the clip's own correction (white "
    "balance, exposure, black and white points measured on its frames, "
    "capped so a scene keeps its intent), before match and the look; a new "
    "composition has project.color.correct: true for its base-track video "
    "clips, so set correct: false on a screen recording, a graphic or "
    "brand-colour footage (an overlay is corrected only when it asks); "
    "project.color (its correction, look, clarity, sharpness) grades "
    "FOOTAGE only (video clips and photos), never a still with alpha (a "
    "logo), an SVG, a GIF, a fill or a clip the tool made (motion graphics, "
    "3D), so graphics keep their brand colours; footage: true | false on a "
    "clip's color overrides that (an RGB PNG graphic needs footage: false); "
    "match: SHOT COLOR-MATCHING (base clips) — {ref: 'path@seconds'} "
    "grades this clip to sit with that reference frame (drone vs camera, "
    "different takes), or bridge mode {ramp_from: 'clipA.mp4@11.9', "
    "ramp_to: 'clipB.mp4@0.1'} which ramps invisibly between a "
    "grade-matched start and end — THE fix for an AI transition bridge "
    "that doesn't color-match its neighbors (keep the cuts hard); "
    "strength 0–1}; color_keys: a grade that MOVES inside the clip, "
    "[{t, exposure?, contrast?, saturation?, brightness?, gamma?, "
    "temperature?}, …] in clip-local seconds, every animated key in every "
    "keyframe (black and white into colour, a flash settling), on top of "
    "the clip's grade; delogo: paints out a logo or burned-in mark from "
    "the pixels around it, {box: [x, y, w, h]} or {track: [{t, box}, …]} "
    "(t in source seconds; from track_object's keyframes t is its start "
    "plus the keyframe's t, and box is [W/2 + pos[0] - w/2, H/2 + pos[1] - "
    "h/2, w, h] for a W×H source and a w×h mark; a pixel of margin inside "
    "the frame), on the source as it shows; inpaint: paints out a mark "
    "of any shape, {mask: picture, radius?: 1-20}, white in the mask painted "
    "from the pixels around it, every frame of the clip, a clip of 600 s at "
    "most. COLOUR MANAGEMENT (media clips): the timeline is "
    "Rec.709; color.input {matrix, primaries, transfer, range} declares the "
    "SOURCE colorimetry when the file is untagged or mistagged (values like "
    "bt2020nc / bt2020 / hlg|pq|bt709 / tv|pc — probe_media shows what the "
    "file carries), and color.convert \"hlg->rec709\" | \"pq->rec709\" "
    "converts HLG or PQ (HDR10) BT.2020 footage (Sony/Panasonic/phones) "
    "into the timeline with a BT.2408 reference-white anchor and a "
    "highlight knee — no technical LUT needed (implies the HDR input "
    "tags; input overrides per key; cannot combine with match); "
    "transition_in: {type, duration} = the transition INTO this clip from "
    "the previous one; volume_db; mute; stabilize: true or {strength: "
    "low|medium|high, smoothing?, zoom?} — vidstab shake removal for "
    "handheld/windy-drone media clips (NOT gimbal/tripod shots; border "
    "compensation zooms in slightly; the analysis pass is cached, so "
    "preview/final/frames reuse it); motion_blur: true | 0–1 | {strength} "
    "— cinematic frame-stacking blur (strongest on high-fps or "
    "flow-interpolated footage); FILMIC FINISHING on base clips AND "
    "project-wide: vignette / grain / sharpen (each true, 0–1, or "
    "{strength|amount}), plus project.letterbox: '2.39' (cinemascope "
    "bars drawn over the frame; captions render on top of the bars).\n"
    "ANIMATION: transform.keyframes = [{t, scale?, pos?, rotate?}, …] with t "
    "in clip-local seconds, linearly interpolated (replaces static "
    "scale/pos/rotate). Base clips animate scale ≥ 1 and pos — the Ken "
    "Burns move (e.g. [{t:0, scale:1, pos:[0,0]}, {t:5, scale:1.15, "
    "pos:[40,-20]}]) — and rotate up to ±45 degrees, zoomed in once so the "
    "frame stays full. Overlays animate pos and rotate.\n"
    "OVERLAY clips add: start (timeline seconds — REQUIRED), fade_in/"
    "fade_out (seconds, alpha fades), transform.opacity 0–1, transform."
    "rotate (degrees), effects: [{type: chromakey|colorkey|despill, color "
    "'#hex', similarity, blend}] (green-screen keying), mask (white shows, "
    "black hides): {image: grayscale path}, {video: path, in?: s} (its "
    "brightness, aligned to the clip's start, the last frame held) or "
    "{shape: rect|ellipse, keys: [{t, box: [x, y, w, h], feather?}], "
    "invert?} (in the overlay's own pixels, t clip-local, straight lines "
    "between keys). Overlays keep natural "
    "size (scale is relative) and honor PNG/WebM alpha — motion clips from "
    "render_motion_clip drop straight in as src.\n"
    + edit.split.CLIP_DOC +
    "AUDIO clips: src, start (REQUIRED), in/out, gain_db, mute, fade_in/fade_out "
    "(seconds; per-sample afade — use these for 20–50 ms splice edges), "
    "gain_keyframes: [{t, gain_db}, …] = GAIN AUTOMATION (clip-local "
    "seconds, absolute dB at each point, linear between points, held "
    "outside; replaces gain_db — one music clip can dip and return without "
    "being split), duck: true or {threshold, ratio, attack, release} — "
    "ducks this clip under everything that is not ducked: base-track "
    "audio plus other audio clips (a music bed dips under a voice-over "
    "clip even when the base video is silent). Base-track clips take the "
    "same gain_keyframes plus audio_fade_in/audio_fade_out (sound only; "
    "picture fades are transitions). DJ MOVES (a base clip, from the clip "
    "before it): audio_transition: {type: filter_swap (the outgoing sound "
    "sinks under a closing low-pass while this one rises out of a "
    "high-pass, 0.8 s) | rewind (the outgoing sound spins back, 0.6 s) | "
    "power_down (it slows to a stop like a turntable, 0.6 s) | echo_out (it "
    "echoes on its beat while this one waits for the next downbeat, 4 "
    "beats), length?: 0.1–3 s | beats?: 0.5–8} on the clips' own sound, "
    "never an audio track's: for a piece the real sound carries, never on "
    "speech or a calm piece; analyze_audio the outgoing clip first so the "
    "move lands on its beat.\n"
    "AUDIO SWEETENING (base + audio media clips): audio: {denoise: true "
    "(broadband) | \"voice\" (speech NN model) | 0–1 (the voice model at "
    "that wet mix — blend when a voice comes through room speakers, a flat "
    "denoise mutes it) | {strength: dB, floor_db} | {mode: \"voice\", mix}, "
    "eq: {preset: voice|music|bright|warm|telephone} or {bands: [{f, "
    "gain_db, q?|width_hz?}]}, compress: true | {threshold_db, ratio, "
    "attack, release, makeup_db}, deess: true | {intensity}, level: true | "
    "{window: s, max_gain_db, target_db} = LEVELLER for uneven speech "
    "(dynaudnorm; levels drift slower than the window — 4.2 s default, "
    "window 1.5–2 for phrase-to-phrase swings)} — fixed order "
    "denoise→eq→compress→deess→level, and the chain is latency-neutral "
    "(the denoisers' 10/25 ms processing delay is compensated inside it). "
    "Master bus: audio_master adds eq/compress/limiter (limiter: true | "
    "{ceiling_db} — the true-peak safety when loudnorm is off) and "
    "loudnorm: true | {target_lufs, true_peak, lra, mode: auto|linear|"
    "dynamic}. auto (default) is ffmpeg's two-pass loudnorm, which "
    "silently switches to a DYNAMIC program compressor when a static gain "
    "would breach true_peak or the mix's LRA exceeds lra (the final "
    "render reports normalization_type and warns); linear = one static "
    "gain to the target + a true-peak limiter at the ceiling, LRA "
    "untouched — the mastering choice for music and mixed programmes; "
    "dynamic = the leveller on purpose.\n"
    "Base-track clips are SEQUENTIAL: no gaps, no start field — order is "
    "position. Built-in looks: teal-orange, filmic, clean-punch, bw-classic, "
    "warm-golden, cool-matte, vivid, faded-retro, moody."
)

# An output path's rule, said on every tool that writes one.
_OUTPUT_PLACE = ("A path in the agents' folders: one under /tmp, or anywhere outside them, is refused "
                 "by design.")

TOOLS = [
    Tool(
        name="probe_media",
        description=(
            "Inspect a media file: container, duration, size, video codec/"
            "resolution/fps, a rotation tag when the file carries one (the "
            "size players show; footage stored turned WITHOUT a tag needs "
            "edit_video rotate), the colour tags (matrix / primaries / "
            "transfer with an HLG|PQ|SDR verdict / range), whether the MP4/MOV "
            "container carries a colr box (camera files often tag only the "
            "bitstream), standard tmcd timecode, and audio codec/rate/"
            "channels. Cheap — use before planning any edit; an HDR verdict "
            "names the color.convert preset the clip needs in a composition "
            "(hlg->rec709 / pq->rec709 — edit_video keeps HDR files as they "
            "are)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Media file path"},
            },
            "required": ["path"],
        },
    ),
    Tool(
        name="analyze_video",
        description=(
            "Detect shots (scene cuts) in a video and return a labeled contact "
            "sheet — one thumbnail per shot — plus a shot table with "
            "timestamps. This is your visual index of the footage: reference "
            "shots by their timestamps from here on. Results are cached next "
            "to the source (<stem>.analysis.json + <stem>.shots.png) for "
            "later sessions. Run once per source file before composing."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Video file path"},
                "threshold": {
                    "type": "number",
                    "description": "Cut-detection sensitivity (lower = more cuts). Default 27.",
                    "default": 27,
                },
                "columns": {"type": "integer", "description": "Contact-sheet columns. Default 4.", "default": 4},
                "output_path": {"type": "string", "description": "Also save the picture here (.png or .jpg), instead of beside the clip. " + _OUTPUT_PLACE},
            },
            "required": ["path"],
        },
    ),
    Tool(
        name="analyze_audio",
        description=(
            "Analyze a music track / voice recording / video's audio: tempo "
            "(BPM), the full BEAT GRID (timestamps — snap cuts to these for "
            "music sync), energy curve, silence map, broadcast loudness "
            "(LUFS/peak/LRA), and a waveform image with beat ticks. The full "
            "beat grid + energy curve land in <stem>.analysis.json. "
            "Beat-syncing an edit = arithmetic against this grid, not "
            "listening."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Audio or video file path"},
            },
            "required": ["path"],
        },
    ),
    Tool(
        name="sample_frames",
        description=(
            "Extract frames from a SOURCE media file at given timestamps and "
            "return them as one labeled grid image. Use to see specific "
            "moments before choosing in/out points. (For frames of a "
            "COMPOSITION use render_frames.)"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Video file path"},
                "timestamps": {
                    "type": "array", "items": {"type": "number"},
                    "description": "Seconds into the file (max 24)",
                },
                "columns": {"type": "integer", "default": 4},
                "output_path": {"type": "string", "description": "Also save the picture here (.png or .jpg). " + _OUTPUT_PLACE},
            },
            "required": ["path", "timestamps"],
        },
    ),
    Tool(
        name="listen",
        description=(
            "Hear a window of a sound file or of a video's sound, up to 60 s a call. The window "
            "goes to this chat's model as sound (MP3, mono) only when OtoDock says the model "
            "hears it, and the answer says how much sound the chat has left. Otherwise nothing "
            "is sent and the answer says why: a transcription tool, when this chat has one, "
            "gives the words, and analyze_audio the levels and pauses. The sound goes again with every later request "
            "until the chat is compacted: listen to the part you need, from the transcript or "
            "analyze_audio first. frames adds that many frames of the same window from a video, "
            "as one picture, on every model. Hand on the answer's sound and picture as they are, "
            "once each. Never print the answer or copy it into text."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "A sound file, or a video with sound"},
                "start": {"type": "number", "minimum": 0, "default": 0,
                          "description": "Window start, seconds in the file"},
                "end": {"type": "number", "minimum": 0,
                        "description": "Window end, seconds in the file, at most 60 s after start "
                                       "(default: 60 s after start, or the sound's end)"},
                "frames": {"type": "integer", "minimum": 0, "maximum": 8, "default": 0,
                           "description": "Frames of the same window from a video, in one picture"},
            },
            "required": ["path"],
        },
    ),
    Tool(
        name="track_object",
        description=(
            "Follow a subject through a video span and return its SMOOTHED "
            "motion path as ready-to-paste transform.keyframes — the way to "
            "make an overlay (label, arrow, highlight, callout box) FOLLOW a "
            "moving subject. box = [x, y, width, height] in SOURCE pixels at "
            "the start time (probe_media gives dimensions; sample_frames to "
            "eyeball coordinates — its grid is scaled, so convert back to "
            "source pixels). Tracks frame-by-frame WITHIN ONE SHOT — a cut "
            "in the span loses the target and the result says where. The "
            "result also WARNS when the box does not look like a distinct "
            "subject (a box on open water or sky 'tracks' fine while "
            "drifting) — re-check the coordinates when that appears. "
            "smoothing 0-1 (0.5 default; higher = heavier cinematic "
            "damping), keyframe_interval seconds (0.25 default). Related: "
            "edit_video smart_reframe {aspect, track_box, smoothness?} = "
            "subject-FOLLOWING vertical crop for the whole clip (faceless "
            "subjects: boats, cars, products); edit_video blur_region = "
            "tracked blur patch."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Video file path"},
                "box": {
                    "type": "array", "items": {"type": "number"},
                    "description": "[x, y, width, height] source px at start",
                },
                "start": {"type": "number", "default": 0},
                "end": {"type": "number",
                        "description": "Stop time (default: end of file)"},
                "smoothing": {"type": "number", "default": 0.5},
                "keyframe_interval": {"type": "number", "default": 0.25},
            },
            "required": ["path", "box"],
        },
    ),
    Tool(
        name="align_audio",
        description=(
            "Find the time offset between two recordings of the same event "
            "— a camera clip and a separate audio recorder, two cameras, a "
            "clean voice-over and the scratch track — by GCC-PHAT "
            "cross-correlation of their audio (works on ambience and room "
            "tone as well as on speech and clicks; 0.125 ms resolution). "
            "Returns offset with the convention target_time = ref_time + "
            "offset, a confidence, the implied placement (where the target "
            "starts on the ref, how long the files overlap, whether their "
            "loudness envelopes agree there), the runner-up candidates for "
            "a timecode cross-check, and the two ways to apply it in a "
            "composition (target in = ref.in + offset with the same start, "
            "or target start = ref.start − offset). A placement that cannot "
            "hold is marked IMPLAUSIBLE. max_offset = search window in "
            "seconds (default 60; the searched range is bounded by the "
            "files' own lengths and printed). Both files need audio; works "
            "on video or audio files."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "ref": {"type": "string", "description": "Reference media path (the clip that stays put)"},
                "target": {"type": "string", "description": "Media path to align to the reference"},
                "max_offset": {"type": "number", "default": 60,
                               "description": "Largest offset to search, seconds (1–600)"},
            },
            "required": ["ref", "target"],
        },
    ),
    Tool(
        name="create_composition",
        description=(
            "Create a composition project file (<name>.vproj.json) — the "
            "declarative timeline this MCP renders. Pass project settings "
            "(width/height/fps/background) and optionally a full composition "
            "object. 1080x1920 for vertical short-form, 1920x1080 for "
            "landscape. The file lives in the workspace: iterate on it with "
            "edit_composition, check with validate_composition, render with "
            "render_composition. Edit ONLY through edit_composition — never "
            "write the .vproj.json with a file tool (on satellite installs a "
            "hand-written file can silently miss the render until the turn "
            "ends, so you render a stale timeline). A timeline a script wrote "
            "as JSON becomes a project with from_file: it is read and checked "
            "like 'composition', and a file still on its way from a computer "
            "is said so.\n\n" + _CLIP_SCHEMA_DOC
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Project file path, e.g. /workspace/videos/launch.vproj.json"},
                "project": {
                    "type": "object",
                    "description": "{width, height, fps, background '#hex', color {global grade}}",
                },
                "composition": {
                    "type": "object",
                    "description": "Full composition object (advanced — overrides 'project')",
                },
                "from_file": {
                    "type": "string",
                    "description": ("Or a JSON file with the full composition (a timeline a "
                                    "script wrote): read and checked like 'composition'. Up to "
                                    "16 MB."),
                },
                "create_new": {"type": "boolean", "description": "Overwrite if the file exists. Default false."},
            },
            "required": ["path"],
        },
    ),
    Tool(
        name="edit_composition",
        description=(
            "Apply edit operations to a composition file (sequential, "
            "continue-on-error, saved once). Operations:\n"
            "add_clip {track: 'video'|'overlay'|'audio'|index, clip: {…}, at?} "
            "(overlay/audio tracks auto-create) · update_clip {track, index, "
            "patch {…} — null deletes a key; e.g. {op: 'update_clip', track: "
            "'video', index: 3, patch: {in: 2.5, out: 4.0, color: {lut: "
            "'filmic'}}} changes one clip and keeps the rest} · remove_clip {track, index} · "
            "move_clip {track, from, to} · set_transition {index, transition: "
            "xfade-name|'cut', duration, ramp?: in|out|through, peak?} "
            "(transition INTO base clip index; ramp speeds the clip before up into "
            "the join (in), the clip after down out of it (out) or both (through), "
            "peak speed 3 by default, by writing speed_ramp points on the two clips, "
            "which need in and out set) · "
            "add_track {kind} · remove_track {track} · set_project {width/"
            "height/fps/background/color/vignette/grain/sharpen/letterbox} "
            "· set_captions {source: "
            ".transcript.json/.srt/.ass, preset: karaoke|word-pop|clean|"
            "minimal, position: lower_third|center|top, highlight_color, "
            "uppercase, font_size, max_words_per_cue, offset, font: a "
            "family of the tool's library (" + fonts_mod.library_line() + "), "
            "or any Google Fonts family by its name (fetched once, before the "
            "render), or font_file: a workspace .ttf/.otf (its declared family "
            "is used), bold (default true), italic} · "
            "set_audio_master {gain_db, loudnorm: true|{target_lufs, "
            "true_peak, lra, mode: auto|linear|dynamic}, eq, compress, "
            "limiter}"
            + "".join(f" · {name} {doc}" for name, doc in edit.OP_DOCS.items())
            + ".\n"
            "Common transitions: fade, dissolve (a crossfade), circleopen, "
            "wipeleft, slideleft, smoothleft, zoomin, pixelize (full xfade "
            "set supported; pixel_dissolve is ffmpeg's random-pixel "
            "dissolve; the slides are eased pushes with a light blur, the "
            "wipes an eased soft edge, fadeblack/fadewhite an even dip "
            "through the colour, zoomin a push-in while the next shot fades "
            "in; a transition with no duration lasts 0.5 s). WOW PRESETS (social-style, duration 0.1–0.6s): "
            "whip_pan, zoom_punch, flash_cut, glitch, spin, shake — these "
            "style the frames around a HARD CUT (no overlap, timeline "
            "unchanged) and hit hardest on a beat; glitch and shake are "
            "the proven social picks. flash_cut/zoom_punch dip to BLACK "
            "by default — {flash: 'white'} for the classic white pop. "
            "zoom_out / zoom_in (Kolder-style): the outgoing frame zooms "
            "through a MIRRORED tile (no black edges) with an eased "
            "slow-fast-slow ramp and building blur, the incoming zooms to "
            "rest — zoom_out pulls back, zoom_in punches forward. "
            "PREMIUM MOTION PRESETS (overlap like an xfade): whip_left / "
            "whip_right (a camera whip: the two shots move as one strip, "
            "slow-fast-slow, with a motion blur that peaks mid-move, 0.3 s "
            "unless given; "
            "whip_right moves the picture left and brings the next shot in "
            "from the right), luma_wipe (the "
            "next scene grows out of the brightest shapes of the outgoing "
            "frame — an organic mask-style reveal, no mask asset needed) and "
            "defocus (a crossfade while the outgoing shot blurs out and the "
            "next comes into focus, 0.6–1.5s). "
            "Slow filmic joins: use fadeblack/fadewhite or dissolve at "
            "1.5–3s. Returns per-op results "
            "+ validation + the computed timeline.\n\n" + _CLIP_SCHEMA_DOC
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Composition file path"},
                "operations": {
                    "type": "array", "items": {"type": "object"},
                    "description": "Operations to apply in order",
                },
            },
            "required": ["path", "operations"],
        },
    ),
    Tool(
        name="validate_composition",
        description=(
            "Validate a composition (structure, files, transition feasibility, "
            "parameter ranges) and print the computed timeline — every base "
            "clip's start/end after transition overlaps. Renders run this "
            "automatically. format=json answers the same as data (issues, "
            "duration, base clips with their places, the other tracks' clips) "
            "for a page that draws the timeline. Both end with Video Tools' "
            "memory: the most it may use and what it holds now."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Composition file path"},
                "format": {"type": "string", "enum": ["text", "json"], "default": "text"},
            },
            "required": ["path"],
        },
    ),
    Tool(
        name="render_composition",
        title="video render",
        description=(
            "Render a composition to MP4 (H.264/AAC, faststart — web-safe, "
            "plays inline via display_video with no re-transcode).\n"
            "mode=preview (default): fast, 540p-class, no loudness "
            "normalization — for iteration. mode=final: crf 18 preset slow + "
            "two-pass EBU R128 loudness normalization — the deliverable; the "
            "result reports which normalization ran (linear gain vs the "
            "dynamic leveller — auto mode warns when ffmpeg fell back to "
            "dynamic; set audio_master.loudnorm.mode 'linear' to forbid it) "
            "and the loudness/true-peak/LRA MEASURED on the encoded audio "
            "(when the AAC encode passes the true-peak ceiling, the audio is "
            "encoded again with its peaks held lower until it is under). A final, and any "
            "background render, also writes <name>.render.json beside its "
            "output: its state, times, steps, memory, loudness and error. "
            "`crf` overrides the mode's default quality (final 18 / preview "
            "27) — use ~28 to hit small web/site size budgets.\n"
            "range=[start,end] renders just that timeline slice (preview a "
            "transition without rendering the whole video).\n"
            "background=true checks the composition and every path, starts the "
            "render and answers at once with a job_id, expected_s (its expected "
            "seconds: look again once, after that long) and report_file: ask "
            "render_status(job_id) how far it is and for its report, "
            "cancel_render(job_id) to stop it. Without background the call waits: "
            "past 150 s it may answer 'Still running as a job.', and its result "
            "comes back by itself. A render writes beside its "
            "output under a hidden name and takes the output's name only when "
            "it succeeded. A job's record lasts a week, through the tool's "
            "sleeps, restarts and updates.\n"
            "Workflow: preview → render_frames to inspect → adjust → final."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Composition file path"},
                "mode": {"type": "string", "enum": ["preview", "final"], "default": "preview"},
                "output_path": {"type": "string", "description": "Optional output path (default: sibling of the project file). " + _OUTPUT_PLACE},
                "range": {
                    "type": "array", "items": {"type": "number"},
                    "description": ("[start, end] seconds on the timeline — render only this slice, in "
                                    "whole frames: both snap to the nearest frame, the start's frame is "
                                    "in and the end's is not"),
                },
                "crf": {
                    "type": "integer", "minimum": 0, "maximum": 51,
                    "description": "x264 CRF override (final defaults 18, preview 27); ~28 for ≤20 MB site MP4s",
                },
                "background": {
                    "type": "boolean", "default": False,
                    "description": "Start the render and answer at once with a job_id (see render_status)",
                },
            },
            "required": ["path"],
        },
    ),
    Tool(
        name="render_status",
        description=(
            "How far a render is, by its job_id, or by its output_path for the "
            "newest render of that file: state (waiting, running, done, "
            "failed, cancelled, stopped, lost), percent, the step it is on, "
            "seconds_left, output, memory (the most Video Tools may use, what "
            "it holds now, this render's peak), report_file (the "
            "<name>.render.json beside the output, kept after the tool "
            "restarts), and when done the render's report (loudness, true "
            "peak, warnings), when failed its error. stopped: the tool "
            "restarted while it ran. lost: no render of it is known. A record "
            "lasts a week, through the tool's sleeps, restarts and updates."
        ),
        inputSchema={
            "type": "object",
            "properties": {"job_id": {"type": "string", "maxLength": 64},
                           "output_path": {"type": "string",
                                           "description": "Or the render's output file"}},
        },
    ),
    Tool(
        name="cancel_render",
        description=(
            "Stop a background render. Its encode ends and its partial file is removed, so the "
            "output keeps the file it had. A render that has already written its file is not "
            "stopped, and the answer says so."
        ),
        inputSchema={
            "type": "object",
            "properties": {"job_id": {"type": "string", "maxLength": 64}},
            "required": ["job_id"],
        },
    ),
    Tool(
        name="render_filmstrip",
        description=(
            "One small JPEG of `count` frames spread over a clip, each `height` "
            "pixels tall, side by side: a timeline's thumbnails from one file. "
            "`start` and `end` (seconds in the file) take the frames from that "
            "span only, a timeline clip's in and out; the whole file by default. "
            "Answers its path, the frame width, the span and each frame's time. "
            "Written beside the clip unless output_path is given."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Video file path"},
                "count": {"type": "integer", "minimum": 2, "maximum": 60, "default": 10},
                "height": {"type": "integer", "minimum": 32, "maximum": 240, "default": 90},
                "start": {"type": "number", "minimum": 0, "default": 0,
                          "description": "Span start, seconds in the file"},
                "end": {"type": "number",
                        "description": "Span end, seconds in the file (default: the file's end)"},
                "output_path": {"type": "string", "description": "Optional output path (.jpg). " + _OUTPUT_PLACE},
            },
            "required": ["path"],
        },
    ),
    Tool(
        name="render_frames",
        description=(
            "Render single frames FROM THE COMPOSITION (all effects, "
            "transitions, captions, grades applied) at given timeline "
            "timestamps, returned as one labeled grid image. This is your "
            "visual QC loop: after each preview render, inspect cut points "
            "(±0.2s around transitions), caption moments, and framing. "
            "Adjust, re-render, re-check."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Composition file path"},
                "timestamps": {
                    "type": "array", "items": {"type": "number"},
                    "description": "Timeline seconds (max 16)",
                },
                "columns": {"type": "integer", "default": 3},
                "output_path": {"type": "string", "description": "Also save the picture here (.png or .jpg). " + _OUTPUT_PLACE},
            },
            "required": ["path", "timestamps"],
        },
    ),
    Tool(
        name="render_motion_clip",
        title="motion clip",
        description=(
            "Render agent-authored HTML/CSS (+JS) into a video clip, GIF, or "
            "animated WebP with a deterministic headless browser — the "
            "motion-graphics engine. Write normal web animation (CSS "
            "@keyframes, Web Animations API, or rAF-driven JS); every frame "
            "is stepped to exactly t = n/fps, so renders are reproducible.\n"
            "USE FOR: animated titles, lower thirds, callout boxes, logo "
            "stings (transparent=true → alpha WebM that drops into a "
            "composition as an OVERLAY clip src), full-frame title cards, "
            "and standalone social assets (gif/webp/mp4).\n"
            "Rules: design for the exact width and height given. The page "
            "reaches no network. Every request goes through the tool, which "
            "serves the page and the files the session may read and refuses "
            "the rest. WebSockets, service workers and WebRTC find no network "
            "either, so inline any CSS or JS from the web. One capture is "
            "served at most 64 files and 256 MB. file:// references "
            "resolve through the agent's workspace, so use workspace paths. "
            "An unresolvable file:// reference fails the render before "
            "capture. Timing contract: capture starts after a "
            "1s virtual-clock settle — anchor JS timelines with "
            "t=(Date.now()-(window.VT_T0??0))/1000 (VT_T0 is injected; a "
            "'vt:capture-start' event fires and <html> gets class "
            "'vt-capture' at frame 0). CSS/WAAPI animations need no anchor "
            "(stepped 0-based automatically). Plain system fonts (Roboto, "
            "Noto, color emoji) work by name; for transparent output leave "
            "the page background unset.\n"
            "A frame from its time: define window.vtRender(t) and draw the "
            "frame at t seconds. It may be async, and the picture waits for "
            "it. A frame may wait for a load or a promise, never for a timer "
            "(setTimeout, requestAnimationFrame): the clock stands still "
            "while a frame is drawn. Only the page itself is stepped: an "
            "iframe's own vtRender is not called. "
            "The built-in vt object does the same for libraries: "
            "vt.anime(timeline), vt.three({renderer, scene, camera, update}), "
            "vt.lottie(player), vt.d3(d3), vt.echarts(chart, option), and "
            "vt.frame(fn), vt.ready(promise), vt.start(fn), vt.clip.\n"
            "Libraries ship with the tool. In a module script import them by "
            "name: 'animejs', 'three', 'three/addons/...', "
            "'troika-three-text', 'd3', 'echarts', "
            "'@lottiefiles/dotlottie-web', 'katex'. By a script tag: "
            "/__kit__/animejs/dist/bundles/anime.umd.min.js, "
            "/__kit__/d3/dist/d3.min.js, /__kit__/echarts/dist/echarts.min.js, "
            "and /__kit__/vt-motion.js for the tool's motion helpers "
            "(vtMotion: eases, springs, staggered entrances, a blur-in, a "
            "typist, a counter, a camera). Fonts: link "
            "/__kit__/fonts/<name>/wght.css and use the family's name, every "
            "axis there: the library by its name in lowercase with hyphens ("
            + ", ".join(f.key for f in fonts_mod.listing().library()) + "), and "
            "any other Google Fonts family the same way (fetched once, before "
            "the capture).\n"
            "A page that draws with WebGL says so in its head: "
            "<meta name=\"vt-needs\" content=\"webgl\">. Without that line "
            "it gets no WebGL. Every workspace file the page shows is loaded "
            "before the first frame: load it as the page loads, or list it "
            "in vt.preload([...]). A file not loaded by then is refused and "
            "named in the answer. A page with its own import map keeps its "
            "own copy of a library it maps.\n"
            "An opaque clip is drawn and encoded inside the page, several "
            "times faster than screenshots. Screenshots take the rest, and "
            "the answer says why: a transparent WebM, GIF or WebP, a WebGL "
            "page, a page past 4096 device pixels a side, a page with "
            "frames, and a page that touches what the fast way does not "
            "draw: its <html> or <body> (their attributes, styles or "
            "animations), the scroll, or a style rule like body > div. "
            "An MP4 or WebM is BT.709 at limited range, tagged so. A GIF or "
            "WebP is made from RGB and carries no colour tags.\n"
            "Templates: instead of html, give template and its params "
            "(list_motion_templates names each template's parameters). "
            "Size, fps and duration then default to the template's, or to "
            "the composition's when one is given. The step_label template "
            "with params.cues and a composition makes a label track: one "
            "transparent overlay for the whole edit, each label shown during "
            "its shot. A brand file (default brand.json in the workspace, if "
            "it exists) sets colours, fonts and the logo of every template."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "html": {"type": "string", "description": "Inline HTML document (preferred)"},
                "html_path": {"type": "string", "description": "Or: path to an HTML file"},
                "template": {"type": "string",
                             "description": "Or: a template by name (list_motion_templates lists them)"},
                "params": {"type": "object", "description": "The template's parameters"},
                "brand": {"type": "string",
                          "description": "A brand file for the template. Default: brand.json in the workspace, if any"},
                "composition": {"type": "string",
                                "description": "A composition file: its size, fps and length, and its shot times "
                                               "for the step label's cues"},
                "range": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2,
                          "description": "With a composition: [start, end] of the edit a label track covers, "
                                         "placed at its start (an edit past 2 minutes takes a track a stretch)"},
                "width": {"type": "integer", "default": 1920, "description": "Pixels, 16–4096"},
                "height": {"type": "integer", "default": 1080, "description": "Pixels, 16–4096"},
                "fps": {"type": "number", "default": 30},
                "duration": {"type": "number",
                             "description": "Clip length in seconds (0.2–120). REQUIRED, except with a template"},
                "supersample": {"type": "integer", "enum": [1, 2], "default": 1,
                                "description": "2 draws the page at twice the size and brings it down: smoother "
                                               "edges and slow moves, and slower"},
                "transparent": {"type": "boolean", "default": False,
                                "description": "Capture alpha (webm/gif/webp keep it; mp4 flattens over 'background')"},
                "background": {"type": "string", "default": "#000000",
                               "description": "Flatten color for mp4 when transparent=true"},
                "format": {"type": "string", "enum": ["mp4", "webm", "gif", "webp"],
                           "description": "Default: webm when transparent, else mp4"},
                "output_path": {"type": "string", "description": "Output file path. REQUIRED. " + _OUTPUT_PLACE},
            },
            "required": ["output_path"],
        },
    ),
    Tool(
        name="render_still",
        description=(
            "Render HTML/CSS to a single PNG/JPEG — the thumbnail, social "
            "card, and collage engine (same deterministic browser as "
            "render_motion_clip, one frame). Full CSS is available: layer "
            "workspace photos via file:// paths with object-fit, filters, "
            "mix-blend-mode, gradients, masks; big typography; CSS 3D "
            "transforms (perspective/rotateY) for 3D-look compositions.\n"
            "USE FOR: video thumbnails (1280x720, scale=2 for crisp text), "
            "social post cards, photo collages, quote cards, OG images. "
            "transparent=true → alpha PNG usable as a composition overlay "
            "or for further compositing.\n"
            "The rules of motion clips apply. The page reaches no network, "
            "only the files the session may read, so inline any CSS from the "
            "web. file:// references resolve through the agent's workspace, "
            "and an unresolvable one fails before capture. System fonts work "
            "by name. 'at' seeks every CSS and Web Animations animation to "
            "that second, and the page's vt.frame steps and "
            "window.vtRender(t) get it. A still's clock starts at 0, with "
            "no settle and no VT_T0 offset, and is not stepped to 'at': an "
            "animation driven by timers, Date or requestAnimationFrame shows "
            "where it stands when the picture is taken. The "
            "result is shown inline to the user automatically. A template "
            "and its params work as in render_motion_clip, and 'at' then "
            "defaults to a moment the template is whole."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "html": {"type": "string", "description": "Inline HTML document (preferred)"},
                "html_path": {"type": "string", "description": "Or: path to an HTML file"},
                "template": {"type": "string",
                             "description": "Or: a template by name (list_motion_templates lists them)"},
                "params": {"type": "object", "description": "The template's parameters"},
                "brand": {"type": "string",
                          "description": "A brand file for the template. Default: brand.json in the workspace, if any"},
                "composition": {"type": "string",
                                "description": "A composition file: its size, fps and length, and its shot times "
                                               "for the step label's cues"},
                "width": {"type": "integer", "default": 1920, "description": "Pixels, 16–4096"},
                "height": {"type": "integer", "default": 1080, "description": "Pixels, 16–4096"},
                "scale": {"type": "number", "default": 1,
                          "description": "Device pixel ratio 1–3 — output is width×scale px (use 2 for thumbnails)"},
                "at": {"type": "number",
                       "description": "Freeze animations at this second. Default 0, or with a template a "
                                      "moment it is whole"},
                "transparent": {"type": "boolean", "default": False},
                "format": {"type": "string", "enum": ["png", "jpeg"], "default": "png"},
                "quality": {"type": "integer", "default": 92, "description": "JPEG quality"},
                "output_path": {"type": "string", "description": "Output file path. REQUIRED. " + _OUTPUT_PLACE},
            },
            "required": ["output_path"],
        },
    ),
    Tool(
        name="edit_video",
        title="video edit",
        description=(
            "One-shot edits on a single media file — no composition needed. "
            "Operations run in sequence (pipeline stops on first error):\n"
            "trim {start, end} · remove {start, end} (cut a segment OUT) · "
            "crop {aspect '9:16' centered, or x/y/width/height} · "
            "smart_reframe {aspect: '9:16', track_box?: [x,y,w,h], "
            "track_start?, smoothness?: 0-1} (subject-aware: face detection "
            "picks a stable crop center per shot — the right way to turn "
            "landscape footage into vertical; with track_box the crop "
            "FOLLOWS a tracked subject for the WHOLE clip — bidirectional "
            "tracking from wherever the box was drawn, deadzone glide, and "
            "the subject is guaranteed to stay in frame; smoothness 0.7 "
            "default, higher = calmer, lower = snappier — use for faceless "
            "subjects like boats/cars/products, box in source px at "
            "track_start) · "
            "blur_faces {start?, end?, pixelate?} (YuNet per frame, "
            "±3-frame smoothing — privacy blur) · "
            "blur_region {box, start?, end?, pixelate?} (tracked blur "
            "patch — plates, logos, bystanders) · "
            "stabilize {strength: low|medium|high, smoothing?, zoom?} "
            "(vidstab two-pass shake removal for handheld/drone footage; "
            "slight zoom-in) · "
            "resize "
            "{width/height or short_side} · speed {factor 0.1–4, "
            "interpolate: flow|blend|duplicate — flow synthesizes real "
            "slow-motion frames when the source fps can't cover the "
            "slowdown} · speed_ramp {from, to, curve: "
            "linear|ease_in|ease_out — ramps the whole file's speed in 6 "
            "constant steps; slow segments duplicate frames here, so trim "
            "first and use a composition clip's speed_ramp + interpolate: "
            "flow for the cinematic version} · fps "
            "{fps} · concat {paths: […] appended after this file} · "
            "rotate {degrees: 90|180|270|-90, flip?: 'h'|'v'} (bakes a "
            "quarter turn into the pixels — footage a rig stores turned "
            "with an identity matrix; a source's rotation tag is applied "
            "first and the output carries none; HDR tags survive) · "
            "extract_audio {format: wav|mp3|aac|flac} · replace_audio "
            "{audio_path, mix_original_db?} · enhance_audio {preset: "
            "voice|music, denoise?: 0–1, level?: true} (voice: NN denoise + "
            "clarity EQ + compression + de-ess + limiter — the one-shot "
            "interview/VO cleanup; stages can be overridden, e.g. denoise: "
            "false, or denoise: 0.4 to keep a voice that comes through room "
            "speakers; level: true adds the leveller for phrase-to-phrase "
            "swings; output is 48 kHz and latency-neutral — the chain's "
            "processing delay is compensated, nothing to re-align) · "
            "match_color {ref: 'path@seconds', target_time?, strength?} "
            "(grade this video to match a reference frame from another "
            "clip — shot matching) · "
            "motion_blur {strength: 0–1} (cinematic frame-stacking blur) · "
            "mute · volume {db} · "
            "loudness_normalize {target_lufs: -14, true_peak: -1.5, lra: 11, "
            "mode: auto|linear|dynamic} (two-pass R128; auto is ffmpeg's "
            "choice and WARNS when it fell back to the dynamic leveller, "
            "linear = static gain + true-peak limiter, LRA kept; the note "
            "carries the loudness measured on the encoded file) · "
            "burn_subtitles {subtitle_path: .transcript.json/.srt/.ass, "
            "preset: karaoke|word-pop|clean|minimal, position, "
            "highlight_color, uppercase, font, font_file, bold, italic} · "
            "to_gif {fps, width, start, end} · "
            "to_webp {fps, width, quality, start, end}.\n"
            "cut_out {start?, end?, alpha?: 'path.webm', smoothing?: 0.7} = a person "
            "cut out of footage with NO green screen. A model reads every frame "
            "(about 0.4 s a 1080p frame on a slow CPU), so give it only the span "
            "you need. The call's output is the MATTE, a gray video where white is "
            "the person: put it on an overlay clip of the same source as mask "
            "{video: <the matte>}, with the clip's in at the second the answer "
            "names. alpha also saves the picture with the matte as its alpha (VP9 "
            "WebM) for other tools. The alpha file needs far more memory: on a "
            "default install it is written up to 4K, and a bigger frame is "
            "refused with the numbers (the matte works at every size). "
            "cut_out works for a presenter or a walking person on "
            "a plain or moderate background, and fails on a busy background, on a "
            "thing that moves in front of the person and on fine hair. Footage shot "
            "on a green screen: key it in a composition with chromakey and despill "
            "instead. Give cut_out a call of its own. Use its start and end, never a "
            "trim before it.\n"
            "Colour: re-encoded outputs are tagged Rec.709 (untagged HD is "
            "declared, 601 and full-range sources converted); HLG/PQ sources "
            "keep their colorimetry and bit depth — no tone-mapping here, "
            "use a composition with color.convert for an SDR deliverable.\n"
            "Writes <stem>_edited.<ext> next to the source unless "
            "output_path is given. The source file is never overwritten."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Input media file path"},
                "operations": {
                    "type": "array", "items": {"type": "object"},
                    "description": "Operations to apply in order",
                },
                "output_path": {"type": "string", "description": "Optional output path. " + _OUTPUT_PLACE},
            },
            "required": ["path", "operations"],
        },
    ),
    Tool(
        name="import_media",
        title="media import",
        description=(
            "Bring media from a link into the workspace. A direct link to a "
            "video, sound or picture file is downloaded by the tool itself: "
            "a picture lands as it was served, and video and sound are "
            "copied stream by stream into a clean file, with no subtitles, "
            "data or tags. Any other "
            "link is read as a post on a site (YouTube, Instagram, TikTok, "
            "Vimeo and many more, through yt-dlp): PUBLIC posts only, with "
            "no login, no cookies and no browser profile, so a post that "
            "asks to sign in fails with the site's own words. Limits: 4 GB, "
            "two hours of media, 30 minutes of download, no live stream, "
            "one import at a time; from a link that lists several items "
            "only the first is taken. Links to the local network are "
            "refused unless an admin turned on \"Local network\" on Video "
            "Tools' row in Admin, MCP Servers.\n"
            "conform: true makes an edit intermediate (constant frame rate, "
            "H.264 CRF 16, AAC 48 kHz) at the media's own size; "
            "{width, height, fps} of the project fits it inside that size "
            "(never enlarged, never cropped) at that frame rate. Use it for "
            "phone and web footage with a changing frame rate before "
            "cutting it. Without conform the site's own streams are kept, "
            "in mp4 when players read them there, else mkv.\n"
            "The answer names the file with its facts, the source, the "
            "post's author and the license the site names, if any. The tool "
            "does not check rights: tell the person that they answer for "
            "the right to use what they import."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "The link: http:// or https://"},
                "output_path": {"type": "string",
                                "description": "Where the media goes, e.g. /workspace/videos/source/clip.mp4. "
                                               "The extension follows what the media is. " + _OUTPUT_PLACE},
                "conform": {
                    "description": "true, or {width, height, fps} of the project the media is for",
                    "anyOf": [
                        {"type": "boolean"},
                        {"type": "object", "properties": {
                            "width": {"type": "integer"}, "height": {"type": "integer"},
                            "fps": {"type": "number"}}},
                    ],
                },
            },
            "required": ["url", "output_path"],
        },
    ),
    Tool(
        name="log_footage",
        title="footage log",
        description=(
            "Read a whole folder of footage once and write it down: the "
            "first step of an edit from many clips. Per clip: length, "
            "picture size, frame rate, the shots, the loudness, and where "
            "speech is likely (a guess from the sound alone: use the "
            "Transcribe tool for the words). Writes in output_folder, or "
            "else in the folder: footage-log.md (a table and each clip's "
            "shots and speech), footage-log.json (the same as data) and, "
            "when a clip gave frames, footage-log.jpg (one tall contact "
            "sheet, a row of frames per clip). Each clip's shots and sound "
            "are also kept beside it, as "
            "analyze_video does, so a second run and later analyze calls "
            "reuse them. Reads the folder's own video and sound files, not "
            "its subfolders, up to 200 clips. A big folder can take the "
            "call's whole hour: what was not reached is listed, and a "
            "second run finishes it from the first run's log."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "folder": {"type": "string", "description": "The folder of footage, e.g. /workspace/videos/shoot-day-1"},
                "output_folder": {"type": "string",
                                  "description": "Where the log files go when not the folder itself. "
                                                 + _OUTPUT_PLACE},
            },
            "required": ["folder"],
        },
    ),
    Tool(
        name="check_motion",
        description=(
            "Check a motion clip or its page before you show it. A rendered "
            "clip (path) is read through its frames: a stretch where nothing "
            "moves (1.5 s or more), a frame 0 of one plain colour (it is the "
            "thumbnail), and where each scene starts. A page (html, html_path, "
            "or template with params, as render_motion_clip takes them) is "
            "captured a few frames a second and its text read as well: text on "
            "screen for less than its reading time (0.5 s and 0.3 s a word), "
            "text outside the middle 80% of the frame and graphics outside the "
            "middle 90%, text of low contrast (under 3:1 for large text, 4.5:1 "
            "for the rest), and a font the tool lacks. The answer lists each "
            "problem with its time and writes one sheet of the frames where the "
            "scenes start (beside the file, or at output_path). A transparent "
            "page or clip is checked as an overlay, over a dark backdrop."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "A rendered clip (mp4, webm, gif or webp)"},
                "html": {"type": "string", "description": "Or: a page, inline"},
                "html_path": {"type": "string", "description": "Or: a page's file"},
                "template": {"type": "string", "description": "Or: a template by name"},
                "params": {"type": "object", "description": "The template's parameters"},
                "brand": {"type": "string", "description": "A brand file for the template"},
                "composition": {"type": "string", "description": "A composition for the template's size and cues"},
                "width": {"type": "integer", "default": 1920, "description": "A page's width"},
                "height": {"type": "integer", "default": 1080, "description": "A page's height"},
                "fps": {"type": "number", "default": 30},
                "duration": {"type": "number", "description": "A page's length in seconds"},
                "transparent": {"type": "boolean", "default": False,
                                "description": "A page made for a transparent overlay (a template says so itself)"},
                "output_path": {"type": "string",
                                "description": "Where the sheet of frames goes (PNG). Needed for an inline page. "
                                               + _OUTPUT_PLACE},
            },
        },
    ),
    Tool(
        name="list_motion_templates",
        description=(
            "The motion templates render_motion_clip and render_still take: "
            "each one's parameters with their kinds, defaults and limits, and "
            "one picture of them all drawn with sample values in the brand's "
            "colours. With template: that one at four moments. Fill a "
            "template's params from the person's words; ask for what a "
            "required parameter needs when the words do not say it."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "template": {"type": "string", "description": "One template by name"},
                "params": {"type": "object", "description": "With template: draw it with these parameters"},
                "brand": {"type": "string", "description": "A brand file. Default: brand.json in the workspace, if any"},
            },
        },
    ),
    Tool(
        name="render_scene",
        title="3D scene",
        description=(
            "Render a 3D scene, written as JSON in metres, to video. One mechanism, two styles. "
            "style 'reference' (default): a plain clay blockout a video generator follows for the camera and the "
            "layout (1280x720, 24 fps, H.264, the shot's length in whole seconds, one camera move a shot, hard "
            "cuts between shots). style 'showcase': a product or explainer scene with real materials, a studio light with "
            "soft shadows on a dark floor, an exploded view and labels pinned to parts (1920x1080, 30 fps).\n"
            "SCENE: {style, size: [w, h], fps, duration (seconds), light: clay|studio|outdoor, hdri, background, "
            "floor: true|false|{kind: checker|studio|plain, color}, objects: [...], animate: "
            "[...], explode: {...}, labels: [...], camera: {...}}.\n"
            "OBJECTS: {id, kind, at: [x, z] on the ground or [x, y, z], rotation: [x, y, z] degrees (or yaw), "
            "scale, opacity, parent (a group's id), material, color, finish: {roughness, metalness, opacity, ...}, "
            "hero (its own flat colour in clay), facing (an id it turns to), path: {points: [[x, z], ...], from, "
            "to} to move along}. An object's origin is the centre of its base. Kinds: box, rounded_box "
            "(size [w, h, d]), sphere ([diameter]), cylinder, cone, capsule ([diameter, height]), torus, plane "
            "([w, d]); mannequin {height, pose, action: walk|run} (poses: stand, relax, t_pose, sit, crouch, "
            "point, wave, think, talk, reach); model {src: a GLB, STL, OBJ, 3MF or PLY file of the workspace, "
            "or asset: a CC0 prop of the tool's archive, units (STL and 3MF are mm, z up), up: y|z, fit: "
            "{height|width|length|max: metres}, place: base|file (file keeps an assembly's own coordinates), "
            "parts: {name: {material, color}}}; group (holds objects by their parent, fit applies to all).\n"
            "Materials: clay, plastic-matte, plastic-glossy, rubber, metal, metal-brushed, gold, glass, "
            "half-mirror, board, screen, light, xray, own (a model file's own).\n"
            "ANIMATE: [{target, prop: position|position.y|rotation|rotation.y|scale|opacity|material|pose, "
            "keys: [[seconds, value], ...], ease}]: a material key turns an object x-ray (a frosted shell in its own colour) or glass. "
            "EXPLODE: {target: a group or a model, distance (metres the farthest part moves), axis: y, from, to, "
            "stagger, fixed: first|last|centre, back: [from, to]}. LABELS (showcase): [{target: 'id' or "
            "'model/part', text, subtitle, side: right|left, from, to}], each the callout template's ring, line "
            "and badge in the brand (brand.json in the workspace, or the call's brand file).\n"
            "CAMERA: {rig, target (an id or [x, y, z]), start: {distance (metres, or \"auto\"), azimuth (0 in "
            "front, on +z), elevation or height, aim, mm (the lens on a 36 mm sensor), truck, pedestal, pan, "
            "tilt, roll}, end: {...the numbers that move}, ease, shake: handheld|shoulder|vehicle|impact} or "
            "{shots: [...] with from/to}. Rigs: static, dolly, push, pull, truck, pedestal, crane, pan, tilt, "
            "orbit, arc (may also come closer or rise), zoom, dolly_zoom, follow (lag), path (points), keys, free "
            "(combines moves). A rig makes one move: a shot that moves more is refused unless its rig is free.\n"
            "PASSES (at most six files a call): beauty, clay, depth (near is white), normal, id (lossless, with "
            "an .ids.json), pose (OpenPose skeletons of the mannequins), camera_path (from above). camera_json "
            "writes the camera of every frame; glb writes <name>.scene.glb, the scene with its moves for Blender "
            "(its lens is the first frame's). Every output lands only when all are made: a call that runs out of "
            "time writes nothing, so render fewer passes or a shorter scene. Run "
            "validate_scene first: it measures the scene and returns a contact sheet. Every file the scene "
            "names is resolved before the render, and the page reaches no network. A scene draws a million "
            "triangles at most, every object counted: a model shown twice counts twice."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "scene": {"type": "object", "description": "The scene as JSON (or give scene_path)"},
                "scene_path": {"type": "string", "description": "Or: a .json file of the scene. A model's "
                               "relative src is beside it."},
                "style": {"type": "string", "enum": ["reference", "showcase"],
                          "description": "Overrides the scene's style"},
                "passes": {"type": "array", "items": {"type": "string", "enum": [
                    "beauty", "clay", "depth", "normal", "id", "pose", "camera_path"]},
                    "description": "Default: clay for a reference, beauty for a showcase"},
                "camera_json": {"type": "boolean", "default": False},
                "glb": {"type": "boolean", "default": False},
                "brand": {"type": "string",
                          "description": "A brand file for the labels. Default: brand.json in the workspace, if any"},
                "output_path": {"type": "string", "description": "The clip's .mp4. With several passes each is "
                                "<name>.<pass>.mp4 beside it. REQUIRED. " + _OUTPUT_PLACE},
            },
            "required": ["output_path"],
        },
    ),
    Tool(
        name="validate_scene",
        description=(
            "Check a 3D scene before render_scene: every fault of its format at once, each object's real size "
            "and a model's part names, warnings (the subject lost or tiny in the frame, the camera inside an "
            "object, an object floating or two sunk into each other, a figure of an odd height, several camera "
            "moves fused in one shot, a move too fast for a video generator, a reference outside what most "
            "generators take), the shots with their seconds, and a contact sheet: six stills of the clip and the "
            "camera's path from above, shown inline to the user. Look at it, fix, then render."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "scene": {"type": "object", "description": "The scene as JSON (or give scene_path)"},
                "scene_path": {"type": "string", "description": "Or: a .json file of the scene"},
                "style": {"type": "string", "enum": ["reference", "showcase"]},
                "brand": {"type": "string",
                          "description": "A brand file for the labels. Default: brand.json in the workspace, if any"},
                "output_path": {"type": "string", "description": "The contact sheet's .png. Default: beside "
                                "scene_path as <name>.sheet.png. " + _OUTPUT_PLACE},
            },
        },
    ),
]


# ===================================================================
# MCP SERVER SETUP
# ===================================================================

mcp_server = Server("video-tools")

sse = SseServerTransport("/messages/")


@mcp_server.list_tools()
async def list_tools() -> list[Tool]:
    return TOOLS


# Each tool's handler as "module:function", imported on the tool's first call:
# librosa and cv2 are heavy imports.
HANDLERS = {
    "probe_media": "analysis:handle_probe_media",
    "analyze_video": "analysis:handle_analyze_video",
    "analyze_audio": "analysis:handle_analyze_audio",
    "sample_frames": "analysis:handle_sample_frames",
    "listen": "analysis:handle_listen",
    "align_audio": "analysis:handle_align_audio",
    "render_filmstrip": "analysis:handle_render_filmstrip",
    "create_composition": "project:handle_create_composition",
    "edit_composition": "project:handle_edit_composition",
    "validate_composition": "project:handle_validate_composition",
    "render_composition": "project:handle_render_composition",
    "render_frames": "project:handle_render_frames",
    "render_status": "project:handle_render_status",
    "cancel_render": "project:handle_cancel_render",
    "edit_video": "quickops:handle_edit_video",
    "track_object": "track:handle_track_object",
    "render_motion_clip": "motion:handle_render_motion_clip",
    "render_still": "motion:handle_render_still",
    "import_media": "ingest.importer:handle_import_media",
    "log_footage": "ingest.footage:handle_log_footage",
    "check_motion": "motion_engine.check:handle_check_motion",
    "list_motion_templates": "motion:handle_list_motion_templates",
    "render_scene": "motion_engine.scene_render:handle_render_scene",
    "validate_scene": "motion_engine.scene_render:handle_validate_scene",
}


def tool_handler(name: str):
    """The handler of a tool by its name, or None for a name no tool has."""
    target = HANDLERS.get(name)
    if target is None:
        return None
    module, function = target.split(":")
    return getattr(importlib.import_module(module), function)


def job_tools() -> frozenset[str]:
    """The tools whose waiting calls may go on as platform jobs: the
    manifest's ``server.jobs``, which the image carries."""
    try:
        manifest = json.loads((Path(__file__).parent / "manifest.json").read_text(encoding="utf-8"))
        return frozenset(manifest["server"].get("jobs") or ())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return frozenset()


# Each of them has a ``title``: the platform names its job by it, on the
# badge and in the chat's lines ("The job video render finished.").
JOB_TOOLS = job_tools()
#: The declaration's key in an answer's ``_meta``: the platform gives each
#: declared file its name.
OUTPUTS_KEY = "otodock/outputs"
# A call that failed answers an error; an edit that stopped ends with its
# stop line (``quickops.STOPPED``). A success may quote any words.
_FAILED = "Error:"


def _failed(name: str, content: list) -> bool:
    text = next((c.text for c in content if isinstance(c, TextContent)), "")
    if text.startswith(_FAILED):
        return True
    if name == "edit_video":
        import quickops
        return text.rstrip().rpartition("\n")[2] == quickops.STOPPED
    return False


@mcp_server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent] | CallToolResult:
    # A background job this call starts keeps the call's record. A waiting
    # call of a job tool hands its files to the platform: every call of one
    # but a background render (``background`` is a colour to a motion clip).
    background = name == "render_composition" and bool((arguments or {}).get("background"))
    handed = name in JOB_TOOLS and not background
    begin_call(handed=handed)
    handler = tool_handler(name)
    if not handler:
        return [TextContent(type="text", text=f"Unknown tool: {name}")]
    try:
        result = await handler(arguments)
        content = result if isinstance(result, list) else [TextContent(type="text", text=result)]
    except Exception as exc:
        logger.exception(f"Tool {name} failed")
        content = [TextContent(type="text", text=f"Error: {exc}")]
    except BaseException:
        # A cancel: nobody reads an answer, so no hidden copy is left.
        shared.discard_handed()
        raise
    if not handed:
        return content
    failed = _failed(name, content)
    try:
        files = shared.declared(failed=failed)
    except BaseException:
        shared.discard_handed()
        raise
    return CallToolResult(content=content, isError=failed,
                          _meta={OUTPUTS_KEY: files} if files else None)


# ===================================================================
# DUAL TRANSPORT ENDPOINTS — SSE (/sse) + Streamable HTTP (/mcp)
# ===================================================================


async def handle_sse(request):
    """SSE endpoint for Claude CLI and legacy MCP clients."""
    session_id = request.query_params.get("session_id", "")
    set_request_context(session_id, request.headers.get("authorization", ""))
    logger.info(f"SSE connection: session_id={session_id[:8] if session_id else '(none)'}...")
    async with sse.connect_sse(
        request.scope, request.receive, request._send,
    ) as streams:
        await mcp_server.run(
            streams[0], streams[1],
            mcp_server.create_initialization_options(),
        )


def mcp_asgi_app(session_manager: StreamableHTTPSessionManager):
    """Streamable HTTP ASGI app for Codex CLI and modern MCP clients."""
    async def app(scope, receive, send):
        if scope["type"] == "http":
            from starlette.requests import Request
            request = Request(scope, receive, send)
            session_id = request.query_params.get("session_id", "")
            set_request_context(session_id, request.headers.get("authorization", ""))
            logger.info(f"MCP request: session_id={session_id[:8] if session_id else '(none)'}...")
        await session_manager.handle_request(scope, receive, send)
    return app


async def handle_health(request):
    return JSONResponse({"status": "ok"})


async def handle_busy(request):
    """Whether a background render waits or runs: the platform keeps the
    tool awake while it says so (the manifest's ``busy_endpoint``)."""
    import jobs
    return JSONResponse({"busy": jobs.busy()})


def make_app() -> Starlette:
    """The tool's web app, with a session manager of its own: a manager
    runs once, so a second app (a test's) needs its own."""
    session_manager = StreamableHTTPSessionManager(app=mcp_server, stateless=True)

    @asynccontextmanager
    async def lifespan(app):
        import jobs
        async with session_manager.run():
            try:
                yield
            finally:
                # Before uvicorn passes the stop signal on: under the
                # entrypoint the server is not the container's first
                # process, and the signal ends it at once.
                await jobs.stop_all()

    return Starlette(
        routes=[
            Route("/sse", endpoint=handle_sse),
            Mount("/messages/", app=sse.handle_post_message),
            Mount("/mcp", app=mcp_asgi_app(session_manager)),
            Route("/health", endpoint=handle_health),
            Route("/busy", endpoint=handle_busy),
        ],
        lifespan=lifespan,
    )


starlette_app = make_app()

if __name__ == "__main__":
    fix_write_root()
    fonts_mod.use_fontconfig()
    logger.info(f"Video-Tools MCP starting on port {MCP_PORT}")
    # A connection still open after 3 s of a stop is closed, so the jobs'
    # records and reports are written inside docker's 10 s.
    uvicorn.run(starlette_app, host="0.0.0.0", port=MCP_PORT, log_level="info", timeout_graceful_shutdown=3)
