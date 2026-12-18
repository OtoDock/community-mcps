// The showcase look of a 3D scene (kit/vt-scene.js): what makes a part look
// made, lit and photographed, on a GPU drawn by the CPU.
//
// Everything here is paid once, at the load or when something moves, and
// costs a frame little: the softboxes are one small picture a part reflects,
// the floor's shadow is one small picture its shader reads, the edges are
// lines. No pass is drawn twice and nothing is random, so a frame is the
// same on every run.

import * as THREE from 'three';

// A mesh past this many triangles keeps its file's normals and gets no
// edge lines: both look at every triangle's neighbours.
const DETAIL_TRIANGLES = 300000;
// A point this many triangles share is a fan's hub, a CAD file's flat cap:
// its corners keep their own triangle's normal, as comparing them all would
// take their number squared.
const FAN_TRIANGLES = 256;

// The showcase's tone curve: three's Neutral one, the darks as deep, and
// no colour added to a grey. Neutral takes the same amount off each channel,
// which makes an orange part vivid, and turns a dark warm grey brown and a
// dark cool one navy: a white part's shaded side, black rubber, the floor.
// Here a colour near grey is scaled by what that takes off its light.
export function toneCurve(renderer) {
  const chunk = THREE.ShaderChunk;
  chunk.tonemapping_pars_fragment = chunk.tonemapping_pars_fragment.replace(
    /vec3 CustomToneMapping\( vec3 color \) \{ return color; \}/, `vec3 CustomToneMapping( vec3 color ) {
      color *= toneMappingExposure;
      float x = min(color.r, min(color.g, color.b));
      float off = x < 0.08 ? x - 6.25 * x * x : 0.04;
      float light = dot(color, vec3(0.2126, 0.7152, 0.0722));
      float peak = max(color.r, max(color.g, color.b));
      float vivid = smoothstep(0.45, 0.85, 1.0 - x / max(peak, 1e-5));
      color = mix(color * max(0.0, light - off) / max(light, 1e-5), color - off, vivid);
      peak = max(color.r, max(color.g, color.b));
      if (peak < 0.76) return color;
      float top = 1.0 - 0.0576 / (peak - 0.52);
      color *= top / peak;
      float g = 1.0 - 1.0 / (0.15 * (peak - top) + 1.0);
      return mix(color, vec3(top), g);
    }`);
  renderer.toneMapping = THREE.CustomToneMapping;
}

export function direction(azimuth, elevation) {
  const az = THREE.MathUtils.degToRad(azimuth);
  const el = THREE.MathUtils.degToRad(elevation);
  return new THREE.Vector3(Math.sin(az) * Math.cos(el), Math.sin(el), Math.cos(az) * Math.cos(el));
}

// ------------------------------------------------------------ the mesh

// The triangles of a geometry on its welded points: a file's triangles each
// carry their own three corners, and a corner is the same point as another's
// within a hundred thousandth of the mesh's size.
function welded(geometry) {
  const position = geometry.attributes.position;
  const index = geometry.index;
  const corners = index ? index.count : position.count;
  if (corners / 3 > DETAIL_TRIANGLES || corners < 3) return null;
  geometry.computeBoundingBox();
  const { min, max } = geometry.boundingBox;
  const k = 1e5 / (min.distanceTo(max) || 1);
  const seen = new Map();
  const points = new Uint32Array(corners);
  for (let c = 0; c < corners; c++) {
    const i = index ? index.getX(c) : c;
    const key = (Math.round((position.getX(i) - min.x) * k) * 131072
      + Math.round((position.getY(i) - min.y) * k)) * 131072 + Math.round((position.getZ(i) - min.z) * k);
    let id = seen.get(key);
    if (id === undefined) seen.set(key, id = seen.size);
    points[c] = id;
  }
  // Each triangle's normal, as long as twice its area, and that length.
  const faces = Math.floor(corners / 3);
  const normal = new Float32Array(faces * 3);
  const size = new Float32Array(faces);
  const [a, b, c] = [new THREE.Vector3(), new THREE.Vector3(), new THREE.Vector3()];
  for (let f = 0; f < faces; f++) {
    a.fromBufferAttribute(position, index ? index.getX(f * 3) : f * 3);
    b.fromBufferAttribute(position, index ? index.getX(f * 3 + 1) : f * 3 + 1);
    c.fromBufferAttribute(position, index ? index.getX(f * 3 + 2) : f * 3 + 2);
    b.sub(a).cross(c.sub(a));
    size[f] = b.length();
    b.toArray(normal, f * 3);
  }
  return { points, count: seen.size, faces, normal, size };
}

function cosine(mesh, f, g) {
  const { normal: n, size } = mesh;
  const product = size[f] * size[g];
  return product > 0 ? (n[f * 3] * n[g * 3] + n[f * 3 + 1] * n[g * 3 + 1] + n[f * 3 + 2] * n[g * 3 + 2]) / product : 1;
}

const smoothed = new WeakMap();

// The geometry with a normal at each corner, the mean of the triangles
// around its point that turn less than `degrees` from its own: a round edge
// shades round and a sharp one stays sharp. A printed part's file is flat
// triangles. The geometry itself when it is too large.
export function smooth(geometry, degrees = 38) {
  const done = smoothed.get(geometry);
  if (done) return done;
  const mesh = welded(geometry);
  if (!mesh) return geometry;
  const { points, count, faces, normal, size } = mesh;
  const start = new Uint32Array(count + 1);
  for (const p of points) start[p + 1] += 1;
  for (let p = 0; p < count; p++) start[p + 1] += start[p];
  const around = new Uint32Array(points.length);
  const next = start.slice();
  points.forEach((p, corner) => { around[next[p]++] = Math.floor(corner / 3); });
  const limit = Math.cos(THREE.MathUtils.degToRad(degrees));
  const out = new Float32Array(points.length * 3);
  for (let corner = 0; corner < faces * 3; corner++) {
    const f = Math.floor(corner / 3);
    const p = points[corner];
    const own = size[f] > 0 ? 1 / size[f] : 0;
    let [x, y, z] = [normal[f * 3] * own, normal[f * 3 + 1] * own, normal[f * 3 + 2] * own];
    const fan = start[p + 1] - start[p] > FAN_TRIANGLES;
    if (!fan) [x, y, z] = [0, 0, 0];
    for (let k = start[p]; !fan && k < start[p + 1]; k++) {
      const g = around[k];
      if (g !== f && cosine(mesh, f, g) < limit) continue;
      x += normal[g * 3];
      y += normal[g * 3 + 1];
      z += normal[g * 3 + 2];
    }
    const len = Math.hypot(x, y, z) || 1;
    out.set([x / len, y / len, z / len], corner * 3);
  }
  const flat = geometry.index ? geometry.toNonIndexed() : geometry.clone();
  flat.setAttribute('normal', new THREE.BufferAttribute(out, 3));
  smoothed.set(geometry, flat);
  return flat;
}

const outlined = new WeakMap();

// The real edges of a geometry: where two of its triangles meet at an
// angle. A line inside a flat face is none, whatever its triangles, and
// neither is the rim of a lone triangle. Each end carries the edge's
// outward direction, and whether it stands out or in. Null for none.
export function edgesOf(geometry, degrees = 30) {
  if (outlined.has(geometry)) return outlined.get(geometry);
  const mesh = welded(geometry);
  let made = null;
  if (mesh) {
    const limit = Math.cos(THREE.MathUtils.degToRad(degrees));
    const { points, count, faces, size } = mesh;
    const edges = new Map();
    for (let f = 0; f < faces; f++) {
      if (!(size[f] > 0)) continue;
      for (let k = 0; k < 3; k++) {
        const [p, q] = [points[f * 3 + k], points[f * 3 + (k + 1) % 3]];
        if (p === q) continue;
        const key = Math.min(p, q) * count + Math.max(p, q);
        const edge = edges.get(key);
        if (!edge) edges.set(key, { corner: f * 3 + k, f, g: -1 });
        // The same face again, or one that lies flat against it, adds no edge.
        else if (edge.g < 0 && Math.abs(cosine(mesh, edge.f, f)) < limit) {
          edge.g = f;
          edge.across = f * 3 + (k + 2) % 3;
        }
      }
    }
    const [place, way, out] = [[], [], []];
    const at = (corner) => new THREE.Vector3().fromBufferAttribute(geometry.attributes.position,
      geometry.index ? geometry.index.getX(corner) : corner);
    for (const { corner, f, g, across } of edges.values()) {
      if (g < 0) continue;
      const a = at(corner);
      const b = at(Math.floor(corner / 3) * 3 + (corner % 3 + 1) % 3);
      const nf = new THREE.Vector3().fromArray(mesh.normal, f * 3).normalize();
      const n = new THREE.Vector3().fromArray(mesh.normal, g * 3).normalize().add(nf).normalize();
      const convex = at(across).sub(a).dot(nf) <= 0 ? 1 : 0;
      for (const p of [a, b]) {
        place.push(p.x, p.y, p.z);
        way.push(n.x, n.y, n.z);
        out.push(convex);
      }
    }
    if (place.length) {
      made = new THREE.BufferGeometry();
      made.setAttribute('position', new THREE.Float32BufferAttribute(place, 3));
      made.setAttribute('edgeNormal', new THREE.Float32BufferAttribute(way, 3));
      made.setAttribute('convex', new THREE.Float32BufferAttribute(out, 1));
    }
  }
  outlined.set(geometry, made);
  return made;
}

// A part's edges as light on them: an edge that turns to the key is bright
// and one that turns away is faint, as a small chamfer is. With `uFlat` at 1
// every edge shows alike (a shell, glass).
export function edgeMaterial(key) {
  return new THREE.ShaderMaterial({
    transparent: true, depthWrite: false,
    uniforms: { uKey: { value: key }, uColor: { value: new THREE.Color() }, uAlpha: { value: 0 }, uFlat: { value: 0 } },
    vertexShader: `attribute vec3 edgeNormal; attribute float convex; uniform vec3 uKey; uniform float uFlat;
      varying float vShow;
      void main() {
        vec3 n = normalize(mat3(modelMatrix) * edgeNormal);
        vShow = mix(convex * (0.08 + 0.92 * smoothstep(0.0, 0.9, dot(n, uKey))), 0.55 + 0.45 * convex, uFlat);
        gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
        gl_Position.z -= 0.0004 * gl_Position.w;
      }`,
    fragmentShader: `uniform vec3 uColor; uniform float uAlpha; varying float vShow;
      void main() {
        gl_FragColor = vec4(uColor, uAlpha * vShow);
        #include <tonemapping_fragment>
        #include <colorspace_fragment>
      }`,
  });
}

// ------------------------------------------------------------ the material

// What a shell and a mirror add to three's material. A mirror's flat faces
// bow a little, so each shows a sweep of the studio and not one point of it,
// and what it reflects is as solid as it is bright. It reflects the strips,
// `uStrips`, by the share `uShare` of it that is a mirror, so a part turns
// into glass with no jump. A shell is more solid where it turns away, as
// frosted plastic is.
export function dress(material, geometry, studio) {
  geometry.computeBoundingSphere();
  const { center, radius } = geometry.boundingSphere;
  const look = { uShell: { value: 0 }, uMirror: { value: 0 }, uCentre: { value: center.clone() },
    uRadius: { value: radius || 1 }, uShare: { value: 0 }, uStrips: { value: studio ? studio.strips : null },
    uGain: { value: studio ? 1 / studio.intensity : 1 } };
  material.look = look;
  material.side = THREE.DoubleSide;
  material.shadowSide = THREE.BackSide;
  material.onBeforeCompile = (shader) => {
    Object.assign(shader.uniforms, look);
    shader.vertexShader = shader.vertexShader
      .replace('#include <common>', '#include <common>\nuniform vec3 uCentre; uniform float uRadius; varying vec3 vBow;')
      .replace('#include <begin_vertex>', `#include <begin_vertex>
        vBow = mat3(modelViewMatrix) * ((position - uCentre) / uRadius) / length(modelViewMatrix[0].xyz);`);
    shader.fragmentShader = shader.fragmentShader
      .replace('#include <common>', `#include <common>
        uniform float uShell; uniform float uMirror; uniform float uShare; uniform float uGain;
        uniform samplerCube uStrips; varying vec3 vBow;`)
      .replace('#include <envmap_physical_pars_fragment>', THREE.ShaderChunk.envmap_physical_pars_fragment
        .replace(/vec4 envMapColor = textureLod\( envMap, (.+) \);/g, `$&
          if (uShare > 0.0) envMapColor.rgb = mix(envMapColor.rgb, uGain * textureLod(uStrips, $1).rgb, uShare);`))
      .replace('#include <normal_fragment_maps>', `#include <normal_fragment_maps>
        normal = normalize(normal + uMirror * 0.3 * vBow);`)
      .replace('#include <opaque_fragment>', `
        float vtTurn = 1.0 - abs(dot(normal, normalize(vViewPosition)));
        float vtLight = max(outgoingLight.r, max(outgoingLight.g, outgoingLight.b));
        diffuseColor.a = clamp(diffuseColor.a + uMirror * vtLight + uShell * 0.5 * vtTurn * vtTurn, 0.0, 1.0);
        #include <opaque_fragment>`);
  };
  material.customProgramCacheKey = () => 'vt-look';
}

// ------------------------------------------------------------ the studio

// A dark room with lit panels in it, as the picture parts reflect and are
// filled by. `panels` are {azimuth, elevation, width, height} in degrees
// with a colour and an intensity, `room` the colours of its top and bottom.
export function softboxes(pmrem, panels, room, blur) {
  const scene = new THREE.Scene();
  const wall = new THREE.SphereGeometry(40, 32, 16);
  const [top, bottom] = room.map((hex) => new THREE.Color(hex));
  const shade = new THREE.Color();
  const colours = [];
  for (let i = 0; i < wall.attributes.position.count; i++) {
    shade.copy(bottom).lerp(top, THREE.MathUtils.smoothstep(wall.attributes.position.getY(i), -20, 20)).toArray(colours, i * 3);
  }
  wall.setAttribute('color', new THREE.Float32BufferAttribute(colours, 3));
  scene.add(new THREE.Mesh(wall, new THREE.MeshBasicMaterial({ vertexColors: true, side: THREE.BackSide })));
  const rad = THREE.MathUtils.degToRad;
  for (const p of panels) {
    const from = Math.max(0, 90 - p.elevation - p.height / 2);
    const to = Math.min(180, 90 - p.elevation + p.height / 2);
    const patch = new THREE.SphereGeometry(10, 24, 24, rad(p.azimuth + 90 - p.width / 2), rad(p.width), rad(from),
      rad(to - from));
    scene.add(new THREE.Mesh(patch, new THREE.MeshBasicMaterial({
      color: new THREE.Color(p.color).multiplyScalar(p.intensity), side: THREE.DoubleSide })));
  }
  const texture = pmrem.fromScene(scene, blur).texture;
  scene.traverse((node) => { if (node.isMesh) { node.geometry.dispose(); node.material.dispose(); } });
  return texture;
}

// The floor's shadow picture is this wide, and drawing it takes this many
// triangles at most.
const SHADOW = 384;
const SILHOUETTES = 2400000;

// How many points around the floor a scene of so many triangles is drawn
// from; the key takes twice as many.
export function skyPoints(triangles) {
  return Math.max(2, Math.min(8, Math.floor(SILHOUETTES / Math.max(1, triangles) / 3)));
}

// A floor gives way to what lies on it: a see-through part's underside is
// drawn, at the floor's own height.
export const BEHIND = { polygonOffset: true, polygonOffsetFactor: 1, polygonOffsetUnits: 4 };

const FULL = { vertexShader: 'varying vec2 vUv; void main() { vUv = uv; gl_Position = vec4(position.xy, 0.0, 1.0); }',
  depthTest: false, depthWrite: false };

// The studio's floor: a pool of light that falls into the backdrop, and the
// soft shadow of a key as large as a softbox. The shadow is drawn from many
// points of the key onto one small picture of the floor, each a plain
// silhouette, and averaged: sharp and dark where a part touches the floor,
// wide and pale under one that floats. More points all around, which see
// only what is near the floor, make the dark of the contact. The floor's own shader reads that picture, so the
// floor costs a frame less than one the key lights.
export class StudioFloor {
  constructor(renderer, scene, S) {
    const L = S.light;
    const box = L.shadow_box;
    const r = Math.max(0.05, box.radius);
    this.renderer = renderer;
    this.scene = scene;
    this.centre = new THREE.Vector3().fromArray(box.centre);
    this.half = r * 3.4;
    const key = direction(L.key.azimuth, L.key.elevation);
    const reach = r * 5;
    const side = new THREE.Vector3(0, 1, 0).cross(key).normalize();
    const up = key.clone().cross(side);
    const golden = Math.PI * (3 - Math.sqrt(5));
    const point = (way) => this.centre.clone().addScaledVector(way.normalize(), reach);
    // Two points of the key for each of the sky's. A heavy scene is drawn
    // from fewer: SILHOUETTES triangles in all.
    this.points = (triangles) => {
      const skies = skyPoints(triangles);
      const keys = skies * 2;
      const points = [];
      for (let i = 0; i < keys; i++) {
        const d = L.key.area * Math.sqrt((i + 0.5) / keys);
        const way = key.clone().addScaledVector(side, d * Math.cos(i * golden)).addScaledVector(up, d * Math.sin(i * golden));
        points.push({ at: point(way), weight: new THREE.Vector2(1 / keys, 0) });
      }
      for (let i = 0; i < skies; i++) {
        const y = Math.sqrt(0.4 + 0.55 * (i + 0.5) / skies);
        const flat = Math.sqrt(1 - y * y);
        points.push({ at: point(new THREE.Vector3(flat * Math.cos(i * golden), y, flat * Math.sin(i * golden))),
          weight: new THREE.Vector2(0, 1 / skies), below: r * 0.45 });
      }
      return points;
    };
    const target = (type) => new THREE.WebGLRenderTarget(SHADOW, SHADOW, { depthBuffer: false, type });
    this.shape = target(THREE.UnsignedByteType);
    this.sum = target(THREE.HalfFloatType);
    this.soft = target(THREE.HalfFloatType);
    this.eye = new THREE.PerspectiveCamera();
    this.eye.quaternion.setFromAxisAngle(new THREE.Vector3(1, 0, 0), -Math.PI / 2);
    this.quad = new THREE.Mesh(new THREE.PlaneGeometry(2, 2));
    this.quad.frustumCulled = false;
    this.screen = new THREE.Scene().add(this.quad);
    this.flat = new THREE.OrthographicCamera(-1, 1, 1, -1, 0, 1);
    this.add = new THREE.ShaderMaterial({ ...FULL, blending: THREE.CustomBlending, blendSrc: THREE.OneFactor,
      blendDst: THREE.OneFactor, transparent: true, uniforms: { uTex: { value: null }, uWeight: { value: null } },
      fragmentShader: `uniform sampler2D uTex; uniform vec2 uWeight; varying vec2 vUv;
        void main() { float s = texture2D(uTex, vUv).r; gl_FragColor = vec4(s * uWeight, 0.0, 1.0); }` });
    this.blur = new THREE.ShaderMaterial({ ...FULL, uniforms: { uTex: { value: null }, uStep: { value: new THREE.Vector2() } },
      fragmentShader: `uniform sampler2D uTex; uniform vec2 uStep; varying vec2 vUv;
        vec2 soft(vec2 d) {
          vec2 s = texture2D(uTex, vUv).rg * 0.227;
          s += (texture2D(uTex, vUv + d * 1.385).rg + texture2D(uTex, vUv - d * 1.385).rg) * 0.316;
          s += (texture2D(uTex, vUv + d * 3.231).rg + texture2D(uTex, vUv - d * 3.231).rg) * 0.0705;
          return s;
        }
        void main() { gl_FragColor = vec4(soft(uStep * 2.0).r, soft(uStep).g, 0.0, 1.0); }` });
    this.casts = new Map();

    const world = S.world;
    // The pool holds the parts, and most of what the camera sees of them:
    // a small part under a wide view stands in the light too.
    const fade = world.floor.fade ?? 0.55;
    const view = Math.max(...S.camera.map((c) => new THREE.Vector3().fromArray(c.eye).distanceTo(this.centre)
      * Math.tan(THREE.MathUtils.degToRad(c.vfov) / 2) * Math.max(1, S.size[0] / S.size[1])));
    const pool = Math.max(r * (1.6 + 2.6 * fade), view * (0.5 + 1.1 * fade));
    const back = new THREE.Vector3();
    const backdrop = new THREE.Color(world.background).getRGB({}, THREE.SRGBColorSpace);
    back.set(backdrop.r, backdrop.g, backdrop.b);
    const tint = new THREE.Color(L.key.color);
    tint.multiplyScalar(1 / Math.max(tint.r, tint.g, tint.b)).lerp(new THREE.Color(0xffffff), 0.9);
    const geometry = new THREE.CircleGeometry(world.floor.size / 2, 96).rotateX(-Math.PI / 2)
      .translate(this.centre.x, 0, this.centre.z);
    this.mesh = new THREE.Mesh(geometry, new THREE.ShaderMaterial({
      ...BEHIND,
      uniforms: {
        uShadow: { value: this.sum.texture }, uCentre: { value: new THREE.Vector2(this.centre.x, this.centre.z) },
        uHalf: { value: this.half }, uColor: { value: new THREE.Color(world.floor.color) }, uTint: { value: tint },
        uBack: { value: back }, uPool: { value: pool },
        uFog: { value: new THREE.Vector2(...(S.fog || [1e6, 2e6])) },
      },
      vertexShader: `varying vec2 vFloor; varying float vDepth;
        void main() {
          vec4 w = modelMatrix * vec4(position, 1.0);
          vec4 mv = viewMatrix * w;
          vFloor = w.xz; vDepth = -mv.z;
          gl_Position = projectionMatrix * mv;
        }`,
      fragmentShader: `uniform sampler2D uShadow; uniform vec2 uCentre; uniform float uHalf; uniform vec3 uColor;
        uniform vec3 uTint; uniform vec3 uBack; uniform float uPool; uniform vec2 uFog;
        varying vec2 vFloor; varying float vDepth;
        void main() {
          vec2 p = vFloor - uCentre;
          vec2 uv = vec2(p.x, -p.y) / (2.0 * uHalf) + 0.5;
          vec2 edge = smoothstep(0.5, 0.42, abs(uv - 0.5));
          vec2 shade = texture2D(uShadow, uv).rg * edge.x * edge.y;
          vec3 lit = uColor * (uTint * 0.8 * (1.0 - 0.94 * shade.x) + 0.2) * (1.0 - 0.75 * shade.y);
          gl_FragColor = vec4(lit, 1.0);
          #include <tonemapping_fragment>
          #include <colorspace_fragment>
          float pool = exp(-dot(p, p) / (uPool * uPool)) * (1.0 - smoothstep(uFog.x, uFog.y, vDepth));
          float grain = fract(sin(dot(gl_FragCoord.xy, vec2(12.9898, 78.233))) * 43758.5453) - 0.5;
          gl_FragColor.rgb = mix(uBack, gl_FragColor.rgb, pool) + grain / 255.0;
        }`,
    }));
    this.mesh.userData.floor = true;
  }

  // The silhouette of a mesh that stops `strength` of the light.
  cast(strength) {
    const step = Math.round(strength * 64);
    if (!this.casts.has(step)) {
      const made = new THREE.MeshBasicMaterial({ side: THREE.DoubleSide, depthTest: false, depthWrite: false,
        toneMapped: false, fog: false, blending: THREE.CustomBlending, blendEquation: THREE.MaxEquation,
        blendSrc: THREE.OneFactor, blendDst: THREE.OneFactor });
      made.color.setRGB(step / 64, step / 64, step / 64);
      this.casts.set(step, made);
    }
    return this.casts.get(step);
  }

  // The shadow of the meshes as they stand, each by its userData.cast.
  update(meshes, others) {
    const { renderer, scene } = this;
    const kept = { background: scene.background, clear: renderer.getClearAlpha(), auto: renderer.autoClear,
      shadows: renderer.shadowMap.needsUpdate, tone: renderer.toneMapping };
    const colour = renderer.getClearColor(new THREE.Color());
    const materials = meshes.map((mesh) => mesh.material);
    const seen = others.map((node) => node.visible);
    const hidden = [];
    meshes.forEach((mesh) => {
      const strength = mesh.userData.cast ?? 1;
      mesh.material = this.cast(strength);
      if (strength < 0.008 && mesh.visible) { mesh.visible = false; hidden.push(mesh); }
    });
    for (const node of others) node.visible = false;
    this.mesh.visible = false;
    scene.background = null;
    renderer.shadowMap.needsUpdate = false;
    renderer.toneMapping = THREE.NoToneMapping;
    renderer.setClearColor(0x000000, 1);
    renderer.setRenderTarget(this.sum);
    renderer.clear();
    const [cx, cz, half] = [this.centre.x, this.centre.z, this.half];
    if (!this.drawn) {
      this.drawn = this.points(meshes.reduce((k, { geometry: g }) => k
        + (g.index ? g.index.count : g.attributes.position.count) / 3, 0));
    }
    for (const { at, weight, below } of this.drawn) {
      const near = below ? Math.max(at.y * 0.05, at.y - below) : at.y * 0.05;
      const k = near / at.y;
      this.eye.position.copy(at);
      this.eye.projectionMatrix.makePerspective((cx - half - at.x) * k, (cx + half - at.x) * k,
        (at.z - cz + half) * k, (at.z - cz - half) * k, near, at.y);
      this.eye.projectionMatrixInverse.copy(this.eye.projectionMatrix).invert();
      renderer.autoClear = true;
      renderer.setRenderTarget(this.shape);
      renderer.render(scene, this.eye);
      renderer.autoClear = false;
      this.add.uniforms.uTex.value = this.shape.texture;
      this.add.uniforms.uWeight.value = weight;
      this.quad.material = this.add;
      renderer.setRenderTarget(this.sum);
      renderer.render(this.screen, this.flat);
    }
    for (const [from, to, x, y] of [[this.sum, this.soft, 2, 0], [this.soft, this.sum, 0, 2],
      [this.sum, this.soft, 1, 0], [this.soft, this.sum, 0, 1]]) {
      this.blur.uniforms.uTex.value = from.texture;
      this.blur.uniforms.uStep.value.set(x / SHADOW, y / SHADOW);
      this.quad.material = this.blur;
      renderer.setRenderTarget(to);
      renderer.render(this.screen, this.flat);
    }
    renderer.setRenderTarget(null);
    meshes.forEach((mesh, i) => { mesh.material = materials[i]; });
    for (const mesh of hidden) mesh.visible = true;
    others.forEach((node, i) => { node.visible = seen[i]; });
    this.mesh.visible = true;
    scene.background = kept.background;
    renderer.autoClear = kept.auto;
    renderer.toneMapping = kept.tone;
    renderer.shadowMap.needsUpdate = kept.shadows;
    renderer.setClearColor(colour, kept.clear);
  }
}
