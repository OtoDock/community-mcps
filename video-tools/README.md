# Video Tools

Agent-driven video editing for OtoDock. The agent authors a declarative
composition file (`<name>.vproj.json`). It holds clips, transitions,
overlays, music with ducking, word-level animated captions and color grades.
This MCP compiles it to an FFmpeg filtergraph and renders web-safe MP4.

| Field | Value |
|-------|-------|
| Upstream project | [OtoDock](https://github.com/OtoDock/community-mcps/tree/main/video-tools) |
| Icon | the OtoDock mark (OtoDock wrote this MCP) |

## Tools

| Tool | What |
|---|---|
| `probe_media` | Container and stream facts for any media file, with its colour tags |
| `analyze_video` | Shot detection and a labeled contact sheet, cached in a file beside the source |
| `analyze_audio` | BPM and beat grid, energy, silences, LUFS and a waveform image |
| `sample_frames` | Frames from a source file at timestamps, as one grid image |
| `track_object` | Follows a boxed subject through a shot and gives keyframes an overlay can follow |
| `align_audio` | Offset between two recordings of one event, with the placement checked |
| `create_composition` | Starts a composition file, empty, from a full timeline or from a JSON file |
| `edit_composition` | Changes a composition with a list of operations |
| `validate_composition` | Checks a composition and prints its timeline and its expected render time |
| `render_composition` | Renders a fast preview or the final video, in the call or in the background |
| `render_status` | How far a render is, by its job or its output file, and its report |
| `cancel_render` | Stops a background render |
| `render_filmstrip` | One small picture of a clip's frames, for a timeline's thumbnails |
| `render_frames` | Frames from the composition: the visual QC loop |
| `render_motion_clip` | HTML and CSS animation rendered to MP4, WebM with alpha, GIF or WebP |
| `render_still` | HTML and CSS rendered to one PNG or JPEG: thumbnails, cards and collages |
| `edit_video` | One-shot ops on one file: trim, crop, reframe, blur, speed, audio, subtitles, GIF |

`render_frames`, `sample_frames` and `analyze_video` can also save their
picture to an `output_path`.

**`render_composition`** runs the final render's loudnorm in `auto`,
`linear` or `dynamic` mode. The result reports which mode ran and the
loudness measured on the encoded file. When the encoded audio passes the
true-peak ceiling, the final turns it down once and says so. A render
writes beside its output under a hidden name. It takes the output's name
only when it succeeded.

**Background renders.** With `background=true` the call checks the
composition and starts the render. It answers at once with the time the
render expects to take. `render_status` gives the render's progress by step
and its report. A render's record lasts a week in the tool's own volume,
through its sleeps, restarts and updates.

A final render, and any background render, writes `<name>.render.json`
beside its output. A render in the call stops when its call is cancelled
before its file lands. While a render runs, OtoDock keeps the tool awake
for up to an hour. A render alone uses the tool's whole memory budget. Two
renders run at once only when they fit in it together, otherwise the second
waits.

**`edit_video`** tags its re-encoded outputs Rec.709. HLG/PQ sources pass
through untouched.

## Design

- **Separate Docker container.** It mirrors file-tools, with a per-session
  JWT through proxy callbacks and a loopback-only port. Every path goes
  through the proxy's `resolve-path` hook for the calling session, even one
  in the container's own form. A write is judged as a write. The `/agents`
  volume is the only file transport.
- **State.** Project state lives in the workspace. The tool's own records,
  its render jobs and its speed history, live in a volume of its own.
- **The model never watches video.** Deterministic analysis (PySceneDetect,
  librosa beat tracking, EBU R128) turns media into timestamped structure.
  Beat-syncing is arithmetic against the grid. QC is rendered frames.
- **Captions** consume word-timestamped transcript JSON (or SRT/ASS) and
  burn styled ASS via libass. The styles are karaoke word-fill, one-word
  pop, broadcast clean and minimal boxed. Captions use a shipped family
  (Inter, Roboto, Comfortaa, Montserrat, Noto, …) or any `.ttf`/`.otf` from
  the workspace.
- **Audio that stays in sync.** The sweetening chain (denoise, EQ,
  compression, de-ess, leveller) is latency-neutral. The denoisers' 10/25 ms
  processing delay is compensated inside it. Per-clip gain automation and
  fades shape levels without splitting clips. Loudness normalization is
  explicit:
  - `auto` reports (and warns) when ffmpeg's two-pass loudnorm fell back to
    its dynamic compressor.
  - `linear` applies one static gain plus a true-peak limiter and keeps the
    mix's dynamics.
- **Looks** are recipe-generated `.cube` LUTs owned by this repo. They are
  baked at image build, and nothing third-party is redistributed. User
  `.cube` files work by path, chain in order, and take a per-LUT strength.
- **Colour-managed timeline.** The timeline is Rec.709/limited:
  - Sources declare their colorimetry (`color.input`).
  - HLG and PQ (HDR10) footage converts with built-in presets
    (`color.convert: "hlg->rec709"` / `"pq->rec709"`), and needs no
    technical LUT.
  - Renders carry a truthful VUI + `colr`.

  `probe_media` tells you what a file carries and which preset it needs.
- Output defaults to H.264/AAC MP4 with `+faststart`. It plays inline in the
  dashboard with zero re-transcoding.

## Development

```
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt pytest
.venv/bin/python -m pytest __tests__ -q
```

Execution tests need an `ffmpeg`/`ffprobe` on PATH (or `FFMPEG_PATH`/
`FFPROBE_PATH`). They synthesize their own media. Lockfile changes:
`uv pip compile requirements.in -o requirements.txt`.
