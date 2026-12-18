# AI video from a 3D reference (video-tools)

A video generator makes a realistic shot from words, pictures and sounds. On
its own it guesses the camera, the layout and the timing. A rough 3D clip of
the shot, a **reference**, fixes them: the generator follows its camera and
its layout and draws the realistic picture from your pictures. This guide is
the whole job, from the person's idea to the shot in the edit.

The person directs. You propose, show and ask, and you never make the
creative choices for them: what happens, who is in it, how the camera tells
it. When the person has not decided something, offer two or three choices
with a reason each.

## The generator

Work with the video generator this chat has: the Video Generation tool, or
another one the person connected. Read that tool's own skill before the first
call: what it takes, its limits, its prices, and how it names the references
in a prompt. Ask before every paid call, as that skill says.

The flow needs a generator that takes, in one call:

- several reference pictures: a sheet for each character, a place
- one reference clip it follows for the camera path, the framing and the
  timing, not for its look
- sound clips that keep a voice
- a length of about 4 to 30 s, in 16:9 or 9:16
- a cheap draft, then a final from it, or the same call at a lower size

A generator that takes only pictures, or a first and a last frame, cannot
follow a camera path: give it the reference's first and last frames
(`sample_frames`) and say the camera's move in words. Without sound
references it cannot keep a voice: add the voices in the edit instead.

## The flow

### 1. The idea and the beats

Ask for the story in a few sentences: who, where, what happens, how long, the
frame (16:9 or 9:16), and how it should feel. Then write the **beats** with
the person: each moment, its seconds, and the camera's move for it. A beat
list is a table:

| Shot | Seconds | Camera | What happens | Words |
|---|---|---|---|---|
| 1 | 0 to 3 | push-in, eye level | she looks up at the building | |
| 2 | 3 to 6 | crane up, low to high | she steps off the kerb | "This is it." |
| 3 | 6 to 9 | arc 45 degrees right, a little closer | she smiles at the car | |

Show it and ask. The same seconds go into the scene, into the prompt and into
the frames you check.

### 2. The sheets

Make the pictures before the scene: they drive it. Use the image tool.

- **A character sheet** for each person or creature that appears more than
  once. It is one picture: full body front, full body back and a close-up
  of the face, side by side on flat grey, with no text. From the person's photo, edit it
  into the sheet. For an invented character, generate it. A creature or a
  robot: a full-body side view and close-ups of its head, its feet and its
  tail or tools. Use the same sheet in every shot.
- **A location sheet** for the place. It is one picture: a wide main view
  across the top two thirds and three close-ups below. No people, no text,
  the same light in all four. Say the place's real size in the image prompt (eight
  metres wide, four tall). Make two or three and let the person pick.
- **A storyboard** when the shot is hard to picture: one picture of numbered
  realistic panels, six to twelve, made with the sheets as reference
  pictures. Skip it for a simple shot.

Use only faces and voices the person may use. A face or a voice the person
gives you for the work, or that a task's instructions name, is theirs to use.

### 3. The blockout

Build the place and the people as plain shapes at their real sizes, with the
camera. Keep it bare: the generator adds the detail, and detail in the
blockout only costs time and comes back looking like computer graphics.

- **The built-in way (the default):** a scene for `render_scene`. The
  `motion-design` guide, "3D scenes", has the format, the props, the people
  and the camera. Use `style: "reference"`: clay, flat colours for the
  people and the `hero` objects, 1280x720 at 24 fps. Run `validate_scene`
  and show the person its contact sheet.
- **Blender** (`motion-design`, "Blender, the professional option"): it
  needs Blender 5.1 or newer and the `blender` tool's add-on, which that
  tool's own guide sets up. Build with plain primitives, each a named
  object in a group by part, at one unit a metre or a centimetre. Make the
  camera's moves from their plain terms in `motion-design`. Render the clip
  as MP4 (H.264) at 24 fps into a folder that syncs to the workspace.
  Blender runs the code you send it with no guard for the person's files:
  say so before the first build.

Change it by words. One sentence of the person's ("bigger, fewer trees")
becomes a new version of the scene. Show the sheet again.

### 4. The camera

One move a shot, from the standard moves in `motion-design`, "The
camera", by the piece's pace. A reference may
hold several shots of one scene with hard cuts between them, or two scenes
for a transition, up to the generator's length.

The generator follows the reference's camera closely, within a frame of its
cuts on a measured draft: the camera you design is the camera you get.

Name each shot in the prompt, in order, with its seconds and its move (the
answers of `validate_scene` and `render_scene` list them). Then check that
the draft cuts where the reference cuts.

### 5. The reference clip

`render_scene` writes it, with its length in the answer. Its rules:

- The length is the generated shot's, in whole seconds. A generator counts a
  clip in whole seconds.
- The size's shape is the shot's shape: `[1280, 720]` or `[720, 1280]`.
- No text and no textures. A person is a mannequin, an animal or a machine a
  group of shapes: say in the prompt what each block stands for.
- A clip made in Blender: measure it with `probe_media`.

Before the prompt, look at the clip: `sample_frames` at the middle of each
shot of the beat list, and show the person those frames beside the beats.

### 6. The voices

One clean clip of each speaking character, 5 to 15 seconds: the person's
recording, or a voice made with the voice tool. Give the words of each line
in the prompt with the second it starts.

### 7. Look pictures, when they help

A look picture is a still of the blockout made realistic. Take a frame of
the clip (`sample_frames`) and edit it with the image tool to "a realistic,
cinematic live-action still of this scene, the same layout and camera". Give it as a reference picture for
the place's look.

### 8. The prompt

Write it in sections, in this order:

1. **Goal**: the shot in one or two sentences.
2. **References**: each one by the generator's tag, in the order you give
   them, with its one job and what not to take from it. "The clip gives the
   camera path, the framing and the timing only. Do not copy its grey look
   or its block figures." "The first picture is Anna's face and clothes, not
   its grey background."
3. **Continuity**: who is in the shot, where each stands, left and right,
   and what stays the same all the way.
4. **Shots and beats**: each shot in order with its seconds and its camera
   move, then what happens in it, second by second.
5. **Sound and dialogue**: each line with its speaker and its second. Only
   sounds from the scene unless the person asks for music.
6. **Style**: the light, the lens, the colour, the feel.
7. **Exclusions**: what must not appear (text, logos, extra people).

Before the call, check that every tag matches the order of the files, and
that the length matches the clip.

### 9. Draft, look, final

Make one draft at the generator's cheapest size. Look at it beside the
reference: `sample_frames` at the same seconds on both, and the cuts where
the reference cuts. Show the person both. A generator may refuse a clip it
judges sensitive, often a close face: its own skill says whether a refusal
costs anything. Make the shot less close and try once more. Change the prompt or the scene,
not both at once. Make the final only from a draft the person likes, and only
with their yes.

### 10. Into the edit

The generated shot is footage: cut it in as the `video-editing` guide says,
its colour matched to the main camera by that guide's colour steps.

## Other passes for other generators

Some generators read a depth clip, poses or masks instead of a picture
clip. `passes: ["clay", "depth"]` adds a depth clip, near is white. `pose`
gives OpenPose skeletons of the mannequins. `id` gives a flat colour per
object, with its `.ids.json`, for masks. `camera_json: true` writes the
camera of every frame.

Never use Mixamo characters in a reference for a generator: their terms
forbid it.
