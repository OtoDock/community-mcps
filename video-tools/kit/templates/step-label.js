// The step label: a title with an optional step number and a smaller line
// under it, in one of six looks, from quiet to bold:
//
//   plain     two lines of type and no box; they rise into place
//             (documentary, interviews)
//   hairline  the title over a thin rule, the line under it in spaced
//             capitals; both part from the rule as it draws (brand films)
//   kicker    the second line above the title, small, in spaced capitals:
//             a place, a company, a topic (news, explainers)
//   cinema    the title in spaced capitals that close in slowly, the line
//             under it quiet (travel, film, luxury)
//   panel     a rounded box, the title and its line in it; it grows out of
//             a light blur in a tenth of a second (product and explainer
//             reels, busy footage)
//   bold      the title in heavy capitals on a light block (or the label's
//             accent), the line on a dark block; the blocks wipe in
//             (events, sport, social)
//
// Every look is there on its first frame already, partly in, so a cut lands
// on it, and it comes in fast, as professionals' labels do: in a quarter of
// a second (plain, kicker, bold), in at most 0.4 s (hairline, cinema), the
// panel in a tenth; a label of a short shot comes in over a quarter of its
// time. It is cut at its end, or
// leaves in its last moments with exit 'fade'. A long title wraps, its lines
// balanced, inside the middle 80% of the frame. An accent bar at the box's
// left edge is an option of the panel and plain looks (style.bar), off unless
// asked for. The four looks with no box (plain, hairline, kicker, cinema)
// carry a shade: the words' own soft shadows (shade()).
//
//   <script src="/__kit__/vt-motion.js"></script>
//   <script src="/__kit__/templates/step-label.js"></script>
//
//   const label = vtStepLabel.mount(document.body, {
//     title: 'Screen in', number: '1', subtitle: 'Waveshare · 1.3 inch',
//     start: 0.12, end: 1.4,                 // seconds of the clip
//     look: 'plain',                         // or the brand's, or plain
//     anchor: { x: 0.5, y: 0.74 },           // 0 to 1 of the frame, from the top left
//     align: 'center',                       // the label's side on its anchor
//     pointer: { x: 0.42, y: 0.58 },         // optional: a dot and a leader line to it
//   });
//   vt.frame((t) => { label.set({ anchor, pointer }); label.draw(t); });
//
// A page that places its labels itself (a 3D scene's callouts) takes the
// panel look alone: vtStepLabel.box(options, w, h) and vtStepLabel.entrance(t,
// start, end, exit, titlePx).
//
// Every look of a frame is a function of t and of the anchor and pointer set
// for that frame, so a label that follows a moving part stays where it is put.
// Options, stable for every page that uses them: title, number, subtitle,
// start, end, anchor, align, pointer, exit ('cut' or 'fade'), look, size (the
// title's share of the frame's shorter side; by the frame's shape when left
// out), style (background, text, accent, radius as a share of the title's
// size, bar), shade (color, strength, softness, reach).
(() => {
  'use strict';

  const ENTER = 0.1;
  const FROM_SCALE = 0.75;
  const FROM_OPACITY = 0.5;
  const FADE = 0.15;
  const POINTER_DRAW = 0.25;
  const TITLE_SAFE = 0.8;
  // Each look's longest entrance and exit in seconds, and its size beside
  // the plain look's. Measured labels are whole within 0.1 s of their cut
  // and animated changes take 0.13 to 0.3 s. An entrance takes at most a
  // quarter of the label's time; the title's page takes the same entrances.
  const LOOKS = {
    plain: { enter: 0.25, out: 0.2, size: 1 },
    hairline: { enter: 0.4, out: 0.25, size: 1 },
    kicker: { enter: 0.25, out: 0.2, size: 1 },
    cinema: { enter: 0.4, out: 0.3, size: 0.8 },
    panel: { enter: ENTER, out: FADE, size: 1 },
    bold: { enter: 0.25, out: 0.2, size: 0.9 },
  };
  const ENTER_SHARE = 0.25;
  // Where a look's entrance is on the label's first frame: already a little
  // way in, so the cut lands on something.
  const HEAD = 0.1;
  // The title's share of the frame's shorter side, by the frame's shape.
  const SIZE = { portrait: 0.07, square: 0.06, landscape: 0.045 };
  const DEFAULTS = {
    title: '', number: '', subtitle: '', start: 0, end: Infinity, anchor: { x: 0.5, y: 0.74 },
    align: 'center', pointer: null, exit: 'cut', look: null, size: null, style: {}, shade: {},
  };
  // The looks that stand on the picture with no box of their own.
  const SHADED = ['plain', 'hairline', 'kicker', 'cinema'];
  // The shade's house values: how dark it is at the letters, how much of it
  // lies in the wide shadows, and how far those reach (1 is 0.45 and 1.1 of
  // the letters' size).
  const SHADE = { strength: 0.55, softness: 0.5, reach: 1 };
  const GREEK = /[\u0370-\u03ff\u1f00-\u1fff]/;

  function motion() {
    if (!globalThis.vtMotion) throw new Error('step-label.js needs /__kit__/vt-motion.js loaded before it');
    return globalThis.vtMotion;
  }

  // A soft ease out: quick at first, then settling, with no overshoot.
  const settle = (x) => 1 - (1 - Math.min(1, Math.max(0, x))) ** 3;

  function frameSize() {
    const clip = globalThis.vt && globalThis.vt.clip;
    return clip && clip.width ? [clip.width, clip.height] : [innerWidth, innerHeight];
  }

  function cssVar(name, fallback) {
    const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return value || fallback;
  }

  function flag(given, name, fallback) {
    if (typeof given === 'boolean') return given;
    const value = cssVar(name, '');
    return value ? value === 'true' : fallback;
  }

  function number(given, name, fallback) {
    if (typeof given === 'number' && Number.isFinite(given)) return given;
    const value = Number.parseFloat(cssVar(name, ''));
    return Number.isFinite(value) ? value : fallback;
  }

  // The shade over words that stand on the picture: their own soft shadows,
  // a tight one and two wide ones, in the shade's colour (the brand's
  // background unless one is named). It follows the letters and fades to
  // nothing, so no edge shows on light, busy or dark footage, and on dark
  // footage it is not seen at all. The call's values go over the brand's
  // (--vt-shade-*): strength 0 turns it off, softness moves its weight from
  // the tight shadow to the wide ones, reach widens them. The CSS answer
  // serves text-shadow and box-shadow alike, or 'none'.
  function shade(given = {}) {
    const strength = Math.min(1, Math.max(0, number(given.strength, '--vt-shade-strength', SHADE.strength)));
    if (strength <= 0) return 'none';
    const softness = Math.min(1, Math.max(0, number(given.softness, '--vt-shade-softness', SHADE.softness)));
    const reach = Math.min(3, Math.max(0.25, number(given.reach, '--vt-shade-reach', SHADE.reach)));
    const colour = given.color || cssVar('--vt-shade-color', '') || 'var(--vt-background, #0f1115)';
    const layer = (blur, share) => {
      const alpha = Math.round(Math.min(1, share * strength) * 1000) / 10;
      return `0 0 ${blur}em color-mix(in srgb, ${colour} ${alpha}%, transparent)`;
    };
    return [layer(0.12, Math.min(1, 1.1 - 0.4 * softness)), layer(0.45 * reach, 0.6),
      layer(1.1 * reach, 0.1 + 0.5 * softness)].join(',');
  }

  // The look a label takes: its own, the brand's, or plain.
  function lookOf(given) {
    if (LOOKS[given]) return given;
    const brand = cssVar('--vt-label-look', '');
    return LOOKS[brand] ? brand : 'plain';
  }

  // The title's size in px: the option's share of the frame's shorter side,
  // or the frame shape's share, beside the look's.
  function titleSize(options, look, w, h) {
    if (typeof options.size === 'number' && options.size > 0) return options.size * Math.min(w, h);
    const shape = h > w * 1.15 ? 'portrait' : w > h * 1.15 ? 'landscape' : 'square';
    return SIZE[shape] * LOOKS[look].size * Math.min(w, h);
  }

  // Greek capitals drop their accents only in text marked as Greek.
  function text(node, value) {
    node.textContent = value;
    if (GREEK.test(value)) node.lang = 'el';
  }

  // Dark or light words, whichever reads on a colour.
  function readableOn(colour) {
    const probe = document.body.appendChild(document.createElement('i'));
    probe.style.color = colour;
    const [r, g, b] = getComputedStyle(probe).color.match(/[\d.]+/g).map(Number);
    probe.remove();
    const lin = (v) => ((v /= 255) <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
    const lum = 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
    return (lum + 0.05) / 0.05 > 1.05 / (lum + 0.05) ? '#111215' : '#ffffff';
  }

  function div(css, parent) {
    const node = document.createElement('div');
    node.style.cssText = css;
    if (parent) parent.appendChild(node);
    return node;
  }

  // A line that is revealed through its own edge: `clip` hides what is
  // outside it, `inner` moves. The padding keeps the accents and the
  // descenders inside the clip.
  function masked(css, parent, px, edge) {
    // Wide on every side but the edge the line comes through, so the shade
    // around the words is not cut; the clip is lifted once the line is in.
    const pad = edge === 'bottom' ? [1.3, 1.3, 0.16, 1.3] : [0.08, 1.3, 1.3, 1.3];
    const clip = div(`overflow:hidden;font-size:${px}px;padding:${pad.map((v) => `${v}em`).join(' ')};`
      + `margin:${pad.map((v) => `${-v}em`).join(' ')}`, parent);
    const inner = div(`display:block;${css}`, clip);
    return { clip, inner };
  }

  // The label's element in a frame of w by h, in its look and the brand's
  // label style (the page's CSS variables) under the options' own, its title
  // `size` of the frame's shorter side. The step label and the callout
  // (callout.js) are drawn with it. It is not yet in the page, and it wraps
  // at the maxWidth its caller gives it. `title` and `subtitle` are the
  // elements a caller fits its text in; `parts` are what the look moves.
  function labelBox(given, w, h) {
    const options = { ...DEFAULTS, ...given, style: { ...(given && given.style) } };
    const look = lookOf(options.look);
    const titlePx = titleSize(options, look, w, h);
    const radius = Number.parseFloat(cssVar('--vt-label-radius', ''));
    const style = {
      background: options.style.background || cssVar('--vt-label-bg', 'rgba(16, 16, 18, 0.86)'),
      text: options.style.text || cssVar('--vt-label-text', '#ffffff'),
      accent: options.style.accent || cssVar('--vt-label-accent', '#ff7a1a'),
      radius: options.style.radius === undefined ? (Number.isFinite(radius) ? radius : 0.22) : options.style.radius,
      bar: flag(options.style.bar, '--vt-label-bar', false) && (look === 'panel' || look === 'plain'),
    };
    // The small line of the kicker look and the block of the bold one: the
    // label's colour when the call or the brand's label names one, else the
    // label's words' colour.
    const named = options.style.accent || cssVar('--vt-label-block', '') || style.text;
    const shadow = SHADED.includes(look) ? shade(options.shade) : 'none';
    const display = "var(--vt-display, 'Inter', sans-serif)";
    const body = "var(--vt-text-font, 'Inter', sans-serif)";
    const align = options.align === 'right' ? 'right' : options.align === 'center' ? 'center' : 'left';
    const words = options.number ? `${options.number} · ${options.title}` : options.title;
    const muted = (share) => `color-mix(in srgb, ${style.text} ${share}%, transparent)`;

    const box = document.createElement('div');
    box.className = `vt-step-label vt-look-${look}`;
    box.setAttribute('role', 'note');
    box.style.cssText = [
      'position:absolute', 'left:0', 'top:0', 'box-sizing:border-box', 'white-space:normal',
      'width:max-content', 'text-wrap:balance', 'overflow-wrap:break-word', 'opacity:0', `text-align:${align}`,
      'isolation:isolate',
    ].join(';');
    const parts = { look };
    let title;
    let sub = null;
    const lift = `text-shadow:${shadow}`;

    if (look === 'panel') {
      const pad = titlePx * 0.34;
      Object.assign(box.style, {
        padding: `${pad * 0.72}px ${pad * 1.3}px ${pad * 0.8}px ${pad * (style.bar ? 1.95 : 1.3)}px`,
        borderRadius: `${style.radius * titlePx}px`, background: style.background,
      });
      title = div(`font:750 ${titlePx}px/1.15 ${display};color:${style.text};letter-spacing:-0.01em`, box);
      text(title, words);
      if (options.subtitle) {
        sub = div(`font:500 ${titlePx * 0.64}px/1.25 ${body};color:${muted(84)};margin-top:${titlePx * 0.1}px`, box);
        text(sub, options.subtitle);
      }
    } else if (look === 'plain') {
      if (style.bar) box.style.paddingLeft = `${titlePx * 0.42}px`;
      title = div(`font:600 ${titlePx}px/1.12 ${display};color:${style.text};letter-spacing:-0.012em;${lift}`, box);
      text(title, words);
      if (options.subtitle) {
        sub = div(`font:400 ${titlePx * 0.62}px/1.3 ${body};color:${muted(84)};margin-top:${titlePx * 0.12}px;${lift}`,
          box);
        text(sub, options.subtitle);
      }
    } else if (look === 'hairline') {
      const name = masked(`font:600 ${titlePx}px/1.12 ${display};color:${style.text};letter-spacing:-0.01em;${lift}`,
        box, titlePx, 'bottom');
      title = name.clip;
      text(name.inner, words);
      parts.title = name.inner;
      parts.rule = div(`height:${Math.max(1.5, titlePx * 0.03)}px;margin:${titlePx * 0.26}px 0 ${titlePx * 0.3}px;`
        + `background:${muted(72)};transform-origin:${align === 'right' ? '100%' : align === 'center' ? '50%' : '0'} 50%;`
        + `font-size:${titlePx}px;box-shadow:${shadow}`, box);
      if (options.subtitle) {
        const role = masked(`font:500 ${titlePx * 0.46}px/1.3 ${body};color:${muted(86)};letter-spacing:0.16em;`
          + `text-transform:uppercase;${lift}`, box, titlePx * 0.46, 'top');
        sub = role.clip;
        text(role.inner, options.subtitle);
        parts.subtitle = role.inner;
      }
    } else if (look === 'kicker') {
      if (options.subtitle) {
        sub = div(`font:650 ${titlePx * 0.42}px/1.3 ${body};color:${named};letter-spacing:0.15em;`
          + `text-transform:uppercase;margin-bottom:${titlePx * 0.16}px;${lift}`, box);
        text(sub, options.subtitle);
      }
      title = div(`font:600 ${titlePx}px/1.12 ${display};color:${style.text};letter-spacing:-0.012em;${lift}`, box);
      text(title, words);
    } else if (look === 'cinema') {
      title = div(`font:500 ${titlePx}px/1.2 ${display};color:${style.text};text-transform:uppercase;`
        + `letter-spacing:0.24em;margin-right:-0.24em;${lift}`, box);
      text(title, words);
      if (options.subtitle) {
        sub = div(`font:400 ${titlePx * 0.62}px/1.35 ${body};color:${muted(78)};letter-spacing:0.02em;`
          + `margin-top:${titlePx * 0.32}px;${lift}`, box);
        text(sub, options.subtitle);
      }
    } else {
      // bold: each line on its own block, the blocks at the label's side.
      box.style.display = 'flex';
      box.style.flexDirection = 'column';
      box.style.alignItems = align === 'right' ? 'flex-end' : align === 'center' ? 'center' : 'flex-start';
      const ink = readableOn(named);
      const blockName = div(`background:${named};padding:${titlePx * 0.14}px ${titlePx * 0.32}px `
        + `${titlePx * 0.12}px;max-width:100%;box-sizing:border-box`, box);
      title = div(`font:800 ${titlePx}px/1.08 ${display};color:${ink};text-transform:uppercase;letter-spacing:0.005em`,
        blockName);
      text(title, words);
      parts.blocks = [{ block: blockName, words: title }];
      if (options.subtitle) {
        const blockRole = div(`background:${style.background};padding:${titlePx * 0.12}px ${titlePx * 0.32}px;`
          + 'max-width:100%;box-sizing:border-box', box);
        sub = div(`font:650 ${titlePx * 0.46}px/1.25 ${body};color:${style.text};text-transform:uppercase;`
          + 'letter-spacing:0.08em', blockRole);
        text(sub, options.subtitle);
        parts.blocks.push({ block: blockRole, words: sub });
      }
    }
    if (style.bar) {
      const pad = look === 'panel' ? titlePx * 0.34 : 0;
      div(`position:absolute;left:${pad * 0.8}px;top:${pad * 0.62 || titlePx * 0.12}px;`
        + `bottom:${pad * 0.62 || titlePx * 0.12}px;width:${Math.max(2, titlePx * 0.085)}px;border-radius:${titlePx}px;`
        + `background:${style.accent}`, box);
    }
    return { element: box, title, subtitle: sub, titlePx, style, look, parts };
  }

  // How the panel look shows at t: on its first frame already, small and
  // faint (three quarters of its size, half its strength) and readable, as
  // measured labels are on their cut; whole a tenth of a second later, out
  // of a light blur; cut at its end, or faded in its last 0.15 s with exit
  // 'fade'. `blur` is in pixels: 0.12 of the title's size makes the cut
  // frame a smudge at 9:16.
  function entrance(t, start, end, exit, titlePx) {
    const { ease, seg } = motion();
    const enter = seg(t, start, ENTER, ease.arrive);
    const leave = exit === 'fade' ? 1 - seg(t, end - FADE, FADE, ease.exit) : 1;
    return {
      enter, leave, opacity: Math.min(FROM_OPACITY + (1 - FROM_OPACITY) * enter, leave),
      scale: FROM_SCALE + (1 - FROM_SCALE) * enter, blur: titlePx * 0.03 * (1 - enter),
    };
  }

  // The seconds a look's entrance takes in a label of start to end.
  function enterLength(look, start, end) {
    const most = LOOKS[look].enter;
    if (!Number.isFinite(end)) return most;
    return Math.min(most, Math.max(ENTER, ENTER_SHARE * (end - start)));
  }

  // How a look's parts show at t, besides its place: its opacity and scale
  // over all, and each part's own move. Returns what the box takes.
  function animate(made, t, start, end, exit) {
    const { ease, seg, lerp } = motion();
    const { look, parts, titlePx } = made;
    if (look === 'panel') return entrance(t, start, end, exit, titlePx);
    const length = enterLength(look, start, end);
    const out = Math.min(LOOKS[look].out, 0.25 * (end - start));
    const leave = exit === 'fade' && Number.isFinite(end) ? 1 - seg(t, end - out, out, ease.exit) : 1;
    // The entrance's clock: already HEAD of the way in on the first frame.
    const p = (t - start) / length + HEAD;
    const at = (from, span) => settle((p - from) / span);
    const lineIn = (node, share, rise, fade = true) => {
      node.style.transform = `translateY(${(1 - share) * rise}px)`;
      if (fade) node.style.opacity = String(share);
    };
    let blur = 0;
    if (look === 'plain') {
      const name = at(0, 1);
      lineIn(made.title, name, titlePx * 0.3, false);
      made.title.style.opacity = String(0.4 + 0.6 * name);
      blur = (1 - name) * titlePx * 0.05;
      if (made.subtitle) lineIn(made.subtitle, at(0.25, 1), titlePx * 0.3);
    } else if (look === 'hairline') {
      // The rule is drawn from the cut frame on: over half of it there.
      const rule = ease.arrive(Math.min(1, p / 0.8));
      parts.rule.style.transform = `scaleX(${rule})`;
      // Each line out of the rule: hidden under the clip's edge, in, and the
      // clip lifted once it is in, so its shade is whole.
      const name = at(0.2, 0.85);
      lineIn(parts.title, name, parts.title.offsetHeight * 1.2, false);
      made.title.style.overflow = name >= 0.999 ? 'visible' : 'hidden';
      if (parts.subtitle) {
        const role = at(0.32, 0.85);
        lineIn(parts.subtitle, role, -parts.subtitle.offsetHeight * 1.2, false);
        made.subtitle.style.overflow = role >= 0.999 ? 'visible' : 'hidden';
      }
    } else if (look === 'kicker') {
      if (made.subtitle) {
        const tag = at(0, 0.9);
        const from = made.element.style.textAlign === 'right' ? 1 : -1;
        made.subtitle.style.transform = `translateX(${from * (1 - tag) * titlePx * 0.3}px)`;
        made.subtitle.style.opacity = String(0.4 + 0.6 * tag);
      }
      const name = at(made.subtitle ? 0.18 : 0, 1);
      lineIn(made.title, name, titlePx * 0.3, false);
      made.title.style.opacity = String(0.4 + 0.6 * name);
    } else if (look === 'cinema') {
      const shown = at(0, 1);
      made.title.style.opacity = String(shown);
      blur = (1 - shown) * titlePx * 0.1;
      // The capitals close in over the label's time, at most six seconds.
      const span = Number.isFinite(end) ? Math.min(6, end - start) : 6;
      const close = seg(t, start, span);
      const spacing = lerp(0.3, 0.2, close);
      made.title.style.letterSpacing = `${spacing}em`;
      made.title.style.marginRight = `${-spacing}em`;
      if (made.subtitle) made.subtitle.style.opacity = String(at(0.45, 1));
    } else {
      parts.blocks.forEach(({ block, words }, i) => {
        const wipe = settle((p - 0.2 * i) / 0.6);
        const side = made.element.style.alignItems;
        const hide = (1 - wipe) * 100;
        block.style.clipPath = side === 'flex-end' ? `inset(0 0 0 ${hide}%)`
          : side === 'center' ? `inset(0 ${hide / 2}% 0 ${hide / 2}%)` : `inset(0 ${hide}% 0 0)`;
        // The words come with their block: faint while it opens, whole once
        // it covers most of them, never outside it or the safe area.
        words.style.opacity = String(Math.min(1, wipe * 1.3));
      });
    }
    return { enter: Math.min(1, Math.max(0, p - HEAD)), leave, opacity: leave, scale: 1, blur };
  }

  function mount(parent, given) {
    const options = { ...DEFAULTS, ...given, style: { ...(given && given.style) } };
    const [w, h] = frameSize();
    const made = labelBox(options, w, h);
    const { element: box, titlePx, style } = made;
    parent.appendChild(box);
    // The widest the box may be: from its anchor to the title-safe edge on
    // the side it grows to, or the whole safe width when centred.
    function fit(anchor) {
      const inset = (w * (1 - TITLE_SAFE)) / 2;
      const ax = anchor.x * w;
      const room = options.align === 'right' ? ax - inset
        : options.align === 'center' ? 2 * Math.min(ax - inset, w - inset - ax) : w - inset - ax;
      box.style.maxWidth = `${Math.max(titlePx * 4, room)}px`;
    }

    // The pointer: a dot on the point and a line from the box's nearest side.
    const svgNS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(svgNS, 'svg');
    svg.setAttribute('width', w);
    svg.setAttribute('height', h);
    svg.style.cssText = 'position:absolute;left:0;top:0;overflow:visible;pointer-events:none;opacity:0';
    const line = document.createElementNS(svgNS, 'line');
    line.setAttribute('stroke', style.accent);
    line.setAttribute('stroke-width', Math.max(1.5, titlePx * 0.07));
    line.setAttribute('stroke-linecap', 'round');
    const dot = document.createElementNS(svgNS, 'circle');
    dot.setAttribute('fill', style.accent);
    const ring = document.createElementNS(svgNS, 'circle');
    ring.setAttribute('fill', 'none');
    ring.setAttribute('stroke', style.text);
    ring.setAttribute('stroke-width', Math.max(1, titlePx * 0.05));
    svg.append(line, ring, dot);
    parent.insertBefore(svg, box);

    const state = { anchor: options.anchor, pointer: options.pointer };
    fit(state.anchor);

    function set(update) {
      if (update.anchor) {
        state.anchor = update.anchor;
        fit(state.anchor);
      }
      if ('pointer' in update) state.pointer = update.pointer;
    }

    function draw(t) {
      const { ease, seg } = motion();
      // A label shows on the frames its times name, as an overlay does
      // (the whole-frame rule): a frame's middle inside start to end. A
      // shot's start rounded to six decimals lies a hair after its frame.
      const half = 0.5 / ((globalThis.vt && globalThis.vt.clip && globalThis.vt.clip.fps) || 30);
      const visible = t + half > options.start && t + half <= options.end;
      if (!visible) {
        box.style.opacity = '0';
        svg.style.opacity = '0';
        return;
      }
      const look = animate(made, t, options.start, options.end, options.exit);
      const bw = box.offsetWidth;
      const bh = box.offsetHeight;
      const ax = state.anchor.x * w;
      const ay = state.anchor.y * h;
      const left = options.align === 'right' ? ax - bw : options.align === 'center' ? ax - bw / 2 : ax;
      const top = ay - bh / 2;
      const origin = options.align === 'right' ? '100% 50%' : options.align === 'center' ? '50% 50%' : '0% 50%';
      box.style.transformOrigin = origin;
      box.style.transform = `translate(${left}px, ${top}px) scale(${look.scale})`;
      // On its first frame it already shows: the cut lands on it.
      box.style.opacity = String(look.opacity);
      box.style.filter = look.blur > 0.01 ? `blur(${look.blur}px)` : '';

      if (!state.pointer) {
        svg.style.opacity = '0';
        return;
      }
      const px = state.pointer.x * w;
      const py = state.pointer.y * h;
      // The line leaves the box from the middle of its side nearest the point.
      const cx = left + bw / 2;
      const cy = top + bh / 2;
      let sx;
      let sy;
      if (Math.abs(px - cx) / bw > Math.abs(py - cy) / bh) {
        sx = px < cx ? left : left + bw;
        sy = cy;
      } else {
        sx = cx;
        sy = py < cy ? top : top + bh;
      }
      const drawn = seg(t, options.start + ENTER * 0.5, POINTER_DRAW, ease.move);
      line.setAttribute('x1', sx);
      line.setAttribute('y1', sy);
      line.setAttribute('x2', sx + (px - sx) * drawn);
      line.setAttribute('y2', sy + (py - sy) * drawn);
      const r = titlePx * 0.16;
      dot.setAttribute('cx', px);
      dot.setAttribute('cy', py);
      dot.setAttribute('r', r * seg(t, options.start, ENTER, ease.overshoot(1.2)));
      ring.setAttribute('cx', px);
      ring.setAttribute('cy', py);
      ring.setAttribute('r', r * 1.9);
      ring.setAttribute('opacity', String(0.9 * drawn));
      svg.style.opacity = String(look.leave);
    }

    return { element: box, pointer: svg, set, draw };
  }

  // Where a position preset puts a label, by its alignment. In a tall
  // frame the lower third sits above the band at the bottom that the apps
  // cover with their captions and buttons (the lowest 35%).
  function anchorOf(position, align, anchor) {
    if (position === 'anchor') return anchor;
    const [w, h] = frameSize();
    const x = align === 'right' ? 0.9 : align === 'center' ? 0.5 : 0.1;
    const low = h > w * 1.15 ? 0.6 : 0.74;
    const y = position === 'upper-third' ? 0.22 : position === 'middle' ? 0.5 : low;
    return { x, y };
  }

  globalThis.vtStepLabel = {
    mount, box: labelBox, entrance, anchorOf, lookOf, readableOn, shade, greek: (value) => GREEK.test(value),
    LOOKS: Object.keys(LOOKS), SHADED, ENTER, FADE, FROM_SCALE,
    ENTRANCE: Object.fromEntries(Object.entries(LOOKS).map(([look, { enter }]) => [look, enter])),
  };
})();
