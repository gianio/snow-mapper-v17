"""SLF snow profiles as a check on the snow TYPE the app shows.

IMIS stations measure depth on flat ground; the snow type (powder, crust,
wet, hard, faceted) had no independent check apart from community reports.
Observers of the SLF dig profiles on real slopes every day and publish them
on the White Risk / SDS map. Each profile gives, layer by layer, the grain
form (IACS), the hand hardness and often the wetness -- the surface of it is
exactly what the app's "Skiqualität" claims to know.

1. Fetch. The SDS map endpoint returns the profiles of the 7 days ending on
   a date (one feature per profile: id, time, point). The profile itself is
   only published rendered (PNG / PDF); the PDF carries the numbers as text
   and vectors, so it is parsed -- no image recognition.

2. Parse (PDF, German). Header: place, elevation, aspect / slope, point,
   total snow depth. Table: one row per layer with grain form (IACS symbol
   font), grain size, hand hardness (1 F .. 5 K) and wetness. Layer heights:
   the steps of the hand-hardness polygon, converted to cm through the depth
   axis labels (the table rows are evenly spaced, not to scale).

3. Observed surface type, in the categories both sides can say:
   powder (+ cm) / crust / wet / hard / faceted / thin / none.

4. Match. Like the community reports (community.match): nearest weather
   point within MATCH_KM, nearest height band, slope class and aspect, at the
   last model frame before the profile. The model side is classified with
   the app's own SKI6 rules (classify.classify_ski6) and folded into the same
   categories.

5. Compare: hit rate overall and per observed category, a confusion table,
   snow depth and powder depth error.

Nothing of the profiles themselves is stored or published: the export keeps
the derived categories and numbers per profile, its id (a link to the SLF
map) and the summary. Source: WSL Institute for Snow and Avalanche Research
SLF (snow profiles of the SLF observers, White Risk).
"""
from __future__ import annotations

import io
import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

BASE = "https://snow-maps-sds.slf.ch/public/sds"
DELAY_S = 0.3                # between requests: a public service, be polite
MAX_PROFILES = 120           # per cycle (a winter week has ~100-300)
MATCH_KM = 12.0
POWDER_MIN_CM = 5.0          # as classify.SK_POWDER_MIN
THIN_HS_CM = 20.0            # as classify.THIN_COVER_HS
CRUST_TOP_CM = 3.0           # a hard layer this close under the surface is felt as crust
WET_INDEX = 3                # wetness index >= 3 (wet) at the surface

# IACS glyphs of the SLF "SnowSymbolsIACS" font, as the legend line of the
# PDF spells them: a Neuschnee, c Filz, d kleine runde, e kantige,
# C kantig abgerundet, f Becher, g Oberflächenreif, h Schmelzform,
# i Eislamelle, o Graupel. A leading O marks the crust variant (Oh = MFcr).
GRAIN = {"a": "PP", "o": "PPgp", "c": "DF", "d": "RG", "e": "FC", "C": "FCxr",
         "f": "DH", "g": "SH", "h": "MF", "i": "IF"}
SOFT_NEW = {"PP", "PPgp", "DF"}
FACETS = {"FC", "FCxr", "DH", "SH"}
CATS = ["powder", "crust", "wet", "hard", "faceted", "thin", "none"]
CAT_DE = {"powder": "Pulver", "crust": "Kruste", "wet": "nass / Sulz", "hard": "hart",
          "faceted": "kantig, locker", "thin": "dünn", "none": "kein Schnee"}
ASPECT_DEG = {"N": 0, "NNE": 22.5, "NE": 45, "ENE": 67.5, "E": 90, "ESE": 112.5, "SE": 135,
              "SSE": 157.5, "S": 180, "SSW": 202.5, "SW": 225, "WSW": 247.5, "W": 270,
              "WNW": 292.5, "NW": 315, "NNW": 337.5,
              "NO": 45, "O": 90, "SO": 135, "NNO": 22.5, "ONO": 67.5, "OSO": 112.5, "SSO": 157.5}


@dataclass
class Layer:
    bottom: float            # cm above ground
    top: float
    form: str | None         # primary IACS class
    form2: str | None = None
    crust: bool = False      # MFcr ("O" prefix)
    hardness: float | None = None   # 1 F, 2 4F, 3 1F, 4 P, 5 K
    wet: float | None = None        # wetness index 1..5

    @property
    def thick(self):
        return max(0.0, self.top - self.bottom)


@dataclass
class Profile:
    pid: str
    t: datetime              # UTC, naive
    lat: float
    lon: float
    elev: float | None = None
    aspect: float | None = None
    slope: float | None = None
    hs: float | None = None
    place: str = ""
    kind: str | None = None  # FLAT / RB / ECT ... (map metadata)
    layers: list = field(default_factory=list)   # bottom -> top
    scaled: bool = False     # layer heights read from the drawing (else evenly spread)


# ── 1. fetch ─────────────────────────────────────────────────────────────

def fetch_meta(end: datetime, days: int = 7, sess=None):
    """{id: (feature properties, lon, lat)} of the profiles of `days` days
    ending on `end` (UTC date). The endpoint answers 7 days per request."""
    import requests
    sess = sess or requests.Session()
    out, d = {}, end.date()
    start = d - timedelta(days=max(1, days) - 1)
    while d >= start:
        r = sess.get(f"{BASE}/map/SDS7D/v2/{d.isoformat()}/geojson", timeout=30)
        if r.ok:
            for f in r.json().get("features", []):
                p = f.get("properties") or {}
                c = (f.get("geometry") or {}).get("coordinates") or [None, None]
                if p.get("id") and c[0] is not None:
                    out[p["id"]] = (p, float(c[0]), float(c[1]))
        d -= timedelta(days=6)
        time.sleep(DELAY_S)
    return out


def fetch_pdf(pid, cache_dir: Path | None = None, sess=None, lang="de"):
    """The rendered profile (PDF bytes), cached by id (a profile never changes)."""
    import requests
    if cache_dir is not None:
        f = Path(cache_dir) / f"{pid}.pdf"
        if f.exists() and f.stat().st_size > 1000:
            return f.read_bytes()
    sess = sess or requests.Session()
    r = sess.get(f"{BASE}/profile/v2/{pid}/{lang}/pdf", timeout=60)
    time.sleep(DELAY_S)
    if not r.ok or not r.content.startswith(b"%PDF"):
        return None
    if cache_dir is not None:
        Path(cache_dir).mkdir(parents=True, exist_ok=True)
        (Path(cache_dir) / f"{pid}.pdf").write_bytes(r.content)
    return r.content


# ── 2. parse ─────────────────────────────────────────────────────────────

def pdf_items(data: bytes):
    """(texts, polys) of the first page: texts [(x0, y0, x1, y1, text, symbol_font)],
    polys [(filled, [(x, y), ...])]."""
    from pdfminer.high_level import extract_pages
    from pdfminer.layout import LTChar, LTCurve, LTLine, LTRect, LTTextContainer, LTTextLine
    page = next(iter(extract_pages(io.BytesIO(data))))
    texts, polys = [], []
    for e in page:
        if isinstance(e, LTTextContainer):
            for ln in e:
                if isinstance(ln, LTTextLine):
                    fonts = {c.fontname for c in ln if isinstance(c, LTChar)}
                    sym = any("SnowSymbols" in f for f in fonts)
                    texts.append((ln.x0, ln.y0, ln.x1, ln.y1, ln.get_text().strip(), sym))
        elif isinstance(e, LTCurve) and not isinstance(e, (LTLine, LTRect)) and len(e.pts) >= 6:
            polys.append((bool(e.fill), [(float(x), float(y)) for x, y in e.pts]))
    return texts, polys


def _num(s):
    try:
        v = float(str(s).replace(",", ".").replace("−", "-"))
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def parse_header(texts):
    s = "\n".join(t[4] for t in texts)
    h = {}
    m = re.search(r"Ort:\s*(.*)", s)
    h["place"] = m.group(1).strip() if m else ""
    m = re.search(r"Höhe ü\. ?M\.:\s*([\d'.]+)\s*m", s)
    h["elev"] = _num(m.group(1).replace("'", "")) if m else None
    m = re.search(r"Exposition:\s*([A-Za-z/]+)\s*/\s*Neigung:\s*([\d.]+)", s)
    if m:
        h["aspect"] = ASPECT_DEG.get(m.group(1).upper())
        h["slope"] = _num(m.group(2))
    m = re.search(r"Koordinaten:\s*([\d.]+)\s*/\s*([\d.]+)", s)
    if m:
        h["lat"], h["lon"] = _num(m.group(1)), _num(m.group(2))
    m = re.search(r"Schneehöhe:\s*([\d.]+)\s*cm", s)
    h["hs"] = _num(m.group(1)) if m else None
    m = re.search(r"Datum / Zeit:\s*(\d{4}-\d\d-\d\d \d\d:\d\d)\s*([+-]\d\d):?(\d\d)", s)
    if m:
        t = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M")
        off = int(m.group(2)) * 60 + (1 if m.group(2)[0] != "-" else -1) * int(m.group(3))
        h["t"] = t - timedelta(minutes=off)
    return h


def parse_grain(code):
    """'c(a)' -> ('DF', 'PP', False); 'Oh' -> ('MF', None, True)."""
    code = (code or "").strip()
    crust = code.startswith("O") and len(code) > 1
    if crust:
        code = code[1:]
    m = re.match(r"([A-Za-z])(?:\(([A-Za-z])\))?", code)
    if not m:
        return None, None, crust
    return GRAIN.get(m.group(1)), (GRAIN.get(m.group(2)) if m.group(2) else None), crust


def _axis(texts):
    """cm = a * y + b from the depth-axis labels (numbers right of the graph
    in one column, multiples of 10)."""
    lab = [((t[1] + t[3]) / 2, _num(t[4]), (t[0] + t[2]) / 2) for t in texts
           if not t[5] and re.fullmatch(r"\d{1,3}", t[4] or "")]
    if not lab:
        return None
    # the depth labels share one x (± 6 pt) and step by 10; the hardness /
    # temperature labels run along a row instead
    xs = sorted(round(x / 6) for _, v, x in lab if v and v % 10 == 0)
    if not xs:
        return None
    col = max(set(xs), key=xs.count)
    pts = [(y, v) for y, v, x in lab if v and v % 10 == 0 and abs(round(x / 6) - col) <= 1]
    if len(pts) < 3:
        return None
    y, v = np.array([p[0] for p in pts]), np.array([p[1] for p in pts])
    a, b = np.polyfit(y, v, 1)
    return float(a), float(b)


def _hardness_poly(texts, polys):
    """The hand-hardness polygon: the filled curve whose x positions sit on
    the hardness labels (K P 1F 4F F). The ram profile has free x values."""
    hx = [(t[0] + t[2]) / 2 for t in texts if not t[5] and t[4] in ("K", "P", "1F", "4F", "F")]
    if len(hx) < 3:
        return None
    best, bk = None, (0.0, 0.0)
    for filled, pts in polys:
        if not filled:
            continue
        xs, ys = [x for x, _ in pts], [y for _, y in pts]
        # the profile runs from the ground up: tall, and not one of the small
        # density / temperature marks drawn as filled circles
        if max(ys) - min(ys) < 8 or max(xs) - min(xs) < 3:
            continue
        inner = [x for x in xs if x < max(xs) - 0.5]          # the axis edge is not a step
        if not inner:
            continue
        sc = sum(1 for x in inner if min(abs(x - h) for h in hx) <= 3.0) / len(inner)
        k = (round(sc, 2), max(ys) - min(ys))
        if k > bk:
            best, bk = pts, k
    return best if bk[0] >= 0.6 else None


def parse_layers(texts, polys, hs=None):
    """(layers bottom -> top, heights read from the drawing?); [] when the
    PDF has none / is not readable."""
    ax = _axis(texts)
    # the table head (θ F E R); "E" and "R" also head the stability columns
    # further right and lower -- the topmost occurrence is the layer table's
    head = {}
    for t in sorted((t for t in texts if not t[5] and t[4] in ("θ", "F", "E", "R")), key=lambda t: (-t[1], t[0])):
        head.setdefault(t[4], ((t[0] + t[2]) / 2, (t[1] + t[3]) / 2))
    if "R" not in head:
        return [], False
    top_y = head["R"][1] - 4
    # grain cells below the head (the legend line above it uses the same font)
    rows = sorted([t for t in texts if t[5] and t[3] < top_y], key=lambda t: t[1])   # bottom first
    if not rows:
        return [], False

    def cell(col, yc, width=14):
        if col not in head:
            return None
        cx = head[col][0]
        c = [t for t in texts if not t[5] and abs((t[0] + t[2]) / 2 - cx) <= width
             and abs((t[1] + t[3]) / 2 - yc) <= 4 and _num(t[4]) is not None and t[1] < head[col][1] - 4]
        return _num(c[0][4]) if c else None

    out = []
    for t in rows:
        yc = (t[1] + t[3]) / 2
        f1, f2, cr = parse_grain(t[4])
        out.append(Layer(0.0, 0.0, f1, f2, cr, cell("R", yc), cell("θ", yc)))
    # the layer heights: the steps of the hand-hardness polygon. Candidates
    # are the tall filled step polygons standing on the ground (hardness and
    # ram profile look alike); the one whose steps fit the table wins --
    # one step per layer, or one per run of layers of equal hardness (those
    # make no step). The label test only breaks ties.
    if ax:
        groups = []
        for L in out:
            if groups and groups[-1][-1].hardness == L.hardness:
                groups[-1].append(L)
            else:
                groups.append([L])
        pref = _hardness_poly(texts, polys)
        cands = sorted((pts for f, pts in polys if f), key=lambda pts: pts is not pref)
        for pts in cands:
            ys0 = [y for _, y in pts]
            if max(ys0) - min(ys0) < 8:
                continue
            ys = sorted({round(y, 1) for y in ys0})
            b = [ys[0]]
            for y in ys[1:]:
                if y - b[-1] > 0.4:
                    b.append(y)
            cm = [ax[0] * y + ax[1] for y in b]
            base = cm[0]
            if hs and abs((cm[-1] - base) - hs) > max(3.0, 0.08 * hs):
                continue                                   # not the whole pack
            if len(cm) == len(out) + 1:
                for k, L in enumerate(out):
                    L.bottom, L.top = round(cm[k] - base, 1), round(cm[k + 1] - base, 1)
                return out, True
            if len(cm) == len(groups) + 1:
                for k, g in enumerate(groups):
                    lo, hi = cm[k] - base, cm[k + 1] - base
                    for jj, L in enumerate(g):
                        L.bottom = round(lo + (hi - lo) * jj / len(g), 1)
                        L.top = round(lo + (hi - lo) * (jj + 1) / len(g), 1)
                return out, True
    # no polygon (or it disagrees with the table): only the order is known;
    # spread the layers evenly over HS so "top layer" still means something
    if hs:
        n = len(out)
        for i, L in enumerate(out):
            L.bottom, L.top = hs * i / n, hs * (i + 1) / n
    return out, False


def parse_pdf(data: bytes, pid="", meta=None):
    texts, polys = pdf_items(data)
    h = parse_header(texts)
    meta = meta or {}
    p = Profile(pid=pid, t=h.get("t") or meta.get("t"), lat=h.get("lat") or meta.get("lat"),
                lon=h.get("lon") or meta.get("lon"), elev=h.get("elev"), aspect=h.get("aspect"),
                slope=h.get("slope"), hs=h.get("hs"), place=h.get("place", ""), kind=meta.get("kind"))
    p.layers, p.scaled = parse_layers(texts, polys, p.hs)
    if p.hs is None and p.layers:
        p.hs = p.layers[-1].top
    return p


# ── 3. observed surface type ─────────────────────────────────────────────

def observed(p: Profile):
    """(category, powder_cm) of the surface a skier meets."""
    hs = p.hs if p.hs is not None else (p.layers[-1].top if p.layers else None)
    if hs is not None and hs < 3:
        return "none", 0.0
    L = list(reversed(p.layers))                        # top first
    if not L:
        return ("thin" if hs is not None and hs < THIN_HS_CM else None), None
    top = L[0]
    # loose new snow on top: PP / DF / graupel, at most 4F
    # the loose top: soft (<= 4F) new snow, surface hoar or facets -- as in
    # the model, it is powder when at least half of it is new snow
    pw, pf = 0.0, 0.0
    for x in L:
        soft = (x.hardness is None or x.hardness <= 2.0) and not x.crust
        if soft and x.form in SOFT_NEW:
            pw += x.thick
        elif x.form == "RG" and not x.crust and (x.hardness or 5) <= 1.5:
            # very soft (F) rounded snow: settled powder. The model's loose
            # top is low-density snow too (< 200 kg/m3), whatever the grain
            pw += x.thick
        elif soft and x.form in FACETS:
            pf += x.thick
        else:
            break
    loose_fac = pf > pw and pf >= POWDER_MIN_CM
    if loose_fac:
        pw = 0.0
    else:
        pw += pf
    if top.wet is not None and top.wet >= WET_INDEX:
        cat = "wet"
    elif pw >= POWDER_MIN_CM:
        # less than SK_CRUST_PW on a crust is "Pulver auf Harsch" -- the
        # model calls that crust, so does this
        under = L[next((i for i, x in enumerate(L) if not (x.form in SOFT_NEW | FACETS and (x.hardness or 0) <= 2.0 and not x.crust)), len(L) - 1)]
        hard_under = under.crust or under.form == "IF" or (under.form == "MF" and (under.hardness or 0) >= 3)
        cat = "crust" if (pw < 10 and hard_under) else "powder"
    else:
        # within the top few cm: a crust or ice is what the ski feels
        d, cat = 0.0, None
        for x in L:
            if x.crust or x.form == "IF" or (x.form == "MF" and (x.hardness or 0) >= 3):
                cat = "crust"
                break
            d += x.thick
            if d >= CRUST_TOP_CM:
                break
        if cat is None:
            if top.form == "MF" and (top.hardness or 5) <= 2:
                cat = "wet"
            elif loose_fac or (top.form in FACETS and (top.hardness or 5) <= 2 and top.thick >= 2):
                cat = "faceted"
            else:
                cat = "hard"
    if hs is not None and hs < THIN_HS_CM and cat != "powder":
        cat = "thin"
    return cat, round(pw, 1)


# ── 4. model side ────────────────────────────────────────────────────────

SKI6_CAT = {0: "none", 1: "hard", 2: "crust", 3: "powder", 4: "powder", 5: "powder", 6: "wet",
            7: "wet", 8: "powder", 9: "powder", 10: "thin", 11: "faceted", 12: "hard"}


def model_class(m: dict, rules_only=False):
    """SKI6 class of one run's metrics, as the app draws it (with classify.RF_MAP on:
    from the surface correction rf_*, see classify.ski6_rf). rules_only: the rules alone."""
    from . import classify as C
    g = lambda k: (np.array([m[k]]) if k in m else None)
    kw = {}
    if all(k in m for k in ("soft_top_cm", "mf_base_cm", "refrozen")):
        kw.update(soft=g("soft_top_cm"), base=g("mf_base_cm"), refrozen=g("refrozen"))
    if "powder_facet" in m:
        kw["facet"] = g("powder_facet")
    if "wind_scour" in m:
        kw["scour"] = g("wind_scour")
    if "sun_crust" in m:
        kw["sun"] = g("sun_crust")
    rf = {k: g(k) for k in m if k.startswith("rf_")}
    if rf and not rules_only:
        kw["rf"] = rf
    return int(C.classify_ski6(g("total_hs_cm"), g("powder_depth_cm"), g("crust_thick_cm"),
                               g("surface_density"), g("surface_lw"), **kw)[0])


def compare(profiles, wps, runs, results, layer_ts, mets):
    """Per profile: observed vs model. Returns (rows, summary)."""
    from .community import Obs, match
    by_wp = {}
    for r in runs:
        if r["id"] in results:
            by_wp.setdefault(r["wp"], []).append(r)
    ts = list(layer_ts)
    rows = []
    for p in profiles:
        if not ts or p.t is None or p.t < ts[0] or p.t > ts[-1] + timedelta(hours=3):
            continue
        cat, pw = observed(p)
        if cat is None:
            continue
        o = Obs(rid=p.pid, uid="slf", kind="profile", lat=p.lat, lon=p.lon, t=p.t, elev=p.elev,
                aspect=p.aspect, slope=p.slope)
        mt = match(o, wps, by_wp)
        if mt is None:
            continue
        w, run = mt
        fi = max(i for i, t in enumerate(ts) if t <= p.t) if p.t >= ts[0] else 0
        vec = results[run["id"]][0][fi]
        m = {k: float(vec[i]) for i, k in enumerate(mets)}
        k6 = model_class(m)
        mcat = SKI6_CAT.get(k6, "hard")
        # side by side (Vorschlag 10): the rules alone, and the surface
        # correction's own class (argmax of rf_*, unweighted) -- whatever the
        # map currently draws (classify.RF_MAP)
        k6r = model_class(m, rules_only=True)
        rcat = SKI6_CAT.get(k6r, "hard")
        rf = {k[3:]: round(m[k], 3) for k in m if k.startswith("rf_")}
        fcat = max(rf, key=rf.get) if rf and sum(rf.values()) > 0 else None
        # what calibration needs to re-classify with other thresholds: the
        # run's metrics now, and the last SER_DAYS of top-melt / depth (the
        # sun-crust series)
        mm = {k: round(m[k], 3) for k in CAL_METS if k in m}
        ser = None
        if "top_lw" in mets and "total_hs_cm" in mets:
            i0 = max(0, fi - int(SER_DAYS * 12))
            blk = [results[run["id"]][0][j] for j in range(i0, fi + 1)]
            ser = {"dt_h": round((ts[1] - ts[0]).total_seconds() / 3600.0, 3) if len(ts) > 1 else 2.0,
                   "top_lw": [round(float(v[mets.index("top_lw")]), 2) for v in blk],
                   "hs": [round(float(v[mets.index("total_hs_cm")]), 1) for v in blk]}
        rows.append({"id": p.pid, "t": p.t.strftime("%Y-%m-%dT%H:%M"), "lat": round(p.lat, 5),
                     "lon": round(p.lon, 5), "elev": p.elev, "aspect": p.aspect, "slope": p.slope,
                     "place": p.place[:40], "kind": p.kind, "scaled": p.scaled,
                     "obs": cat, "obs_pw": pw, "obs_hs": p.hs,
                     "mod": mcat, "mod_k": k6, "mod_pw": round(m.get("powder_depth_cm", 0.0), 1),
                     "mod_hs": round(m.get("total_hs_cm", 0.0), 1),
                     "wp": w["id"], "run": run["id"], "hit": cat == mcat, "m": mm, "ser": ser,
                     "mod_rules": rcat, "hit_rules": cat == rcat,
                     "mod_rf": fcat, "hit_rf": (cat == fcat) if fcat else None, "rf": rf or None})
    return rows, summarize(rows)


# metrics a re-classification needs (classify_ski6 inputs)
CAL_METS = ("total_hs_cm", "powder_depth_cm", "crust_thick_cm", "surface_density", "surface_lw",
            "soft_top_cm", "mf_base_cm", "refrozen", "powder_facet", "wind_scour", "sun_crust", "top_lw")
SER_DAYS = 10.0
HIST_FILE = "slf_profiles_hist.json"
HIST_VERSION = 1


def load_hist(state_dir, season):
    """The season's profile comparisons so far ({id: row}), carried with the state."""
    import json
    f = Path(state_dir) / HIST_FILE if state_dir else None
    if f is not None and f.exists():
        try:
            h = json.loads(f.read_text())
            if h.get("version") == HIST_VERSION and h.get("season") == season:
                return h
        except Exception:
            pass
    return {"version": HIST_VERSION, "season": season, "rows": {}}


def update_hist(hist, rows):
    """Add this cycle's rows. A profile already in it is replaced: the newer
    cycle saw it closer to its own forecast time (analysis, not forecast)."""
    for r in rows:
        hist["rows"][r["id"]] = r
    return len(rows)


def save_hist(path, hist):
    import json
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(hist, separators=(",", ":")))
    return path


def summarize(rows):
    if not rows:
        return {"profiles": 0}
    conf = {o: {m: 0 for m in CATS} for o in CATS}
    for r in rows:
        conf[r["obs"]][r["mod"]] += 1
    per = {c: {"n": sum(conf[c].values()), "hit": round(conf[c][c] / max(1, sum(conf[c].values())), 3)}
           for c in CATS if sum(conf[c].values())}
    hs = [(r["mod_hs"] - r["obs_hs"]) for r in rows if r["obs_hs"] is not None]
    # flat study plots only: slope profiles are dug where the snow is
    # deep (hollows, drift) and measured normal to the slope -- not a fair
    # test of the depth (the IMIS stations are); the flat ones are
    hsf = [(r["mod_hs"] - r["obs_hs"]) for r in rows if r["obs_hs"] is not None and not (r["slope"] or 0) >= 10]
    pw = [(r["mod_pw"] - r["obs_pw"]) for r in rows if r["obs"] == "powder" and r["obs_pw"] is not None]
    # powder yes / no is what the map is used for
    pow_ok = sum(1 for r in rows if (r["obs"] == "powder") == (r["mod"] == "powder"))
    return {"profiles": len(rows), "hit": round(sum(r["hit"] for r in rows) / len(rows), 3),
            "powder_yes_no": round(pow_ok / len(rows), 3), "per_obs": per,
            "variants": variants(rows),
            "confusion": {o: {m: v for m, v in d.items() if v} for o, d in conf.items() if any(d.values())},
            "hs": ({"n": len(hs), "bias_cm": round(float(np.mean(hs)), 1),
                    "mae_cm": round(float(np.mean(np.abs(hs))), 1)} if hs else {"n": 0}),
            "hs_flat": ({"n": len(hsf), "bias_cm": round(float(np.mean(hsf)), 1),
                         "mae_cm": round(float(np.mean(np.abs(hsf))), 1)} if hsf else {"n": 0}),
            "powder_cm": ({"n": len(pw), "bias_cm": round(float(np.mean(pw)), 1),
                           "mae_cm": round(float(np.mean(np.abs(pw))), 1)} if pw else {"n": 0})}


def variants(rows):
    """Map class, rules alone and the RF's own class on the same profiles
    (those where the RF ran): hits, balanced hits (mean over the observed
    classes) and powder yes / no. Rows from before the RF fields carry none."""
    rr = [r for r in rows if r.get("mod_rf") and r.get("mod_rules")]
    if not rr:
        return {"n": 0}

    def score(key):
        per = {}
        for r in rr:
            per.setdefault(r["obs"], []).append(r[key] == r["obs"])
        return {"hit": round(sum(r[key] == r["obs"] for r in rr) / len(rr), 3),
                "balanced": round(float(np.mean([np.mean(v) for v in per.values()])), 3),
                "powder_yes_no": round(sum((r["obs"] == "powder") == (r[key] == "powder") for r in rr) / len(rr), 3)}

    return {"n": len(rr), "map": score("mod"), "rules": score("mod_rules"), "rf": score("mod_rf")}


# ── one cycle ────────────────────────────────────────────────────────────

def fetch_profiles(start: datetime, end: datetime, cache_dir: Path | None = None, limit=MAX_PROFILES):
    """Parsed profiles observed between start and end (UTC, naive)."""
    import requests
    sess = requests.Session()
    sess.headers["User-Agent"] = "snowmapper-validation (model check; few requests per day)"
    days = max(1, (end.date() - start.date()).days + 1)
    meta = fetch_meta(end, days, sess)
    items = []
    for pid, (p, lon, lat) in meta.items():
        t = _iso(p.get("obsDate"))
        if t is None or t < start or t > end:
            continue
        items.append((t, pid, p, lon, lat))
    items.sort(reverse=True)                     # newest first: they matter most
    out = []
    for t, pid, p, lon, lat in items[:limit]:
        try:
            data = fetch_pdf(pid, cache_dir, sess)
            if not data:
                continue
            out.append(parse_pdf(data, pid, {"t": t, "lat": lat, "lon": lon, "kind": p.get("type")}))
        except Exception as e:                   # one bad PDF never stops the rest
            print(f"  slf profile {pid}: {type(e).__name__}: {e}")
    return out


def _iso(s):
    if not s:
        return None
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.astimezone(timezone.utc).replace(tzinfo=None) if t.tzinfo else t


def cycle(wps, runs, results, layer_ts, mets, cache_dir: Path | None = None):
    ts = list(layer_ts)
    if not ts:
        return [], {"profiles": 0}
    now = datetime.utcnow()
    end = min(now, ts[-1])
    profs = fetch_profiles(ts[0], end, cache_dir)
    rows, summ = compare(profs, wps, runs, results, ts, mets)
    summ.update({"fetched": len(profs), "source": "SLF snow profiles (White Risk / SDS)"})
    return rows, summ
