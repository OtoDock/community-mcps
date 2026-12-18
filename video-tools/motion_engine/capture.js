// The fast capture, run inside the page: the page's body is moved into a
// canvas that draws it with drawElementImage, and each frame is encoded in
// the page by a VideoEncoder. The encoded chunks go out in batches through
// the tool's sink, one request at a time, so no call holds the whole clip.
//
// Chromium 159 draws a child of a canvas only when the canvas has
// content="drawable" and the child the attribute drawable, and it gives
// avc1 only on a secure page. A frame is drawn in the canvas's paint event,
// which requestPaint() asks for; the page's fake clock does not hold it.
//
// Once moved, the page sees another document: its body holds only the
// canvas. What the page then does to the body, the root or the scroll is not
// drawn, so the fast way stops at the first frame that does it, and at the
// end the page is put back and its picture held against the last frame.
(() => {
  'use strict';
  if (globalThis.__vtFast) return;

  const SINK = '/__vt_sink__/';
  const BATCH_BYTES = 1 << 20;
  const MAX_BATCHES_IN_FLIGHT = 3;
  const CHECK = 'check';
  const LAST = 'last';
  // A rule that names the body or the root as an element's parent, or as its
  // sibling, stops matching once the body's children are in the stage.
  const PARENT_RULE = /(^|[\s,(])(body|:root)\s*[>+~]/i;

  const st = {
    canvas: null, g: null, stage: null, enc: null, observer: null, watcher: null, fill: '#ffffff', dpr: 1,
    width: 0, height: 0, fps: 30, parts: [], partBytes: 0, sent: 0, seq: 0,
    chain: Promise.resolve(), inFlight: 0, error: null, pageError: null, frames: 0, queueMax: 0, colorSpace: null,
  };

  function clear(colour) {
    return !colour || colour === 'transparent' || /^rgba\(.*,\s*0\)$/.test(colour);
  }

  // The colour under everything: the root's background, else the body's
  // (it propagates to the root), else the browser's white.
  function rootFill() {
    const root = getComputedStyle(document.documentElement).backgroundColor;
    if (!clear(root)) return root;
    const body = document.body ? getComputedStyle(document.body).backgroundColor : '';
    return clear(body) ? '#ffffff' : body;
  }

  // The layout the body gave its children, for the box that holds them now.
  const LAYOUT = ['display', 'flex-direction', 'flex-wrap', 'justify-content', 'align-items', 'align-content',
    'justify-items', 'grid-template-columns', 'grid-template-rows', 'grid-template-areas', 'grid-auto-flow',
    'grid-auto-rows', 'grid-auto-columns', 'row-gap', 'column-gap', 'text-align'];
  const BACKGROUND = ['background-color', 'background-image', 'background-size', 'background-position',
    'background-repeat', 'background-origin', 'background-clip'];

  function stageStyle(width, height) {
    const body = getComputedStyle(document.body);
    const root = getComputedStyle(document.documentElement);
    const rect = document.body.getBoundingClientRect();
    const px = (v) => parseFloat(v) || 0;
    const parts = ['position:relative', 'box-sizing:border-box', `width:${width}px`, 'margin:0', 'border:0',
      `min-height:${height}px`, 'overflow:hidden'];
    for (const name of LAYOUT) parts.push(`${name}:${body.getPropertyValue(name)}`);
    const top = rect.top + px(body.borderTopWidth) + px(body.paddingTop);
    const left = rect.left + px(body.borderLeftWidth) + px(body.paddingLeft);
    const right = width - rect.right + px(body.borderRightWidth) + px(body.paddingRight);
    const bottom = px(body.marginBottom) + px(body.borderBottomWidth) + px(body.paddingBottom);
    parts.push(`padding:${top}px ${right}px ${bottom}px ${left}px`);
    parts.push(`height:${Math.max(height, rect.bottom + px(body.marginBottom))}px`);
    // The background the viewport shows: the root's, or the body's when the
    // root has none.
    const shown = clear(root.backgroundColor) && root.backgroundImage === 'none' ? body : root;
    for (const name of BACKGROUND) parts.push(`${name}:${shown.getPropertyValue(name)}`);
    return parts.join(';');
  }

  function send(blob, name) {
    st.inFlight += 1;
    const sent = st.chain.then(async () => {
      const answer = await fetch(SINK + name, { method: 'POST', body: blob });
      if (!answer.ok) throw new Error(`the tool's sink answered ${answer.status}`);
    });
    st.chain = sent.catch((e) => { st.error = st.error || String(e.message || e); }).finally(() => { st.inFlight -= 1; });
    return st.chain;
  }

  function flushParts() {
    if (!st.parts.length) return;
    const blob = new Blob(st.parts);
    st.sent += st.partBytes;
    st.parts = [];
    st.partBytes = 0;
    send(blob, String(st.seq++));
  }

  function paint() {
    if (!st.canvas.isConnected) return Promise.reject(new Error('the page took the canvas out of its body'));
    return new Promise((done, fail) => {
      st.canvas.addEventListener('paint', () => {
        try {
          const g = st.g;
          g.reset();
          g.fillStyle = st.fill;
          g.fillRect(0, 0, st.canvas.width, st.canvas.height);
          // The element comes at its device pixels: a canvas of the page's
          // device size takes it whole, with no scale of its own.
          g.drawElementImage(st.stage, 0, 0);
          done();
        } catch (e) {
          fail(e);
        }
      }, { once: true });
      st.canvas.requestPaint();
    });
  }

  // Every style rule of the page, inside its @media, @supports and @layer
  // blocks and nested rules too. A sheet the page cannot read is skipped.
  function* rules(list) {
    for (const rule of list) {
      if (rule.selectorText) yield rule;
      if (rule.cssRules) yield* rules(rule.cssRules);
    }
  }

  function parentRule() {
    for (const sheet of document.styleSheets) {
      let list;
      try {
        list = sheet.cssRules;
      } catch (e) {
        continue;
      }
      for (const rule of rules(list)) if (PARENT_RULE.test(rule.selectorText)) return rule.selectorText;
    }
    return '';
  }

  // What the page does that the canvas would not draw: an animation of its
  // root or body, or a scroll.
  function unseen() {
    if (document.documentElement.getAnimations().length || document.body.getAnimations().length) {
      return 'the page animates its root or its body';
    }
    if (scrollX || scrollY) return 'the page scrolls';
    return '';
  }

  // Once the body holds only the fixed canvas the document cannot scroll, so
  // a scroll would do nothing and read as none: the call itself is the sign.
  // A box of the page that scrolls its own content is drawn as it is.
  function watchScroll() {
    const said = () => { st.pageError = st.pageError || 'the page scrolls'; };
    const whole = (node) => node === document.documentElement || node === document.body
      || node === document.scrollingElement;
    for (const name of ['scroll', 'scrollTo', 'scrollBy']) {
      const real = window[name];
      window[name] = function scrolled(...args) { said(); return real.apply(this, args); };
      const own = Element.prototype[name];
      Element.prototype[name] = function scrolled(...args) {
        if (whole(this)) said();
        return own.apply(this, args);
      };
    }
    for (const name of ['scrollTop', 'scrollLeft']) {
      const desc = Object.getOwnPropertyDescriptor(Element.prototype, name);
      Object.defineProperty(Element.prototype, name, {
        ...desc,
        set(value) {
          if (whole(this)) said();
          desc.set.call(this, value);
        },
      });
    }
    const into = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = function scrolled(...args) { said(); return into.apply(this, args); };
  }

  // Moves the page into the canvas. Returns {} when the page can be drawn so,
  // else {why, page}: page says whether the page could change it. Nothing
  // has moved when it refuses.
  async function begin({ width, height, fps, bitrate, codec, fill }) {
    if (typeof HTMLCanvasElement.prototype.requestPaint !== 'function') {
      return { why: 'this browser cannot draw a page into a canvas', page: false };
    }
    if (typeof VideoEncoder !== 'function') return { why: 'this browser has no video encoder in the page', page: false };
    const config = {
      codec, width, height, bitrate, bitrateMode: 'variable', framerate: fps, latencyMode: 'quality',
      hardwareAcceleration: 'prefer-software', avc: { format: 'annexb' },
    };
    const support = await VideoEncoder.isConfigSupported(config).catch(() => ({ supported: false }));
    if (!support.supported) {
      return { why: `this browser cannot encode ${codec} at ${width}x${height} in the page`, page: false };
    }
    if (!document.body) return { why: 'the page has no body', page: true };
    if (document.querySelector('iframe, frame, object, embed')) return { why: 'the page holds a frame', page: true };
    const rule = parentRule();
    if (rule) return { why: `a style rule names the body or the root as a parent (${rule.slice(0, 60)})`, page: true };
    const now = unseen();
    if (now) return { why: now, page: true };
    st.width = width;
    st.height = height;
    st.fps = fps;
    st.dpr = devicePixelRatio || 1;
    st.fill = fill || rootFill();
    const stage = document.createElement('div');
    stage.setAttribute('drawable', '');
    stage.style.cssText = stageStyle(width, height);
    const canvas = document.createElement('canvas');
    canvas.setAttribute('content', 'drawable');
    canvas.width = Math.round(width * st.dpr);
    canvas.height = Math.round(height * st.dpr);
    canvas.style.cssText = `position:fixed;left:0;top:0;width:${width}px;height:${height}px;margin:0;padding:0;border:0;`
      + 'display:block;z-index:2147483647';
    const moving = Array.from(document.body.childNodes);
    for (const node of moving) stage.appendChild(node);
    canvas.appendChild(stage);
    document.body.appendChild(canvas);
    // What the page adds to its body later joins the drawn box.
    st.observer = new MutationObserver((records) => {
      for (const record of records) {
        for (const node of record.addedNodes) if (node !== canvas) stage.appendChild(node);
      }
    });
    st.observer.observe(document.body, { childList: true });
    // A change to the root's, the body's or the canvas's attributes is not
    // drawn the same in the canvas.
    st.watcher = new MutationObserver((records) => {
      const what = records[0].target === canvas ? 'the canvas that holds it' : `its <${records[0].target.localName}>`;
      st.pageError = st.pageError || `the page changed ${what}`;
    });
    for (const node of [document.documentElement, document.body, canvas]) st.watcher.observe(node, { attributes: true });
    watchScroll();
    st.canvas = canvas;
    st.stage = stage;
    st.g = canvas.getContext('2d');
    st.enc = new VideoEncoder({
      output: (chunk, metadata) => {
        if (!st.colorSpace && metadata && metadata.decoderConfig && metadata.decoderConfig.colorSpace) {
          st.colorSpace = metadata.decoderConfig.colorSpace;
        }
        const bytes = new Uint8Array(chunk.byteLength);
        chunk.copyTo(bytes);
        st.parts.push(bytes);
        st.partBytes += bytes.byteLength;
        if (st.partBytes >= BATCH_BYTES) flushParts();
      },
      error: (e) => { st.error = st.error || String(e.message || e); },
    });
    st.enc.configure(config);
    return {};
  }

  // Why the page cannot go on in the canvas, or ''.
  function refused() {
    if (st.pageError) return st.pageError;
    if (!st.canvas.isConnected) return 'the page took the canvas out of its body';
    return unseen();
  }

  // The first frame drawn, as a PNG to the sink, for the tool to hold
  // against its own picture of the page before the canvas came.
  async function check() {
    await paint();
    const blob = await new Promise((done) => st.canvas.toBlob(done, 'image/png'));
    await send(blob, CHECK);
    if (st.error) throw new Error(st.error);
  }

  // One frame drawn and encoded. Returns {} or {page: why} when the page did
  // what the canvas does not draw; a browser's failure throws.
  async function frame(n) {
    if (st.error) throw new Error(st.error);
    const why = refused();
    if (why) return { page: why };
    await paint();
    const picture = new VideoFrame(st.canvas, {
      timestamp: Math.round((n * 1e6) / st.fps), duration: Math.round(1e6 / st.fps),
    });
    try {
      st.enc.encode(picture, { keyFrame: n === 0 });
    } finally {
      picture.close();
    }
    st.frames += 1;
    st.queueMax = Math.max(st.queueMax, st.enc.encodeQueueSize);
    if (st.enc.encodeQueueSize > 2) {
      await new Promise((done) => st.enc.addEventListener('dequeue', done, { once: true }));
    }
    if (st.inFlight > MAX_BATCHES_IN_FLIGHT) await st.chain;
    if (st.error) throw new Error(st.error);
    return {};
  }

  // Ends the stream: the bytes sent, for the tool to hold against what it
  // received, the encoder's own colour space, and its deepest backlog.
  async function finish() {
    await st.enc.flush();
    flushParts();
    await st.chain;
    if (st.error) throw new Error(st.error);
    st.enc.close();
    return { bytes: st.sent, frames: st.frames, colorSpace: st.colorSpace, queueMax: st.queueMax, page: refused() };
  }

  // The last frame as the canvas drew it, to the sink; then the page put
  // back as it was, for the tool's screenshot of the same moment.
  async function last() {
    const blob = await new Promise((done) => st.canvas.toBlob(done, 'image/png'));
    await send(blob, LAST);
    if (st.error) throw new Error(st.error);
    st.observer.disconnect();
    st.watcher.disconnect();
    for (const node of Array.from(st.stage.childNodes)) document.body.insertBefore(node, st.canvas);
    st.canvas.remove();
  }

  Object.defineProperty(globalThis, '__vtFast', {
    value: Object.freeze({ begin, check, frame, finish, last }), enumerable: false,
  });
})();
