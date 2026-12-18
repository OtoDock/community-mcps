// The callout's look, for the callout template and for a 3D scene's labels: a
// small accent ring on the point, a thin light line, and a badge the line
// enters straight, at the middle of its near side. A badge that sits higher
// or lower than its point is reached by an elbow: a diagonal, then a short
// level stretch into the badge; one straight above or below it is reached
// around its corner. The badge is the step label's box with no
// accent bar, since the line already points at it, and a light subtitle that
// reads at a phone's size.
//
//   <script src="/__kit__/vt-motion.js"></script>
//   <script src="/__kit__/templates/step-label.js"></script>
//   <script src="/__kit__/templates/callout.js"></script>
//
//   const badge = vtCallout.badge({ title, subtitle, size: 0.046 }, w, h);
//   const marks = vtCallout.marks(parent, badge.style, w, h);
//   marks.set({ x, y }, { left, top, width, height });
//   marks.show({ opacity, ring, line });   // ring: its size, line: its share drawn
(() => {
  'use strict';

  // Shares of the frame's shorter side.
  const RING = 0.0145;
  const STROKE = 0.0026;
  const LEVEL = 0.04;
  const SUBTITLE = 0.74;
  const NS = 'http://www.w3.org/2000/svg';

  // The badge: what vtStepLabel.box answers ({element, title, subtitle,
  // titlePx, style}) in its panel look, in the brand's label style but its
  // bar.
  function badge(given, w, h) {
    const made = globalThis.vtStepLabel.box({ ...given, look: 'panel', align: 'left',
      style: { ...given.style, bar: false } }, w, h);
    if (made.subtitle) {
      Object.assign(made.subtitle.style, { fontSize: `${made.titlePx * SUBTITLE}px`, fontWeight: '550',
        color: `color-mix(in srgb, ${made.style.text} 84%, transparent)` });
    }
    return made;
  }

  // Where the line runs from a point to a badge's rectangle: from the ring's
  // edge, over the elbow when there is one, to the middle of the side the
  // point is on. `side` is 1 for the badge's left side and -1 for its right.
  function path(point, box, w, h) {
    const short = Math.min(w, h);
    const side = point.x <= box.left + box.width / 2 ? 1 : -1;
    const end = { x: side > 0 ? box.left : box.left + box.width, y: box.top + box.height / 2 };
    const rise = end.y - point.y;
    const run = Math.abs(end.x - point.x);
    const points = [];
    if (Math.abs(rise) > 0.5) {
      const beside = side * (end.x - point.x) > 0;
      const x = end.x - side * Math.min(LEVEL * short, beside ? run * 0.45 : LEVEL * short);
      if (!beside) {
        // Out from under the badge first, then along its side.
        const out = Math.abs(x - point.x);
        points.push({ x, y: rise < 0 ? Math.max(point.y - out, box.top + box.height)
          : Math.min(point.y + out, box.top) });
      }
      points.push({ x, y: end.y });
    }
    points.push(end);
    const ring = Math.max(4, RING * short);
    const first = points[0];
    const far = Math.hypot(first.x - point.x, first.y - point.y);
    const start = far > ring
      ? { x: point.x + ((first.x - point.x) / far) * ring, y: point.y + ((first.y - point.y) / far) * ring } : point;
    // A point its own badge covers has no line to it.
    const under = point.x > box.left - ring && point.x < box.left + box.width + ring
      && point.y > box.top - ring && point.y < box.top + box.height + ring;
    return { side, end, points: [start, ...points], reach: far > ring && !under };
  }

  // The lighter of two colours: a line is light, also in a brand whose label
  // has dark words on a light box.
  function lighter(a, b) {
    const probe = document.body.appendChild(document.createElement('i'));
    const light = (colour) => {
      probe.style.color = colour;
      const [r, g, blue] = getComputedStyle(probe).color.match(/[\d.]+/g).map(Number);
      return 0.2126 * r + 0.7152 * g + 0.0722 * blue;
    };
    const found = light(a) >= light(b) ? a : b;
    probe.remove();
    return found;
  }

  function marks(parent, style, w, h) {
    const short = Math.min(w, h);
    const ringR = Math.max(4, RING * short);
    const stroke = Math.max(1.5, STROKE * short);
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('width', w);
    svg.setAttribute('height', h);
    svg.setAttribute('aria-hidden', 'true');
    svg.style.cssText = 'position:absolute;left:0;top:0;overflow:visible;pointer-events:none;opacity:0';
    const node = (tag, look) => {
      const made = document.createElementNS(NS, tag);
      for (const [name, value] of Object.entries(look)) made.setAttribute(name, value);
      svg.appendChild(made);
      return made;
    };
    const drawn = { fill: 'none', 'stroke-linejoin': 'round', 'stroke-linecap': 'round', pathLength: 1,
      'stroke-dasharray': 1 };
    // A faint dark line under the light one, so it shows on light footage.
    const under = node('polyline', { ...drawn, stroke: 'rgba(0,0,0,0.35)', 'stroke-width': stroke * 2.2 });
    const line = node('polyline', { ...drawn, stroke: lighter(style.text, style.background), 'stroke-opacity': 0.92, 'stroke-width': stroke });
    const ring = node('circle', { fill: style.accent, 'fill-opacity': 0.28, stroke: style.accent,
      'stroke-width': stroke * 1.5 });
    parent.appendChild(svg);

    function set(point, box) {
      const found = path(point, box, w, h);
      const at = found.points.map((p) => `${p.x.toFixed(2)},${p.y.toFixed(2)}`).join(' ');
      for (const l of [under, line]) l.setAttribute('points', at);
      ring.setAttribute('cx', point.x);
      ring.setAttribute('cy', point.y);
      return found;
    }

    function show({ opacity = 1, ring: size = 1, line: share = 1 } = {}) {
      svg.style.opacity = String(opacity);
      ring.setAttribute('r', Math.max(0, (ringR - stroke * 0.75) * size));
      for (const l of [under, line]) {
        l.setAttribute('stroke-dashoffset', 1 - share);
        l.style.visibility = share > 0 ? 'visible' : 'hidden';
      }
    }

    return { element: svg, ringR, stroke, set, show };
  }

  globalThis.vtCallout = { badge, marks, path };
})();
