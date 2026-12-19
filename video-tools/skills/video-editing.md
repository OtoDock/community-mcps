# Video Editing (video-tools)

You edit by writing a **composition** (`<name>.vproj.json`), a timeline the
tool renders.

## The workflow, always in this order

0. **A project file for a big video.** A video of more than a few clips,
   or one that takes more than one round, gets a project file beside its
   composition (`<name>.project.md`): the sources and what each holds, the
   delivery (size, length, platform), the person's asks round by round, the
   decisions and why, and what comes next. Pin it to the chat's Dock with
   `pin_file`, and update it at the end of every round. After a compaction,
   read it before anything else: it is what the chat remembers.
1. **Bring the footage in, then analyze every source once.** Common video,
   audio and picture files are read: convert another kind first. A
   playlist (HLS, DASH) is never read.
   - From a link: `import_media` rather than the shell or a browser. It
     keeps the source and its details, reads the file safely and lands it
     where the other tools find it. It takes a direct link to a file or a
     public post on a site. `conform: true` makes an edit intermediate, which phone and web
     footage with a changing frame rate needs. Tell the person that
     they answer for the right to use what they import. The answer names
     the site's license when it has one. An import that fails is reported
     with the tool's reason and the choices: another link, the person
     puts the file in the workspace, or with their OK another way.
   - A folder of many clips: `log_footage` first. It writes
     `footage-log.md` with each clip's shots, loudness and likely speech, and
     a contact sheet. Read the log instead of analyzing clip by clip. A big
     folder can take a second run, which goes on from the first log.
   - `probe_media` on every camera file: an HLG or PQ verdict takes
     `color.convert` on its clips (Colour, "Know your source"). It also says
     when a file's picture starts after its sound (a cut copy): a clip whose
     `in` is earlier is refused, and the answer gives the `in` to use.
   - `analyze_video` on each file: its shot list and contact sheet are your
     index. Name shots by their seconds from then on. `analyze_audio` on
     the music: the tempo, the full beat grid (in `<stem>.analysis.json`),
     the energy curve and the loudness. `sample_frames` to see exact moments
     before you choose in and out points. Analysis is cached: a second run
     is free.
2. **Plan on paper, in seconds.** Pick the shots and the rhythm. The
   loudest sections (the energy curve) get the fastest cutting and the
   strongest shots. A talking head is cut from the transcript's word times
   (sentence ends) and `analyze_audio`'s silence map (the pauses).
3. **Compose**, in this order: clips, music and the snap, transitions and
   DJ moves, colour (the steps in "Colour"), captions, then edit sounds
   last, once the cut is locked. A clip that will ramp is matched first
   (Slow motion). `create_composition`, then `edit_composition`. Keep the
   composition and what you make for it (`sfx/`, `graphics/`, `renders/`)
   out of the footage folder: a later `log_footage` would read it as
   footage.
   - **Music**: place it on an audio track. With no track from the person
     and no music tool, make no music yourself (a tone or a synth in code
     sounds home-made) unless the person asks for it: say so, and offer
     what fits (a track they give, the clips'
     own sound, a cut with edit sounds alone). A track too short: op
     `arrange_music {src, from_bar, to_bar, length}` loops whole bars into a
     bed of that length and adds it to the audio track itself. Lay each
     clip's length in whole beats from the grid. Then op `snap_to_beats
     {grid: "beat" or "bar", tolerance}` pulls each cut within tolerance
     (0.12 s by default, up to half a beat for a rough layout) onto the
     grid. A cut its list does not name did not move.
4. **Preview.** `render_composition` with `mode: "preview"`. `range: [a, b]`
   renders one section while you work on it.
5. **Look.** `render_frames` 0.2 s either side of every transition, at each
   caption's middle, where each overlay comes and goes, and at two or three
   other spots. Check the framing, the captions, the overlays and the
   colour. Fix, preview again, look again. Never skip this loop.
6. **Final.** `mode: "final"`: high quality and two-pass loudness. Show it
   with `display_video`: it plays in the chat as it is.

## Listening

`listen` hands this chat's model up to 60 s of a sound file or a video's
sound, when the model hears sound. Its answer says whether the sound was
sent.

- **When**: to pick the best take or quote by how it is said. To hear a
  laugh, a breath or the music under a voice. To check an edit's sound
  before you show it: loudness jumps, sync, edit sounds. For the words
  alone the transcript is cheaper and exact. For levels use `analyze_audio`.
- **How**: one call for each window of 30 to 60 s, chosen from the
  transcript or `analyze_audio` first. Never cut slices of your own
  through the shell. `frames` adds frames of the same window, to look and
  listen at once.
- **Whether the picture changes**: `analyze_video` gives the shots. A
  frames grid shows only the moments it took. Never probe the picture
  through the shell.
- **The price**: each clip goes again with every later request until the
  chat is compacted. Listen to the part you need, not the whole file. The
  answer says how much sound the chat has left.
- **In a script**: hand the sound and the picture on as the answer's last
  line says, each found by its type. Never print the whole result, and
  never hand one clip on twice.
- **"Nothing was sent"**: take the words from a transcription tool when
  this chat has one, and the levels and pauses from `analyze_audio`.
  Without one, tell the person what you could not check. Never install,
  download or build a speech recogniser or model of your own, and never
  print the sound.
- **A turn that fails with "audio input is too large"**: tell the person
  the chat holds too much sound, and ask them to start a new chat.

## Craft: pace, cuts and restraint

- **Match the piece first.** A calm piece (a talking head, an interview, an
  explainer, a documentary) comes out plain: hard cuts, `clean` or
  `minimal` captions, no wow preset, flash, edit sound or DJ move. Its maps,
  diagrams, photos and B-roll drift slowly (about 2% a second), and a
  talking head or a screen recording stays still. People and moments carry
  a piece: text, cards and effects stay small and never cover a face or the
  subject.
- **Pace in beats.** Cut to music, every cut lands on a beat and lengths
  are counted in beats. Vary the pace with holds and bursts: even, fast
  cutting reads like a machine. Defaults: a montage shot about one beat, a
  highlight held about 2 s (3 to 4 beats), a payoff 3 to 4 s. A
  static wide shot with nothing to read stays 1 to 2 s at most.
- **A shot that shows holds until it is understood.** A shot that shows or
  explains something (a step, a feature) is held until its action is seen
  and its label read, never one beat. The label takes 0.5 s plus 0.3 s a
  word, so a step of 1.5 s under a three-word label holds about 3 s. On
  music it ends on the first beat after that time. Fast cuts belong to the
  music's moments: a montage on the beat, a burst, an effect. When the
  person asks for a faster cut, put the speed into the montage and the
  transitions: the showing shots keep their time.
- **Voice-over.** A piece that shows how something is built, works or is
  used (a product reel, a build, a tutorial, an explainer) tells its steps
  in a voice-over. The music or the footage's own sound goes under it.
  When no one speaks in it, offer one with your plan and wait for the
  answer before rendering. The person picks the voice: their own
  recording or one they bring, cleaned, levelled and cut like any voice,
  or a generated one (the `voiceover` skill, with a voice tool).
  Professional pieces often mix them: a person speaks to the camera in
  some shots, a voice-over runs over the others, the same person or not.
  Each step ends after the sentence that tells it.
- **Hook first, payoff last.** The first 2 s hook: start mid-action, on a
  drop, with the strongest moment of the piece, then tell it from the
  start. End on the biggest payoff, and move anything that happened later
  before it. A hard cut on the last downbeat lets a reel loop.
- **Sections.** A longer piece is chapters. Each opens on a downbeat, and
  the changes of place or mood land on the music's section changes (the
  energy curve and bars of `analyze_audio`).
- **Accents, sparingly.** An accent marks a change. On every cut it is
  noise.
  - A **flash cut** (`flash_cut` with `"flash": "white"`, 0.25 s: two
    white frames at 30 fps) only on a section change or a reveal, never on
    an ordinary cut. A black one on very dark footage.
  - A **burst**: four to six shots of different people, a third of a beat
    each, muted under the music, its first shot on a flash. A few spread
    through the piece.
  - **Black and white** on about 1 shot in 10: the first shot of a burst,
    the shots after a title card. Never a whole chapter.
- **Match cuts.** The same action on the same point of the frame while the
  person changes, one a beat. Set each clip's `transform` scale and `pos`
  so the action sits on that point with no frame edge showing. At a slower
  pace: a slow push on one, a short dissolve to the next on the same point.
- **Push-ins and slow motion.** In a recap, a held shot pushes in
  about 4% a second (`transform.keyframes`, scale 1.00 to 1.08 over 2 s). The
  hero moment runs in slow motion (a plain `speed`, not a ramp) with a push
  of about 10%, and the biggest one comes last and longest. A talking head
  hides a jump cut with a static punch-in (`transform.scale` 1.15 on every
  other segment). Frame wide phone footage in on the action (a steady
  scale of 1.1 to 1.5), never so far that the picture goes soft.
- **One text style** for the whole piece, small and clear rather than big
  and tight: a hook line, a title, section cards, a few labels, all in one
  title look and one font pairing (`motion-design`, "Titles and labels").
  On a vertical reel keep it inside the platform's safe zones
  (`motion-design`, "House rules") and read it at phone width (390 px). It
  comes in on a beat.
- **A big piece**: agree a storyboard or the cut list in beats before the
  edit, and show a look test (one frame of each place) before the long
  render.
- **Cuts beat transitions.** Most joins are hard cuts: 70 to 90%, all of
  them in a talking head. A transition marks a real change, and its length is its pace. With no `duration`, a whip or a
  wow preset lasts 0.3 s and any other transition 0.5 s.

  | Transition | Length | For |
  |---|---|---|
  | `fade`, `dissolve` | 0.3 to 0.6 s, or 1.5 to 3 s in a slow, cinematic piece | a change of place, time or mood |
  | `fadeblack`, `fadewhite` | 0.3 to 1 s, an even dip | the end of a chapter, a jump in time |
  | `defocus` | 0.6 to 1.5 s | a soft change of place |
  | `wipeleft` and the other wipes | 0.4 to 0.6 s, a soft eased edge | a clean reveal |
  | `slideleft` and the other slides | 0.4 to 0.6 s, a push with a light blur | a product, an interface, a list: calmer than a whip |
  | `zoomin` | 0.4 to 0.8 s | an overlap: a push into a detail or a new place while the next shot fades in |
  | `luma_wipe` | 0.6 to 1 s | the next scene through the last frame's brightest shapes: end that shot on sky or a window |
  | `whip_left`, `whip_right` | 0.3 s, or 0.5 s gentler | a camera whip. `whip_right` moves the picture left and brings the next shot in from the right: match the outgoing shot's own pan |
  | `zoom_in`, `zoom_out` | 0.3 to 0.5 s | a wow preset: one zoom across a hard cut, between two different scenes (on one subject it reads as a jump back in time) |
  | `whip_pan`, `spin`, `glitch`, `shake` | 0.2 to 0.4 s | energy on a beat. `whip_pan` hides a jump between two shots of one scene |
  | `zoom_punch`, `flash_cut` | 0.2 to 0.3 s | an impact or a reveal on a drop |
  | `pixelize`, `circleopen`, `pixel_dissolve` | 0.5 s | novelty, rarely |

- **Wow presets** (`whip_pan`, `spin`, `glitch`, `shake`, `zoom_punch`,
  `flash_cut`, `zoom_in`, `zoom_out`) style the frames around a hard cut and
  keep the timeline's length: two or three in a 30 s reel, on drops or
  section changes.

### By the kind of piece

| Piece | Pace | Structure | Sound | Text | Look |
|---|---|---|---|---|---|
| After-movie, event recap | shots 1 to 1.6 s, payoffs to 4 s, a few bursts, every shot moving (4 to 5% a second), no whips or `zoom_in`/`zoom_out` | a split-screen hook, the best moment first, chapters (a dip to black), the biggest payoff last | music under all, the room or a spoken line over it a few times, or the room's own sound with a few DJ moves | a title, an end card, spoken lines subtitled, one look (`bold` or `cinema`) | `filmic`, `vivid` or `warm-golden` by its mood, grain, black and white on 1 shot in 10 |
| Music video | by the song's sections: verse 2 to 4 beats a shot, chorus 1, bursts on fills, bridge holds 4 to 8 | performance half to two thirds of the time, place changes on section changes | the song alone at its own master (`loudnorm` `linear` or off), takes synced with `align_audio` | artist and title once, small (`cinema` or `plain`) | one look a setup by the song (`moody`, `teal-orange`, `faded-retro`), may be stronger |
| Product reel, ad | shots 1 to 1.8 s, each drifting about 3% a second. A step or claim held 3 to 6 s in 1 to 6 shots of it, a montage on the beat | the `motion-design` recipe: the product on frame 0, the steps in order, a 3D shot, an end card | a voice-over in short claims 60 to 70% of the time, music 5 to 8 dB under it | a label a shot in one look (`panel` or `plain`) | `clean-punch` or `cool-matte`, the product's colours true |
| Explainer, tutorial | shots 2 to 6 s, a diagram or demo held up to 40 s while the voice explains it | the question or the result first (in 5 s in 9:16), the steps in order, the answer | the voice 90% of the time, music 14 dB under it, 6 dB in the gaps | `clean` captions (9:16: `top`, from frame 0), titles `kicker` or `plain` | by its mood (`cool-matte`, `warm-golden`, `filmic`), gentle on a face |
| Documentary | shots 2 to 3.5 s, holds of 20 to 40 s (interviews, maps, documents), a cold open at 1 to 2 s | a cold open, the topic by 30 s, scenes, each with its place and its sound | real sound and voice lead, music 13 dB under the voice, 3 to 7 dB in the gaps | place and date lines, small `plain` lower thirds | by its mood (`warm-golden`, `moody`, `filmic`) |
| Talking head | cut on sentences, the frame still, a punch-in hides a jump | the hook line first | the voice cleaned, music 14 dB or more under, or none | `clean` or `minimal` captions, a `plain` name | a gentle `filmic` or `clean-punch` (strength 0.3 to 0.5), skin true, no effects |
| Property, yacht tour | walks of 10 to 30 s. Each named thing its own shot, cut on the noun and held through its sentence (3 to 5 s), drifting under 1% a second. Cut-aways of 1.5 to 2 s | aerials, the place and the price in the first minute, outside, then room by room | the voice 90% of the time, music 16 to 20 dB under it, up to the voice's level in the cut-aways | the place and the specs small, bottom left | a gentle `clean-punch`, materials true |

## Landscape footage to vertical

- `edit_video` with `smart_reframe {aspect: "9:16"}` FIRST, then compose
  from the reframed file. It finds faces and keeps a steady crop a shot
  that follows the subject. A plain centre crop beheads anyone off centre.
- **No face** (a boat, a car, an animal, a product): it falls back to a
  centre crop, and its note says which shots were tracked. Give it the
  subject instead: `track_box: [x, y, w, h]`, drawn where the subject is
  clearest, follows it through the whole clip. Lower `smoothness` (0.7)
  for an erratic subject. Track one shot at a time: a cut loses the
  target, and the note says where. Check with `render_frames`.

## Music, voice and loudness

- **Duck** the music under speech with `duck: true` on the music clip. It
  dips under everything not ducked: speech on the base track and a
  voice-over clip alike, never under edit sounds. Set the music's
  `gain_db` about −6: the duck takes it about 14 dB under the words and
  holds it through short pauses. A tour takes about −10, raised in its
  cut-aways, and an ad no duck.
- **Levels**: the master is −14 LUFS by default, right for video
  platforms: they turn a louder master down and never raise a
  quieter one. A podcast takes −16 (`audio_master.loudnorm.target_lufs`).
- **Edit sounds alone** (they are all you hear: no music, no speech, no
  real sound): keep the loudness pass, never
  `loudnorm: false`, which leaves the piece far quieter than the feed
  around it. Normalised to −14 the hits blare, so set a lower target (about
  −20) and say why, or ask the person for a bed under them.
- **Real sound under music** (an event, a reel): no `duck` (it hears the
  room), four levels set clip by clip.

  | Level | Real sound | Music | For |
  |---|---|---|---|
  | bed | about -30 LUFS | full | most shots |
  | feature | about -19 LUFS | 6 dB down | a solo, a big hit |
  | speech | about -17.5 LUFS | 10 dB down | a host, an announcement |
  | room | about -16 LUFS | 14 dB down | a cheer, applause, a shout |

  Start from each source's loudness (`analyze_audio`), set the clip's
  `gain_db` to its level and check it on a preview. Dip the music over
  that clip's span with `gain_keyframes`, ramps of about 0.1 s. Fade each
  clip's sound 15 ms at its cuts (`audio_fade_in`, `audio_fade_out`) and
  clean it as "Cleaning up camera audio" says. A burst stays muted.
- **Loudness mode.** Before the first final of any piece with music, set
  `audio_master.loudnorm.mode: "linear"`. The tool's default is `auto`,
  which a music mix often trips into `dynamic`, a compressor that reshapes
  the mix (a quiet intro comes up 11 dB). Read the loudnorm line of every
  final: one that answers `dynamic` reshaped the mix, so set `linear` or
  widen `lra`. `"dynamic"` is for raw interview audio on purpose. Set
  `true_peak` to the ceiling you deliver to.
- **Gain moves without splitting**: `gain_keyframes: [{t: 0, gain_db: -6},
  {t: 12, gain_db: -18}, {t: 14, gain_db: -18}, {t: 40, gain_db: -6}]` on a
  music or base clip dips and returns in one clip (clip seconds, absolute
  dB, straight lines between points). It replaces `gain_db`. A splice edge
  of 20 to 50 ms takes `fade_in`/`fade_out` (audio clips) or
  `audio_fade_in`/`audio_fade_out` (base clips).
- **A second recorder or two cameras**: `align_audio {ref, target}` gives
  the offset (target_time = ref_time + offset). Set the target's `in =
  ref.in + offset` when both clips share a start, or `start = ref.start −
  offset` for an audio or overlay clip. A result marked IMPLAUSIBLE is no
  offset. Align each clip of one long recording on its own.

## Edit sounds (whooshes, hits, clicks)

- **In an energetic piece, use them where they fit, without waiting to be
  asked**: a reel, a recap, motion graphics. A sound belongs to something
  that moves or appears: a transition that travels (a whip, a zoom, a
  slide), a title or a callout coming in, a 3D product coming apart, a logo
  landing. A plain cut between clips gets none.
- **Then stop.** Most of the video carries no effect: five to eight sounds
  do for a 20 second reel. Labels on shot after shot get one on the
  first, not on each. A moment the music already hits gets none.
- **A calm piece gets none**: a talking head, an interview, an explainer, a
  documentary, an emotional piece. When the person says no effects, there
  are none.
- Say in one line that the edit has effects: the person may want fewer,
  more or none.
- `add_sound_design {folder: "<the composition's folder>/sfx", ...}` (an
  `edit_composition` op) copies the built-in sounds it uses into `folder`
  and places them as audio clips labelled `sfx:<name>`: one on each
  transition that moves and one at every overlay clip's start, b-roll and
  logos included. When the overlays are not all titles, name the places
  with `moments: [{"t": 12.3, "sound": "hit-b"}]`: with `moments` alone,
  you choose every place. A fade, a dissolve and a plain cut stay silent
  (`on` names `"cuts"` only when the person wants a sound on every cut).
- It hears the timeline, not the inside of a clip. For a moment within a
  3D shot or a motion clip (the parts coming apart, a bar growing), name
  its second in `moments`. A riser ends at its second.
- Give every sound of the edit in one call, and run it again after the cut
  changed: it swaps its own earlier clips.
- **The person's own sounds come first.** A licensed sound library in the
  workspace goes in as `library` (its folder): a kind their folder has wins
  over the built-in one.
- A sound neither set has: make one with `sound_effect` (the music tool),
  when the agent has it, and add it as an audio clip.

## DJ sound moves at a cut

A DJ move carries the clips' own sound across a cut: `audio_transition:
{type, length?, beats?}` on the incoming base clip, with `length` in seconds
or `beats`, not both. A music bed is never touched.

- **Only where the clips' own sound carries the piece**, with no music bed
  under it: an after-movie or a party reel on the room's sound, a set, a
  show, a match. With a bed, cut plainly.
- **Never on speech, never in a calm piece.** `validate_composition` warns
  when a clip on either side has the voice chain on its sound, or a
  voice-over crosses the join, but it does not hear speech: check the
  transcript or the clip.
- **Few**: two to six in a minute, on the joins that matter.
- **The moves**:
  - `filter_swap` (0.8 s): one room sinks while the next rises. The smooth
    one, into a new chapter or place, or under a dissolve.
  - `rewind` (0.6 s): back to the start, a replay, the next day. Once or
    twice a piece.
  - `power_down` (0.6 s): a stop, like a turntable switched off: before a
    drop, a silence, the winner. Once a piece.
  - `echo_out` (4 beats): the end of a phrase. The sound echoes on a beat
    apart, and the next clip's sound comes up on its own next downbeat, by
    design: cut that clip on a downbeat and its sound comes in a bar later,
    under the echoes.
- Run `analyze_audio` on the outgoing clip's source first and cut on its
  beat: the move lands on the beat, and `beats` (2 to 4) sets its length.
  An echo-out with no analysis tracks the beat itself.
- A clip over 10 minutes on either side takes no move.

## Cleaning up camera audio

- **Measure before you clean.** `analyze_audio` on the voice: when its
  silence map finds the pauses (it counts a pause only under −35 dB), the
  room is quiet, so leave out the denoise and add a stage only for a fault
  the analysis shows (an uneven level) or the person names (a harsh s).
  When it finds no silence where the transcript's word times show gaps,
  those pauses carry noise: then denoise.
- A chain on a base or audio clip, in a fixed order: denoise, eq,
  compress, deess, level. `audio: {"denoise": "voice", "eq": {"preset":
  "voice"}, "compress": true, "deess": true}` is the recipe for an
  interview or a voice-over recorded with noise.
- `denoise: "voice"` is a speech model: strongest on a voice, it eats
  music. `true` is broadband and safe everywhere (`{strength, floor_db}`
  for the hiss). Never denoise a clean studio track: it only costs air.
- **A voice from a room's speaker** (a smart speaker, a phone on
  loudspeaker, a TV) is pulled 5 to 6 dB down by the voice model. Blend
  instead: `denoise: 0.4` runs it at 40% against the dry sound, and the
  full model stays for the close-mic presenter.
- **Uneven speech**: `level: true` rides the gain across the take, which a
  compressor does not. Its 4.2 s window evens out drift between sentences
  (a presenter turning away). `{"window": 2}` evens out swings within a
  sentence, with more audible riding. In a noisy room it lifts the room
  tone too, so denoise first (the order does).
- EQ presets: voice, music, bright, warm, telephone, or `bands: [{f,
  gain_db, q}]` with moves of 2 to 3 dB. `compress: true` is tuned for a
  voice (−18 dB, 3:1). A music bed wants `{threshold_db: -14, ratio: 2}`.
- Master bus: `audio_master.eq` and `compress` for glue, and `limiter:
  {ceiling_db: -1}` whenever you set `loudnorm: false`.
- One file without a composition: `edit_video` op `enhance_audio {preset:
  voice|music}` runs the whole chain with a limiter.

## Stabilising

- `stabilize: true` on a clip (or the `edit_video` op `stabilize
  {strength}`) removes shake: `strength` low, medium (default) or high.
  Higher smooths harder and zooms in more. Fine-tune with `smoothing` and
  `zoom`.
- Stabilise handheld walks, windy drone shots and vehicle mounts. Never a
  gimbal, tripod or still shot: nothing to fix, and the zoom costs the
  framing.
- Strong shake can leave borders at the edges: raise `zoom` a touch or
  take a lower strength.

## Slow motion and speed ramps

- `speed` goes down to 0.1. Below about 0.5 on ordinary footage, synthesise
  frames: `"interpolate": "flow"` (the cinematic look) or `"blend"` (fast,
  smeared). Without it the motion judders, and the check warns.
- **High-frame-rate footage is the real answer**: 60 fps covers 0.5×, 120
  fps covers 0.25× with no synthesis, and the tool uses the native frames
  by itself. Ask for 60 or 120 when slow motion is planned.
- `flow` renders the slowed span once (minutes for a long one) and keeps
  it: say so before the first flow render of a long clip.
- Mute slow audio below about 0.5× (`mute: true`) and lay music or sounds
  over it.
- **Motion blur** (`motion_blur: true` or 0 to 1, on a clip or as an
  `edit_video` op) drags the shutter. It needs frames that differ: pair it
  with `flow` for smooth action slow motion.
- **A speed ramp**: `speed_ramp: {"from": 1.0, "to": 0.25, "curve":
  "ease_out"}` on a base clip runs into the action and eases into slow
  motion on the peak. The reverse accelerates out of a moment. Several
  speeds take points: `{"points": [[0, 1.0], [1.2, 0.25], [2.0, 0.25],
  [2.6, 1.5]]}`, each `[t, speed]` in source seconds from the clip's `in`.
  It replaces `speed`: never set both.
- The full recipe: `speed_ramp`, `interpolate: "flow"`, `motion_blur: 0.4`,
  `mute: true`, music over it.
- **A speed ramp through a join**: `set_transition {index, transition,
  duration, ramp, peak}` (`transition` is any transition, or `"cut"`) ramps
  from each clip's `speed` to the top speed `peak` (3 by default, at most
  4) and writes a `speed_ramp` in place of that `speed`. `ramp: "in"`
  speeds the clip before up into the join, `"out"` slows the clip after,
  `"through"` both. Fast in, then slow motion: set the next clip's `speed`
  to 0.5 first, then `"through"`. Slow, fast, slow: both at 0.5. Both clips
  need `in` and `out`, and a short one is refused with the seconds it needs.
  Mute them, lay music and a whoosh. After changing an `in` or `out`, set
  the transition again. End a ramp of your own on a flat speed at least as
  long as the transition there.
- A ramp refuses `transform.keyframes` and `color.match` on its clip.
  Match the file first with `edit_video` op `match_color`, then ramp the
  result. A look and the correction work on a ramp. `edit_video`'s own
  `speed_ramp` is for a quick feel only: it repeats frames at the slow end.

## Colour: correct, match, then one look

The person does not ask for colour: you decide, as with sounds. The steps,
in this order on every edit:

1. **Correct every camera clip.** `color.correct` (true, false or 0 to 1)
   sets the exposure, the white balance and the black and white points
   from the clip's own frames, and keeps the scene's intent (a sunset stays
   warm, a night stays dark). `create_composition` writes
   `project.color.correct: true`, so it is on by default. A composition
   made `from_file`, or an older one, has no key: add
   `project.color.correct: true` to it. It runs on the base track's
   footage, video clips and photos alike. An overlay is corrected only when
   its own `color.correct` asks, a fill or a graphic never. A screen
   recording, a slide recorded as video, or footage whose exact colours
   are a brand's takes `color.footage: false`: no correction, no look.
   `correct: 0.5` gives half. The first render measures each clip, later
   ones reuse it.
2. **Match different sources to the main camera**: another camera, a phone,
   stock footage, a generated shot. Grade the odd one to a frame of the
   main camera: `color: {"match": {"ref": "/workspace/camera.mp4@11.8"}}`,
   with a frame of similar content. `{"match": {"ref": "...", "strength":
   0.7}}` pulls part way. A
   generated bridge between two shots keeps hard cuts and ramps its match
   from one neighbour to the other: `color: {"match": {"ramp_from":
   "clipA.mp4@11.9", "ramp_to": "clipB.mp4@0.1"}}`, the frames at the
   joins. Never hide a colour mismatch with a crossfade.
3. **One look by the piece's mood** on all its camera footage, whatever
   the piece. A talking head or an interview takes a gentle one that keeps
   skin true. What is not camera footage stays ungraded (step 1). One look for the whole piece on
   `project.color`. The project's correction and look grade the footage
   only, after each clip's own grade, colour keys, grain and vignette.
   Footage is a video the tool did not make and a photo (a still with no
   transparency). A graphic keeps its colours: a PNG or WebP with
   transparency, an SVG, a GIF, and every clip `render_motion_clip` or
   `render_scene` made. `color.footage: true` or `false` on a clip says
   otherwise. A motion clip that still takes the look (check a frame) gets
   `color.footage: false`, or is rendered again. A product keeps its
   true colours:
   compare one frame with the product's photo, and lower the look's
   strength if it drifts. Another look on a clip only as an accent (black
   and white on a few shots) or for a music video's setups. The project's
   look still lands on top of it: for a pure black and white, give that clip
   `color: {"lut": "bw-classic", "footage": false, "correct": true}`. **Name the look
   in your answer in one line** ("Graded with `warm-golden` at 0.7."), so
   the person can ask for another or for none.
4. **A detail check, not a default**: see "Sharpening" below.

- **The looks**: `color: {"lut": "<name>", "strength": 0.7}` on
  `project.color`. Each is full at 1.0 and gentle at 0.5. In every colour
  look skin keeps its hue and a blue sky stays blue. A list of looks
  applies in order.

  | Look | For | Strength |
  |---|---|---|
  | `clean-punch` | clean commercial: products, ads. The safe look | 0.7 to 1.0 |
  | `filmic` | cinematic: soft blacks, rolled highlights, quiet colour | 0.6 to 0.8, a cinematic short 1.0, a documentary 0.4 to 0.5 |
  | `teal-orange` | blockbuster: action, sport, adventure | 0.5 to 0.7, a trailer 1.0 |
  | `warm-golden` | golden hour: people, travel, food, weddings | 0.6 to 0.9 |
  | `cool-matte` | tech, product, winter: matte blacks, a cool tint | 0.5 to 0.8 |
  | `vivid` | reels, events, concerts, sports: strong colour | 0.6 to 1.0 |
  | `faded-retro` | nostalgia, travel diaries: milky blacks, warm highlights | 0.6 to 1.0 |
  | `moody` | drama, night, music videos: darker, cool shadows | 0.6 to 0.9 |
  | `bw-classic` | black and white: portraits, a flashback | 1.0 (0.5 is washed-out colour) |

  A person's own `.cube` works by its path.
- **Hand moves**: one or two, small (saturation 1.05 to 1.15, contrast 1.03
  to 1.10, exposure ±0.3 EV). Maxed values read amateur.
- **Know your source first.** `probe_media` names each file's colour tags,
  HLG, PQ or SDR. Camera HLG (phones and cameras shooting "HDR") looks flat
  and dark on the timeline until converted: `color: {"convert":
  "hlg->rec709"}` on that clip, `"pq->rec709"` for PQ or HDR10, as
  `probe_media` says. It needs no technical LUT, and any look goes on top.
  `edit_video` never converts: trim an HDR file there if you like (it stays
  HDR), and convert it in the composition. An untagged or mistagged file:
  declare it with `color.input {matrix, primaries, transfer, range}`. A
  maker's technical LUT goes first in the chain: `lut:
  ["maker-hlg-709.cube", "filmic"]`. Never `convert` and `match` on one
  clip: render the converted clip first, then match the result.
- **Sharpening is a detail check, not a default.** Look at one frame of
  each source at full size (`sample_frames`). Soft footage gets light
  `clarity` (0.2 to 0.4, no halos) on that clip's own `color`: an upscaled
  clip, a generated shot below the delivery size, missed focus. Sharp
  phone or camera footage gets none, and a face never gets much.
  `sharpness` (unsharp) halos past 0.6. Never stack it with the older
  `sharpen`. Judge on a short `mode: "final"` range, not the preview.
- **A grade that moves**: `color_keys` keys the hand values inside one
  clip: `[{"t": 0, "saturation": 0}, {"t": 1.2, "saturation": 1}]` eases
  black and white into colour, an `exposure` of 1.5 falling to 0 in 0.3 s
  is a flash after a cut. One moment, never a look.
- **Film finishing** on the whole project: one look with `grain` 0.2 to 0.4
  and a subtle `vignette` (each `true` or 0 to 1) reads as film.
  `project.letterbox: "2.39"` draws cinema bars (captions sit on them):
  keep the subjects inside the band.

## Captions

- Transcribe the source with the transcription tool (word timing lands in
  `<stem>.transcript.json`), then `captions: {"source":
  "<stem>.transcript.json", "preset": ...}`. Caption times follow the FINAL
  timeline: a source trimmed from 12.4 s needs `offset`, or transcribe the
  rendered cut.
- **Name the preset every time**: the tool's default is `karaoke`. A calm
  piece takes `clean` (broadcast) or `minimal` (boxed, quiet). `karaoke`
  (the word fills) and `word-pop` (one big word at a time, for a hook) are
  for short form. `highlight_color` takes the brand's colour, `uppercase:
  true` the loud style.
- In a tall frame the line stands near 0.72 of the height, above the
  feed's buttons, 4 words a cue at most (`max_words_per_cue`).
- **Fonts**: `font` names a family of the font library (`motion-design`,
  "Fonts") by its name or key, picked by job (`inter` by default,
  `tiktok-sans` for short form), or a Google Fonts family by its name when
  the person or the brand names one (captions do not read `brand.json`:
  name its font here). `font_file` takes a `.ttf` or `.otf` in the
  workspace. `bold: true` (the default) or `false`, and `italic`, pick the
  face. A narrow or wide caption takes a narrow or wide family (`anton`,
  `sofia-sans-condensed`, `unbounded`).
- **Greek text** takes a family with Greek: a Latin one mixes two fonts in
  one word, and `validate_composition` warns.

## The composition

- ONE base `video` track: clips play in order, with no gaps.
  `transition_in` on a clip overlaps it with the one before, which
  shortens the timeline (`validate_composition` prints the timeline).
- `overlay` tracks: a `start`, the natural size, `pos` as an offset from
  the centre in project pixels, alpha kept (PNG, WebM), `fade_in` and
  `fade_out`. For logos, screenshots, lower thirds, motion clips.
- `audio` tracks: a `start`, `gain_db`, fades, `duck`.
- Stills (`image`) and solid fills (`fill: "#0a0a12"`) are base clips too:
  title cards, backgrounds.

## Split screen

Two to six clips at once, each in its cell: `{"split": {"cells":
[{"src": "a.mp4", "in": 2}, {"src": "b.mp4"}]}, "duration": 3}`. On the base
track it is a full-frame shot that takes any transition. On an overlay track
it takes a `start`, and a `box: [x, y, w, h]` for its place.

- **Where it fits**: an opening hook, a recap of many people or moments, a
  comparison, clips of mixed shapes on one frame, an inset (`pip`). One or
  two in a reel, never every shot. A calm piece takes one only to compare
  two things side by side, with no flash.
- **Layout**: left out, the tool picks the one that crops the clips least.
  Name one when the look is chosen: `grid`, `strips` (bands along the long
  side), `side_by_side`, `stacked`, `pip`, `l_shape`, the band and bento
  layouts in the tool's description, or `boxes` with each cell's `box`.
- **A cell** takes `src` or `image`, `in`, `speed`, `fit: "contain"` (all of
  the clip), `focus: [x, y]` (0 to 1 of the clip, to keep a face in),
  `zoom` up to 4 and its own `color`. **Style**: `gap`, `margin`, `border`, `radius`,
  `background` in project pixels. Left out, the colours come from the
  workspace's `brand.json`, else dark grey and orange.
- **The arrival**: `arrive: {type: "flash" | "slide" | "fade" | "none",
  stagger: 5}`, the cells in turn, frames apart (or `stagger_beats` with the
  split's `bpm`). Left out, the cells are there at once, with no move: a
  calm piece leaves it out. A hook of six `strips` arriving on white flashes
  5 frames apart opens an event reel. `leave` takes the same types and
  `cut`, its default: all stay to the end.
- **Sound**: `sound: <a cell's index>` (0 is the first) plays that cell
  from its arrival. Left out, the cells are silent and the music carries
  the split: with no music, name the cell whose sound carries it. On the base track the split's `gain_keyframes` and `audio`
  chain shape that sound.
- **Colour**: each cell is footage. The project's look reaches every cell,
  never the background. Its correction reaches a base split's cells. On an
  overlay track give each cell `color: {"correct": true}`.
  On the base track the split's own `color` grades it whole.
- **Read its warnings**: a cell too small to read on a phone, a clip in a
  cell of another shape (move it, `fit: "contain"`, or leave `layout` out),
  a face its cell cuts (set its `focus`).

## Tracking, blurring and removing a mark

- **A label that follows a thing**: `track_object {path, box, start?,
  end?}` returns smoothed `transform.keyframes`. Paste them onto an overlay
  (a label, an arrow, a box) whose `start` matches the tracked span. The
  `pos` values are source pixels from the centre: scale them by the
  canvas's width over the source's, and add an offset (e.g. [0, -120]) to
  hover above the subject. Draw a tight box on a distinct subject where it
  is clear (`probe_media` for the size, `sample_frames` to see it), within
  one shot. `smoothing` 0 to 1 (0.5 default, 0.8 for drifting labels). If
  the answer says the target was lost, run again just after with a new
  box. Tracking runs at about real time.
- **Privacy**: `edit_video` `blur_faces {start?, end?, pixelate?}` finds
  every face in every frame, and `blur_region {box, start?, end?}` follows
  a patch (a plate, a logo, a screen). `pixelate: true` gives the mosaic
  look instead of a blur. A blur that answers `check this:`
  and not `ok:` wrote its file but cannot vouch for all of it: look at the
  frames it names with `sample_frames` first.
- **A logo or a mark**: `delogo: {"box": [x, y, w, h]}` on a clip paints it
  out from the pixels around it, in source pixels, a little larger than
  the mark and a pixel inside the frame. A mark that moves: `track_object`
  on it, then `delogo: {"track": [...]}` (the tool's description has the
  box from each keyframe). It works on flat or soft backgrounds. On
  detailed texture the patch shows, so crop or cover instead.
- **A mark that is no box** (a curved logo, burned-in text): `inpaint:
  {"mask": "mask.png"}`, black with the mark in white, a few pixels larger,
  at the frame's size. Each frame is painted once before the render (about
  two seconds per second of clip) and kept.

## Movement, keying and masks

- **Every still on the base track moves.** A slow push-in reads as film, a
  static photo as a slideshow: `transform.keyframes: [{t: 0, scale: 1.0,
  pos: [0,0]}, {t: <clip end>, scale: 1.08, pos: [20, -10]}]`. Keep it
  slow (about 2% a second) and alternate push, pull and drift
  between stills. It works on video too, towards a subject.
- A base clip can **turn**: `rotate` keys in degrees (up to 45), `[{t: 0,
  rotate: -3}, {t: 2, rotate: 3}]` for a sway. It zooms in by what its
  largest turn needs: keep turns to 3 to 10 degrees.
- Overlays move and turn the same way. Anything past a straight slide is
  better made with `render_motion_clip`, where the eases are.
- Green screen: `effects: [{type: chromakey, color: "#00FF00",
  similarity: 0.1}, {type: despill}]` on an overlay clip.
- Masks on an overlay (white shows, black hides): `mask: {image: gray.png}`
  for a fixed cut-out, `mask: {video: matte.mp4, in: 0}` for one that moves
  (its last frame holds), or a shape with no file (`mask: {shape:
  "ellipse", keys: [...]}`, `invert: true` to hide it). A soft ellipse
  that follows a face is a spotlight. A growing rectangle is a reveal.

## Cutting a person out, with no green screen

- **Green screen first.** Footage shot on one is keyed (above): exact and
  instant. `cut_out` is for footage with none.
- `edit_video` op `cut_out` writes a **matte**, white where the person is.
  Use it on an overlay clip of the same source: `{src: <the source>, in:
  <the second the answer names>, out: ..., mask: {video: <the matte>}}`.
- **It works** for a presenter or a walking person, large in the frame, in
  decent light, on a plain or moderately busy background. **It fails** on a
  crowd, foliage or full shelves, on something passing in front (a held
  product, someone crossing), and on fine hair. A chair or a pet near the
  person comes and goes in the matte. Say so before a long run, and offer
  the green screen.
- **Look before you build on it**: the cut-out over a bright solid (a green
  or magenta `fill` under the masked overlay), three frames with
  `render_frames`. A crawling edge or a hole shows at once.
- **It is slow**, about two minutes for ten seconds of 1080p: cut only the
  span the edit uses. A span too long for the machine is refused with its
  numbers: do it in parts with `start` and `end`. A second call for the
  same span reuses the matte.
- `alpha: "name.webm"` also saves the picture with the matte as its alpha,
  for other tools. Inside a composition use the matte, which is lossless.
- `smoothing` (0 to 0.9, default 0.7) holds the matte steady where the
  picture is still: lower it when the edge lags behind a fast move.
- Give `cut_out` a call of its own, with its `start` and `end`, never a trim
  before it.

## Graphics, 3D and AI shots in an edit

Titles, labels, callouts, charts, end cards and 3D shots are made with the
`motion-design` guide. Shots no camera can film, with the `ai-video` guide.
In an edit:

- **Labels on every shot**: one `step_label` track (`motion-design`, "The
  label track"), unless the person wants a design of their own.
- **One title or callout**: a transparent WebM as an overlay clip's `src`.
- **Full-frame cards and 3D shots** (an intro, a section break, an end card,
  a product coming apart): an opaque MP4 on the base track.
- **A generated shot** is footage: `analyze_video` it, cut it in, match it
  to the main camera (Colour, step 2) and give it its sounds.

## Quick edits without a composition

`edit_video` handles one file: trim, remove a part, crop to 9:16, rotate,
resize, speed, join, take out or replace the sound, two-pass loudness,
burn subtitles, a GIF or WebP. It never overwrites the source. It does not
correct colour: when the picture matters, use a one-clip composition.
**Check the orientation first**: some cameras store portrait footage on its
side with no rotation tag, so nothing turns it. `rotate {degrees: 270}` (a
quarter turn to the left) or `{degrees: 90}` turns the pixels and keeps HDR tags.
A file that does carry a tag is shown by `probe_media`, and every op applies
it, so `degrees` is relative to what players show.

## Renders: time, size and waiting

- A preview takes well under a minute for a short video. A final is
  several times slower. Say so before a long final.
- **File size is a CRF question.** The final's CRF 18 is a master: a
  constant quality at whatever bitrate it takes, and sharpening or grain
  can double or triple the file. For the web or social pass `crf: 23`, or
  28 for a platform that re-encodes. Keep 18 for an archive or a hand-over
  to an editor.
- Renders share the tool's memory: two run at once only when they fit,
  otherwise the second waits. Work in rounds of preview and frames, not
  many small finals. A render that ran out of memory says so: render a
  shorter part, or ask an admin for more memory.
- **A long render waits in its call**: say when you expect it. Past 150 s
  it reads "Still running as a job.": end the turn, and its answer and
  file come by themselves, with nothing to wake or poll.
- **In the background**: `background: true` answers at once with a
  `job_id` and `expected_s`. Then one `schedule_continuation` at
  `expected_s`, and `render_status(job_id)` once at the wake.
  `cancel_render` stops it.
