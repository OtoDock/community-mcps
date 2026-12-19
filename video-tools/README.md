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
| `listen` | Lets the chat's model hear up to a minute of a file, with frames, when it takes in sound |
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
| `list_motion_templates` | The motion templates' parameters, with one picture of them all in the brand's colours |
| `check_motion` | Checks a motion clip or its page: a frozen stretch, a plain first frame, text too short to read, outside the safe areas or of low contrast, a missing font |
| `edit_video` | One-shot ops on one file: trim, crop, reframe, blur, speed, audio, subtitles, GIF, a person's cut-out |
| `import_media` | Brings a link into the workspace: a direct media link, or a public post on a site (through yt-dlp). `conform` makes an edit intermediate |
| `log_footage` | Writes a folder of footage down: each clip's shots, loudness and likely speech, with one contact sheet |
| `render_scene` | A 3D scene written as JSON, rendered to video. A reference is a clay blockout for an AI video model. A showcase is a product shot with materials, an exploded view and labels pinned to parts. Also depth, normals, object ids, poses, the camera of every frame and a `.glb` |
| `validate_scene` | Checks a 3D scene, gives each object's real size, and shows a contact sheet before the render |

`render_frames`, `sample_frames` and `analyze_video` can also save their
picture to an `output_path`.

**`render_composition`** runs the final render's loudnorm in `auto`,
`linear` or `dynamic` mode. The result reports which mode ran and the
loudness measured on the encoded file. When the encoded audio passes the
true-peak ceiling, the final turns it down once and says so. A render
writes beside its output under a hidden name. It takes the output's name
only when it succeeded.

**Long calls.** A render, an edit, a motion clip, a 3D scene, an import or
a footage log waits for its result in one call. After 150 seconds such a
call goes on as a job, and the chat is free again. The result comes to the
chat by itself, and its files take their names then. Stopping the job stops
the work, and no file of it is left.

**Background renders.** With `background=true` the call checks the
composition and starts the render. It answers at once with the time the
render expects to take. `render_status` gives the render's progress by step
and its report. A render's record lasts a week in the tool's own volume,
through its sleeps, restarts and updates.

A final render, and any background render, writes `<name>.render.json`
beside its output. A render in the call stops when its call is cancelled
before its file lands. While a background render waits or runs, OtoDock
keeps the tool awake for up to an hour. A render alone uses the tool's whole
memory budget. Two renders run at once only when they fit in it together,
otherwise the second waits.

**`edit_video`** tags its re-encoded outputs Rec.709. HLG/PQ sources pass
through untouched.

**`edit_video` `cut_out`** cuts a person out of footage that has no green
screen. Its output is a gray matte video, which an overlay clip uses as its
mask. On request it also writes the picture with an alpha channel as VP9
WebM. A default install writes that file for frames up to 4K.

A model reads every frame, so `cut_out` is slow: about 0.4 seconds a 1080p
frame on a slow CPU. It suits one person against a plain or moderate
background. Footage shot on a green screen is keyed with `chromakey`, which
is exact and fast.

**A split screen** shows 2 to 6 clips at once, as a full-frame shot of the edit or
over footage. It has presets for grids, strips, bands, bento layouts, an L shape and
picture in picture, on 9:16 and 16:9. Left out, the layout follows the clips'
shapes.

Each cell of a split arrives and leaves by a flash, a slide, a fade or nothing, in
turn. Its gaps, border, corners and background are set, with the brand's colours by
default. `validate_composition` says when a cell is too small, crops its clip hard
or cuts a face.

## Design

- **Separate Docker container.** It runs with a per-session
  JWT through proxy callbacks and a loopback-only port. Every path goes
  through the proxy's `resolve-path` hook for the calling session, even one
  in the container's own form. A write is judged as a write. The `/agents`
  volume is the only file transport.
- **State.** Project state lives in the workspace. The tool's own records,
  its render jobs and its speed history, live in a volume of its own. So do
  the newer copies of yt-dlp it installs for `import_media`.
- **The model never watches video.** Deterministic analysis (PySceneDetect,
  librosa beat tracking, EBU R128) turns media into timestamped structure.
  Beat-syncing is arithmetic against the grid. QC is rendered frames.
- **Captions** consume word-timestamped transcript JSON (or SRT/ASS) and
  burn styled ASS via libass. The styles are karaoke word-fill, one-word
  pop, broadcast clean and minimal boxed.
- **Fonts.** Twenty families ship, one for each job of video text, nine
  with Greek. Captions and motion pages use the same files. Any other Google
  Fonts family works by its name: the tool fetches it once, before the
  render. A font file from the workspace works too.
- **Audio that stays in sync.** The sweetening chain (denoise, EQ,
  compression, de-ess, leveller) is latency-neutral. The denoisers' 10/25 ms
  processing delay is compensated inside it. Per-clip gain automation and
  fades shape levels without splitting clips. Loudness normalization is
  explicit:
  - `auto` reports (and warns) when ffmpeg's two-pass loudnorm fell back to
    its dynamic compressor.
  - `linear` applies one static gain plus a true-peak limiter and keeps the
    mix's dynamics.
- **DJ moves at a cut.** A clip's `audio_transition` moves the sound into
  it from the clip before, as a DJ moves between records. It is a filter
  swap, a rewind, a power-down or an echo on the beat. It lands on the
  clip's beat grid. Each clip's sound is made once with its move and kept.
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
