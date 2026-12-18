// The page's half of a 3D scene (render_scene, validate_scene).
//
// The tool computes everything that moves, for every frame, before the page
// loads (motion_engine/scene.py): each object's place, turn, size, opacity
// and material, each part's offset, the mannequins' joints, the camera, the
// labels' pins. This file builds what the scene names, measures it, and draws
// the numbers it is given. It reads no clock: frame n is drawn from frame
// n's numbers alone, so a clip is the same on every run.
//
// One document draws one pass: beauty, clay, depth, normal or id. In
// "measure" mode the page builds every object at rest and answers what it
// measured (window.vtScene.measure()); in "export" mode it answers the
// scene with its moves as a .glb for Blender (window.vtScene.exportGlb()).
//
// An object's origin is the centre of its base. A model file is turned so
// its up axis is y, scaled by its units and its fit, and moved so its base
// sits on its origin, unless its place is the file's own (a part of an
// assembly), when only the turn and the units apply.

import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { DRACOLoader } from 'three/addons/loaders/DRACOLoader.js';
import { KTX2Loader } from 'three/addons/loaders/KTX2Loader.js';
import { MeshoptDecoder } from 'three/addons/libs/meshopt_decoder.module.js';
import { STLLoader } from 'three/addons/loaders/STLLoader.js';
import { OBJLoader } from 'three/addons/loaders/OBJLoader.js';
import { ThreeMFLoader } from 'three/addons/loaders/3MFLoader.js';
import { PLYLoader } from 'three/addons/loaders/PLYLoader.js';
import { HDRLoader } from 'three/addons/loaders/HDRLoader.js';
import { RoundedBoxGeometry } from 'three/addons/geometries/RoundedBoxGeometry.js';
import { GLTFExporter } from 'three/addons/exporters/GLTFExporter.js';
import { clone as cloneSkinned } from 'three/addons/utils/SkeletonUtils.js';
import { BEHIND, StudioFloor, direction, dress, edgeMaterial, edgesOf, smooth, softboxes, toneCurve }
  from '/__kit__/vt-look.js';

const LIBS = '/__kit__/three/examples/jsm/libs/';
const UNITS = { m: 1, cm: 0.01, mm: 0.001, in: 0.0254, ft: 0.3048 };
const DATA_PASSES = new Set(['depth', 'normal', 'id']);

// A value of every frame, or one for all of them.
function at(channel, n) {
  if (!channel) return undefined;
  return 'v' in channel ? channel.v : channel.f[Math.min(n, channel.f.length - 1)];
}

// A material's [a, b, share] at a frame: one for all frames, or a list.
function mixAt(track, n) {
  if (!track) return null;
  return typeof track[0] === 'number' ? track : track[Math.min(n, track.length - 1)];
}

function colour(hex) {
  return new THREE.Color(hex);
}

function baseCentred(geometry) {
  geometry.computeBoundingBox();
  const box = geometry.boundingBox;
  geometry.translate(-(box.min.x + box.max.x) / 2, -box.min.y, -(box.min.z + box.max.z) / 2);
  return geometry;
}

function primitive(entry) {
  const s = entry.size;
  switch (entry.kind) {
    case 'box': return baseCentred(new THREE.BoxGeometry(s[0], s[1], s[2]));
    case 'rounded_box': return baseCentred(new RoundedBoxGeometry(s[0], s[1], s[2], 4, entry.radius));
    case 'sphere': return baseCentred(new THREE.SphereGeometry(s[0] / 2, 48, 24));
    case 'cylinder': return baseCentred(new THREE.CylinderGeometry(s[0] / 2, s[0] / 2, s[1], 48));
    case 'cone': return baseCentred(new THREE.ConeGeometry(s[0] / 2, s[1], 48));
    case 'capsule': {
      const r = s[0] / 2;
      return baseCentred(new THREE.CapsuleGeometry(r, Math.max(0, s[1] - 2 * r), 8, 24));
    }
    case 'torus': {
      const tube = s[1] / 2;
      return baseCentred(new THREE.TorusGeometry((s[0] - s[1]) / 2, tube, 24, 64).rotateX(Math.PI / 2));
    }
    case 'plane': return new THREE.PlaneGeometry(s[0], s[1]).rotateX(-Math.PI / 2).translate(0, 0.0005, 0);
    default: throw new Error(`vt-scene: no primitive '${entry.kind}'`);
  }
}

// A file's normals when they are there and of unit length: many CAD
// exporters write zeros, which draw the mesh black.
function goodNormals(geometry) {
  const n = geometry.attributes.normal;
  if (!n) return false;
  const step = Math.max(1, Math.floor(n.count / 64));
  for (let i = 0; i < n.count; i += step) {
    const len = Math.hypot(n.getX(i), n.getY(i), n.getZ(i));
    if (!(len > 0.5 && len < 1.5)) return false;
  }
  return true;
}

// The meshes of a loaded file, given one material of ours each. A file's
// own numbers are kept on the mesh, for the 'own' material and for blends.
function adopt(root, showcase) {
  root.traverse((node) => {
    if (!node.isMesh) return;
    const own = Array.isArray(node.material) ? node.material[0] : node.material;
    const mat = new THREE.MeshPhysicalMaterial();
    if (own) {
      for (const key of ['map', 'normalMap', 'roughnessMap', 'metalnessMap', 'emissiveMap', 'aoMap', 'alphaMap']) {
        if (own[key]) mat[key] = own[key];
      }
      if (own.vertexColors) mat.vertexColors = true;
    }
    node.userData.own = {
      color: own && own.color ? own.color.clone() : new THREE.Color(0xcccccc),
      roughness: own && own.roughness !== undefined ? own.roughness : 0.6,
      metalness: own && own.metalness !== undefined ? own.metalness : 0,
      opacity: own && own.opacity !== undefined ? own.opacity : 1,
      emissive: own && own.emissive ? own.emissive.clone() : new THREE.Color(0),
      maps: mat.map !== null,
    };
    if (node.geometry && (node.geometry.userData.flat || !goodNormals(node.geometry))) {
      if (showcase && !node.isSkinnedMesh) node.geometry = smooth(node.geometry);
      else if (!goodNormals(node.geometry)) node.geometry.computeVertexNormals();
    }
    node.material = mat;
  });
  return root;
}

class Loaders {
  constructor(renderer) {
    const draco = new DRACOLoader().setDecoderPath(LIBS + 'draco/gltf/');
    const ktx2 = new KTX2Loader().setTranscoderPath(LIBS + 'basis/').detectSupport(renderer);
    this.gltf = new GLTFLoader().setDRACOLoader(draco).setKTX2Loader(ktx2).setMeshoptDecoder(MeshoptDecoder);
    this.files = new Map();
  }

  // A file is read once, however many objects show it: each gets a copy
  // that shares its geometry.
  async load(entry) {
    if (!this.files.has(entry.url)) this.files.set(entry.url, this.read(entry));
    // A skinned mesh's copy needs its own skeleton, or it draws with the
    // first copy's bones, which are in no scene.
    return cloneSkinned(await this.files.get(entry.url));
  }

  async read(entry) {
    const url = entry.url;
    const what = entry.src || entry.asset || 'a model';
    try {
      switch (entry.format) {
        case 'glb': return (await this.gltf.loadAsync(url)).scene;
        case 'stl': {
          const geometry = await new STLLoader().loadAsync(url);
          geometry.userData.flat = true;
          const mesh = new THREE.Mesh(geometry, new THREE.MeshStandardMaterial({ vertexColors: !!geometry.hasColors }));
          return mesh;
        }
        case 'obj': return await new OBJLoader().loadAsync(url);
        case '3mf': return await new ThreeMFLoader().loadAsync(url);
        case 'ply': {
          const geometry = await new PLYLoader().loadAsync(url);
          return new THREE.Mesh(geometry, new THREE.MeshStandardMaterial({ vertexColors: !!geometry.attributes.color }));
        }
        default: throw new Error(`no loader for .${entry.format}`);
      }
    } catch (error) {
      throw new Error(`the model ${what} could not be read: ${error && error.message ? error.message : error}`);
    }
  }
}

// The parts of a loaded model: the children of its first node with more
// than one, so a wrapper node around an assembly is looked through.
function partsOf(root) {
  let node = root;
  while (!node.isMesh && node.children.length === 1) node = node.children[0];
  if (node.isMesh || node.children.length < 2) return [];
  return node.children.map((child, i) => ({ key: String(i), name: child.name || `part${i}`, node: child }));
}

// The mannequin: a capsule per bone on a skeleton the tool gives, a head
// with a visor that shows which way it faces, hands and feet.
function mannequin(entry, material, data) {
  const joints = {};
  const root = new THREE.Group();
  for (const j of entry.skeleton) {
    const node = new THREE.Group();
    node.name = j.name;
    node.position.fromArray(j.offset);
    (j.parent ? joints[j.parent] : root).add(node);
    joints[j.name] = node;
    node.userData.rest = node.position.clone();
    if (j.bone > 0) {
      const torso = j.name === 'spine' || j.name === 'chest';
      const geo = new THREE.CapsuleGeometry(j.radius, Math.max(0.001, j.bone - j.radius), 6, 16);
      geo.translate(0, j.dir * j.bone / 2, 0);
      if (torso) geo.scale(1.55, 1, 0.95);
      node.add(new THREE.Mesh(geo, material));
    }
  }
  const h = entry.height;
  const r = entry.head_radius;
  const head = new THREE.Mesh(new THREE.SphereGeometry(r, 32, 16), material);
  head.position.y = r;
  joints.head.add(head);
  const visorMat = material.clone();
  if (!data) visorMat.color.multiplyScalar(0.35);
  const visor = new THREE.Mesh(new RoundedBoxGeometry(r * 1.2, r * 0.42, r * 0.5, 2, r * 0.1), visorMat);
  visor.position.set(0, r * 1.1, r * 0.72);
  joints.head.add(visor);
  for (const side of ['l', 'r']) {
    const hand = new THREE.Mesh(new THREE.SphereGeometry(h * 0.03, 16, 12), material);
    hand.position.y = -h * 0.07;
    joints[`wrist_${side}`].add(hand);
    const foot = new THREE.Mesh(new RoundedBoxGeometry(h * 0.055, h * 0.035, h * 0.15, 2, h * 0.012), material);
    foot.position.set(0, -h * 0.012, h * 0.045);
    joints[`ankle_${side}`].add(foot);
  }
  const pelvis = new THREE.Mesh(new RoundedBoxGeometry(h * 0.2, h * 0.08, h * 0.12, 2, h * 0.03), material);
  joints.hips.add(pelvis);
  root.userData.joints = joints;
  return root;
}

function checker(world) {
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = 256;
  const g = canvas.getContext('2d');
  g.fillStyle = world.floor.color;
  g.fillRect(0, 0, 256, 256);
  g.fillStyle = world.floor.color2 || world.floor.color;
  g.fillRect(0, 0, 128, 128);
  g.fillRect(128, 128, 128, 128);
  const tex = new THREE.CanvasTexture(canvas);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.wrapS = tex.wrapT = THREE.RepeatWrapping;
  const repeat = world.floor.size / (2 * world.floor.tile);
  tex.repeat.set(repeat, repeat);
  tex.magFilter = THREE.NearestFilter;
  tex.anisotropy = 4;
  return tex;
}

// A studio floor: lighter where the product stands, fading into the
// backdrop's colour towards its edge.
function studio(world) {
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = 512;
  const g = canvas.getContext('2d');
  const grad = g.createRadialGradient(256, 256, 0, 256, 256, 256);
  grad.addColorStop(0, world.floor.color);
  grad.addColorStop(Math.max(0.05, Math.min(0.95, world.floor.fade ?? 0.55)), world.floor.color);
  grad.addColorStop(1, world.background);
  g.fillStyle = grad;
  g.fillRect(0, 0, 512, 512);
  const tex = new THREE.CanvasTexture(canvas);
  tex.colorSpace = THREE.SRGBColorSpace;
  return tex;
}

function floorMesh(world, radius) {
  const f = world.floor;
  const size = f.kind === 'studio' ? f.size : Math.max(f.size, radius * 6);
  let mat;
  if (f.kind === 'checker') mat = new THREE.MeshStandardMaterial({ map: checker(world), roughness: 1 });
  // A studio floor reflects little of the room: at a grazing angle a
  // shiny floor stays bright up to where the fog swallows it, a hard line.
  else if (f.kind === 'studio') {
    mat = new THREE.MeshStandardMaterial({ map: studio(world), roughness: 0.85, metalness: 0, envMapIntensity: 0.15 });
  }
  else mat = new THREE.MeshStandardMaterial({ color: colour(f.color), roughness: 0.9 });
  Object.assign(mat, BEHIND);
  const geo = f.kind === 'studio' ? new THREE.CircleGeometry(size / 2, 96) : new THREE.PlaneGeometry(size, size);
  const mesh = new THREE.Mesh(geo.rotateX(-Math.PI / 2), mat);
  mesh.receiveShadow = true;
  mesh.userData.floor = true;
  return mesh;
}

function lights(S, scene) {
  const L = S.light;
  const box = L.shadow_box;
  const centre = new THREE.Vector3().fromArray(box.centre);
  const radius = Math.max(0.05, box.radius);
  if (L.hemi) scene.add(new THREE.HemisphereLight(colour(L.hemi.sky), colour(L.hemi.ground), L.hemi.intensity));
  for (const role of ['key', 'fill', 'rim']) {
    const spec = L[role];
    if (!spec) continue;
    const light = new THREE.DirectionalLight(colour(spec.color), spec.intensity);
    light.position.copy(centre).addScaledVector(direction(spec.azimuth, spec.elevation), radius * 4);
    light.target.position.copy(centre);
    scene.add(light, light.target);
    if (spec.shadow) {
      light.castShadow = true;
      const cam = light.shadow.camera;
      cam.left = cam.bottom = -radius * 1.25;
      cam.right = cam.top = radius * 1.25;
      cam.near = radius * 0.5;
      cam.far = radius * 8;
      light.shadow.mapSize.set(2048, 2048);
      light.shadow.radius = 6;
      light.shadow.bias = -0.0004;
      light.shadow.normalBias = radius * 0.004;
    }
  }
}

// What the parts reflect: {env} for every material, {strips} for glass and
// mirrors. three takes a preset's own share of it (`env`) from a map set on
// the material and not from the scene's.
async function environment(S, scene, renderer) {
  const L = S.light;
  if (!L.env) return null;
  const pmrem = new THREE.PMREMGenerator(renderer);
  let strips = null;
  if (L.env === 'softboxes') {
    scene.environment = softboxes(pmrem, L.boxes, L.room, 0.03);
    strips = softboxes(pmrem, L.strips, ['#000000', '#000000'], 0.004);
  } else if (L.env === 'hdri') {
    if (!S.hdri) throw new Error('the outdoor light needs an HDRI, and none was given');
    const tex = await new HDRLoader().loadAsync(S.hdri);
    tex.mapping = THREE.EquirectangularReflectionMapping;
    scene.environment = pmrem.fromEquirectangular(tex).texture;
    tex.dispose();
  }
  scene.environmentIntensity = L.env_intensity ?? 1;
  pmrem.dispose();
  return { env: scene.environment, strips: strips || scene.environment, intensity: scene.environmentIntensity };
}

// The callouts of a showcase, in the callout template's look
// (kit/templates/callout.js): a ring on the part, a thin line and a badge,
// with the step label's entrance. A label shows from its first frame to its
// end, and one that ends before the clip fades out as the step label's
// 'fade' does. Its title is CALLOUT_SIZE of the frame's shorter side, its
// badge wraps within CALLOUT_WIDTH of the frame, the same on every frame,
// and stays inside it.
const CALLOUT_SIZE = 0.035;
const CALLOUT_WIDTH = 0.4;

function cssFont(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || 'Inter, sans-serif';
}

// The brand's two fonts at the weights the badge draws them with.
function labelFonts() {
  return Promise.all([document.fonts.load(`750 32px ${cssFont('--vt-display')}`),
    document.fonts.load(`550 32px ${cssFont('--vt-text-font')}`)]);
}

function labelLayer(S) {
  const [W, H] = S.size;
  const layer = document.createElement('div');
  layer.className = 'vt-labels';
  Object.assign(layer.style, { position: 'absolute', left: '0', top: '0', width: `${W}px`, height: `${H}px`,
    pointerEvents: 'none' });
  const items = S.labels.map((spec) => {
    const badge = vtCallout.badge({ title: spec.text, subtitle: spec.subtitle, size: CALLOUT_SIZE }, W, H);
    badge.element.style.maxWidth = `${Math.min(Math.max(badge.titlePx * 4, W * CALLOUT_WIDTH), W - 8)}px`;
    const marks = vtCallout.marks(layer, badge.style, W, H);
    return { spec, marks, box: badge.element, titlePx: badge.titlePx };
  });
  // Every badge over every line: no label's line runs over another's words.
  for (const { box } of items) layer.appendChild(box);
  document.body.appendChild(layer);
  let covers = [];

  // Where a label's badge goes: on its side when it fits there, else on the
  // other side of its part, at that side's edge. Then inside the frame and
  // clear of the badges placed before it: at its own height, or the nearest
  // free place in its column, below before above.
  function place({ spec, box }, pin, placed) {
    const [xs, y, xo] = pin;
    const lead = spec.leader;
    const width = box.offsetWidth;
    const height = box.offsetHeight;
    let dir = spec.side === 'right' ? 1 : -1;
    let x = xs;
    const fits = (side, at) => (side > 0 ? at + lead + width <= W - 4 : at - lead - width >= 4);
    if (!fits(dir, xs) && xo !== undefined && fits(-dir, xo)) {
      dir = -dir;
      x = xo;
    }
    const left = Math.min(Math.max(4, dir > 0 ? x + lead : x - lead - width), W - width - 4);
    const inside = (at) => Math.min(Math.max(4, at), H - height - 4);
    const free = (at) => !placed.some((o) => left < o.left + o.width && left + width > o.left
      && at < o.top + o.height && at + height > o.top);
    const want = inside(y - height / 2);
    const far = (at) => (at < want ? 1.5 : 1) * Math.abs(at - want);
    const top = [want, ...placed.flatMap((o) => [o.top + o.height + 4, o.top - 4 - height])]
      .filter((at) => inside(at) === at && free(at)).sort((a, b) => far(a) - far(b))[0];
    return { x, y, left, top: top ?? want, width, height, covers: top === undefined };
  }

  return {
    // The labels whose badge found no free place on the frame last drawn.
    covered: () => covers,
    draw(n) {
      const t = n / S.fps;
      const placed = [];
      const shown = [];
      for (const item of items) {
        const pin = item.spec.pins[Math.min(n, item.spec.pins.length - 1)];
        if (!pin) {
          item.marks.show({ opacity: 0 });
          item.box.style.opacity = '0';
          continue;
        }
        const at = place(item, pin, placed);
        placed.push(at);
        shown.push({ item, at });
      }
      covers = shown.filter(({ at }) => at.covers).map(({ item }) => item.spec.text);
      for (const { item: { spec, marks, box, titlePx }, at } of shown) {
        const { side, reach } = marks.set({ x: at.x, y: at.y }, at);
        const end = spec.end === null ? Infinity : spec.end;
        const look = vtStepLabel.entrance(t, spec.start, end, end === Infinity ? 'cut' : 'fade', titlePx);
        // A point a badge covers is not marked: its line would come out of
        // that badge, and its ring lie behind the words.
        const r = marks.ringR;
        const hidden = placed.some((o) => at.x > o.left - r && at.x < o.left + o.width + r
          && at.y > o.top - r && at.y < o.top + o.height + r);
        marks.show({ opacity: hidden ? 0 : look.opacity, line: reach ? 1 : 0 });
        // It grows from the side its line comes in.
        box.style.transformOrigin = side > 0 ? '0% 50%' : '100% 50%';
        box.style.transform = `translate(${at.left}px, ${at.top}px) scale(${look.scale})`;
        box.style.opacity = String(look.opacity);
        box.style.filter = look.blur > 0.01 ? `blur(${look.blur}px)` : '';
      }
    },
  };
}

const DEPTH_VERTEX = `varying float vViewZ;
void main() { vec4 mv = modelViewMatrix * vec4(position, 1.0); vViewZ = -mv.z; gl_Position = projectionMatrix * mv; }`;
const DEPTH_FRAGMENT = `uniform float uNear; uniform float uFar; varying float vViewZ;
void main() { float d = clamp((vViewZ - uNear) / (uFar - uNear), 0.0, 1.0); gl_FragColor = vec4(vec3(1.0 - d), 1.0); }`;

function materialFor(S, entry) {
  const pass = S.pass;
  if (pass === 'depth') {
    return new THREE.ShaderMaterial({ uniforms: { uNear: { value: S.depth[0] }, uFar: { value: S.depth[1] } },
      vertexShader: DEPTH_VERTEX, fragmentShader: DEPTH_FRAGMENT });
  }
  if (pass === 'normal') return new THREE.MeshNormalMaterial();
  if (pass === 'id') return new THREE.MeshBasicMaterial({ color: colour(entry.idc) });
  if (pass === 'clay' || entry.kind === 'mannequin') {
    return new THREE.MeshStandardMaterial({ color: colour(entry.clay), roughness: 1, metalness: 0 });
  }
  return new THREE.MeshPhysicalMaterial();
}

export async function boot(S) {
  const [W, H] = S.size;
  const pass = S.pass;
  const data = DATA_PASSES.has(pass);
  let renderer;
  try {
    renderer = new THREE.WebGLRenderer({ antialias: !data, preserveDrawingBuffer: true, powerPreference: 'high-performance' });
  } catch (error) {
    throw new Error(`the browser gave no WebGL to draw the scene: ${error.message}`);
  }
  renderer.setPixelRatio(1);
  renderer.setSize(W, H);
  if (data) {
    // A data pass writes its numbers as they are: no colour conversion.
    THREE.ColorManagement.enabled = false;
    renderer.outputColorSpace = THREE.LinearSRGBColorSpace;
    renderer.toneMapping = THREE.NoToneMapping;
  } else {
    if (S.style === 'showcase' && pass === 'beauty') toneCurve(renderer);
    else renderer.toneMapping = THREE.NeutralToneMapping;
    renderer.toneMappingExposure = S.light.exposure ?? 1;
  }
  renderer.shadowMap.enabled = !data;
  // r187's PCF is soft by its radius, five turned taps a pixel. VSM blurs
  // the whole map twice each time the shadows are drawn: on a software GPU
  // that took most of a frame of moving figures.
  renderer.shadowMap.type = THREE.PCFShadowMap;
  document.body.appendChild(renderer.domElement);

  const scene = new THREE.Scene();
  const background = pass === 'depth' || pass === 'id' ? '#000000' : pass === 'normal' ? '#8080ff' : S.world.background;
  scene.background = colour(background);
  if (S.style === 'showcase' && !data && pass === 'beauty' && S.fog) {
    scene.fog = new THREE.Fog(colour(S.world.background), S.fog[0], S.fog[1]);
  }
  const camera = new THREE.PerspectiveCamera(35, W / H, 0.05, 1000);
  camera.filmGauge = 36;
  const radius = S.light.shadow_box.radius;
  let floor = null;
  let ground = null;
  if (S.world.floor && pass === 'beauty' && S.mode === 'capture' && S.world.floor.kind === 'studio' && S.light.key.area) {
    ground = new StudioFloor(renderer, scene, S);
    floor = ground.mesh;
    scene.add(floor);
  } else if (S.world.floor && pass !== 'id') {
    floor = floorMesh(S.world, radius);
    if (data) floor.material = materialFor(S, { idc: '#000000', clay: '#000000' });
    scene.add(floor);
  }
  if (!data) lights(S, scene);

  const loaders = new Loaders(renderer);
  const nodes = {};
  const built = [];
  const loading = [];
  for (const entry of S.objects) {
    const root = new THREE.Group();
    root.name = entry.id;
    nodes[entry.id] = root;
    const item = { entry, root, meshes: [], parts: [], edges: [] };
    built.push(item);
    if (entry.kind === 'group') continue;
    if (entry.kind === 'mannequin') {
      const body = mannequin(entry, materialFor(S, entry), data);
      root.add(body);
      item.joints = body.userData.joints;
    } else if (entry.kind === 'model') {
      loading.push(loaders.load(entry).then((loaded) => {
        const fit = new THREE.Group();
        const turn = new THREE.Group();
        if (entry.up === 'z') turn.rotation.x = -Math.PI / 2;
        turn.add(adopt(loaded, S.style === 'showcase'));
        fit.add(turn);
        root.add(fit);
        const unit = UNITS[entry.units] ?? 1;
        let scale = unit;
        let offset = new THREE.Vector3();
        if (entry.fitted) {
          scale = entry.fitted.scale;
          offset.fromArray(entry.fitted.offset);
        } else {
          turn.updateMatrixWorld(true);
          const raw = new THREE.Box3().setFromObject(turn, true);
          const dims = raw.getSize(new THREE.Vector3()).multiplyScalar(unit);
          if (entry.fit) {
            const [key, want] = Object.entries(entry.fit)[0];
            const have = { height: dims.y, width: dims.x, length: dims.z, max: Math.max(dims.x, dims.y, dims.z) }[key];
            if (have > 0) scale = unit * (want / have);
          }
          if (entry.place !== 'file') {
            offset.set(-(raw.min.x + raw.max.x) / 2 * scale, -raw.min.y * scale, -(raw.min.z + raw.max.z) / 2 * scale);
          }
        }
        fit.scale.setScalar(scale);
        fit.position.copy(offset);
        item.fitted = { scale, offset: offset.toArray() };
        item.parts = partsOf(loaded);
      }));
    } else {
      root.add(new THREE.Mesh(primitive(entry), materialFor(S, entry)));
    }
  }
  for (const entry of S.objects) {
    (entry.parent ? nodes[entry.parent] : scene).add(nodes[entry.id]);
  }

  const ready = (async () => {
    await Promise.all(loading);
    const studio = await environment(pass === 'clay' || data ? { ...S, light: { ...S.light, env: null } } : S, scene,
      renderer);
    for (const item of built) finish(S, item, studio);
    if (S.labels.length) await labelFonts().catch(() => null);
  })();
  vt.ready(ready);

  const labels = S.mode === 'capture' && S.labels.length ? labelLayer(S) : null;
  const info = () => {
    const gl = renderer.getContext();
    const ext = gl.getExtension('WEBGL_debug_renderer_info');
    return { webgl2: renderer.capabilities.isWebGL2, gpu: ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : '',
      fog: scene.fog ? [scene.fog.near, scene.fog.far] : null, background: '#' + scene.background.getHexString(),
      lights: scene.children.filter((c) => c.isLight).length, environment: !!scene.environment,
      meshes: built.reduce((k, item) => k + item.meshes.length, 0), floor: floor ? floor.geometry.type : null };
  };
  if (S.mode === 'measure') {
    window.vtScene = { info, measure: async () => { await ready; return measure(S, built); } };
    return;
  }
  if (S.mode === 'export') {
    window.vtScene = { info, exportGlb: async () => { await ready; return exportGlb(S, scene, built); } };
    return;
  }
  window.vtScene = { info, covered: () => (labels ? labels.covered() : []) };
  vt.ready(ready.then(() => {
    draw(S, 0, built, camera, floor);
    built.flatMap((item) => item.meshes).map((mesh) => {
      const size = new THREE.Box3().setFromObject(mesh).getSize(new THREE.Vector3());
      return { mesh, size: size.x * size.y * size.z };
    }).sort((a, b) => a.size - b.size).forEach(({ mesh }, i) => { mesh.userData.rank = i; });
    return renderer.compileAsync(scene, camera);
  }));
  // The shadows are drawn again only when something they fall from moved:
  // a camera move alone keeps them.
  const moved = new Set(S.moved || []);
  let casters = [];
  let outlines = [];
  vt.ready(ready.then(() => {
    casters = built.flatMap((item) => (item.entry.kind === 'plane' ? [] : item.meshes));
    outlines = built.flatMap((item) => [...item.edges.map((e) => e.lines),
      ...(item.entry.kind === 'plane' ? item.meshes : [])]);
  }));
  renderer.shadowMap.autoUpdate = false;
  let last = -2;
  vt.frame((t) => {
    const n = Math.max(0, Math.min(S.frames - 1, Math.round(t * S.fps)));
    const again = n !== last + 1 || moved.has(n);
    if (again) renderer.shadowMap.needsUpdate = true;
    last = n;
    draw(S, n, built, camera, floor);
    if (again && ground) ground.update(casters, outlines);
    renderer.render(scene, camera);
    if (labels) labels.draw(n);
  });
}

// After loading: the meshes of each object, their materials and outlines,
// and the parts' rest places in their parents' frames.
function finish(S, item, studio) {
  const { entry, root } = item;
  const pass = S.pass;
  const data = DATA_PASSES.has(pass);
  root.traverse((node) => {
    if (!node.isMesh) return;
    node.castShadow = !data;
    node.receiveShadow = !data;
    item.meshes.push(node);
  });
  const looked = pass === 'beauty' && entry.kind !== 'mannequin' && entry.kind !== 'group';
  if (entry.kind === 'model' && !looked) for (const mesh of item.meshes) mesh.material = materialFor(S, entry);
  if (looked) {
    const used = uses(S, entry);
    const key = direction(S.light.key.azimuth, S.light.key.elevation);
    item.studio = studio;
    for (const mesh of item.meshes) {
      // See-through by its object's material, a part's own, or the file's.
      mesh.material.transparent = !!entry.transparent || used.some((m) => m.opacity < 1)
        || (mesh.userData.own?.opacity ?? 1) < 1;
      if (studio) mesh.material.envMap = studio.env;
      if (used.some((m) => m.shell > 0 || m.mirror > 0)) dress(mesh.material, mesh.geometry, studio);
      const edges = used.some((m) => m.edges > 0) && !mesh.isSkinnedMesh ? edgesOf(mesh.geometry) : null;
      if (edges) {
        const lines = new THREE.LineSegments(edges, edgeMaterial(key));
        lines.visible = false;
        mesh.add(lines);
        item.edges.push({ lines, mesh });
      }
    }
  }
  root.updateMatrixWorld(true);
  const toRoot = new THREE.Matrix4().copy(root.matrixWorld).invert();
  for (const part of item.parts) {
    part.rest = part.node.position.clone();
    const parentToRoot = new THREE.Matrix4().multiplyMatrices(toRoot, part.node.parent.matrixWorld);
    part.toLocal = new THREE.Matrix3().setFromMatrix4(parentToRoot).invert();
    part.meshes = [];
    part.node.traverse((node) => { if (node.isMesh) part.meshes.push(node); });
  }
}

// The materials an object or a part of it takes over the clip.
function uses(S, entry) {
  const rows = [entry.m, ...Object.values(entry.parts_m || {})].filter(Boolean)
    .flatMap((track) => (typeof track[0] === 'number' ? [track] : track));
  return [...new Set(rows.flatMap(([a, b]) => [a, b]))].map((i) => S.materials[i]).filter(Boolean);
}

function measure(S, built) {
  const out = {};
  for (const item of built) {
    if (item.entry.kind === 'group') continue;
    item.root.updateMatrixWorld(true);
    const box = new THREE.Box3().setFromObject(item.root, true);
    let tris = 0;
    item.root.traverse((node) => {
      if (!node.isMesh) return;
      const g = node.geometry;
      tris += g.index ? g.index.count / 3 : g.attributes.position.count / 3;
    });
    const facts = { box: [box.min.toArray(), box.max.toArray()], tris: Math.round(tris) };
    if (item.fitted) facts.fitted = item.fitted;
    facts.parts = item.parts.map((part) => {
      const b = new THREE.Box3().setFromObject(part.node, true);
      return { key: part.key, name: part.name, box: [b.min.toArray(), b.max.toArray()] };
    });
    if (S.solids && item.entry.kind !== 'mannequin' && !box.isEmpty()) facts.solid = solid(item, box);
    out[item.entry.id] = facts;
  }
  return out;
}

// Columns across the box's floor plan, the longer side in SOLID_CELLS;
// SOLID_SHELL is how thick a surface that closes nothing is taken to be.
const SOLID_CELLS = 32;
const SOLID_SHELL = 0.01;

// Where an object is solid, in its own frame: for each column, the heights
// [from, to, from, to, ...] a vertical line through it spends inside. A
// face turned down is where the line goes in, one turned up where it comes
// out, so parts that overlap make one solid. A mesh whose faces do not
// close in a column (an open file, a plane) keeps each of its surfaces
// there as a thin shell, and the other meshes keep their solids. One pass
// over the triangles: a heavy file costs a moment, not a frame.
function solid(item, box) {
  const lo = box.min;
  const size = box.getSize(new THREE.Vector3());
  const long = Math.max(size.x, size.z, 1e-6);
  const nx = Math.max(1, Math.ceil((SOLID_CELLS * size.x) / long));
  const nz = Math.max(1, Math.ceil((SOLID_CELLS * size.z) / long));
  const sx = Math.max(size.x, 1e-6) / nx;
  const sz = Math.max(size.z, 1e-6) / nz;
  // Off the centre by an odd share of a cell, so a line never runs along
  // the edge two triangles share.
  const ox = lo.x + sx * 0.5173;
  const oz = lo.z + sz * 0.4829;
  const hits = Array.from({ length: nx * nz }, () => []);
  const back = new THREE.Matrix4().copy(item.root.matrixWorld).invert();
  const m = new THREE.Matrix4();
  const a = new THREE.Vector3();
  const b = new THREE.Vector3();
  const c = new THREE.Vector3();
  let mesh = 0;
  item.root.traverse((node) => {
    if (!node.isMesh) return;
    mesh += 1;
    m.multiplyMatrices(back, node.matrixWorld);
    const pos = node.geometry.attributes.position;
    const index = node.geometry.index;
    const count = index ? index.count : pos.count;
    const at = (k, v) => v.fromBufferAttribute(pos, index ? index.getX(k) : k).applyMatrix4(m);
    for (let k = 0; k + 2 < count; k += 3) {
      at(k, a); at(k + 1, b); at(k + 2, c);
      const area = (b.x - a.x) * (c.z - a.z) - (c.x - a.x) * (b.z - a.z);
      if (Math.abs(area) < 1e-12) continue;
      const i0 = Math.max(0, Math.ceil((Math.min(a.x, b.x, c.x) - ox) / sx));
      const i1 = Math.min(nx - 1, Math.floor((Math.max(a.x, b.x, c.x) - ox) / sx));
      const j0 = Math.max(0, Math.ceil((Math.min(a.z, b.z, c.z) - oz) / sz));
      const j1 = Math.min(nz - 1, Math.floor((Math.max(a.z, b.z, c.z) - oz) / sz));
      // The face's normal points down when its area seen from above is positive.
      const step = area > 0 ? 1 : -1;
      for (let i = i0; i <= i1; i++) {
        const x = ox + i * sx;
        for (let j = j0; j <= j1; j++) {
          const z = oz + j * sz;
          const u = ((b.x - x) * (c.z - z) - (c.x - x) * (b.z - z)) / area;
          const v = ((c.x - x) * (a.z - z) - (a.x - x) * (c.z - z)) / area;
          const w = 1 - u - v;
          if (u < 0 || v < 0 || w < 0) continue;
          hits[i * nz + j].push([u * a.y + v * b.y + w * c.y, step, mesh]);
        }
      }
    }
  });
  const spans = hits.map((column) => {
    const pairs = [];
    for (const own of Object.values(Object.groupBy(column, (hit) => hit[2]))) {
      own.sort((p, q) => p[0] - q[0]);
      const out = [];
      let depth = 0;
      let from = 0;
      for (const [y, step] of own) {
        const was = depth;
        depth += step;
        if (was === 0 && depth !== 0) from = y;
        if (was !== 0 && depth === 0) out.push([from, y]);
      }
      // A span with no height is a surface: a shell.
      for (const [y0, y1] of depth === 0 ? out : own.map(([y]) => [y, y])) {
        const mid = (y0 + y1) / 2;
        pairs.push(y1 - y0 < 2 * SOLID_SHELL ? [mid - SOLID_SHELL, mid + SOLID_SHELL] : [y0, y1]);
      }
    }
    pairs.sort((p, q) => p[0] - q[0]);
    const merged = [];
    for (const [y0, y1] of pairs) {
      const last = merged[merged.length - 1];
      if (last && y0 <= last[1]) last[1] = Math.max(last[1], y1);
      else merged.push([y0, y1]);
    }
    return merged.flat().map((y) => Math.round(y * 1e4) / 1e4);
  });
  return { from: [lo.x, lo.z], cell: [sx, sz], count: [nx, nz], spans };
}

const _a = new THREE.Color();
const _b = new THREE.Color();
const _white = new THREE.Color(0xffffff);
const _milk = new THREE.Color(0xfff6ea);
const _v = new THREE.Vector3();

// The numbers of a material at a mix: a preset's, or the file's own.
function numbers(S, index, mesh, item) {
  const m = S.materials[index];
  if (!m || m.name === 'own') {
    const own = mesh.userData.own || {};
    return { color: own.color || new THREE.Color(0xcccccc), roughness: own.roughness ?? 0.6, metalness: own.metalness ?? 0,
      opacity: own.opacity ?? 1, clearcoat: 0, env: 1, emissive: own.emissive || new THREE.Color(0), edges: 0,
      edge_color: '#ffffff', maps: own.maps };
  }
  const tint = m.name === 'clay' ? item.entry.clay : m.color;
  const own = m.own_color && mesh.userData.own ? mesh.userData.own.color.clone() : _a.set(tint).clone();
  return { ...m, color: own, emissive: new THREE.Color(m.emissive), maps: false };
}

function applyMaterial(S, item, mesh, mix, opacity) {
  const mat = mesh.material;
  const [ia, ib, u] = mix;
  const A = numbers(S, ia, mesh, item);
  const B = ia === ib ? A : numbers(S, ib, mesh, item);
  const lerp = (x, y) => x + (y - x) * u;
  mat.color.copy(A.color).lerp(B.color, u);
  mat.roughness = lerp(A.roughness, B.roughness);
  mat.metalness = lerp(A.metalness, B.metalness);
  mat.clearcoat = lerp(A.clearcoat ?? 0, B.clearcoat ?? 0);
  const { studio } = item;
  const mirror = lerp(A.mirror ?? 0, B.mirror ?? 0);
  const share = lerp(A.mirror > 0 ? 1 : 0, B.mirror > 0 ? 1 : 0);
  if (studio) mat.envMapIntensity = lerp(A.env ?? 1, B.env ?? 1) * studio.intensity;
  mat.emissive.copy(A.emissive).lerp(B.emissive, u);
  const alpha = lerp(A.opacity, B.opacity) * opacity;
  const shell = lerp(A.shell ?? 0, B.shell ?? 0);
  // Frosted: the part's colour, milky, and lit a little from inside.
  if (shell > 0) {
    mat.color.lerp(_milk, 0.24 * shell);
    mat.emissive.add(_b.copy(mat.color).multiplyScalar(0.1 * shell));
  }
  if (mat.look) {
    mat.look.uShell.value = shell;
    mat.look.uMirror.value = mirror;
    mat.look.uShare.value = share;
  }
  mat.opacity = alpha;
  mat.depthWrite = alpha > 0.98;
  const wantMap = (u < 0.5 ? A : B).maps;
  if (wantMap && !mat.map && mesh.userData.map) {
    mat.map = mesh.userData.map;
    mat.needsUpdate = true;
  } else if (!wantMap && mat.map) {
    mesh.userData.map = mat.map;
    mat.map = null;
    mat.needsUpdate = true;
  }
  const edges = lerp(A.edges ?? 0, B.edges ?? 0) * opacity;
  for (const e of item.edges) {
    if (e.mesh !== mesh) continue;
    const { uAlpha, uColor, uFlat } = e.lines.material.uniforms;
    e.lines.visible = edges > 0.01;
    uAlpha.value = edges;
    uFlat.value = Math.max(shell, mirror);
    // A solid part's edge is its own colour with the light on it.
    uColor.value.copy(mat.color).lerp(_white, 0.45);
    if (share > 0) uColor.value.lerp(_b.set((B.mirror > 0 ? B : A).edge_color), share);
  }
  mesh.castShadow = alpha > 0.5;
  mesh.userData.cast = alpha;
  // What is see-through is drawn after what is solid, the smallest first, in
  // the same order on every frame: an inside shows through its case, and does
  // not stand in front of it the moment the case is not quite solid.
  mesh.renderOrder = alpha > 0.98 ? 0 : 1 + (mesh.userData.rank ?? 0);
  for (const e of item.edges) if (e.mesh === mesh) e.lines.renderOrder = mesh.renderOrder;
}

function draw(S, n, built, camera, floor) {
  const pass = S.pass;
  for (const item of built) {
    const { entry, root } = item;
    root.position.fromArray(at(entry.p, n));
    root.quaternion.fromArray(at(entry.q, n));
    root.scale.fromArray(at(entry.s, n));
    const opacity = at(entry.o, n);
    if (item.joints) {
      const q = at(entry.joints, n);
      for (const [name, joint] of Object.entries(item.joints)) {
        if (q[name]) joint.quaternion.fromArray(q[name]);
      }
      item.joints.hips.position.y = item.joints.hips.userData.rest.y + at(entry.drop, n);
    }
    if (entry.offsets) {
      for (const part of item.parts) {
        const track = entry.offsets[part.key];
        if (!track) continue;
        _v.fromArray(track[Math.min(n, track.length - 1)]).applyMatrix3(part.toLocal);
        part.node.position.copy(part.rest).add(_v);
      }
    }
    if (DATA_PASSES.has(pass) || pass === 'clay' || entry.kind === 'mannequin') {
      root.visible = opacity > 0.5 || (!DATA_PASSES.has(pass) && opacity > 0);
      for (const mesh of item.meshes) {
        mesh.material.transparent = opacity < 1 && !DATA_PASSES.has(pass);
        mesh.material.opacity = DATA_PASSES.has(pass) ? 1 : opacity;
      }
      continue;
    }
    root.visible = opacity > 0;
    const base = mixAt(entry.m, n);
    if (!base) continue;
    const byPart = new Map();
    for (const part of item.parts) {
      const track = (entry.parts_m || {})[part.name];
      if (track) for (const mesh of part.meshes) byPart.set(mesh, mixAt(track, n));
    }
    for (const mesh of item.meshes) applyMaterial(S, item, mesh, byPart.get(mesh) || base, opacity);
  }
  const c = S.camera[Math.min(n, S.camera.length - 1)];
  camera.position.fromArray(c.eye);
  camera.up.fromArray(c.up);
  camera.lookAt(_v.fromArray(c.look));
  camera.fov = c.vfov;
  camera.near = c.near;
  camera.far = c.far;
  camera.updateProjectionMatrix();
  if (floor) floor.visible = true;
}

// The scene and its moves as a .glb: every object's place, turn and size as
// keyframes at each frame, and the camera as a node with its own track.
async function exportGlb(S, scene, built) {
  const times = Array.from({ length: S.frames }, (_, n) => n / S.fps);
  const tracks = [];
  for (const item of built) {
    const { entry, root } = item;
    const p = [], q = [], s = [];
    for (let n = 0; n < S.frames; n++) {
      p.push(...at(entry.p, n));
      q.push(...at(entry.q, n));
      s.push(...at(entry.s, n));
    }
    tracks.push(new THREE.VectorKeyframeTrack(`${root.name}.position`, times, p));
    tracks.push(new THREE.QuaternionKeyframeTrack(`${root.name}.quaternion`, times, q));
    tracks.push(new THREE.VectorKeyframeTrack(`${root.name}.scale`, times, s));
    if (item.joints) {
      // A figure's joints, each named after its figure, and its hips'
      // height: a walk, a sit or a wave moves in Blender too.
      for (const [name, joint] of Object.entries(item.joints)) {
        joint.name = `${root.name}__${name}`.replace(/[^A-Za-z0-9_-]/g, '_');
        const values = [];
        for (let n = 0; n < S.frames; n++) values.push(...(at(entry.joints, n)[name] || [0, 0, 0, 1]));
        tracks.push(new THREE.QuaternionKeyframeTrack(`${joint.name}.quaternion`, times, values));
      }
      const hips = item.joints.hips;
      const heights = [];
      for (let n = 0; n < S.frames; n++) heights.push(hips.userData.rest.x, hips.userData.rest.y + at(entry.drop, n),
        hips.userData.rest.z);
      tracks.push(new THREE.VectorKeyframeTrack(`${hips.name}.position`, times, heights));
    }
    for (const part of item.parts) {
      const track = (entry.offsets || {})[part.key];
      if (!track) continue;
      part.node.name = `${root.name}__${part.name}`.replace(/[^A-Za-z0-9_-]/g, '_');
      const values = [];
      for (let n = 0; n < S.frames; n++) {
        _v.fromArray(track[Math.min(n, track.length - 1)]).applyMatrix3(part.toLocal).add(part.rest);
        values.push(_v.x, _v.y, _v.z);
      }
      tracks.push(new THREE.VectorKeyframeTrack(`${part.node.name}.position`, times, values));
    }
  }
  const camera = new THREE.PerspectiveCamera(35, S.size[0] / S.size[1], 0.05, 1000);
  camera.name = 'camera';
  camera.filmGauge = 36;
  draw(S, 0, built, camera, null);
  scene.add(camera);
  const cp = [], cq = [];
  const holder = new THREE.PerspectiveCamera();
  for (let n = 0; n < S.frames; n++) {
    const c = S.camera[n];
    holder.position.fromArray(c.eye);
    holder.up.fromArray(c.up);
    holder.lookAt(_v.fromArray(c.look));
    cp.push(...holder.position.toArray());
    cq.push(...holder.quaternion.toArray());
  }
  tracks.push(new THREE.VectorKeyframeTrack('camera.position', times, cp));
  tracks.push(new THREE.QuaternionKeyframeTrack('camera.quaternion', times, cq));
  const clip = new THREE.AnimationClip('scene', S.frames / S.fps, tracks);
  for (const item of built) item.root.traverse((node) => { if (node.isLineSegments) node.visible = false; });
  const exporter = new GLTFExporter();
  const glb = await exporter.parseAsync(scene, { binary: true, animations: [clip], onlyVisible: true });
  const bytes = new Uint8Array(glb);
  if (S.glb_max && bytes.length > S.glb_max) {
    throw new Error(`the .glb would be ${Math.round(bytes.length / 1e6)} MB, past ${Math.round(S.glb_max / 1e6)} MB`);
  }
  let text = '';
  for (let i = 0; i < bytes.length; i += 0x8000) text += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(text);
}
