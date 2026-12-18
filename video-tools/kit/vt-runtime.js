// The page's half of the renderer. The tool runs this file in every page
// before the page's own scripts, so `vt` is there without a script tag.
//
// A frame is a function of its time. For every frame the tool advances the
// faked clock to the frame's time, seeks every CSS and Web Animations
// animation to it, runs what the page registered here in the order it was
// registered, calls `window.vtRender(t)` when the page defines it, waits for
// all of it, and only then takes the picture. `t` is in seconds, exactly
// frame / fps. A page that registers nothing and defines no `vtRender` is
// stepped by the clock and the seek alone.
//
//   vt.ready(work)            the first frame waits for a promise or an async function
//   vt.preload([urls])        the files a later frame shows: asked for now
//   vt.start(fn)              runs once, as capture starts
//   vt.frame(fn)              fn(t) runs for every frame
//   vt.anime(timeline)        an anime.js timeline or animation follows t
//   vt.three({renderer, scene, camera, update, composer})
//   vt.lottie(player)         a dotLottie player follows t
//   vt.d3(d3)                 d3's timers and transitions run at the frame's time
//   vt.echarts(chart, option) a chart's own animation runs at the frame's time
//   vt.clip                   {width, height, fps, duration, frames} of this render
(() => {
  'use strict';
  if (window.__vtEngine) return;

  const waits = new Set();
  const starts = [];
  const frames = [];
  const clip = { width: 0, height: 0, fps: 0, duration: 0, frames: 0 };
  let failure = null;
  let started = false;

  function hold(work) {
    const promise = Promise.resolve().then(() => (typeof work === 'function' ? work() : work));
    waits.add(promise);
    promise.then(
      () => waits.delete(promise),
      (error) => { failure = failure || error; waits.delete(promise); });
    return promise;
  }

  function each(fn) {
    if (typeof fn !== 'function') throw new TypeError('vt: a function is expected');
    return fn;
  }

  const vt = {
    clip,
    ready: hold,
    preload(urls) {
      return hold(Promise.all([].concat(urls).map(async (url) => {
        const answer = await fetch(url).catch(() => null);
        if (!answer || !answer.ok) throw new Error(`vt.preload: ${url} was not served`);
        await answer.arrayBuffer();
      })));
    },
    start(fn) {
      each(fn);
      if (started) fn(); else starts.push(fn);
    },
    frame(fn) {
      frames.push(each(fn));
    },
    // anime.js keeps its default time unit, milliseconds. `at` is the second
    // of the clip the timeline starts at.
    anime(timeline, { at = 0 } = {}) {
      if (typeof timeline.pause === 'function') timeline.pause();
      frames.push((t) => { timeline.seek(Math.max(0, t - at) * 1000); });
      return timeline;
    },
    // The scene is drawn from t alone: `update(t)` places everything, then
    // the frame is rendered. Shaders are compiled before the first frame,
    // so no frame shows a half-built scene.
    three({ renderer, scene, camera, update, composer }) {
      if (renderer.compileAsync) hold(() => renderer.compileAsync(scene, camera));
      frames.push(async (t) => {
        if (update) await update(t);
        if (composer) composer.render(); else renderer.render(scene, camera);
      });
    },
    lottie(player, { at = 0, loop = false } = {}) {
      hold(() => new Promise((resolve, reject) => {
        if (player.isLoaded) { resolve(); return; }
        player.addEventListener('load', () => resolve());
        player.addEventListener('loadError', (event) => reject(new Error(`vt.lottie: ${event.error || 'the animation did not load'}`)));
      }).then(() => player.pause()));
      frames.push((t) => {
        const total = player.totalFrames;
        const length = player.duration;
        if (!total || !length) return;
        let frame = (Math.max(0, t - at) / length) * total;
        frame = loop ? frame % total : Math.min(frame, total - 1);
        return player.setFrame(frame);
      });
      return player;
    },
    // d3's timers run on the faked clock. A flush at the frame's time puts
    // every running transition exactly there.
    d3(d3) {
      frames.push(() => { d3.timerFlush(); });
    },
    // A chart animates from the moment its option is set. Given here, the
    // option is set as capture starts, so the animation begins at t = 0.
    echarts(chart, option) {
      if (option) vt.start(() => chart.setOption(option));
      // A chart has a refresh pending while anything of it moves, and its
      // flush steps the animation to the clock's time before it draws.
      frames.push(() => { chart.getZr().flush(); });
      return chart;
    },
  };

  function begin() {
    if (started) return;
    started = true;
    for (const fn of starts.splice(0)) fn();
  }

  // A page gets WebGL only when its document asks for it. One that asks the
  // browser anyway gets no context: noted, so the answer can say why the
  // picture is empty.
  let webglRefused = false;
  for (const kind of [window.HTMLCanvasElement, window.OffscreenCanvas]) {
    if (!kind) continue;
    const getContext = kind.prototype.getContext;
    kind.prototype.getContext = function vtGetContext(type, ...rest) {
      const context = getContext.call(this, type, ...rest);
      if (!context && /^(webgl2?|experimental-webgl)$/.test(String(type))) webglRefused = true;
      return context;
    };
  }

  function seekAnimations(ms) {
    for (const animation of document.getAnimations()) {
      try { animation.pause(); animation.currentTime = ms; } catch (error) { /* a finished or detached animation */ }
    }
  }

  const engine = {
    clip(info) { Object.assign(clip, info); },
    // What the first frame waits for: everything the page held, work added
    // while waiting included.
    async ready() {
      while (waits.size) await Promise.allSettled([...waits]);
      if (failure) throw failure;
    },
    start(t0) {
      document.documentElement.classList.add('vt-capture');
      window.dispatchEvent(new CustomEvent('vt:capture-start', { detail: { t0 } }));
      begin();
    },
    // One frame. It says whether the page follows the contract (it
    // registered a step or defines vtRender) and which document drew it. A
    // still has no capture start: its one frame runs what waits for it.
    async step(t, ms) {
      const address = location.href;
      begin();
      seekAnimations(ms);
      for (const fn of frames) await fn(t);
      const render = window.vtRender;
      if (typeof render === 'function') await render(t);
      while (waits.size) await Promise.allSettled([...waits]);
      if (failure) throw failure;
      return { follows: frames.length > 0 || typeof render === 'function', address };
    },
    notes() {
      return { webglRefused, address: location.href };
    },
  };

  Object.defineProperty(window, '__vtEngine', { value: engine });
  Object.defineProperty(window, 'vt', { value: vt, writable: true, configurable: true });
})();
