// Node side of tools/test_va_engine_parity.py: runs the app's own
// vaHiEngine on the fixture's cells and compares with the Python classes.
const fs = require('fs');
const fx = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const src = fs.readFileSync(process.argv[3] || 'dist/app.js', 'utf8');
function grab(name) {
  const i = src.indexOf('function ' + name + '(');
  if (i < 0) throw new Error(name + ' not found in app.js');
  let d = 0;
  for (let k = src.indexOf('{', i); k < src.length; k++) {
    if (src[k] === '{') d++;
    else if (src[k] === '}') { d--; if (!d) return src.slice(i, k + 1); }
  }
  throw new Error(name + ' unbalanced');
}
const vaHiEngine = new Function(grab('vaHiEngine') + '\nreturn vaHiEngine;')();
let fails = [];
const check = (n, c, d = '') => { console.log((c ? '  [PASS] ' : '  [FAIL] ') + n + (d ? '  ' + d : '')); if (!c) fails.push(n); };

const E = vaHiEngine();
const sh = { w: fx.shade.w, h: fx.shade.h, data: Uint8Array.from(fx.shade.data) };
E.init(fx.pack, sh, null);
E.setFrame(Float32Array.from(fx.vals), Uint8Array.from(fx.ok));
const m = new Float64Array(E.nm);
let nOk = 0, ski = 0, sim = 0, s6 = 0, wd = 0, miss = [], miss6 = [];
const t0 = Date.now();
for (const s of fx.samples) {
  const [e, n, elev, slope, aspect, shade, pySki, pySim, pySk6, pyWind] = s;
  const cand = E.candidates(e, n, 60000);
  if (!E.evalAt(e, n, elev, slope, aspect, shade, cand, m)) continue;
  nOk++;
  const a = E.clsSki(m), b = E.clsSimple(m);
  if (a === pySki) ski++; else if (miss.length < 5) miss.push(`ski ${a} vs py ${pySki}`);
  if (b === pySim) sim++;
  const c6 = E.clsSki6(m), cw = E.clsWind(m);
  if (c6 === pySk6) s6++; else if (miss6.length < 5) miss6.push(`ski6 ${c6} vs py ${pySk6}`);
  if (cw === pyWind) wd++;
}
const N = fx.samples.length;
console.log('engine parity (' + N + ' cells, ' + (Date.now() - t0) + ' ms)');
check('every modelled cell evaluates', nOk === N, nOk + '/' + N);
check('ski18 class agrees with the pipeline', ski / N >= 0.985, (100 * ski / N).toFixed(1) + '% ' + miss.join('; '));
check('simple class agrees with the pipeline', sim / N >= 0.985, (100 * sim / N).toFixed(1) + '%');
check('ski6 (Skiqualität) agrees with the pipeline', s6 / N >= 0.985, (100 * s6 / N).toFixed(1) + '% ' + miss6.join('; '));
check('wind (Triebschnee) agrees with the pipeline', wd / N >= 0.985, (100 * wd / N).toFixed(1) + '%');

// render(): one tile over the fixture grid, flat 2000 m terrain
{
  const G = fx.pack.grid;
  // grid centre -> WGS84 by inverting E.wgs2lv03 numerically
  const ce = G.xll + G.nc * G.cs / 2, cn = G.yll + G.nr * G.cs / 2;
  let lat = 46.5, lon = 7.5;
  for (let it = 0; it < 50; it++) {
    const [e, n] = E.wgs2lv03(lat, lon);
    lon += (ce - e) / 76000; lat += (cn - n) / 111000;
  }
  const z = 12, nn = 2 ** z;
  const x = Math.floor((lon + 180) / 360 * nn);
  const y = Math.floor((1 - Math.log(Math.tan(lat * Math.PI / 180) + 1 / Math.cos(lat * Math.PI / 180)) / Math.PI) / 2 * nn);
  const tb = new Uint8ClampedArray(256 * 256 * 4);
  const v = 2000 + 32768;
  for (let i = 0; i < 256 * 256; i++) { tb[i * 4] = v >> 8; tb[i * 4 + 1] = v & 255; tb[i * 4 + 3] = 255; }
  const t1 = Date.now();
  const px = E.render({ z, x, y, size: 256, layer: 'ski18', tkey: 'k', tz: z, tx: x, ty: y, tbytes: tb });
  const ms = Date.now() - t1;
  let painted = 0; for (let i = 3; i < px.length; i += 4) if (px[i]) painted++;
  check('render() paints a tile inside the model area', painted > 1000, painted + ' px in ' + ms + ' ms');
  const px2 = E.render({ z, x, y, size: 256, layer: 'density', tkey: 'k', tz: z, tx: x, ty: y, tbytes: tb });
  let p2 = 0; for (let i = 3; i < px2.length; i += 4) if (px2[i]) p2++;
  check('density layer renders too', p2 > 1000, p2 + ' px');
  // depth bands: "density@2" is the 40-60 cm band, the band resets afterwards
  const px3 = E.render({ z, x, y, size: 256, layer: 'density@2', tkey: 'k', tz: z, tx: x, ty: y, tbytes: tb });
  check('density band key is read and the tile has the right size', px3.length === px2.length && E.densBand === 2, 'band ' + E.densBand);
  E.render({ z, x, y, size: 16, layer: 'density', tkey: 'k', tz: z, tx: x, ty: y, tbytes: tb });
  check('plain "density" is the top band again', E.densBand === 0);
  // density steps: 150 pulvrig (class 3), 250 gesetzt (5), 320 hart (7)
  const mm = new Float64Array(E.nm), col = [0, 0, 0, 0], cls = [];
  [150, 250, 320].forEach(d => { mm.fill(0); mm[E.mi.total_hs_cm] = 80; mm[E.mi.surface_density] = d; if (E.mi.dens_0_20 != null) mm[E.mi.dens_0_20] = d; E.color('density', mm, col); cls.push(E.cls); });
  mm.fill(0); mm[E.mi.surface_density] = 150; mm[E.mi.total_hs_cm] = 3; E.color('density', mm, col);
  check('no density on a cover under 5 cm', col[3] === 0);
  check('density classes split at 180 / 300 kg/m3', cls[0] <= 3 && cls[1] >= 4 && cls[1] <= 6 && cls[2] >= 7, cls.join(','));
}
// precipitation pattern: same scaling as variant_a/precip.apply()
{
  const G = fx.pack.grid, x = E.mi;
  const e = G.xll + 10.5 * G.cs, n = G.yll + (G.nr - 10.5) * G.cs;   // centre of cell (10, 10)
  const m2 = new Float64Array(E.nm);
  m2[x.powder_depth_cm] = 20; m2[x.total_hs_cm] = 100;
  E.adjPrecip(m2, e, n);
  check('no precip raster -> nothing changes', m2[x.powder_depth_cm] === 20 && m2[x.total_hs_cm] === 100);
  const data = new Uint8Array(G.nr * G.nc).fill(255);
  for (let r = 8; r <= 12; r++) for (let c = 8; c <= 12; c++) data[r * G.nc + c] = 130;
  E.precip = { w: G.nc, h: G.nr, data }; E.pk.precip = { file: 'x', cs: G.cs };
  E.adjPrecip(m2, e, n);
  check('R = 1.3 scales powder x1.3 and moves HS by the same', Math.abs(m2[x.powder_depth_cm] - 26) < 1e-6
        && Math.abs(m2[x.total_hs_cm] - 106) < 1e-6, m2[x.powder_depth_cm] + ' / ' + m2[x.total_hs_cm]);
  // an older export's x2 is held to x1.4 (precip.py R_MAX)
  for (let r = 8; r <= 12; r++) for (let c = 8; c <= 12; c++) data[r * G.nc + c] = 200;
  const m4 = new Float64Array(E.nm); m4[x.powder_depth_cm] = 20; m4[x.total_hs_cm] = 100;
  E.adjPrecip(m4, e, n);
  check('R above 1.4 is held at 1.4', Math.abs(m4[x.powder_depth_cm] - 28) < 1e-6, String(m4[x.powder_depth_cm]));
  const m3 = new Float64Array(E.nm); m3[x.powder_depth_cm] = 20; m3[x.total_hs_cm] = 100;
  E.adjPrecip(m3, G.xll + 30.5 * G.cs, G.yll + (G.nr - 30.5) * G.cs);
  check('255 (no correction) leaves the cell alone', m3[x.powder_depth_cm] === 20);
  E.precip = null; E.pk.precip = undefined;
}
console.log('\n' + (fails.length ? 'FAILED: ' + fails : 'VA ENGINE OK'));
process.exit(fails.length ? 1 : 0);
