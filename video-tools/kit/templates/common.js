// What the template pages share: the frame's size, the brand's fonts loaded
// before the first frame, text fitted to the frame, words split for motion,
// numbers formatted, and one way to place an element for a frame.
//
//   <script src="/__kit__/vt-motion.js"></script>
//   <script src="/__kit__/templates/common.js"></script>
//
// Nothing here keeps time: a page builds once its fonts are in, then draws
// every frame from t alone (window.vtRender).
(() => {
  'use strict';

  const M = globalThis.vtMotion;
  if (!M) throw new Error('common.js needs /__kit__/vt-motion.js loaded before it');
  const root = document.documentElement;
  const { clamp, times } = M;

  function css(name, fallback = '') {
    return getComputedStyle(root).getPropertyValue(name).trim() || fallback;
  }

  // The frame in px and the clip's length, from the runtime (the CSS
  // variables the tool sets are the same numbers).
  function frame(duration = 3) {
    const clip = (globalThis.vt && globalThis.vt.clip) || {};
    const w = clip.width || parseFloat(css('--vt-w')) || innerWidth;
    const h = clip.height || parseFloat(css('--vt-h')) || innerHeight;
    return {
      w, h, short: Math.min(w, h), fps: clip.fps || 30, duration: clip.duration || duration,
      portrait: h > w * 1.15, landscape: w > h * 1.15,
    };
  }

  // The brand's background over the whole frame, or nothing at all. With
  // nothing, what the page draws gets a soft shade of the background colour
  // around it (unless `shade` is false), so it reads over any footage.
  function backdrop(fill, { shade = true } = {}) {
    const value = fill ? 'var(--vt-background)' : 'transparent';
    root.style.background = value;
    document.body.style.background = value;
    if (!fill && shade) {
      const stage = document.getElementById('stage');
      if (stage) {
        stage.style.filter = 'drop-shadow(0 0 calc(var(--vt-short) * 0.012) '
          + 'color-mix(in srgb, var(--vt-background) 55%, transparent))';
      }
    }
    return Boolean(fill);
  }

  // Seconds the clip's frame 0 is into the build: a page with a background
  // is its own thumbnail, so its first frame already shows something.
  function lead(fill, seconds = 0.2) {
    return fill ? seconds : 0;
  }

  // Every face the page draws, loaded for every character it shows, before
  // the first frame: a glyph asked for later would not be served.
  async function fonts(text = '') {
    const sample = `${text} ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.,:;!?%+-\u2212·$€£°`;
    const loads = [];
    for (const name of ['--vt-display', '--vt-text-font']) {
      const family = css(name, 'sans-serif');
      for (const weight of [400, 700]) {
        loads.push(document.fonts.load(`${weight} 40px ${family}`, sample).catch(() => []));
      }
    }
    await Promise.all(loads);
    await document.fonts.ready;
  }

  // A picture loaded and decoded before the first frame, or null when there
  // is none or it cannot be shown.
  async function picture(src) {
    if (!src) return null;
    const image = new Image();
    image.decoding = 'sync';
    image.src = src;
    try {
      await image.decode();
    } catch (error) {
      return null;
    }
    return image;
  }

  function el(tag, className, parent, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (parent) parent.appendChild(node);
    return node;
  }

  // An element's place for a frame: an offset in px, a scale, an opacity and
  // a blur in px.
  function pose(node, { x = 0, y = 0, scale = 1, opacity = 1, blur = 0 } = {}) {
    node.style.transform = `translate(${x}px, ${y}px) scale(${scale})`;
    node.style.opacity = String(clamp(opacity));
    node.style.filter = blur > 0.05 ? `blur(${blur}px)` : '';
  }

  // The font size, from `size` down to `min`, at which `fits()` holds: the
  // largest that does, or `min`.
  function fit(node, size, min, fits) {
    let px = size;
    for (let i = 0; i < 60; i += 1) {
      node.style.fontSize = `${px}px`;
      if (px <= min || fits(px)) break;
      px = Math.max(min, px * 0.95);
    }
    return px;
  }

  // How many lines a block of text takes at its line height.
  function lineCount(node, px, lineHeight) {
    return Math.max(1, Math.round(node.offsetHeight / (px * lineHeight)));
  }

  // A text fitted to a box: at most `lines` lines of at most `width` px,
  // the largest size from `size` down to `min`; below `min` only when a
  // word alone is wider than the box, down to `floor`. With `shrink` the
  // element is then only as wide as its longest line.
  function fitText(node, { size, min, width, lines = 2, lineHeight = 1.1, height = Infinity, floor = min * 0.6,
                           shrink = false }) {
    node.style.width = `${width}px`;
    node.style.lineHeight = String(lineHeight);
    const inside = (px) => node.scrollWidth <= width + 0.5 && node.offsetHeight <= height + 0.5;
    let px = fit(node, size, min, (at) => inside(at) && lineCount(node, at, lineHeight) <= lines);
    if (!inside(px)) px = fit(node, px, floor, inside);
    if (shrink) {
      node.style.width = 'max-content';
      node.style.maxWidth = `${width}px`;
    }
    return px;
  }

  // A title fitted to a box: at least 4% of the frame's height on at most
  // `lines` lines; smaller (down to 2.8%) only when it cannot be done.
  function fitTitle(node, { size, width, lines = 2, lineHeight = 1.06, height = Infinity, shrink = false }, f = frame()) {
    let px = fitText(node, { size, min: 0.04 * f.h, width, lines, lineHeight, height, shrink });
    if (lineCount(node, px, lineHeight) > lines || node.offsetHeight > height + 0.5) {
      if (shrink) node.style.width = `${width}px`;
      px = fitText(node, { size: px, min: 0.028 * f.h, width, lines, lineHeight, height, shrink });
    }
    return px;
  }

  // The words of a text in spans of their own, the spaces kept between them.
  // The element keeps the whole text for a screen reader.
  function words(node, text) {
    node.textContent = '';
    node.setAttribute('aria-label', text);
    const spans = [];
    String(text).split(/(\s+)/).filter(Boolean).forEach((part) => {
      if (!part.trim()) {
        node.appendChild(document.createTextNode(' '));
        return;
      }
      const span = el('span', 'w', node, part);
      span.setAttribute('aria-hidden', 'true');
      spans.push(span);
    });
    return spans;
  }

  // Word spans grouped by the line they sit on (call once laid out).
  function lines(spans) {
    const out = [];
    let top = null;
    for (const span of spans) {
      const y = span.offsetTop;
      if (top === null || Math.abs(y - top) > 2) out.push([]);
      top = y;
      out[out.length - 1].push(span);
    }
    return out;
  }

  // A word as it is compared: lower case, without punctuation or accents.
  function bare(word) {
    return String(word).toLowerCase().normalize('NFKD').replace(/[^\p{L}\p{N}]+/gu, '');
  }

  // Which of a phrase's words are emphasised: each emphasis entry is a word,
  // or a few words in a row, matched without case or punctuation.
  function emphasised(phraseWords, entries) {
    const keys = phraseWords.map(bare);
    const marked = keys.map(() => false);
    for (const entry of entries || []) {
      const want = String(entry).split(/\s+/).map(bare).filter(Boolean);
      if (!want.length) continue;
      for (let i = 0; i + want.length <= keys.length; i += 1) {
        if (want.every((key, k) => keys[i + k] === key)) want.forEach((_, k) => { marked[i + k] = true; });
      }
    }
    return marked;
  }

  // A number with its decimals and thousands separators.
  function number(value, decimals = 0) {
    const places = clamp(Math.round(decimals || 0), 0, 6);
    let v = Number(value) || 0;
    if (Math.abs(v) < 0.5 * 10 ** -places) v = 0;
    // A true minus sign: as wide as the figures, and level with them.
    return v.toLocaleString('en-US', { minimumFractionDigits: places, maximumFractionDigits: places })
      .replace(/^-/, '\u2212');
  }

  // The second an ending exit starts so that it is over on the clip's last
  // frame, or null when the text could not be held long enough before it.
  function exitAt(arrived, text, length, f = frame()) {
    const start = f.duration - 1 / f.fps - length;
    return start - arrived >= times.hold(text) ? start : null;
  }

  // A safe area ('title', the middle 80%, or 'action', 90%) drawn in by
  // `pad` px on every side, so text placed on its edge (whose glyphs reach a
  // little past its line) and pushed in by the drift stays inside.
  function safe(kind = 'title', pad = 0) {
    const area = M.safe(kind);
    return { left: area.left + pad, top: area.top + pad, width: area.width - 2 * pad, height: area.height - 2 * pad };
  }

  // A slow push while everything holds: 1 to 2% over the clip.
  function drift(t, f, amount = 0.015) {
    return 1 + amount * clamp(t / Math.max(0.1, f.duration));
  }

  globalThis.vtTemplate = {
    css, frame, backdrop, lead, fonts, picture, el, pose, fit, fitText, fitTitle, lineCount, words, lines, bare,
    emphasised, number, exitAt, drift, safe,
  };
})();
