# Video Editing (video-tools)

You edit video by writing a **composition** — a declarative timeline file
(`<name>.vproj.json`) that video-tools compiles and renders with FFmpeg. You
never watch video: you read **structured analysis** (shots, beat grids,
transcripts, loudness) and you look at **rendered frames**. The human does
the final full-speed watch.

## The workflow (always in this order)

0. **A project file for a big video.** A video of more than a few clips,
   or one that will take more than one round, gets a project file beside
   its composition (`<name>.project.md`): the sources and what each holds,
   the delivery (size, length, platform), the person's asks round by round,
   the decisions and why, and what comes next. Pin it to the chat's Dock
   with `pin_file` when you have it, and update it at the end of every
   round. After a compaction, read it before anything else: it is what the
   chat remembers.
1. **Analyze every source once.**
   - `analyze_video` on each footage file → shot list + contact sheet. This
     is your visual index; refer to shots by timestamp from here on.
   - `analyze_audio` on the music track → BPM + the full **beat grid**
     (timestamps in `<stem>.analysis.json`), energy curve, loudness.
   - `probe_media` for quick facts; `sample_frames` to see exact moments
     before choosing in/out points.
   - Analysis is cached in sidecars — re-runs are free across sessions.
2. **Plan on paper, in timestamps.** Pick shots, decide the cut rhythm, and
   for music-driven edits snap EVERY cut to a beat: cut points = beat-grid
   arithmetic, not feel. Chorus/drop sections (energy curve) get the fastest
   cutting and the strongest shots.
3. **Compose.** `create_composition` → `edit_composition` with clips,
   transitions, overlays, music, captions. Edit the project ONLY through
   `edit_composition` — NEVER write the `.vproj.json` with a file tool: on
   satellite installs a hand-written file can silently miss the render until
   the turn ends, and you render a stale timeline without knowing it.
4. **Preview render.** `render_composition` mode=preview (fast, small).
   Use `range=[a,b]` to iterate on one section without re-rendering all.
5. **Look at it.** `render_frames` at: ±0.2s around every transition, each
   caption's midpoint, overlay in/out moments, and 2–3 random spots. Check
   framing, caption legibility, overlay position, grade consistency. Fix →
   re-preview → re-check. Do not skip this loop.
6. **Final render.** mode=final (high quality + two-pass loudness
   normalization). Show the user with `display_video` (it plays inline —
   the output is web-safe, no re-transcode).

## The files it reads

The tool reads these kinds of file, and answers any other kind with one
sentence: "The tool does not read this kind of file: <name>."

- Video: MP4, MOV, M4V and 3GP, MKV and WebM, AVI, MPEG-TS and M2TS, MPEG
  program streams (MPG and VOB), FLV, WMV, MXF, Ogg video, DV, and raw
  H.264 and H.265 streams.
- Audio: MP3, WAV and Wave64, AIFF, FLAC, AAC, M4A, AC-3 and E-AC-3, CAF,
  AMR, Ogg and Opus, and WMA.
- Pictures: PNG and animated PNG, JPEG, WebP, BMP, TIFF, GIF, JPEG XL,
  OpenEXR, DPX, QOI, and PAM, PGM and PPM.

Convert any other kind first, such as TGA, SVG, PSD, DTS, WavPack, Y4M or
IVF. A playlist or a list of other files (HLS, DASH, concat) is never read.

## Editing taste (defaults that read as professional)

- **Cuts beat transitions.** Most joins should be hard cuts. Use a
  transition to mark a real change (scene, chapter, mood) — typically
  `fade`/`dissolve` 0.3–0.6s. Showy wipes (`circleopen`, `slideleft`,
  `pixelize`) are for high-energy short-form, sparingly.
- **Wow presets** (`whip_pan`, `zoom_punch`, `flash_cut`, `glitch`,
  `spin`, `shake`) style the frames around a HARD CUT — the cut stays a
  cut and the timeline doesn't shorten. Rules: land them ON a beat
  (ideally a drop), 0.2–0.4s duration, at most one every few cuts — a
  reel where every cut whips reads amateur. **First picks for social:
  `glitch` and `shake`** (verified on real footage — the RGB
  glitch pop and the impact drop). `flash_cut`/`zoom_punch` dip to BLACK
  by default; add `"flash": "white"` on the transition for the classic
  white pop. Match energy: whip presets/spin for camera-motion joins,
  zoom_punch/shake for impact moments, flash_cut for reveals, glitch for
  tech/gaming content.
- **Premium motion presets**: `whip_left`/`whip_right` (overlap like an
  xfade) are a true camera whip — the two shots form one continuous
  STRIP: the frame rushes left (or right) and the next shot slides in
  attached on that side, seam feathered into a blur band (never a hard
  line), speed and directional blur both riding a slow-fast-slow ramp.
  Strongest when the outgoing shot already pans that way.
  `zoom_out`/`zoom_in` (hard-cut core) are the Kolder zoom — ONE
  continuous motion across the cut: `zoom_in` accelerates INTO the
  outgoing frame, then the next shot arrives pulled-out through its
  MIRRORED tile (revealed edges are reflections, never black) and keeps
  pushing in to rest; `zoom_out` is the exact reverse (pull back through
  mirrors, arrive magnified, settle out). Mirror-tiled clips cost ~4×
  render pixels — keep those clips short.
  **Zoom presets need DIFFERENT scenes on the two sides.** Between two
  shots of the same scene (same subject at two distances) the arriving
  magnified frame looks like the shot you just left — the viewer reads a
  jump cut backward in time. For a same-scene jump (close → wide of the
  same subject) hide the cut with a whip (`whip_pan`/`whip_left`) or
  `glitch` — hiding jump cuts is what whips are for. `luma_wipe` (overlap) reveals
  the next scene through the brightest shapes of the outgoing frame — an
  organic, mask-like reveal with no mask asset; end the outgoing shot on
  a clear bright subject (sky, wake, window) for the "grows out of the
  object" effect. `defocus` (overlap) is a focus pull between two shots:
  the outgoing one blurs out as the next comes into focus, 0.6–1.5s, for a
  calm change of place or a dream-like beat.
- **Every transition takes a `duration`** — pacing is the knob: social =
  fast (0.2–0.4s presets), filmic = slow (`dissolve` or `fadeblack`/
  `fadewhite` at 1.5–3s reads as cinema; `fade` IS the standard
  crossfade). A 2s `whip_left` becomes a dreamy drift — legal, but know
  why you're doing it.
- **Short-form pacing:** 1080x1920, clips 1.5–3s between cuts, first 2s must
  hook (start mid-action, caption on screen from t=0).
- **Landscape footage → vertical:** run `edit_video` with
  `smart_reframe {aspect: "9:16"}` FIRST (face detection picks a stable
  per-shot crop that follows the subject), then compose from the reframed
  file. A plain center crop beheads off-center subjects.
- **When the subject has no face** (boats, cars, animals, products),
  smart_reframe falls back to a center crop — its result note says which
  shots were subject-tracked. Do NOT accept the fallback blind: give it
  the subject instead — `smart_reframe {aspect: "9:16", track_box:
  [x, y, w, h]}` tracks that box and the crop FOLLOWS it for the WHOLE
  clip (tracking runs backward AND forward from wherever you drew the
  box, so draw it where the subject is clearest). The window uses a
  deadzone glide: still while the subject is near center, accelerating
  as it drifts, and the subject is guaranteed never to leave the frame.
  `smoothness` 0–1 (default 0.7) trades calm cinematic motion against
  responsiveness — lower it for erratic subjects. Box coordinates are
  SOURCE pixels at `track_start` (default 0): probe_media for
  dimensions, sample_frames to eyeball the position. Track one shot at
  a time — a cut loses the target (the note says where). Re-check with
  render_frames after.
- **Music first:** place the track, read its beat grid, then cut picture to
  it. Duck music under speech with `duck: true` on the music clip.
- **Levels:** speech-led videos target the default −14 LUFS master; music
  beds sit −6 to −12 dB under (set `gain_db` on the music clip). Final
  renders normalize automatically — set `audio_master.loudnorm.target_lufs`
  to −16 for calmer platforms (YouTube) and keep −14 for short-form.
- **Read the loudnorm line of every final render.** ffmpeg's two-pass
  loudnorm has two personalities: a static gain (`linear`) when that gain
  keeps the true peak under `true_peak` and the mix's LRA is within
  `lra`, otherwise a silent switch to a `dynamic` program compressor that
  reshapes the mix (measured on a real short: the quiet music intro came
  up 11 dB and LRA fell from 6.3 to 3.5 — three rounds of "the music is
  too loud" notes were the master chain, not the mix). The result
  reports `loudnorm auto → linear|dynamic` plus the loudness, true peak
  and LRA measured on the encoded file, and warns on the dynamic
  fallback. When it does, set `audio_master.loudnorm.mode: "linear"`
  (one static gain + a true-peak limiter, dynamics untouched — the
  mastering default for music and mixed programmes) or widen `lra`.
  `mode: "dynamic"` asks for the leveller on purpose (raw interview
  audio you have not otherwise treated). A constant-level source (LRA
  0.0) always trips the dynamic branch in auto mode — use `linear`.
- **True peak after the codec.** The ceiling is met on the PCM bus, and
  AAC can pass it. A final measures its encoded audio and, when it passed
  the ceiling, encodes it once more turned down by the excess; the answer
  says so in a warning. Set `true_peak` to the ceiling you deliver to and
  read the delivered line.
- **Gain automation and fades, no splitting.** `gain_keyframes: [{t: 0,
  gain_db: -6}, {t: 12, gain_db: -18}, {t: 14, gain_db: -18}, {t: 40,
  gain_db: -6}]` on a music (or base) clip dips and returns in one clip
  — clip-local seconds, absolute dB, linear between points, held outside;
  it replaces `gain_db`. Steps are per audio frame (~21 ms), so splice
  edges (20–50 ms) use `fade_in`/`fade_out` on audio clips and
  `audio_fade_in`/`audio_fade_out` on base clips, which are per-sample.
- **Second recorder or two cameras:** `align_audio {ref, target}` returns
  the offset (target_time = ref_time + offset) with a confidence and the
  two recipes — target `in = ref.in + offset` when both clips share a
  start, or `start = ref.start − offset` for an audio/overlay clip. The
  searched range is bounded by the files themselves (a 13 s clip against
  a 50 s recording searches −13 … +50 s) and printed; the result also
  states the implied placement, the overlap, whether the two loudness
  envelopes agree inside it, and the runner-up candidates — cross-check
  against timecode when a camera has it. A result marked IMPLAUSIBLE is
  not an offset: raise `max_offset`, align a shorter excerpt around the
  shared event, or check that both files contain it. One long recording
  spanning several clips: align each clip separately (each is a
  different offset), or align one well and propagate by timecode delta.

## Audio sweetening (make camera audio sound produced)

- Per-clip chain on base/audio media clips, fixed order
  denoise → eq → compress → deess → level:
  `audio: {"denoise": "voice", "eq": {"preset": "voice"},
  "compress": true, "deess": true}` is the interview/VO recipe.
- `denoise: "voice"` (neural, speech only — strongest on voice, eats
  music) vs `true` (broadband spectral, safe everywhere; tune
  `{strength, floor_db}` for hiss level). Never denoise a clean studio
  track — it can only cost air.
- **Never flat-denoise a camera track when a voice comes through room
  speakers** (an agent answering on a smart speaker, a phone on
  loudspeaker, a TV): the voice model hears a distant reverberant voice
  as noise and pulls it 5–6 dB down with its timbre. Blend instead —
  `denoise: 0.4` runs the voice model at 40 % wet against the dry
  signal (0–1; `{"mode": "voice", "mix": 0.4}` is the long form) —
  and keep the full model for the close-mic presenter clip only.
- **The chain is latency-neutral.** The denoisers delay the signal
  (rnnoise 10 ms, broadband 25 ms) and the limiter 5 ms; every chain
  compensates that internally, so enhanced or sweetened audio stays in
  sync with its picture and needs no re-alignment (until 0.4.3 the
  voice chain shipped 15 ms late — a sync bug for every unaligned VO).
- **Uneven speech — `level`.** A compressor barely narrows a 12 dB
  phrase-to-phrase swing; `level: true` is a leveller (dynaudnorm in
  RMS-target mode) that rides gain across the take. It levels changes
  slower than its window: the 4.2 s default handles sentence-scale
  drift (a presenter turning away, a mic moving); for phrase-to-phrase
  swings inside a sentence set `{"window": 2}` (a 12 dB swing measured
  down to 4 dB), at the cost of more audible gain riding. It lifts room
  tone between phrases too, so denoise first (the fixed order does).
  Options: `window` (s), `max_gain_db` (28), `target_db` (−6 dBFS RMS).
- EQ presets: voice (rumble cut + presence + air), music (gentle smile),
  bright, warm, telephone (stylistic band-limit). Or explicit
  `bands: [{f, gain_db, q}]` — same restraint as color: ±2–3 dB moves.
- `compress: true` is voice-tuned (−18 dB, 3:1). Music beds want gentler:
  `{threshold_db: -14, ratio: 2}`.
- Master bus: `audio_master.eq/compress` for glue, and
  `limiter: {ceiling_db: -1}` as the true-peak safety whenever you set
  `loudnorm: false` (loudnorm already limits when on).
- One-shot cleanup without a composition: `edit_video` op
  `enhance_audio {preset: voice|music}` — denoise + EQ + compression +
  de-ess + limiter in one pass (override stages, e.g. `denoise: false`,
  `denoise: 0.4`, `level: true`). Output is 48 kHz and in sync with the
  input.

## Stabilization (handheld & drone)

- `stabilize: true` on a media clip (or the `edit_video` op
  `stabilize {strength}`) removes camera shake via two-pass motion
  analysis. Presets `strength: low|medium|high` (default medium) — higher
  smooths the camera path harder but zooms in more (border compensation).
  Fine-tune with `smoothing` (frames of path averaging) and `zoom`
  (extra %).
- Stabilize handheld walking shots, windy drone footage, vehicle mounts.
  Do NOT stabilize gimbal/tripod/static shots — nothing to fix, and the
  zoom-in costs composition.
- The motion analysis is cached next to the source: the first render pays
  for it once; previews, frame checks, and the final all reuse it.
- QC with render_frames near the clip's edges: very strong shake can leave
  border artifacts — raise `zoom` a touch or drop a strength level.

## Real slow motion

- `speed` goes down to 0.1. Below ~0.5 on ordinary footage, ask for frame
  synthesis: `"speed": 0.25, "interpolate": "flow"` (motion-compensated —
  the cinematic look) or `"blend"` (fast preview-grade, motion-smear).
  Without it frames duplicate and the motion judders — the validator
  warns when the source fps can't cover a slowdown.
- **High-fps sources are the real answer**: 60 fps covers 0.5×, 120 fps
  covers 0.25× natively — perfect slow motion with zero synthesis
  (video-tools retimes native frames automatically and tells you).
  Shoot 60/120 whenever slow motion is planned.
- `flow` pre-renders the slowed span once (minutes for long spans) and
  caches it — previews, frame checks, and the final reuse it. Tell the
  user before the first flow render of a long clip.
- Extreme slow-mo audio is a droning smear: `mute: true` the clip and lay
  music/SFX instead. Combined with `stabilize`, stabilization is applied
  before synthesis (the right order) automatically.
- **Motion blur** (`motion_blur: true | 0–1` on a clip, or the
  `edit_video` op): temporal frame stacking for the cinematic
  shutter-drag look. It needs frames that differ — strongest on high-fps
  sources and flow-interpolated slow motion; pair `interpolate: "flow"`
  + `motion_blur` for buttery action slow-mo.

## Speed ramps (the Kolder move)

- `speed_ramp: {"from": 1.0, "to": 0.25, "curve": "ease_out"}` on a base
  clip: realtime into the action, easing down into slow motion right at
  the peak moment. Reverse (`from` slow, `to` fast) accelerates OUT of a
  moment. It replaces `speed` — never set both.
- A curve with several speeds takes points: `speed_ramp: {"points": [[0,
  1.0], [1.2, 0.25], [2.0, 0.25], [2.6, 1.5]]}`, each `[t, speed]` with t
  in source seconds from the clip's `in`. Realtime, a slow hold on the hit,
  then a fast exit.
- The full recipe: `speed_ramp` + `interpolate: "flow"` + `motion_blur:
  0.4` + `mute: true` with music over it. Ramped audio steps through
  tempo changes segment by segment — always mute below ~0.5×.
- How it works (and what that means for you): the ramp compiles to 6
  constant-speed segments over the source span (a ramp of points to 6 to
  24). Curves are sampled in SOURCE time, so the slow end occupies most of
  the output. A transition on a ramped clip only has the edge segment to
  play in — the validator checks the room, but keep transitions into
  ramps short (0.2–0.4 s) regardless.
- Not combinable with `transform.keyframes` (Ken Burns) or `color.match`
  on the same clip — segmentation would restart both. Match or grade the
  file first via `edit_video`, then ramp the result.
- `edit_video` also has a one-shot `speed_ramp {from, to, curve}` for the
  whole file — quick previews of a ramp feel; it duplicates frames on the
  slow end, so the composition path is the deliverable one.

## Color (restraint wins)

- **Know your source first.** `probe_media` prints each file's colour
  tags with an HLG / PQ / SDR verdict and whether the container declares
  them. Camera HLG (Sony, Panasonic, phones shooting "HDR") on a normal
  timeline looks flat, dark and desaturated until it is converted: put
  `color: {"convert": "hlg->rec709"}` on that clip (`"pq->rec709"` for
  PQ / HDR10 files — probe_media names the one you need) — the built-in
  conversion anchors HDR reference white (203 nits) near SDR white with a
  soft highlight roll-off; no technical LUT needed, and any look goes on
  top. `edit_video` never tone-maps: trim or crop an HDR file first if you
  like (it stays HDR), then convert in the composition.
  A file the camera left untagged or mistagged: declare it with
  `color.input {matrix, primaries, transfer, range}` (`"hlg"`, `"pq"`,
  `"rec709"`, `"rec2020"`, `"601"`, `"full"`/`"limited"` are accepted
  names). If you DO have the maker's technical LUT, chain it first —
  `lut: ["sony-hlg-709.cube", "filmic"]` with `input` declaring the
  source. The timeline is always Rec.709, so the output is tagged right
  either way. Never combine `convert` with `match` on one clip (render the
  converted clip first, then match the result).
- Prefer a built-in look over hand grading: `color: {"lut": "clean-punch"}`
  per clip or on `project.color` for the whole video. Looks: teal-orange,
  filmic, clean-punch, bw-classic, warm-golden, cool-matte, vivid,
  faded-retro. User `.cube` LUTs work by path.
- **LUT chains and strength.** `lut` takes a list applied in order, and
  each entry may carry its own strength — `{"lut": "teal-orange",
  "strength": 0.6}` is the standard "LUT intensity" — while
  `color.strength` mixes the whole creative grade against the ungraded
  clip (0.6–0.8 is where most pro grades sit; 1.0 is the raw look).
  Technical steps (`input`, `convert`, `match`) never mix.
- **Sharpening belongs in the grade**: `clarity` 0–1 (contrast-adaptive,
  no halos — the first choice, 0.3–0.5) and `sharpness` 0–1 (classic
  unsharp, 0.2–0.4; halos above 0.6). Both run after the LUTs at the
  render resolution — judge them on a `mode: final` render of a short
  `range`, not on the 540p preview where the radius reads differently.
  The finishing `sharpen` knob is the older control: don't stack both.
- Hand adjustments: one or two moves, small values (saturation 1.05–1.15,
  contrast 1.03–1.10, exposure ±0.3 EV). Same restraint rules as photo
  editing: subtle moves compound; maxed sliders read amateur.
- Grade consistency across cuts matters more than any single clip looking
  great — same look on every clip of a scene.
- **Filmic finishing** (clip or project-wide): `vignette`, `grain`,
  `sharpen` — each `true`, a 0–1 strength, or `{strength|amount}`. Grain
  0.2–0.4 + a subtle vignette sells "shot on film"; project-wide beats
  per-clip for consistency. `project.letterbox: "2.39"` draws cinemascope
  bars over the frame (captions sit on the bars) — keep subjects inside
  the band, and pair it with `filmic`/grain for the cinematic package.
- **Shot matching (`color.match`)**: when two sources don't sit together
  (drone vs camera, different takes, an AI-generated bridge), grade the
  odd one to a reference frame from the good one:
  `color: {"match": {"ref": "/workspace/camera.mp4@11.8"}}` — then put any
  creative look ON TOP (match normalizes first). `strength: 0.7` for a
  partial pull.
- **AI-bridge joins**: keep the cuts HARD and ramp-match the bridge to
  both neighbors: `color: {"match": {"ramp_from": "clipA.mp4@11.9",
  "ramp_to": "clipB.mp4@0.1"}}` — the bridge starts graded like A's last
  frame and ends graded like B's first, dissolving between the two grades
  of the same footage. Invisible; never hide a color mismatch with a
  crossfade. Sample refs at the junction frames (similar content is what
  makes the match exact).

## Captions (short-form's most important element)

- Pipeline: transcribe the SOURCE with the transcribe MCP (word-level
  timestamps land in `<stem>.transcript.json`) → set
  `captions: {"source": "<stem>.transcript.json", "preset": …}`.
  Caption times must match the FINAL timeline: if the speech clip starts at
  0 on your timeline and you trimmed the source from 12.4s, transcribe the
  trimmed/rendered cut instead — or pass `offset` to shift.
- Presets: `karaoke` (word fill — the TikTok default), `word-pop` (one big
  word at a time — hook sections), `clean` (broadcast), `minimal` (boxed,
  unobtrusive). `highlight_color` takes a brand hex; `uppercase: true` for
  the aggressive style.
- **Fonts.** `font` names a family shipped in the image — Inter (the
  presets' default), Roboto, Comfortaa, Montserrat, Liberation Sans,
  DejaVu Sans, Noto Sans, JetBrains Mono — or `font_file` points at a
  `.ttf`/`.otf` in the workspace (the family the file declares is used;
  a brand font is a one-liner, no HTML overlay needed). `bold` (default
  true) and `italic` pick the face. validate_composition warns when a
  named family is not installed — libass would substitute silently.
- Always `render_frames` on 2–3 caption moments: check size, margin
  collisions, and that the highlight lands on the spoken word.

## Composition mental model

- ONE base `video` track: clips are **sequential** — order is position, no
  gaps. `transition_in` on a clip overlaps it into the previous one (the
  timeline shortens by the transition duration; validate_composition prints
  the computed timeline).
- `overlay` tracks: explicit `start`, natural size, `pos` = center offset
  in project pixels, PNG/WebM alpha honored, `fade_in`/`fade_out` are alpha
  fades. Use for logos, screenshots, lower-third images, motion clips.
- `audio` tracks: explicit `start`, `gain_db`, fades. `duck` sidechains a
  clip under everything not ducked — base-track speech AND other audio
  clips, so a music bed dips under a separate voice-over clip too.
- Stills (`image`) and solid fills (`fill: "#0a0a12"`) are first-class base
  clips — title cards, background beds.

## Motion tracking (callouts, follow crops, privacy blur)

- **Tracked callout/label**: `track_object {path, box, start?, end?}`
  returns smoothed `transform.keyframes` — paste them onto an overlay
  (motion-graphics label from render_motion_clip, an arrow PNG, a
  highlight box) whose `start` matches the tracked span, and it follows
  the subject. `pos` values are source-pixel offsets from the frame
  center: scale them by canvas_width/source_width when the project canvas
  differs, and ADD a constant offset (e.g. [0, -120]) to hover the label
  above the subject instead of covering it.
- Getting the box: probe_media for the source dimensions, sample_frames
  near the start time, estimate [x, y, w, h] in source pixels. A tight
  box on a distinct subject tracks best; track WITHIN one shot.
- `smoothing` 0–1: 0.5 default; 0.8+ for cinematic drifting labels; low
  values track snappy subjects closely.
- **Privacy blur**: `edit_video` `blur_faces {start?, end?, pixelate?}`
  (detects every frame, ±3-frame smoothing so faces never flash through)
  and `blur_region {box, start?, end?}` (tracked patch — license plates,
  logos, bystanders' screens). Gaussian by default; `pixelate: true` for
  the deliberate mosaic look.
- Tracking walks every frame — expect roughly real-time speed. If the
  result says the target was lost mid-span (occlusion, cut, subject
  exiting), re-run from just after that time with a fresh box.

## Movement (Ken Burns) and keying

- **Every still image on the base track should move.** A static photo reads
  as a slideshow; a slow push-in reads as a film:
  `transform.keyframes: [{t: 0, scale: 1.0, pos: [0,0]},
  {t: <clip end>, scale: 1.08, pos: [20, -10]}]`. Keep it subtle
  (scale 1.05–1.3 over the whole clip); alternate push-in / pull-back /
  lateral drift between consecutive stills. Works on video clips too
  (slow zoom toward the subject for emphasis).
- Overlays animate **position** the same way (fly-ins:
  keyframes from off-canvas pos to the resting pos) — though for anything
  beyond a straight slide, build the animation in `render_motion_clip`
  instead (easing curves live there).
- Green-screen: `effects: [{type: chromakey, color: "#00FF00",
  similarity: 0.1}, {type: despill}]` on an overlay clip. Shape cutouts:
  `mask: {image: gray.png}` (white shows, black hides).

## Motion graphics (`render_motion_clip`)

The title/lower-third/callout engine. Write plain HTML/CSS animation, get a
deterministic clip back:

- **Overlay elements**: `transparent: true` → alpha WebM → use directly as
  an overlay clip's `src`. Design at the project resolution and leave the
  page background unset. Animated titles, name straps, feature callouts,
  logo stings, animated arrows/highlights.
- **Full-frame cards**: opaque render (mp4) → base-track clip. Intros,
  section breaks, end cards.
- **Standalone assets**: gif/webp for posts and READMEs.
- Craft rules: real easing (`cubic-bezier`, not linear), animate transform/
  opacity, 2–4 elements max per clip, match the video's color palette and
  fonts (Inter/Roboto/Noto/emoji available), end states via
  `animation-fill-mode: forwards`. No network — inline everything;
  reference workspace assets by WORKSPACE path in `file://` refs (the
  renderer runs platform-side and resolves them; an unresolvable ref fails
  the render loudly before capture — fix the path or inline the asset as a
  data: URI).
- JS timing contract: capture starts after a 1s virtual-clock settle.
  Anchor rAF/JS timelines as `const t = (Date.now() - (window.VT_T0 ?? 0))
  / 1000` — `VT_T0` is injected before your scripts run, `<html>` gains
  class `vt-capture` and a `vt:capture-start` event fires at frame 0.
  CSS/WAAPI animations need no anchor (each frame is seeked 0-based).
- **Stills** (`render_still`): the same engine, one frame — thumbnails
  (1280×720 with `scale: 2` for crisp text), social cards, photo collages,
  quote cards. Layer real photos with `background-image`/`object-fit`, CSS
  `filter`/`mix-blend-mode`, gradient scrims under text, and CSS 3D
  transforms (`perspective` + `rotateY`) for the floating-screenshot look.
  Division of labor: file-tools edits PHOTOGRAPHS (tone/color of real
  pixels); image-gen generates imagery; render_still COMPOSES designed
  layouts from both.

## Quick edits without a composition

`edit_video` for single-file jobs: trim, remove a segment, crop to 9:16,
rotate, resize, speed, concat, extract/replace audio, two-pass loudness
normalize, burn subtitles, GIF/WebP export. It never overwrites the source.
**Check orientation first**: a rig can store portrait footage turned on
its side with an identity matrix (no rotation tag, so nothing
auto-corrects) — `rotate {degrees: 270}` (= −90, counter-clockwise) or
`{degrees: 90}` bakes the turn into the pixels and keeps HDR tags; a file
that DOES carry a tag is shown by probe_media and every op applies it on
decode, so `degrees` is relative to what players show. Re-encoded
outputs are tagged Rec.709 (an untagged HD file is declared as such, 601
and full-range sources are converted, GIF/WebP get the right matrix); an
HLG/PQ file stays HLG/PQ with its bit depth — for an SDR deliverable
convert it in a composition.

## Performance expectations

- preview ≈ well under a minute for short videos; final is several times
  slower (crf 18, preset slow, loudness measurement pass) — say so before
  long final renders.
- A preview has a keyframe every 2 seconds, so a player jumps inside it
  fast: give a player that must scrub the preview. A final keeps the
  encoder's own spacing (about 8 s), which makes it smaller.
- **File size is a CRF question, not a quality bug.** Final's CRF 18 is a
  master setting: constant visual quality, whatever bitrate that takes —
  and sharpening (`clarity`, `sharpness`, `sharpen`) or `grain` can double
  or triple the file because fine detail costs bits. For a web or social
  deliverable pass `crf` on `render_composition`: 23 is the balanced
  choice, 28 for platforms that re-encode anyway. Keep 18 for archives and
  hand-offs to an editor.
- Renders are CPU-bound and share the tool's memory. A render alone gets
  all of it. Two run at once only when they fit together, otherwise the
  second waits for the first. Batch your iteration into preview+frames
  rounds rather than many tiny final renders. A render that ran out of
  memory says so: render a shorter part, or ask an admin for more memory.
- **A long render in the background.** `render_composition` with
  `background=true` checks the composition, starts the render and answers
  at once with a `job_id` and `expected_s`, the seconds it expects to take.
  Ask `render_status(job_id)` for its percent, its step and the time left,
  and when it is done its report; `cancel_render(job_id)` stops it. A
  render's record outlives the tool's restarts, and `render_status` also
  takes the `output_path`. An app's Export button works this way, since a
  button's call waits a minute at most. The output takes its name only
  when the render succeeded.
- **Waiting for it.** Never poll and never sleep in a loop. Set one
  `schedule_continuation` at about `expected_s` plus a fifth, say when you
  expect it, and end your turn. At the wake, ask `render_status` once: done,
  show it; still running, set one more wake at its `seconds_left`.
- **Thumbnails for a timeline.** `render_filmstrip(path, count, height)`
  writes one small picture of `count` frames side by side and answers each
  frame's time. For one clip of a timeline pass its `start` and `end`
  (seconds in the source file, the clip's in and out): the frames then come
  from that span only, under a file name of their own.
