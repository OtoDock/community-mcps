// Motion helpers for pages the tool renders. Load it with a script tag:
//
//   <script src="/__kit__/vt-motion.js"></script>
//
// Everything here is a function of the frame's time t, in seconds, so a
// clip renders the same at any speed and from any frame. A helper that
// moves elements registers itself with the runtime (vt.frame) and returns
// the second it ends at, so the next beat can start from it.
//
// The numbers (eases by role, stagger between words and lines, exits
// shorter than entrances, how long text is held, the safe areas) follow the
// motion guide of HeyGen's HyperFrames, https://github.com/heygen-com/hyperframes
// (Apache-2.0). The code is the tool's own.
(() => {
  'use strict';

  const clamp = (x, low = 0, high = 1) => Math.min(high, Math.max(low, x));
  const lerp = (a, b, x) => a + (b - a) * x;

  // Eases by role. Things arrive fast and settle, move between two rests
  // evenly, and leave by speeding up. Linear is for turning and progress.
  const ease = {
    linear: (x) => x,
    arrive: (x) => (x >= 1 ? 1 : 1 - 2 ** (-10 * x)),
    move: (x) => (x < 0.5 ? 4 * x * x * x : 1 - (-2 * x + 2) ** 3 / 2),
    exit: (x) => x * x * x * x,
    // Past the target and back, for shapes. Never for text or interface.
    overshoot: (amount = 1.4) => (x) => 1 + (amount + 1) * (x - 1) ** 3 + amount * (x - 1) ** 2,
  };

  // A spring from 0 to 1 over x in 0..1, by its damping ratio: 1 does not
  // bounce, 0.7 to 0.85 is a restrained settle, 0.4 to 0.6 is playful.
  function spring(damping = 0.8) {
    const zeta = clamp(damping, 0.05, 1);
    // The stiffness that leaves about a thousandth to go at x = 1, so the
    // end is no visible step.
    if (zeta >= 1) {
      const critical = 9.2335;
      return (x) => (x >= 1 ? 1 : 1 - Math.exp(-critical * x) * (1 + critical * x));
    }
    const omega = Math.log(1000 / Math.sqrt(1 - zeta * zeta)) / zeta;
    const damped = omega * Math.sqrt(1 - zeta * zeta);
    return (x) => (x >= 1 ? 1 : 1 - Math.exp(-zeta * omega * x)
      * (Math.cos(damped * x) + ((zeta * omega) / damped) * Math.sin(damped * x)));
  }

  // The eased share of a stretch of time that has passed at t: 0 before
  // `start`, 1 after `start + duration`.
  // A frame's time is a fraction, so a stretch that ends on a frame can be
  // a hair short of 1 there: within a billionth of an end it is the end.
  function seg(t, start, duration, curve = ease.linear) {
    if (duration <= 0) return t >= start ? 1 : 0;
    const share = clamp((t - start) / duration);
    return curve(share > 1 - 1e-9 ? 1 : share < 1e-9 ? 0 : share);
  }

  // The same numbers for the same seed, on every run.
  function rng(seed = 1) {
    let state = (seed >>> 0) || 1;
    return () => {
      state = (state + 0x6d2b79f5) >>> 0;
      let mixed = Math.imul(state ^ (state >>> 15), 1 | state);
      mixed = (mixed + Math.imul(mixed ^ (mixed >>> 7), 61 | mixed)) ^ mixed;
      return ((mixed ^ (mixed >>> 14)) >>> 0) / 4294967296;
    };
  }

  // Smooth noise in -1..1 along one axis, for drift and shake.
  function noise(seed = 1) {
    const at = (i) => rng(seed * 7919 + i * 104729)() * 2 - 1;
    return (x) => {
      const whole = Math.floor(x);
      const part = x - whole;
      return lerp(at(whole), at(whole + 1), part * part * (3 - 2 * part));
    };
  }

  const times = {
    wordStagger: 0.11,   // between words: 60 to 120 ms
    lineStagger: 0.06,   // between lines or list items: 40 to 80 ms
    enter: 0.5,
    exitShare: 0.55,     // an exit takes about half its entrance
    label: 0.3,          // a label's blur-in
    count: 1.4,          // a number counts up in 1.2 to 1.6 s, then holds
    // How long text stays readable: half a second and 0.3 s a word.
    hold: (text) => 0.5 + 0.3 * String(text).trim().split(/\s+/).filter(Boolean).length,
  };

  // The middle 90% of the frame holds everything that matters, the middle
  // 80% holds every title.
  function safe(kind = 'title') {
    const share = kind === 'action' ? 0.9 : 0.8;
    const { width, height } = window.vt ? window.vt.clip : { width: innerWidth, height: innerHeight };
    const [w, h] = [width || innerWidth, height || innerHeight];
    const [inside, tall] = [Math.round(w * share), Math.round(h * share)];
    return { left: Math.round((w - inside) / 2), top: Math.round((h - tall) / 2), width: inside, height: tall };
  }

  function list(target) {
    if (typeof target === 'string') return [...document.querySelectorAll(target)];
    if (target instanceof Element) return [target];
    return [...target];
  }

  function register(step) {
    if (window.vt) window.vt.frame(step);
    return step;
  }

  // An element's text as one span a word, a line or a letter, so each can
  // move alone. Lines are found from where the words wrap, so call it once
  // the fonts are loaded. A screen reader still gets the whole text.
  function split(element, by = 'words') {
    const text = element.textContent;
    element.setAttribute('aria-label', text);
    element.textContent = '';
    const piece = (content) => {
      const span = document.createElement('span');
      span.textContent = content;
      span.setAttribute('aria-hidden', 'true');
      span.style.display = 'inline-block';
      span.style.whiteSpace = 'pre';
      return span;
    };
    if (by === 'chars') {
      const spans = [...text].map(piece);
      element.append(...spans);
      return spans.filter((span) => span.textContent.trim());
    }
    const words = text.split(/(\s+)/).filter(Boolean).map((part) => (part.trim() ? piece(part) : part));
    element.append(...words);
    const spans = words.filter((part) => typeof part !== 'string');
    if (by !== 'lines') return spans;
    const lines = [];
    let top = null;
    for (const span of spans) {
      const y = span.offsetTop;
      if (top === null || Math.abs(y - top) > 1) lines.push([]);
      top = y;
      lines[lines.length - 1].push(span);
    }
    return lines;
  }

  function place(element, share, from) {
    const rest = 1 - share;
    const moves = [];
    if (from.x || from.y) moves.push(`translate(${(from.x || 0) * rest}px, ${(from.y || 0) * rest}px)`);
    if (from.scale !== undefined) moves.push(`scale(${lerp(from.scale, 1, share)})`);
    if (from.rotate) moves.push(`rotate(${from.rotate * rest}deg)`);
    element.style.transform = moves.join(' ');
    element.style.opacity = String(lerp(from.opacity === undefined ? 0 : from.opacity, 1, share));
    element.style.filter = from.blur && rest > 0.001 ? `blur(${from.blur * rest}px)` : '';
  }

  // Elements arrive one after the other from the same side. `from` is
  // where each starts: an offset in px, a scale, a blur in px, an opacity.
  // An entry of `targets` may be a list (a line of words): it arrives as one.
  function enter(targets, { at = 0, duration = times.enter, stagger = times.wordStagger,
                            from = { y: 28, opacity: 0 }, curve = ease.arrive } = {}) {
    const groups = list(targets).map((entry) => (Array.isArray(entry) ? entry : [entry]));
    register((t) => {
      groups.forEach((group, index) => {
        const share = seg(t, at + index * stagger, duration, curve);
        for (const element of group) place(element, share, from);
      });
    });
    return at + Math.max(0, groups.length - 1) * stagger + duration;
  }

  // The same way out, sooner: all together unless a stagger is given.
  function exit(targets, { at = 0, duration = times.enter * times.exitShare, stagger = 0,
                           to = { y: -16, opacity: 0 }, curve = ease.exit } = {}) {
    const groups = list(targets).map((entry) => (Array.isArray(entry) ? entry : [entry]));
    register((t) => {
      if (t < at) return;
      groups.forEach((group, index) => {
        const share = 1 - seg(t, at + index * stagger, duration, curve);
        for (const element of group) place(element, share, to);
      });
    });
    return at + Math.max(0, groups.length - 1) * stagger + duration;
  }

  // A label's entrance: out of a blur, a little smaller, in a third of a second.
  function blurIn(targets, { at = 0, duration = times.label, blur = 14, scale = 0.94, stagger = 0 } = {}) {
    return enter(targets, { at, duration, stagger, from: { blur, scale, opacity: 0 }, curve: ease.arrive });
  }

  // Text typed a key at a time, each key a little early or late, the same
  // on every run. Returns the end and the second of every key, for sounds.
  function typist(element, text, { at = 0, rate = 18, jitter = 0.35, seed = 1, caret = '' } = {}) {
    const random = rng(seed);
    const letters = [...text];
    let clock = at;
    const keys = letters.map(() => {
      clock += (1 / rate) * (1 + (random() * 2 - 1) * jitter);
      return clock;
    });
    register((t) => {
      let shown = 0;
      while (shown < keys.length && keys[shown] <= t) shown += 1;
      element.textContent = letters.slice(0, shown).join('') + (shown < letters.length ? caret : '');
    });
    return { end: clock, keys };
  }

  // A number that counts up and stops. Its digits keep their width.
  function counter(element, { from = 0, to = 100, at = 0, duration = times.count, curve = ease.arrive,
                              format = (value) => Math.round(value).toLocaleString('en-US') } = {}) {
    element.style.fontVariantNumeric = 'tabular-nums';
    register((t) => { element.textContent = format(lerp(from, to, seg(t, at, duration, curve))); });
    return at + duration;
  }

  // Something always moves: a slow push in (or out) on a picture or a
  // whole scene, a few percent over its time on screen.
  function drift(target, { at = 0, rate = 0.015, x = 0, y = 0, origin = '50% 50%' } = {}) {
    const elements = list(target);
    register((t) => {
      const passed = Math.max(0, t - at);
      for (const element of elements) {
        element.style.transformOrigin = origin;
        element.style.transform = `translate(${x * passed}px, ${y * passed}px) scale(${1 + rate * passed})`;
      }
    });
  }

  // A camera over a stage: the stage element is moved and scaled so that
  // the point (x, y) of it sits in the middle of the frame at each key's
  // time. Zoom runs through its logarithm, so a move from 1 to 4 passes 2
  // halfway. Keys: [{ t, x, y, zoom }], held until the next one starts
  // (`move` seconds before its time).
  function camera(stage, keys, { move = 0.8, curve = ease.move } = {}) {
    const sorted = [...keys].sort((a, b) => a.t - b.t);
    const frame = () => (window.vt && window.vt.clip.width
      ? [window.vt.clip.width, window.vt.clip.height] : [innerWidth, innerHeight]);
    const view = (t) => {
      let now = sorted[0];
      for (let i = 1; i < sorted.length; i += 1) {
        const next = sorted[i];
        const share = seg(t, next.t - move, move, curve);
        if (share <= 0) break;
        now = {
          x: lerp(now.x, next.x, share), y: lerp(now.y, next.y, share),
          zoom: Math.exp(lerp(Math.log(now.zoom || 1), Math.log(next.zoom || 1), share)),
        };
      }
      return now;
    };
    stage.style.transformOrigin = '0 0';
    register((t) => {
      const { x, y, zoom = 1 } = view(t);
      const [width, height] = frame();
      stage.style.transform = `translate(${width / 2 - x * zoom}px, ${height / 2 - y * zoom}px) scale(${zoom})`;
    });
    return view;
  }

  // A pointer that travels between points on a slight arc and rings where
  // it clicks. Points: [{ t, x, y, click }] in the frame's px.
  function cursor(points, { size = 28, colour = '#ffffff', move = 0.6, parent = document.body } = {}) {
    const sorted = [...points].sort((a, b) => a.t - b.t);
    const pointer = document.createElement('div');
    pointer.style.cssText = `position:absolute;left:0;top:0;width:${size}px;height:${size}px;z-index:9999;`
      + 'pointer-events:none;will-change:transform;';
    pointer.innerHTML = `<svg viewBox="0 0 24 24" width="${size}" height="${size}"><path d="M4 2l15 9-6.5 1.5L9 19z" `
      + `fill="${colour}" stroke="#000" stroke-width="1.2" stroke-linejoin="round"/></svg>`;
    const ring = document.createElement('div');
    ring.style.cssText = `position:absolute;left:0;top:0;width:${size}px;height:${size}px;border-radius:50%;`
      + `border:2px solid ${colour};pointer-events:none;opacity:0;z-index:9998;`;
    parent.append(ring, pointer);
    register((t) => {
      let [x, y] = [sorted[0].x, sorted[0].y];
      for (let i = 1; i < sorted.length; i += 1) {
        const [a, b] = [sorted[i - 1], sorted[i]];
        const share = seg(t, b.t - move, move, ease.move);
        if (share <= 0) break;
        const lift = Math.sin(Math.PI * share) * Math.hypot(b.x - a.x, b.y - a.y) * 0.08;
        x = lerp(a.x, b.x, share);
        y = lerp(a.y, b.y, share) - lift;
      }
      pointer.style.transform = `translate(${x}px, ${y}px)`;
      const click = sorted.filter((point) => point.click && t >= point.t).pop();
      const since = click ? t - click.t : 1;
      ring.style.opacity = String(click ? 1 - seg(since, 0, 0.45, ease.arrive) : 0);
      if (click) {
        ring.style.transform = `translate(${click.x - size / 2}px, ${click.y - size / 2}px) `
          + `scale(${lerp(0.4, 1.8, seg(since, 0, 0.45, ease.arrive))})`;
      }
    });
    return pointer;
  }

  globalThis.vtMotion = {
    clamp, lerp, ease, spring, seg, rng, noise, times, safe, split, enter, exit, blurIn, typist, counter,
    drift, camera, cursor,
  };
})();
