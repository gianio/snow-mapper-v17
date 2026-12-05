// Pre-render sharp SNOWPACK tiles in CI (GitHub Actions), so the Worker
// only has to SERVE them -- which fits the Cloudflare Workers free plan.
//
//   node prerender.mjs <exportDir> <outDir> --views ski6 --days 5 [--day 6-14] [--procs 4]
//   node prerender.mjs <exportDir> <outDir> --views ski6 --hours 24 [--shift 10]   (old window)
//
// --days: the DAYTIME frames (UTC hours --day, default 06-14 = 07-15 Swiss
// winter time) from today on for that many days -- the ski map has no night
// frames. --hours: the frames within +-hours/2 of now (+ --shift).
//
// Only zoom 12 is rendered with the engine (the tiles touching snow in the
// frame's overview PNG). Zoom 11 down to 5 are built from it, 2x2 pixels ->
// 1 by majority, so the map is the SAME picture at every zoom -- no coarser
// classification when zoomed out. Tiles with snow on them are written as
//   <outDir>/<view>/<tag>/<z>/<x>/<y>.png
// plus <outDir>/sharp.json = {view: [tags]}  (what the app may ask for; the
// Worker answers the missing, empty tiles of these frames with a blank one).
import { readFileSync, writeFileSync, mkdirSync, existsSync } from 'node:fs';
import { join } from 'node:path';
import { fork, execFileSync } from 'node:child_process';
import net from 'node:net';
import { decode } from 'fast-png';
import { encode } from 'fast-png';
import { readdirSync } from 'node:fs';
import { createRenderer, ZMIN, ZMAX, SIZE, VIEW_SRC } from './src/render.js';

const args = process.argv.slice(2);
const opt = (k, d) => { const i = args.indexOf('--' + k); return i >= 0 ? args[i + 1] : d; };
const [EXP, OUT] = args;
// --views ski6,density:2 -- a view may carry its own number of days
// (the density bands only for today and tomorrow, ski6 for all --days)
const VIEW_SPECS = opt('views', 'ski6').split(',').filter(Boolean).map(v => { const [n, d] = v.split(':'); return [n, d != null ? +d : null]; });
const HOURS = +opt('hours', '24'), PROCS = +opt('procs', '4'), STEP_H = 2;
// --shift H: centre the window H hours after now (the daily run looks ahead
// to tomorrow, where planning happens, instead of half into the past)
const SHIFT = +opt('shift', '0');
let DAYS = +opt('days', '0');
const [DAY_LO, DAY_HI] = opt('day', '6-14').split('-').map(Number);

net.setDefaultAutoSelectFamilyAttemptTimeout?.(2000);

const man = JSON.parse(readFileSync(join(EXP, 'manifest.json'), 'utf8'));

function pickTags() {
  if (opt('tags')) return opt('tags').split(',').filter(t => man.tags.includes(t));
  const ts = man.timestamps.map(t => Date.parse(t.slice(0, 16) + ':00Z'));
  if (DAYS > 0) {
    const d0 = new Date(); d0.setUTCHours(0, 0, 0, 0);
    let from = d0.getTime();
    // a replayed (old) export: from its first day
    if (from > ts[ts.length - 1] || from < ts[0] - 86400e3) { const f = new Date(ts[0]); f.setUTCHours(0, 0, 0, 0); from = f.getTime(); }
    const to = from + DAYS * 86400e3;
    return man.tags.filter((tag, i) => ts[i] >= from && ts[i] < to
      && new Date(ts[i]).getUTCHours() >= DAY_LO && new Date(ts[i]).getUTCHours() <= DAY_HI
      && new Date(ts[i]).getUTCMinutes() === 0 && (new Date(ts[i]).getUTCHours() - DAY_LO) % 2 === 0);
  }
  const now = Date.now(), lo = ts[0], hi = ts[ts.length - 1];
  const anchor = Math.min(hi, Math.max(lo, (now >= lo && now <= hi ? now : (lo + hi) / 2) + SHIFT * 3600e3));
  const half = HOURS / 2 * 3600e3;
  // same rule as the app's slider (vaAllowedIdx): only an hourly export is
  // thinned to even hours; a 2 h export keeps its frames whatever the hour
  let gap = 24;
  for (let i = 1; i < ts.length; i++) { const g = (ts[i] - ts[i - 1]) / 3600e3; if (g > 0) gap = Math.min(gap, g); }
  return man.tags.filter((tag, i) => Math.abs(ts[i] - anchor) <= half
    && (gap >= STEP_H || new Date(ts[i]).getUTCHours() % STEP_H === 0));
}
// zoom-12 tiles touching non-transparent pixels of the frame overview PNG
function tilesFor(view, tag) {
  const f = join(EXP, man.layers[VIEW_SRC[view] || view].file.replace('{tag}', tag));
  if (!existsSync(f)) return [];
  const im = decode(readFileSync(f)), W = im.width, H = im.height, ch = im.channels;
  const [[s, w], [n, e]] = man.bounds;
  const lonOf = c => w + (c + 0.5) / W * (e - w), latOf = r => n - (r + 0.5) / H * (n - s);
  const set = new Set();
  for (let r = 0; r < H; r += 1) for (let c = 0; c < W; c += 1) {
    if (ch === 4 && !im.data[(r * W + c) * 4 + 3]) continue;
    const lat = latOf(r), lon = lonOf(c), lr = lat * Math.PI / 180;
    { const z = ZMAX;
      const k = 2 ** z, x = (lon + 180) / 360 * k, y = (1 - Math.log(Math.tan(lr) + 1 / Math.cos(lr)) / Math.PI) / 2 * k;
      // one frame pixel is ~300 m: also take the neighbour tile it may reach into
      for (const dx of [-0.02, 0.02]) for (const dy of [-0.02, 0.02])
        set.add(z + '/' + Math.floor(x + dx * k / 4096) + '/' + Math.floor(y + dy * k / 4096));
    }
  }
  return [...set].map(s => s.split('/').map(Number));
}

let fetchFailNoted = false;
async function work(jobs) {
  const bucketGet = async (key) => {
    const rel = key.replace(/^runs\/[^/]+\//, '');
    const f = join(EXP, rel);
    return existsSync(f) ? readFileSync(f) : null;
  };
  // Node's fetch fails now and then on a runner ("fetch failed": a reset or
  // a connect timeout -- s3.amazonaws.com answers on many addresses and
  // Node gives each only 250 ms). Retry, then fall back to curl, so a
  // transient error does not leave a hole in the pre-rendered tiles.
  const curl = (u) => execFileSync('curl', ['-sfL', '--retry', '3', '--retry-all-errors', '-m', '30', u]);
  const fetchTerrain = async (key) => {
    const u = 'https://s3.amazonaws.com/elevation-tiles-prod/terrarium/' + key + '.png';
    if (process.env.TERRAIN_CURL) return curl(u);
    let err;
    for (let a = 0; a < 3; a++) {
      try {
        const r = await fetch(u, { signal: AbortSignal.timeout(30000) });
        if (r.ok) return r.arrayBuffer();
        err = new Error('terrain HTTP ' + r.status);
        if (r.status === 404) throw err;
      } catch (e) { err = e; if (String(e.message).includes('HTTP 404')) throw e; }
      await new Promise(ok => setTimeout(ok, 500 * 2 ** a));
    }
    if (!fetchFailNoted) { fetchFailNoted = true; console.error(`  terrain fetch: ${err.message}${err.cause ? ' (' + (err.cause.code || err.cause.message) + ')' : ''} -- using curl`); }
    return curl(u);
  };
  const R = createRenderer({ getObject: bucketGet, fetchTerrain });
  let n = 0, empty = 0, failed = 0;
  for (const [view, tag, z, x, y] of jobs) {
    const dir = join(OUT, view, tag, String(z), String(x));
    const out = join(dir, y + '.png');
    if (existsSync(out)) continue;
    try {
      const { png, painted } = await R.renderTile('pre', view, tag, z, x, y);
      n++;
      // an empty tile is not stored: the Worker answers it with a blank one
      // for every frame in sharp.json (most tiles are empty, and each stored
      // file is one more upload and one more R2 write)
      if (!painted) { empty++; continue; }
      mkdirSync(dir, { recursive: true });
      writeFileSync(out, png);
    } catch (e) { failed++; if (failed <= 20) console.error(`  ${view} ${tag} ${z}/${x}/${y}: ${e.message}${e.cause ? ' (' + (e.cause.code || e.cause.message) + ')' : ''}`); }
  }
  return { n, empty, failed };
}

// Zoom 11 .. ZMIN from the zoom-12 tiles on disk: each parent pixel takes
// the colour most of its 2x2 children have (transparent counts as a colour:
// a pixel half on snow stays coloured only when the snow wins). Ties go to
// the coloured pixel so narrow couloirs do not vanish one zoom out.
function buildPyramid(view, tag) {
  const base = join(OUT, view, tag);
  let n = 0;
  for (let z = ZMAX - 1; z >= ZMIN; z--) {
    const cd = join(base, String(z + 1));
    if (!existsSync(cd)) break;
    const parents = new Map();
    for (const xs of readdirSync(cd)) for (const f of readdirSync(join(cd, xs))) {
      const x = +xs, y = +f.replace('.png', '');
      const k = (x >> 1) + '/' + (y >> 1);
      if (!parents.has(k)) parents.set(k, []);
      parents.get(k).push([x & 1, y & 1, join(cd, xs, f)]);
    }
    for (const [k, kids] of parents) {
      const out = new Uint8Array(SIZE * SIZE * 4), H = SIZE / 2;
      let painted = 0;
      for (const [qx, qy, f] of kids) {
        const im = decode(readFileSync(f)), d = im.data, ch = im.channels;
        for (let r = 0; r < H; r++) for (let c = 0; c < H; c++) {
          const cand = [];
          for (const [dr, dc] of [[0, 0], [0, 1], [1, 0], [1, 1]]) {
            const o = ((2 * r + dr) * SIZE + 2 * c + dc) * ch;
            cand.push(ch === 4 && d[o + 3] < 8 ? -1 : (d[o] << 16) | (d[o + 1] << 8) | d[o + 2]);
          }
          let best = -1, bc = 0;
          for (const v of cand) {
            let cnt = 0; for (const w of cand) if (w === v) cnt++;
            if (cnt > bc || (cnt === bc && best === -1 && v !== -1)) { best = v; bc = cnt; }
          }
          if (best === -1) continue;
          const o = ((qy * H + r) * SIZE + qx * H + c) * 4;
          out[o] = best >> 16; out[o + 1] = (best >> 8) & 255; out[o + 2] = best & 255; out[o + 3] = 255; painted++;
        }
      }
      if (!painted) continue;
      const [px, py] = k.split('/');
      mkdirSync(join(base, String(z), px), { recursive: true });
      writeFileSync(join(base, String(z), px, py + '.png'), encode({ width: SIZE, height: SIZE, data: out, channels: 4, depth: 8 }));
      n++;
    }
  }
  return n;
}

if (process.env.PRERENDER_CHILD) {
  process.on('message', async (jobs) => { process.send(await work(jobs)); process.exit(0); });
} else {
  const tags = pickTags(), D0 = DAYS;
  const jobs = [], sharp = {};
  for (const [view, vd] of VIEW_SPECS) {
    if (!man.layers[VIEW_SRC[view] || view]) { console.log(`  ${view}: not in this export, skipped`); continue; }
    // a shorter window for this view: the first vd of the --days (by-day mode only)
    let vt = tags;
    if (vd != null && D0 > 0 && vd < D0) { DAYS = vd; vt = pickTags(); DAYS = D0; }
    sharp[view] = vt;
    for (const tag of vt) for (const [z, x, y] of tilesFor(view, tag)) jobs.push([view, tag, z, x, y]);
  }
  if (!tags.length) { console.error('prerender: no frame in the window -- nothing to do'); process.exit(1); }
  console.log(`prerender: ${tags.length} frames (${tags[0]} .. ${tags[tags.length - 1]}), views ${Object.keys(sharp)}, ${jobs.length} tiles, ${PROCS} processes`);
  const t0 = Date.now();
  // group by terrain tile so each process reuses its decoded terrain
  jobs.sort((a, b) => (a[2] - b[2]) || (a[3] - b[3]) || (a[4] - b[4]));
  const parts = Array.from({ length: PROCS }, () => []);
  jobs.forEach((j, i) => parts[Math.floor(i * PROCS / jobs.length)].push(j));
  const res = await Promise.all(parts.map(p => new Promise((ok) => {
    if (!p.length) return ok({ n: 0, empty: 0, failed: 0 });
    const ch = fork(new URL(import.meta.url).pathname, args, { env: { ...process.env, PRERENDER_CHILD: '1' } });
    ch.on('message', ok); ch.send(p);
  })));
  const n = res.reduce((s, r) => s + r.n, 0), empty = res.reduce((s, r) => s + r.empty, 0),
        failed = res.reduce((s, r) => s + r.failed, 0);
  let pyr = 0;
  for (const view of Object.keys(sharp)) for (const tag of sharp[view]) pyr += buildPyramid(view, tag);
  console.log(`prerender: ${pyr} tiles of zoom ${ZMIN}-${ZMAX - 1} built from zoom ${ZMAX}`);
  mkdirSync(OUT, { recursive: true });
  writeFileSync(join(OUT, 'sharp.json'), JSON.stringify(sharp));
  console.log(`prerender: ${n} tiles rendered, ${n - empty} with snow written (${empty} empty, served blank by the Worker; ${failed} failed) in ${((Date.now() - t0) / 1000).toFixed(0)} s`);
  // Frames with holes would show blank squares: the app asks the service
  // for every tile of a "sharp" frame. Too many failures -> stop here.
  if (failed > jobs.length * 0.01) { console.error(`prerender: ${failed} of ${jobs.length} tiles failed -- not publishing them`); process.exit(1); }
}
