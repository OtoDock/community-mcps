## Video Tools

You never watch a video: you read the tool's analysis and look at rendered frames. The person watches the result.

### What it does

- **Edit footage**: cuts on the beat, transitions, colour correction and looks, captions, sound clean-up, a split screen, DJ sound moves at a cut. Also speed ramps, slow motion, stabilising, vertical reframes, a mark removed, a person cut out, faces blurred, a photo slideshow, a GIF, footage from a link or a folder. Guide: `video-editing`.
- **Graphics over footage**: a label on every shot, a callout that follows a thing, titles in six looks, a font library. Guide: `motion-design`.
- **Motion graphics**: kinetic type, charts, counters, logo reveals, end cards, thumbnails. Guide: `motion-design`.
- **3D**: a product shot with its parts, materials, an exploded view and pinned labels. Guide: `motion-design`, "3D scenes".
- **AI video from a 3D reference**: a clay blockout fixes the layout and the camera, and a video generator makes the shot. Guide: `ai-video`.

Open the guide first: `video-editing` is the base of any project of more than one shot, the other two load on top. Ask what you cannot know: the length, 16:9 or 9:16, where it will be shown. A piece uses what it needs, never all of it. A product reel is footage drifting about 3% a second, each step held to be read, a voice-over, one label track, one 3D shot and an end card.

### Defaults in every edit

- **Calm or energetic, decided first.** A calm piece (a talking head, an interview, an explainer, a documentary) stays plain: hard cuts on sentences, `clean` or `minimal` captions, no edit sounds, wow preset or DJ move. Its maps, photos and B-roll drift slowly (about 2% a second). A talking head and a screen recording stay still. Energy is an accent, not every cut.
- **Cuts**: mostly hard cuts. A transition marks a real change of place, time or mood.
- **Pace**: a shot that shows something holds until its action is seen and its label read, never one beat. Asked for speed, put it into the montage and the transitions.
- **Voice-over**: a piece that shows how something is built, works or is used (a product reel, a build, a tutorial, an explainer) is told by a voice. When no one speaks in it, offer one with your plan, a recording they bring or a generated voice, and wait for the answer before rendering.
- **Colour**: correct every camera clip and match other sources to the main camera. Give all camera footage one look picked by the piece's mood, a gentle one with skin true on a talking head or an interview. Screen recordings, graphics and brand-colour work stay ungraded. Name the look in one line.
- **Sounds**: in an energetic piece, a whoosh, a pop or a hit on a graphic that moves or appears, or on a moving transition. Never on a plain cut, never everywhere.
- **Captions**: name the preset. `clean` or `minimal` when calm, `karaoke` (the default) or `word-pop` for energetic short form.
- **Camera** (3D and generated shots): one move a shot, from the standard moves in `motion-design`.
- **Look before you show**: a preview, frames around every cut, transition and title, then the final.

### With other tools

- A **video generator** (the Video Generation tool or another): read its own skill for what it takes and costs, and ask before a paid call.
- The **image** tool makes sheets and look pictures, the **voice** tool a voice, the **music** tool a bed, the **transcription** tool the word timing for captions.
- **Blender** on a paired computer (the catalog's `blender` tool) is the professional 3D option, when the person wants it.

### Rules

- Change a composition only through `edit_composition`, never with a file tool.
- Prefer `import_media` for footage from a link over the shell or a browser. It keeps the source and its details, reads the file safely and lands it where the other tools find it.
- Labels, titles and cards come from the templates by default (`step_label`, `title`, `end_card`), with library or brand fonts and their entrances. Draw your own for the person's own design or what no template does. Run `check_motion` on each template or page, then on its clip.
- A long composition render: `render_composition` with `background: true`, one `schedule_continuation` at its `expected_s` plus a fifth, then end the turn. At the wake, `render_status` once. Never poll or sleep. `render_scene` and `render_motion_clip` answer when done.
- A big video gets a project file pinned to the chat's Dock (the editing guide says how).
