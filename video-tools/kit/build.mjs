// Builds the kit from node_modules: the files package.json names under
// "vtKit", and nothing else. Run after `npm ci --ignore-scripts`:
//
//   node build.mjs              copy, record and write the notices
//   node build.mjs --out lib    the same into kit/lib (the image's build stage)
//   node build.mjs --check      the same into a scratch folder, compared with the built kit
//
// On a developer's machine the kit is built into node_modules/.kit, beside
// what npm brought: one folder that git, the catalog's size and its structure
// check all leave out. The image carries it as kit/lib.
//
// Every file lands under <its package's folder>/<its path in the package>.
// index.json records each one with its source, license, size and sha256, the
// import map a page gets, and the addresses of other hosts the page's route
// answers from the kit. THIRD_PARTY_NOTICES.txt holds every license text. A
// license outside the allowed list, a file that is missing, or an import
// that leaves the kit fails the build.

import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const MODULES = path.join(HERE, 'node_modules');
const pkg = JSON.parse(fs.readFileSync(path.join(HERE, 'package.json'), 'utf8'));
const conf = pkg.vtKit;
const ALLOWED = new Set(conf.licenses);
const LICENSE_NAME = /^(licen[sc]e|notice|copying)(\.(md|txt))?$/i;
const IMPORT = /(?:\bimport|\bexport)\s[^'";]*?\bfrom\s*['"]([^'"]+)['"]|\bimport\s*['"]([^'"]+)['"]|\bimport\(\s*['"]([^'"]+)['"]\s*\)/g;

/** What the build refuses. Thrown, so the scratch folder of a build is removed on the way out. */
class Refused extends Error {}

function fail(message) {
  throw new Refused(message);
}

function sha256(bytes) {
  return createHash('sha256').update(bytes).digest('hex');
}

/** A license id, or several joined by " AND ": each one is on the allowed list. */
function allowed(license, what) {
  for (const id of String(license).split(' AND ')) {
    if (!ALLOWED.has(id)) fail(`${what} is under "${license}", which is not in the allowed list`);
  }
  return license;
}

/** The copies the build makes: `to` path -> {from, record}. */
const copies = new Map();
const packages = [];
const notices = [];

function add(to, from, record) {
  if (!fs.existsSync(from) || !fs.statSync(from).isFile()) fail(`${record.source} is not a file`);
  const before = copies.get(to);
  if (before && before.from !== from) fail(`two files land on ${to}`);
  copies.set(to, { from, record });
}

/** The part of a package a file belongs to, when the package holds code under another license. */
function partOf(rel, entry) {
  for (const [prefix, part] of Object.entries(entry.parts || {})) {
    if (rel.startsWith(prefix)) return part;
  }
  return null;
}

/** Relative imports of a module, as paths inside its package. */
function importsOf(file, rel, source) {
  const found = [];
  const text = fs.readFileSync(file, 'utf8');
  for (const match of text.matchAll(IMPORT)) {
    const spec = match[1] || match[2] || match[3];
    if (spec.startsWith('.')) {
      found.push(path.posix.normalize(path.posix.join(path.posix.dirname(rel), spec)));
    } else if (!spec.startsWith('/') && !bare(spec)) {
      fail(`${source} imports "${spec}", which the kit's import map does not name`);
    }
  }
  return found;
}

function bare(spec) {
  return Object.keys(conf.imports).some((name) => (name.endsWith('/') ? spec.startsWith(name) : spec === name));
}

/** `url(./x)` references of a stylesheet, as paths inside its package. */
function urlsOf(file, rel) {
  const text = fs.readFileSync(file, 'utf8');
  const first = new Set();
  // A @font-face lists several formats of one face and the browser takes the
  // first it reads: only that one ships.
  for (const block of text.split('}')) {
    const match = block.match(/url\(\s*['"]?(\.{0,2}\/?[^'")]+?)['"]?\s*\)/);
    if (match && !/^(data:|https?:)/.test(match[1])) {
      first.add(path.posix.normalize(path.posix.join(path.posix.dirname(rel), match[1])));
    }
  }
  return [...first];
}

function npmPackage(name, entry) {
  const root = path.join(MODULES, name);
  const meta = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'));
  const version = pkg.dependencies[name] || meta.version;
  if (meta.version !== version) fail(`${name} is ${meta.version} in node_modules, ${version} in package.json`);
  const license = allowed(meta.license, `${name}@${version}`);
  const to = entry.to || name;
  const texts = fs.readdirSync(root).filter((f) => LICENSE_NAME.test(f)).sort();
  if (!texts.length) fail(`${name} ships no license file`);
  packages.push({ name, version, license, source: `npm:${name}@${version}` });
  notices.push({
    title: `${name} ${version} (${license})`,
    origin: `https://www.npmjs.com/package/${name}/v/${version}`,
    texts: texts.map((f) => [f, fs.readFileSync(path.join(root, f), 'utf8')]),
    extra: (entry.license_files || []).map((f) => [f, fs.readFileSync(path.join(root, f), 'utf8')]),
    parts: Object.entries(entry.parts || {}).map(([prefix, part]) => {
      allowed(part.license, `${name}/${prefix}`);
      return `${prefix}: ${part.license}. ${part.notice}`;
    }),
  });
  const todo = [...(entry.files || [])];
  const follow = new Set([...(entry.modules || []), ...(entry.styles || [])]);
  todo.push(...follow);
  const seen = new Set();
  while (todo.length) {
    const rel = todo.pop();
    if (seen.has(rel)) continue;
    seen.add(rel);
    const from = path.join(root, rel);
    const part = partOf(rel, entry);
    add(path.posix.join(to, rel), from, {
      package: name, version, license: part ? part.license : license,
      source: `npm:${name}@${version}/${rel}`,
    });
    if (!fs.existsSync(from)) fail(`npm:${name}@${version}/${rel} is not in the package`);
    if (rel.endsWith('.css') && (entry.styles || []).includes(rel)) todo.push(...urlsOf(from, rel));
    else if (/\.m?js$/.test(rel) && follow.has(rel)) {
      for (const dep of importsOf(from, rel, `npm:${name}@${version}/${rel}`)) {
        follow.add(dep);
        todo.push(dep);
      }
    }
  }
}

/** A sparse checkout of one commit: only the blobs the paths name are fetched. */
function gitSource(entry, scratch) {
  allowed(entry.license, entry.name);
  const dir = path.join(scratch, entry.name);
  fs.mkdirSync(dir, { recursive: true });
  const git = (...args) => execFileSync('git', args, { cwd: dir, stdio: ['ignore', 'pipe', 'inherit'] }).toString().trim();
  const fonts = [];
  for (const id of entry.fonts.ids) {
    for (const [category, styles] of Object.entries(entry.fonts.typeforms)) {
      for (const [style, weights] of Object.entries(styles)) {
        for (const weight of weights) fonts.push(`font-files/${id}/${category}.${style}.${weight}.woff`);
      }
    }
  }
  const wanted = [...entry.folders.map((f) => `${f}/`), ...entry.files, ...entry.license_files, ...fonts];
  git('init', '-q');
  git('remote', 'add', 'origin', entry.repo);
  git('fetch', '-q', '--depth', '1', '--filter=blob:none', 'origin', entry.commit);
  git('sparse-checkout', 'set', '--no-cone', ...wanted.map((p) => `/${entry.base}/${p}`));
  git('checkout', '-q', 'FETCH_HEAD');
  if (git('rev-parse', 'HEAD') !== entry.commit) fail(`${entry.name}: the checkout is not ${entry.commit}`);
  const base = path.join(dir, entry.base);
  const source = (rel) => `git:${entry.repo}@${entry.commit}/${entry.base}/${rel}`;
  packages.push({ name: entry.name, version: entry.commit, license: entry.license, source: `git:${entry.repo}@${entry.commit}` });
  notices.push({
    title: `${entry.name} at ${entry.commit.slice(0, 12)} (${entry.license}; its font files ${entry.fonts.license})`,
    origin: entry.repo,
    texts: entry.license_files.map((f) => [f, fs.readFileSync(path.join(base, f), 'utf8')]),
    extra: [], parts: [],
  });
  allowed(entry.fonts.license, `${entry.name} font files`);
  const walk = (rel) => {
    for (const item of fs.readdirSync(path.join(base, rel), { withFileTypes: true })) {
      const child = path.posix.join(rel, item.name);
      if (item.isDirectory()) walk(child);
      else add(path.posix.join(entry.to, child), path.join(base, child), { package: entry.name, version: entry.commit, license: entry.license, source: source(child) });
    }
  };
  entry.folders.forEach(walk);
  for (const rel of [...entry.files, ...fonts]) {
    const present = fs.existsSync(path.join(base, rel));
    // A script that has no face of a weight simply has no file of it.
    if (!present && fonts.includes(rel)) continue;
    add(path.posix.join(entry.to, rel), path.join(base, rel), {
      package: entry.name, version: entry.commit,
      license: rel.startsWith('font-files/') ? entry.fonts.license : entry.license, source: source(rel),
    });
  }
  return { base, fonts: new Set(fonts.filter((rel) => fs.existsSync(path.join(base, rel)))) };
}

/**
 * A METADATA.pb of google/fonts, read as the text format of protocol
 * buffers: a field is `name: value` or `name { ... }`, and a field given
 * twice is a list.
 */
function readProto(text) {
  const tokens = text.match(/"(?:[^"\\]|\\.)*"|#[^\n]*|[{}]|[^\s:{}"#]+:?/g) || [];
  let at = 0;
  const block = () => {
    const out = {};
    const put = (key, value) => { (out[key] ||= []).push(value); };
    while (at < tokens.length) {
      const token = tokens[at++];
      if (token.startsWith('#')) continue;
      if (token === '}') return out;
      const key = token.replace(/:$/, '');
      if (tokens[at] === '{') { at += 1; put(key, block()); continue; }
      const raw = tokens[at++];
      put(key, raw.startsWith('"') ? protoString(raw) : Number(raw));
    }
    return out;
  };
  return block();
}

/** A quoted string of the text format: its escapes, octal bytes of UTF-8 among them. */
function protoString(raw) {
  const named = { n: 10, t: 9, r: 13 };
  const parts = raw.slice(1, -1).split(/(\\(?:[0-7]{1,3}|x[0-9a-fA-F]{1,2}|.))/s);
  const bytes = parts.map((part, i) => {
    if (i % 2 === 0) return Buffer.from(part, 'utf8');
    const esc = part.slice(1);
    if (/^[0-7]+$/.test(esc)) return Buffer.from([parseInt(esc, 8)]);
    if (esc.startsWith('x') && esc.length > 1) return Buffer.from([parseInt(esc.slice(1), 16)]);
    return named[esc] ? Buffer.from([named[esc]]) : Buffer.from(esc, 'utf8');
  });
  return Buffer.concat(bytes).toString('utf8');
}

// A family's folder holds its license under one name, by the license.
const GF_LICENSES = { OFL: ['OFL-1.1', 'OFL.txt'], APACHE2: ['Apache-2.0', 'LICENSE.txt'], UFL: ['UFL-1.0', 'UFL.txt'] };
// A font file's name in google/fonts names its axes in brackets; the kit's
// copy drops them, so a stylesheet's url() needs no escape.
const gfFileName = (name) => name.replace(/\[[^\]]*\]/g, '');

/**
 * The font list (fonts.json): google/fonts at the commit it pins, one sparse
 * checkout. Its library and kept families land in fonts/<key>/ with their
 * license; every family of the repository is written to fonts/catalog.json
 * (its folder, license, category, Greek, axes and each file's git blob id),
 * what the tool fetches a family by name from. A family whose Greek is not
 * what the list says, a license outside the allowed list, or a file the
 * folder lacks fails the build.
 */
function googleFonts(scratch) {
  const list = JSON.parse(fs.readFileSync(path.join(HERE, 'fonts.json'), 'utf8'));
  const { repo, commit } = list.source;
  const dir = path.join(scratch, 'google-fonts');
  fs.mkdirSync(dir, { recursive: true });
  const git = (...args) => execFileSync('git', args, { cwd: dir, stdio: ['ignore', 'pipe', 'inherit'], maxBuffer: 64 << 20 }).toString();
  git('init', '-q');
  git('remote', 'add', 'origin', repo);
  git('fetch', '-q', '--depth', '1', '--filter=blob:none', 'origin', commit);
  if (git('rev-parse', 'FETCH_HEAD').trim() !== commit) fail(`google/fonts: the fetch is not ${commit}`);
  const blobs = new Map();
  for (const line of git('ls-tree', '-r', '-z', '--full-tree', 'FETCH_HEAD').split('\0')) {
    const match = line.match(/^\d+ blob ([0-9a-f]{40})\t(.+)$/);
    if (match) blobs.set(match[2], match[1]);
  }
  const metas = [...blobs.keys()].filter((p) => /^(ofl|apache|ufl)\/[^/]+\/METADATA\.pb$/.test(p)).sort();
  const families = [...list.library, ...list.kept];
  const wanted = families.map((f) => `/${f.folder}/*`);
  git('sparse-checkout', 'set', '--no-cone', ...metas.map((p) => `/${p}`), ...wanted);
  git('checkout', '-q', 'FETCH_HEAD');
  const catalog = [];
  const byFolder = new Map();
  for (const meta of metas) {
    const folder = path.posix.dirname(meta);
    const data = readProto(fs.readFileSync(path.join(dir, meta), 'utf8'));
    const license = GF_LICENSES[(data.license || [])[0]];
    if (!license || !data.name) continue;
    const licence = `${folder}/${license[1]}`;
    if (!blobs.has(licence)) continue;
    const files = [];
    for (const font of data.fonts || []) {
      const file = (font.filename || [])[0];
      if (!file || !blobs.has(`${folder}/${file}`) || !/^[\w.\-[\],+]+\.(ttf|otf)$/.test(file)) continue;
      files.push({ file, as: gfFileName(file), blob: blobs.get(`${folder}/${file}`),
                   style: (font.style || ['normal'])[0], weight: (font.weight || [400])[0] });
    }
    if (!files.length || new Set(files.map((f) => f.as)).size !== files.length) continue;
    const axes = {};
    for (const axis of data.axes || []) axes[axis.tag[0]] = [axis.min_value[0], axis.max_value[0]];
    const entry = {
      name: data.name[0], folder, license: license[0], category: (data.category || ['SANS_SERIF'])[0],
      greek: (data.subsets || []).includes('greek'), axes, files,
      licence: { file: license[1], blob: blobs.get(licence) },
    };
    catalog.push(entry);
    byFolder.set(folder, entry);
  }
  const source = (rel) => `git:${repo}@${commit}/${rel}`;
  for (const family of families) {
    const entry = byFolder.get(family.folder);
    if (!entry) fail(`google/fonts has no family in ${family.folder}`);
    if (entry.name !== family.name) fail(`${family.folder} is "${entry.name}", and fonts.json calls it "${family.name}"`);
    if (entry.greek !== family.greek) fail(`${family.name}: fonts.json says Greek ${family.greek}, its METADATA.pb says ${entry.greek}`);
    allowed(entry.license, `${family.name} (${family.folder})`);
    const record = { package: family.name, version: commit, license: entry.license };
    for (const file of entry.files) {
      add(`fonts/${family.key}/${file.as}`, path.join(dir, family.folder, file.file), { ...record, source: source(`${family.folder}/${file.file}`) });
    }
    const licence = path.join(dir, family.folder, entry.licence.file);
    add(`fonts/${family.key}/${entry.licence.file}`, licence, { ...record, source: source(`${family.folder}/${entry.licence.file}`) });
    packages.push({ name: family.name, version: commit, license: entry.license, source: source(family.folder) });
    notices.push({
      title: `${family.name}, google/fonts at ${commit.slice(0, 12)} (${entry.license})`,
      origin: `https://github.com/google/fonts/tree/${commit}/${family.folder}`,
      texts: [[entry.licence.file, fs.readFileSync(licence, 'utf8')]], extra: [], parts: [],
    });
  }
  // One line a family, each file [name in the folder, blob id, style, weight]
  // and the license [name, blob id]. A name a second folder also gives is
  // the first folder's.
  const names = new Set();
  const lines = catalog.filter((entry) => !names.has(entry.name) && names.add(entry.name)).map((entry) => JSON.stringify({
    name: entry.name, folder: entry.folder, license: entry.license, category: entry.category, greek: entry.greek,
    ...(Object.keys(entry.axes).length ? { axes: entry.axes } : {}),
    files: entry.files.map((f) => [f.file, f.blob, f.style, f.weight]),
    licence: [entry.licence.file, entry.licence.blob],
  }));
  const head = JSON.stringify({ schema: 1, repo, commit, raw: list.source.raw });
  return Buffer.from(`${head.slice(0, -1)},"families":[\n${lines.join(',\n')}\n]}\n`);
}

/**
 * The resolver's record of a script names every face its repository has. The
 * kit ships a few, so each shipped script's record is rewritten to the faces
 * that ship: the resolver then picks the nearest one, and never asks for a
 * file the kit lacks.
 */
function trimFontMeta(entry, bytes, id, shipped) {
  const data = JSON.parse(bytes.toString('utf8'));
  const forms = {};
  for (const [category, styles] of Object.entries(entry.fonts.typeforms)) {
    for (const [style, weights] of Object.entries(styles)) {
      const kept = weights.filter((w) => shipped.has(`font-files/${id}/${category}.${style}.${w}.woff`));
      if (kept.length) (forms[category] ||= {})[style] = kept;
    }
  }
  if (!Object.keys(forms).length) fail(`${entry.name}: no font file of "${id}" was found`);
  data[1].typeforms = forms;
  return Buffer.from(JSON.stringify(data));
}

/** An ES module over a library that only sets a global: one export a name. */
function wrapGlobal(entry, out) {
  const require = createRequire(import.meta.url);
  const lib = require(path.join(out, entry.wraps));
  const names = Object.keys(lib).filter((n) => /^[A-Za-z_$][\w$]*$/.test(n) && n !== 'default').sort();
  const file = path.posix.basename(entry.wraps);
  return Buffer.from(
    `// Generated by kit/build.mjs: ${entry.wraps} as an ES module.\n`
    + `import './${file}';\nconst lib = globalThis.${entry.global};\nexport default lib;\n`
    + `export const { ${names.join(', ')} } = lib;\n`);
}

function build(out) {
  const scratch = fs.mkdtempSync(path.join(os.tmpdir(), 'vt-kit-'));
  try {
    for (const [name, entry] of Object.entries(conf.packages)) npmPackage(name, entry);
    const sources = (conf.git || []).map((entry) => [entry, gitSource(entry, scratch)]);
    const catalog = googleFonts(scratch);
    const files = {};
    for (const [to, { from, record }] of [...copies].sort(([a], [b]) => (a < b ? -1 : 1))) {
      let bytes = fs.readFileSync(from);
      for (const [entry, got] of sources) {
        const meta = to.match(new RegExp(`^${entry.to}/font-meta/([^/]+)\\.json$`));
        if (meta && entry.fonts.ids.includes(meta[1])) {
          bytes = trimFontMeta(entry, bytes, meta[1], got.fonts);
          record.changed = 'typeforms cut to the font files that ship';
        }
      }
      const target = path.join(out, to);
      fs.mkdirSync(path.dirname(target), { recursive: true });
      fs.writeFileSync(target, bytes);
      files[to] = { ...record, bytes: bytes.length, sha256: sha256(bytes) };
    }
    fs.mkdirSync(path.join(out, 'fonts'), { recursive: true });
    fs.writeFileSync(path.join(out, 'fonts', 'catalog.json'), catalog);
    const { repo, commit } = JSON.parse(catalog);
    files['fonts/catalog.json'] = {
      package: 'google/fonts', version: commit, license: 'Apache-2.0', source: `git:${repo}@${commit}/*/*/METADATA.pb`,
      changed: 'every family\'s METADATA.pb read into one catalogue', bytes: catalog.length, sha256: sha256(catalog),
    };
    for (const entry of conf.generated || []) {
      const from = conf.packages[entry.package];
      const bytes = wrapGlobal(entry, out);
      fs.writeFileSync(path.join(out, entry.to), bytes);
      const version = pkg.dependencies[entry.package];
      files[entry.to] = {
        package: entry.package, version, license: 'Apache-2.0',
        source: `generated from npm:${entry.package}@${version}/${path.posix.relative(from.to || entry.package, entry.wraps)}`,
        bytes: bytes.length, sha256: sha256(bytes),
      };
    }
    const imports = {};
    for (const [name, to] of Object.entries(conf.imports)) {
      if (!name.endsWith('/') && !to.startsWith('/') && !files[to]) fail(`the import map names ${to}, which is not in the kit`);
      imports[name] = to;
    }
    const hosts = conf.hosts.map((host) => {
      const version = host.package ? pkg.dependencies[host.package] : '';
      const prefix = host.prefix.replace('{version}', version);
      if (!Object.keys(files).some((f) => f.startsWith(host.to))) fail(`${prefix} is answered from ${host.to}, which is empty`);
      return { prefix, to: host.to };
    });
    const total = Object.values(files).reduce((sum, f) => sum + f.bytes, 0);
    const index = { schema: 1, bytes: total, packages, imports, hosts, files };
    fs.writeFileSync(path.join(out, 'index.json'), `${JSON.stringify(index, null, 1)}\n`);
    fs.writeFileSync(path.join(out, 'THIRD_PARTY_NOTICES.txt'), noticesText());
    return index;
  } finally {
    fs.rmSync(scratch, { recursive: true, force: true });
  }
}

function noticesText() {
  const rule = '='.repeat(78);
  const lines = [
    'Video Tools: third-party notices',
    '',
    'The motion kit serves these libraries and fonts to the pages it renders.',
    'Each keeps its own license. kit/lib/index.json names every file with its',
    'source, license and sha256.',
    '',
  ];
  for (const note of notices) {
    lines.push(rule, note.title, note.origin, rule, '');
    for (const part of note.parts) lines.push(part);
    if (note.parts.length) lines.push('');
    for (const [name, text] of [...note.texts, ...note.extra]) lines.push(`--- ${name} ---`, '', text.trim(), '');
  }
  return `${lines.join('\n')}\n`;
}

function tree(dir, rel = '') {
  const found = {};
  for (const item of fs.readdirSync(path.join(dir, rel), { withFileTypes: true })) {
    const child = path.posix.join(rel, item.name);
    if (item.isDirectory()) Object.assign(found, tree(dir, child));
    // fontconfig before 2.14 writes a .uuid into each font folder it scans.
    else if (item.name !== '.uuid') found[child] = sha256(fs.readFileSync(path.join(dir, child)));
  }
  return found;
}

function main() {
  const named = process.argv.indexOf('--out');
  const lib = path.resolve(HERE, named > 0 ? process.argv[named + 1] : path.join('node_modules', '.kit'));
  if (process.argv.includes('--check')) {
    const scratch = fs.mkdtempSync(path.join(os.tmpdir(), 'vt-kit-check-'));
    try {
      build(scratch);
      const [want, have] = [tree(scratch), fs.existsSync(lib) ? tree(lib) : {}];
      const names = new Set([...Object.keys(want), ...Object.keys(have)]);
      const off = [...names].filter((n) => want[n] !== have[n]).sort();
      if (off.length) fail(`the built kit is not what package.json builds: ${off.slice(0, 8).join(', ')}${off.length > 8 ? ` and ${off.length - 8} more` : ''}`);
      console.log(`kit: the built kit matches (${names.size} files)`);
    } finally {
      fs.rmSync(scratch, { recursive: true, force: true });
    }
    return;
  }
  fs.rmSync(lib, { recursive: true, force: true });
  fs.mkdirSync(lib, { recursive: true });
  const index = build(lib);
  console.log(`kit: ${Object.keys(index.files).length} files, ${(index.bytes / 1e6).toFixed(1)} MB, ${index.packages.length} sources`);
}

try {
  main();
} catch (error) {
  if (!(error instanceof Refused)) throw error;
  console.error(`kit build: ${error.message}`);
  process.exitCode = 1;
}
