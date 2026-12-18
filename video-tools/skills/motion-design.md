# Motion design (video-tools)

You make motion graphics (titles, kinetic type, labels, callouts, charts,
counters, logo reveals, end cards) as web pages the tool renders frame by
frame.

Tools: `list_motion_templates`, `render_still`, `render_motion_clip`,
`check_motion`, and the composition tools for putting a clip into an edit.

## Ask first

Beside the length and the frame, ask what you cannot know from the words:

- **Style**: calm and clean, bold and loud, or playful. One reference they
  like is worth a paragraph.
- **Colours and fonts**: their brand, or fonts picked by job ("Fonts"). If the workspace has a
  `brand.json`, every template uses it already. Say so.

When the person has said these, do not ask again.

## House rules

The tool's helpers and templates follow these. Follow them in your own
pages too.

- **Something always moves.** Never 1.5 s or more with nothing moving.
  Keep a slow drift (1.5% a second), a zoom, a counter or a cursor going.
  `check_motion` reports a frozen stretch.
- **Frame 0 is the thumbnail.** A feed shows the first frame. Show the title
  or the subject at `t = 0`, never an empty colour waiting for an entrance.
- **One accent colour.** One colour for what matters, the rest in neutrals.
- **Words enter one by one, about 110 ms apart** (60 to 120 ms). Lines and
  list items 40 to 80 ms apart.
- **Things arrive fast and settle, and leave as fast.** A label or a title
  is in within 0.2 to 0.4 s, as professionals' are. A shape may take 0.5 s.
  Overshoot only for shapes, never for text.
- **Text stays long enough to read**: 0.5 s plus 0.3 s a word.
- **Safe areas**: every title inside the middle 80% of the frame, everything
  that matters inside the middle 90%. A 9:16 reel also keeps text out of the
  top 13%, the bottom 18% and the right 14%, where the platform's buttons
  and captions sit. `check_motion` checks only the 80% and 90%: look at
  these zones yourself.
- **Contrast**: text at least 4.5:1 against what is behind it, 3:1 for large
  text.
- **A label is there on its shot's first frame** (or `lead` seconds after
  the cut), whole within a quarter of its shot (the panel look within a
  tenth of a second). It holds, and leaves with its shot. Keep it to two or three words.
- **A number counts up in 1.2 to 1.6 s**, then holds.

## The workflow

1. `list_motion_templates`: see what exists and what each one takes. A
   label, a title, a callout or a card comes from its template by default,
   with its fonts and entrance. Draw your own for the person's own design or
   what no template does.
2. Draw the key moments with `render_still` (the template and its params, or
   your page, with `at`). Look at them.
3. `check_motion` on the page or the template, every time: on a
   transparent clip it is the check that reads the text. Fix what it reports.
4. `render_motion_clip`. An opaque clip is drawn and encoded in the page,
   several times faster than screenshots. The answer says when a page needed
   screenshots and why.
   Render every clip for an edit at the project's size, never small and
   scaled up (it goes soft): `width` and `height` from the composition, or
   the `composition` itself for a label track, which takes its length too.
5. `check_motion` on an opaque clip for frozen stretches and frame 0.
6. Into the edit: a transparent clip (WebM with alpha) is an overlay clip in
   a composition.
7. Its sounds, in an energetic piece only: the editing guide's "Edit
   sounds".

## Templates and the brand

`list_motion_templates` returns every template's parameters and one picture
of them all. Ten exist: `title`, `kinetic_type`, `step_label`, `callout`,
`bar_chart`, `line_chart`, `counter`, `logo_reveal`, `end_card` and
`captions_card`. Pass `template` and `params` to `render_motion_clip` or
`render_still` instead of `html`. Size, rate and length default to the
template's, or to the composition's when you give one.

A brand file sets every template's colours, fonts, logo and label style:

```json
{
  "colors": {"background": "#0f1115", "text": "#ffffff", "muted": "#9aa3ad",
             "accent": "#ff7a1a", "panel": "rgba(16, 16, 18, 0.86)"},
  "fonts": {"display": "noto-serif-display", "text": "inter"},
  "logo": "brand/logo.png",
  "label": {"look": "plain"},
  "shade": {"strength": 0.55}
}
```

Save it as `brand.json` in the workspace and every template picks it up, or
pass `brand` with its path. A template's fonts come from the brand: `display`
sets titles and names, `text` the smaller lines. Each is a family of the
library ("Fonts", below) by its name or key, or a Google Fonts family by its
name. A logo path is read from beside the brand file.

## Titles and labels: six looks

A title and a step label take the same six looks and the same placement.
Elegant first: `plain` is the default, and a bold look only where the piece
is loud.

| Look | What it is | For |
|---|---|---|
| `plain` | two lines of type, no box, a soft shade | documentary, interviews, any name on calm footage |
| `hairline` | the name over a thin rule, the `subtitle` in spaced capitals | brand and company films, keynotes |
| `kicker` | the `subtitle` small above the name, in spaced capitals | news and explainers, when that line adds a fact: a place, a company, a topic |
| `cinema` | spaced capitals that close in slowly | travel, film and luxury titles |
| `panel` | a rounded box | product reels, busy footage |
| `bold` | heavy capitals on a light block | events, sport, social |

- **One look a piece.** A brand sets its house look with `"label": {"look":
  "hairline"}`, a call with `look`.
- **No side bar.** The accent bar at a label's left edge (`style.bar: true`,
  in `panel` and `plain` only) is off unless the person asks for it.
- **Colours**: the kicker's line and the bold block are white unless
  `style.accent` or the brand's `label.accent` names a colour (the brand's
  general accent does not count). The words on a block take dark or light,
  whichever reads on it.
- **The shade**: `plain`, `hairline`, `kicker` and `cinema` carry the words'
  own soft shadows, so they read on light or busy footage with no box.
  `shade: {strength, softness, reach, color}`: keep the defaults unless
  the frame asks. `strength` (0.55, 0 turns it off): higher for words over
  white or a bright sky, 0 over a plain dark picture. `softness` (0.5)
  spreads it wider and fainter, `reach` (1) widens it over very busy
  footage, and `color` is the brand's background unless named. Where words
  still do not read over light footage, `panel`. A brand sets its own with
  the top-level `shade` key.
- **Placement**, the same for a label and a title: `position` is
  `upper-third`, `lower-third`, `middle` or `anchor` (then an `anchor`
  point `{x, y}`, 0 to 1 from the top left), and `align` is `left`,
  `center` or `right`. In 16:9 put a name on the side away from the
  subject, usually the left. In 9:16 keep it centred: its lower third already stands above
  the apps' captions.
- **A title** fills the frame with the brand's background by default. Over
  footage give `background: false`: its shade then shows. `entrance`
  (words, blur, lines) applies to `plain` and `panel`.
- **Greek**: capitals drop their accents by themselves in every look. Pick
  a family with Greek.
- **Pairings** for when the piece's job leaves the font open: `hairline` and
  `cinema` with `noto-serif-display`, `kicker` with `tiktok-sans`, `bold`
  with `sofia-sans-condensed` (`anton` for Latin only), `plain` and `panel`
  with `inter`. The job in "Fonts" comes first.

## Fonts

Name a family of the library by its name or its key, in any case
(`"TikTok Sans"` is `tiktok-sans`).

| Job | Family | Greek |
|---|---|---|
| clean modern sans: captions, lower thirds, explainers | `inter` | yes |
| short-form captions, condensed to wide | `tiktok-sans` | yes |
| geometric: bold-capital captions, intros, brand titles | `montserrat` | no |
| condensed poster: hooks, thumbnails | `anton` | no |
| condensed with Greek: posters, sport, news | `sofia-sans-condensed` | yes |
| wide display: music and tech titles | `unbounded` | no |
| editorial serif: documentary, food, lifestyle | `fraunces` | no |
| elegant serif: luxury, travel, cinematic | `noto-serif-display` | yes |
| script: weddings, invitations, signatures | `great-vibes` | no |
| handwritten: notes, labels, arrows | `caveat`, with Greek `mynerve` | no, yes |
| marker titles | `permanent-marker`, with Greek `mansalva` | no, yes |
| street: graffiti tags, sprayed letters | `sedgwick-ave-display`, `rubik-spray-paint`, with Greek `mansalva` | no, yes |
| mono: code, data, timestamps | `jetbrains-mono` | yes |
| tech display: gaming, a HUD | `tektur` | yes |
| rounded friendly: kids, food, how-to | `fredoka`, with Greek `comfortaa` | no, yes |
| comic capitals: the loud hook | `bangers` | no |

- **Pick by job.** A family named by the person or their brand comes first: any Google Fonts family works by its
  name (`"Lobster"`), fetched the first time and kept. An install with no
  internet keeps the library: the call stops before it renders and names a
  family to use.
- **Greek text takes a family with Greek.** A Latin family with a few Greek
  letters (`montserrat`, `unbounded`, `anton`) mixes two fonts in one word.
  For a Greek line in a Latin-only job, take its Greek partner: `tiktok-sans`
  for a geometric or wide one, `sofia-sans-condensed` for a poster or comic,
  `noto-serif-display` for a serif or script.
- **Where a font goes**: a caption's `font` (the editing guide), a brand's
  `fonts`, and a page's `<link href="/__kit__/fonts/<key>/wght.css">` with
  `font-family: "<Name>"` (a Google family's key is its name in lowercase
  with hyphens: `lobster`). A page reaches every axis: `font-weight`,
  `font-stretch` (`tiktok-sans` 75% to 150%), italic.

## The label track

A product reel labels each shot: "Screen in.", "1 · Main board". Do not
render one clip per label. Render one transparent overlay for the whole
edit, with a cue for each shot:

```json
{"template": "step_label", "composition": "reel.vproj.json",
 "params": {"cues": [
   {"shot": 0, "title": "Screen in."},
   {"shot": 1, "number": "1", "title": "Main board", "subtitle": "1.3 inch screen"},
   {"shot": 3, "title": "Head on.", "position": "upper-third"}]},
 "output_path": "reel-labels.webm"}
```

Each cue takes its shot's times from the composition and shows from the
cut (`lead` delays it). In a dissolve the labels change at its middle. A cue
may give `start` and `end` in seconds instead of `shot`. Put the label in
the upper third when hands or the subject fill the lower third.

Then add the overlay to the composition at 0 s, over the whole edit. An
edit longer than two minutes takes one track for each stretch. Give `range`
[start, end] in the composition's seconds, and place each track at its
start. When the cuts change, render the track again: `validate_composition`
warns when a track was placed on other cuts.

The step label's parameters:

- A cue: `title`, `number`, `subtitle`, `shot` (or `start` and `end`) and
  its own `position`.
- The track: `look` and `shade`, `position`, `anchor` and `align` ("Titles
  and labels"), `pointer` (a point {x, y} it draws a dot and a line to),
  `lead`, `exit` (`cut`, the default, or `fade` in its last 0.15 s), `size`
  (the title's share of the frame's shorter side: 0.045 wide, 0.07 tall)
  and `style` (background, text, accent, radius and bar). A calm piece
  keeps its text a little smaller than the default, its first title most.

## Writing a page

Write a page when no template fits. The contract:

- Define `window.vtRender = (t) => { ... }` and draw the frame at `t`
  seconds from it. Everything on screen is a function of `t`: no timers, no
  random numbers without a seed (`vtMotion.rng(seed)`).
- Load the helpers with `<script src="/__kit__/vt-motion.js"></script>`.
  `vtMotion` then has:
  - eases by role: `ease.arrive`, `ease.move` and `ease.exit`
  - `seg(t, start, duration, ease)`, the eased share of a stretch of time
  - `split`, which makes words or lines into spans
  - `enter`, `exit`, `blurIn`, `typist`, `counter`, `drift`, `camera` and
    `cursor`
  - `safe()` and `times`, the numbers above
- The step label alone, for your own page:
  `<script src="/__kit__/templates/step-label.js"></script>` and
  `vtStepLabel.mount(document.body, {title, number, subtitle, start, end,
  look, shade, anchor, align, pointer, exit, size, style})`, then call its
  `draw(t)` in your `vtRender`.
- Fonts: link `/__kit__/fonts/<key>/wght.css` ("Fonts", above) and wait
  for `vt.ready(document.fonts.ready)`. `check_motion` reports a font that
  fell back. Greek set in capitals by CSS (`text-transform: uppercase`)
  needs `lang="el"` on the element, or the accents stay.
- Design for the exact width and height of the call. Use the helpers'
  `safe()` box for titles.
- For the fast capture, keep the content in the body. Use no frames
  (`iframe`) and no style that names the body as a parent (`body > div`).
  Such a page still renders, by screenshots.
- `supersample: 2` draws the page at twice its size and brings it down. It
  gives smoother edges and slow moves, for small text and thin lines. It
  takes longer.

## Kinetic type

- One idea a line, three to six words. Large: a title is about a tenth of
  the frame's height.
- Words enter one by one, about 110 ms apart: `vtMotion.enter` on
  `vtMotion.split(el)`. Each rises about 28 px as it fades in.
- Emphasis: one word a line in the accent colour, or heavier. Never all of
  them.
- Hold each line for its reading time, then exit faster than it came.
- Change only one thing at a time: position, then colour, then size.

## Charts

- `bar_chart` and `line_chart` take the numbers, a title, the unit and the
  source. Name one bar or point to highlight: that is the story.
- A chart is read in this order: the title, the axis, the highlight. Let
  the bars grow in 0.8 to 1.2 s, 60 ms apart, before the highlight lights.
- A big number is a `counter`: from a round start, 1.2 to 1.6 s, with its
  unit, then hold.
- For your own charts, d3 and ECharts are in the kit. Hand them to
  `vt.d3(d3)` or `vt.echarts(chart, option)`, which step their animation by
  the frame's time.
- Always show the source of the data, small, in the lower corner.

## Recipes

**A product reel** (9:16, 15 to 30 s, from footage of the product). Cut the
footage as the editing guide's table says: each step held to be seen and
read, a voice-over offered with the plan. Then add:

1. One label track over it, a cue a step: the step's title, and a number
   and subtitle for parts. A montage shot carries no label.
2. Colour variants or features: a `title` card or a callout on the product.
3. A 3D shot of its parts ("A product shot for a reel").
4. An `end_card`: where to get it, one line, the handle.
5. `check_motion` on the label track's page. A label it names as too brief
   gets a longer shot. Keep the words its meaning needs.

**An explainer** (16:9, 30 to 90 s):

1. A title over the subject.
2. One idea a scene in kinetic type, five to eight scenes.
3. A `callout` on the part being explained.
4. A slow drift in every scene.
5. A voice-over, one segment a scene, each scene held for its segment.
   With no one speaking, offer one with the plan (the editing guide's
   "Voice-over"). Captions with `captions_card` when they want no voice.
6. An end card.

**A data story** (16:9 or 1:1, 20 to 45 s):

1. The question, as a title.
2. The one number that answers it, as a `counter`.
3. The context, as a `bar_chart` or `line_chart` with the answer
   highlighted.
4. One line of what it means.
5. The source on every chart.

## Libraries

- anime.js is the default for your own timelines. Import `animejs` in a
  module script, and hand the timeline to `vt.anime(timeline)`. It steps the
  timeline by the frame's time.
- three.js, d3, ECharts, Lottie and KaTeX are in the kit too.
- GSAP is not in the kit. Use it only when the person gives you their own
  copy and their license allows it. Load it from that workspace file.

## 3D scenes

`render_scene` turns a scene you write as JSON into video. `validate_scene`
checks it and shows you a contact sheet first. One scene format serves two
jobs, picked by `style`:

- **reference**: a plain clay blockout that a video generator follows for
  the camera, the pacing and the layout. It is a guide, never shown to the
  viewer. The `ai-video` guide is the whole flow around it.
- **showcase**: a finished 3D shot for an explainer or a product reel: real
  materials, a studio light, an exploded view, labels pinned to the parts.

A scene can start as a reference and be dressed up later: change `style`,
give objects their materials, add labels. The objects and the camera stay.

### The loop, every time

1. Ask for the model files, the part names and the brand. A shot's length
   comes from the edit, and a reference's is the generated shot's: never
   guess it.
2. Write the scene to a file (`<name>.scene.json`) in the workspace, beside
   the model files. A relative `src` is read beside the scene file.
3. `validate_scene` with `scene_path`. Read every warning, then look at the
   contact sheet: six stills and the camera's path from above. Fix and run it
   again until there is no warning you cannot explain.
4. `render_scene`. A 1080p frame takes about 0.3 to 1 s on the tool's CPU, so
   an 8 s clip at 24 fps is one to three minutes. The call answers when the
   clip is written.
5. Look at the result with `sample_frames` before you show it or hand it on.

### Writing a scene

Units are metres, degrees and seconds. Y is up. An object's origin is the
centre of its base, so `"at": [x, z]` stands it on the floor. An object faces
+z at rotation 0, towards a camera at azimuth 0. That camera looks towards
-z, so the frame's left is -x and its right +x. `"rotation": 90` (one number,
or `yaw`) turns an object to face +x. `[x, y, z]` turns it about y first.

```json
{
  "style": "showcase", "size": [1080, 1920], "fps": 30, "duration": 4,
  "objects": [
    {"id": "device", "kind": "group"},
    {"id": "base", "kind": "model", "src": "parts/base.stl", "parent": "device", "place": "file",
     "material": "plastic-matte", "color": "#222222"},
    {"id": "board", "kind": "model", "src": "parts/board.stl", "parent": "device", "place": "file",
     "material": "board"},
    {"id": "cube", "kind": "model", "src": "parts/cube.stl", "parent": "device", "place": "file",
     "material": "half-mirror"},
    {"id": "head", "kind": "model", "src": "parts/head.stl", "parent": "device", "place": "file",
     "material": "plastic-matte", "color": "#d9773a"}
  ],
  "explode": {"target": "device", "distance": 0.06, "from": 0.4, "to": 1.6, "stagger": 0.12},
  "animate": [{"target": "head", "prop": "material", "keys": [[2.6, "plastic-matte"], [3.1, "xray"]]}],
  "labels": [
    {"target": "head", "text": "3D printed head", "from": 1.7},
    {"target": "cube", "text": "Half-mirror cube", "from": 1.85},
    {"target": "board", "text": "Main board", "subtitle": "a tiny screen", "side": "left", "from": 2.0}
  ],
  "camera": {"rig": "orbit", "target": "device", "ease": "inOutSine",
             "start": {"distance": "auto", "azimuth": -28, "elevation": 14, "mm": 50},
             "end": {"azimuth": -16}}
}
```

- **Models.** GLB, STL, OBJ, 3MF and PLY files from the workspace. STL and
  3MF are read in millimetres with z up, GLB in metres with y up: say `units`
  and `up` when a file differs. `fit: {"height": 0.12}` scales a model to its
  real size. Separate files of one assembly keep their places with
  `"place": "file"` in a `group`. A model file with parts (a GLB or 3MF of
  several objects, an OBJ with groups) lists them in `validate_scene`'s
  answer: point at one as `"model/part"`, and give parts their own looks with
  `parts: {"lid": {"material": "glass"}}`. Ask for a `.glb` when someone has
  a `.gltf` with files beside it.
- **Primitives** for a blockout: `box`, `rounded_box`, `sphere`, `cylinder`,
  `cone`, `capsule`, `torus`, `plane`. **Assets** are CC0 props of the tool's
  archive: `{"id": "table", "kind": "model", "asset":
  "kaykit-furniture-bits/table_medium", "fit": {"height": 0.75}}`. Give each a
  `fit`: the packs are stylised and their sizes differ. The props:
  - `kaykit-furniture-bits/`: couch, armchair, chair_A, chair_stool,
    table_medium, table_low, bed_double_A, bed_single_A,
    shelf_B_large_decorated, cabinet_medium, lamp_standing, rug_rectangle_A,
    cactus_medium_A
  - `kaykit-prototype-bits/`: Primitive_Floor, Primitive_Wall,
    Primitive_Wall_Half, Primitive_Doorway, Primitive_Window,
    Primitive_Stairs, Primitive_Slope, Primitive_Cube, Primitive_Pillar,
    Door_A, Box_A, Dummy_Base
  - `kaykit-city-builder-bits/`: car_sedan, car_taxi, building_A,
    building_E, streetlight, trafficlight_A, bench, road_straight
  - `kaykit-restaurant-bits/`: crate, fridge_A, kitchencounter_straight_A;
    `kaykit-medieval-hexagon/`: tree_single_A, tree_single_B;
    `robot-expressive/RobotExpressive`
  - HDRIs for `"light": "outdoor"`, as `"hdri"`: studio_small_09,
    overcast_soil_puresky, kloofendal_48d_partly_cloudy_puresky (the
    default), venice_sunset, shanghai_bund, lebombo.
- **People** are the tool's own mannequin: `{"kind": "mannequin", "height":
  1.7}`. Each gets its own flat colour by itself, and a visor shows where it
  faces. Poses: stand, relax, t_pose, sit, crouch, point, wave, think, talk,
  reach. `"action": "walk"` or `"run"` with a `path` walks it along the
  ground with its feet matched to the distance. A path is straight lines
  between its points, and the figure faces along each line. `"facing":
  "<id>"` turns it to someone once, at the start.
- **A pose keyframe** (`"prop": "pose"`) blends two poses. Sitting lowers
  the hips to about a quarter of the height (a chair's seat) right over the
  figure's origin, and its feet land in front of it.
- **To walk to a chair and sit:** a `path` whose last point is the seat
  itself, pose keys `[[0, "walk"], [4.0, "walk"], [4.6, "sit"]]`, and a
  `rotation.y` key track that turns the figure's back to the chair once it
  arrives: `[[4.0, <the last line's heading>], [4.4, <its back to the
  chair>]]`. On a figure with a path a key track takes over at its first
  key, so the walk keeps facing along its path until then.
- **Keyframes** move anything: `position` (`[x, z]` or `[x, y, z]`),
  `position.y`, `rotation` (one number for the yaw, or `[x, y, z]`),
  `rotation.y`, `scale`, `opacity`, `material`, `pose`, as `[[seconds,
  value], ...]` with an ease. A key at the clip's last second shows only if a
  frame lands on it: end moves a frame before the end.
- **Materials**: clay, plastic-matte, plastic-glossy, rubber, metal,
  metal-brushed, gold, glass, half-mirror, board, screen, light, xray, and
  `own` (a model file's own, the default for a GLB in a showcase). Tune one
  with `color` and `finish: {"roughness": 0.3}`. A material key to `xray`
  turns a part into a frosted shell in its own colour that shows its inside.
  `glass` makes it clear.
- **Background**: `"background": "#ff7a1a"` colours the floor too. Give
  `"floor": {"color": ...}` for another one.
- **Light**: a showcase's studio light comes from the right and the front,
  warm, with a dark left side. A part's left face is its shaded one, so
  turn the side with the detail to the camera's right.

### The camera

A shot names a `rig`, a `target` (an object, or a point), and the camera's
numbers at its `start` and its `end`, relative to the target's centre:
`distance` in metres (or `"auto"`, which frames everything the target covers
during the clip), `azimuth` (0 in front, 90 on its right side), `elevation`
in degrees or `height` in metres, `mm` (the lens on a 36 mm sensor, as
Blender's default camera), and `ease`. The rigs: `static`, `push`, `pull`,
`dolly`, `truck`, `pedestal`, `crane`, `pan`, `tilt`, `orbit`, `arc`,
`zoom`, `dolly_zoom`, `follow` (behind a moving target, with `lag`), `path`
(a curve through points) and `keys` (explicit keys). A rig makes one move and
refuses a second, except `arc`, which may also come closer or rise. `free`
is for a move no rig makes: it is still one move as the eye reads it.
Several shots with
`from` and `to` make hard cuts: `{"shots": [...]}`. `shake: "handheld"` (or
shoulder, vehicle, impact, each with `seed` and `amount`) adds a seeded,
repeatable shake.

**One move a shot.** Never fuse several moves in one shot: it reads as a
game camera, not as filmed. `validate_scene` names a shot that pushes, turns
and rises at once. Cut between moves instead.

#### The standard moves

Use these by default, for a 3D shot and for a reference. Each is written in
plain terms first, so the same shot can be made in Blender, then as our keys.
The numbers are an ad's, for a person 1.7 m tall seen from 3 to 5 m with a
35 mm lens. Scale the distances with the subject.

| Move | What the camera does, start to end | For | Keys |
|---|---|---|---|
| Push-in | Straight towards the subject, 5 m to 4.25 m, at eye level (1.6 m), aimed at it. The lens stays: a zoom is not a push. | emphasis, a feeling that grows, a detail | `push`, `distance` 5 to 4.25, `height` 0.75 |
| Pull-out | The reverse, 3.5 m to 4.2 m, revealing the place. | the place, an ending | `pull`, `distance` 3.5 to 4.2 |
| Crane up | Rises from knee height (0.45 m) to above the head (2.85 m), 3.8 m away, tilting to keep the subject centred. | an opening or an ending, the scale of a place | `crane`, `height` -0.4 to 2.0 |
| Pedestal up | Rises straight up 1 m with the view level: the subject sinks and what is behind it comes in. | a reveal over a foreground | `pedestal` 0 to 1.0 |
| Gimbal arc | Circles 45 degrees at eye level, coming 15% closer (4.2 m to 3.6 m), aimed at the subject. | the ad move: depth and energy around a person or a product | `arc`, `azimuth` -45 to 0 (to the right) or 45 to 0 (to the left), `distance` 4.2 to 3.6 |
| Truck | Slides sideways 3 m, 6.5 m from the subject, looking straight ahead. | a walk, a row of things, a place passing by | `truck` -1.5 to 1.5 |
| Orbit | Circles 90 degrees at one height and distance (3.8 m, 10 degrees down), aimed at its centre. | a product hero, a held moment | `orbit`, `azimuth` -45 to 45 |
| Follow | Moves with a walking person, 4.5 m away at shoulder height, leading or behind. | a journey, a walk and talk | `follow`, `lag` 0.4, the person on a `path` |

**By the format.** The edit's pace decides the move's length first. Count
the shot from the edit: the beats of the music (at 120 beats a minute a bar
is 2 s), a line of dialogue, or the time to read a label. The move fills the
shot. It starts on the cut and lands 0.2 to 0.5 s before the next one. Then
take the format's row:

| Move | A short, a reel, a music video | An ad, a product, an explainer | A documentary, a long piece |
|---|---|---|---|
| Push-in | 15% closer in 1 to 2 s | 15% closer in 3 to 5 s | 10 to 15% closer in 6 to 12 s |
| Pull-out | 20% farther in 1.5 to 2 s | 20% farther in 3 to 5 s | 25% farther in 8 to 12 s |
| Crane up | 1.5 m in 1.5 to 2.5 s | 2.4 m in 4 to 6 s | 2.4 m in 8 to 12 s |
| Pedestal up | 0.6 m in 1.5 to 2 s | 1 m in 4 to 5 s | 1 m in 6 to 10 s |
| Gimbal arc | 30 to 45 degrees in 1.5 to 2.5 s | 45 degrees in 3 to 5 s | 20 to 30 degrees in 6 to 10 s |
| Truck | 1 to 1.5 m in 1 to 2 s | 3 m in 3 to 5 s | 2 to 4 m in 8 to 12 s |
| Orbit | 45 to 60 degrees in 2 to 3 s | 90 degrees in 5 to 6 s | 60 to 90 degrees in 8 to 12 s |
| Follow | one step of the action, 1 to 3 s | 3 to 6 s | the whole walk |
| Ease | `inOutCubic`, or `inOutExpo` for a speed ramp: slow, a rush, slow | `inOutCubic` | `inOutSine` |

A shot longer than its row slows the move. It never adds a second one. In a
reference the short row's speeds are at the edge of what a generator
follows: `validate_scene` says when a move is fast.

**The others, less often:**

- `static`: dialogue, a held look.
- `pan` or `tilt`: the camera turns where it stands, across a landscape or
  up a building.
- `zoom`: the lens alone. It reads as video, not film, so prefer a push.
- `dolly_zoom`: a push while the lens widens, the vertigo look, once in a
  film.
- Straight above (`elevation` 85): a table, a map.
- A whip, a fast turn between two shots: in a reference it is a cut, in the
  edit the `whip_pan`, `whip_left` and `whip_right` transitions.

**In Blender** the same numbers hold: the camera's sensor is 36 mm wide (its
default), with the same lens. Aim it with a Track To constraint on an empty
at the subject's centre. Key its place at the start and at the end, and
keep the keys' Bezier ease, an in-out ease. For a pedestal or a truck move
the camera and the empty together. Give the clip the shot's length at 24 fps.

Lenses: 24 to 35 mm for a room or two people, 50 mm for a person, a desk
or a small product, 85 to 100 mm for a tight product close-up. The 36 mm
sensor lies along the frame's longer side: the height of a 9:16 frame.

### A product shot for a reel

The classic kind: a device's own parts on a dark studio floor, rising
apart, labelled, then see-through.

1. Get the maker's files. Separate STL parts of one assembly: one `group`,
   each part `"place": "file"`. One 3MF or GLB with parts: one model, its
   parts named.
2. `style: "showcase"`, `size: [1080, 1920]` for a vertical reel, 30 fps.
   Materials per part. The labels take the brand the templates take: the
   workspace's `brand.json`, or `brand` with a file's path.
3. `explode` the group: `distance` is how far the farthest part moves
   (about the device's height: `validate_scene` gives each part's size),
   `stagger` 0.1 to 0.15 s. `fixed: "first"` keeps the part lowest on the
   axis on the floor (`"centre"` keeps a middle one, for an object in the
   air). Each part moves for `to - from` seconds, the farthest first, and
   each next one starts a `stagger` later: the last one arrives
   `(parts - 2) x stagger` after `to`. `back: [from, to]` puts them back,
   the nearest part first.
4. Labels one by one after the parts settle, about 0.15 s apart. Hold the
   shot until the last one is read. A label that does not fit on its side
   moves to the other, and up or down to clear the rest. Past five or six
   on one side, `validate_scene` may say that one found no place: name
   fewer parts.
5. A material key to `xray` on the case at the end shows the inside.
6. With labels, an orbit of 10 to 25 degrees with `"distance": "auto"`, or
   a slow push, so the labels stay readable. Without labels, the format
   table's row.
7. Render, `sample_frames`, then put the clip in the composition between the
   footage. A label is the `callout` template's badge in the same brand, so
   it matches the callouts and the step labels of the edit.

### Blender, the professional option

The built-in 3D renders on a CPU with WebGL: fast for blockouts and clean
product shots, with soft shadows, reflections and see-through looks. It has
no ray tracing, no glass that bends what is behind it, no volumetric light,
no rigged characters of the person's own and no physics. When a shot needs
those, and the person has Blender on a paired computer and wants it, the
catalog's `blender` tool drives it there, and Cycles or EEVEE renders it.
The built-in way stays the default.

`glb: true` writes the scene and its moves as `<name>.scene.glb`. Blender
opens it with every object's move, the figures' joints and the camera's
path, to refine the shot by hand. It keeps the first frame's lens:
`camera_json` has the lens of every frame. Never install Blender in the
tool.
