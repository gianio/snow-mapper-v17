"""Checks of the SLF snow-profile comparison (variant_a/slf_profiles.py).

Offline by default: the PDF layout is rebuilt synthetically (text cells,
depth axis, hand-hardness polygon) -- no SLF profile is stored in the repo.
With SLF_LIVE=1 it also fetches and parses the newest real profiles.

    python tools/test_slf_profiles.py
    SLF_LIVE=1 python tools/test_slf_profiles.py
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from variant_a import slf_profiles as S  # noqa: E402
from variant_a.gridding import METS  # noqa: E402

fails = 0


def check(name, ok, info=""):
    global fails
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {info}")
    fails += 0 if ok else 1


# ── grain symbols ─────────────────────────────────────────────────────────
check("c(a) = DF with PP", S.parse_grain("c(a)") == ("DF", "PP", False), str(S.parse_grain("c(a)")))
check("Oh = melt-freeze crust", S.parse_grain("Oh") == ("MF", None, True), str(S.parse_grain("Oh")))
check("C = rounding facets", S.parse_grain("C")[0] == "FCxr")
check("unknown glyph -> None", S.parse_grain("?")[0] is None)

# ── a synthetic PDF page, laid out like the SLF profile ───────────────────
# depth axis: 3.22 pt per cm, ground at y = 36.4, labels every 10 cm at x 371
K = 3.22
y_of = lambda cm: 36.4 + cm * K


def synth(layers, hs, header=True):
    """layers bottom -> top: (top_cm, glyph, hardness, wetness or None)."""
    texts = []
    if header:
        for s in ("Ort: Testhang", "Höhe ü. M.: 2450 m", "Exposition: SE / Neigung: 35°",
                  "Koordinaten: 46.80000 / 9.80000", f"Schneehöhe: {hs} cm",
                  "Datum / Zeit: 2026-11-29 09:00 +01:00"):
            texts.append((20, 800, 200, 808, s, False))
    for cm in range(10, 210, 10):
        y = y_of(cm)
        texts.append((371, y - 4, 384, y + 4, str(cm), False))
    for lab, x in (("K", 27.7), ("P", 165.0), ("1F", 233.2), ("4F", 274.3), ("F", 296.2)):
        texts.append((x - 3, 668, x + 3, 676, lab, False))
    for lab, x in (("θ", 404), ("F", 427), ("E", 467), ("R", 515)):
        texts.append((x - 2, 699, x + 2, 707, lab, False))
    # legend line above the table, in the symbol font too (must be ignored)
    texts.append((24, 716, 405, 725, "a Neuschnee", True))
    hx = {1: 296.2, 2: 274.3, 3: 233.2, 4: 165.0, 5: 27.7}
    poly, bot = [(301.7, 36.4)], 0.0
    for i, (top, g, hard, wet) in enumerate(layers):
        yc = 50 + i * 12                                   # table rows evenly spaced
        texts.append((431, yc - 5, 454, yc + 5, g, True))
        texts.append((513, yc - 4, 518, yc + 4, str(hard), False))
        if wet is not None:
            texts.append((402, yc - 4, 406, yc + 4, str(wet), False))
        x = hx[int(round(hard))]
        poly += [(x, y_of(bot)), (x, y_of(top))]
        bot = top
    poly += [(301.7, y_of(bot)), (301.7, 36.4)]
    return texts, [(True, poly), (True, [(290, 100), (289, 99), (288, 100), (289, 101), (290, 100), (291, 100)])]


texts, polys = synth([(40, "e", 3, None), (55, "Oh", 5, None), (70, "d", 2, None), (82, "c(a)", 1, None)], 82)
h = S.parse_header(texts)
check("header: elevation, aspect, slope, point, HS", h.get("elev") == 2450 and h.get("aspect") == 135
      and h.get("slope") == 35 and abs(h.get("lat") - 46.8) < 1e-6 and h.get("hs") == 82, str(h))
check("header: local time to UTC", h.get("t") == datetime(2026, 11, 29, 8, 0), str(h.get("t")))
lay, scaled = S.parse_layers(texts, polys, 82)
check("four layers, legend ignored", len(lay) == 4, str(len(lay)))
check("heights read from the hardness polygon", scaled and abs(lay[-1].top - 82) < 0.6 and abs(lay[0].top - 40) < 0.6,
      str([(round(L.bottom), round(L.top)) for L in lay]))
check("bottom -> top order and hardness", lay[0].form == "FC" and lay[-1].form == "DF" and lay[1].crust
      and lay[-1].hardness == 1, str([(L.form, L.hardness) for L in lay]))

# ── observed surface type ────────────────────────────────────────────────
mk = lambda pairs, hs=None: S.Profile("x", datetime(2026, 11, 29, 8), 46.8, 9.8, 2400, 0, 35,
                                       hs if hs is not None else pairs[-1][1],
                                       layers=[S.Layer(a, b, f, None, cr, hd, w) for a, b, f, cr, hd, w in pairs])
p = mk([(0, 60, "RG", False, 3, None), (60, 75, "PP", False, 1, None)])
check("15 cm soft PP on settled snow = powder 15", S.observed(p) == ("powder", 15.0), str(S.observed(p)))
p = mk([(0, 60, "RG", False, 3, None), (60, 61, "MF", True, 5, None), (61, 67, "PP", False, 1, None)])
check("6 cm powder on a melt-freeze crust = crust (as the model)", S.observed(p)[0] == "crust", str(S.observed(p)))
p = mk([(0, 60, "RG", False, 3, None), (60, 62, "MF", True, 5, None)])
check("crust at the surface", S.observed(p)[0] == "crust")
p = mk([(0, 60, "RG", False, 3, None), (60, 70, "MF", False, 1, 3)])
check("wet surface", S.observed(p)[0] == "wet")
p = mk([(0, 60, "RG", False, 4, None), (60, 63, "PP", False, 1, None)])
check("3 cm of new snow on hard old snow = hard", S.observed(p)[0] == "hard", str(S.observed(p)))
p = mk([(0, 60, "RG", False, 3, None), (60, 72, "FC", False, 1, None)])
check("12 cm soft facets on top = faceted", S.observed(p)[0] == "faceted", str(S.observed(p)))
p = mk([(0, 10, "RG", False, 3, None), (10, 14, "MF", False, 3, None)])
check("14 cm of old snow = thin", S.observed(p)[0] == "thin", str(S.observed(p)))
p = mk([(0, 60, "RG", False, 3, None), (60, 75, "DF", False, 1, None), (75, 75.5, "SH", False, 1, None)])
check("surface hoar on powder stays powder", S.observed(p)[0] == "powder", str(S.observed(p)))

# ── compare against a tiny matrix ────────────────────────────────────────
t0 = datetime(2026, 11, 28, 0)
ts = [t0 + timedelta(hours=2 * i) for i in range(24)]
wps = [{"id": "w1", "lat": 46.80, "lon": 9.80, "bands": [1800.0, 2100.0, 2400.0, 2700.0]}]
runs, results = [], {}


def vec(**kw):
    v = np.zeros(len(METS), np.float32)
    for k, x in kw.items():
        if k in METS:
            v[METS.index(k)] = x
    return v


for band in wps[0]["bands"]:
    runs.append({"id": f"w1_{int(band)}_F", "wp": "w1", "elev": band, "slope": 0.0, "aspect": 0.0})
    for k in range(8):
        runs.append({"id": f"w1_{int(band)}_{k}_38", "wp": "w1", "elev": band, "slope": 38.0, "aspect": k * 45.0})
for r in runs:
    south = r["slope"] > 0 and 90 <= r["aspect"] <= 270
    v = vec(total_hs_cm=80, powder_depth_cm=0 if south else 15, crust_thick_cm=1.0 if south else 0,
            surface_density=250 if south else 90, surface_lw=0)
    results[r["id"]] = (np.tile(v, (len(ts), 1)), None, None, None)

profs = [
    mk([(0, 65, "RG", False, 3, None), (65, 80, "PP", False, 1, None)]),                 # N 35: powder, model powder
    mk([(0, 78, "RG", False, 3, None), (78, 80, "MF", True, 5, None)]),                  # N 35: crust, model powder
]
profs[1].pid = "y"
sp = mk([(0, 78, "RG", False, 3, None), (78, 80, "MF", True, 5, None)])
sp.pid, sp.aspect = "z", 180.0                                                          # S 35: crust, model crust
profs.append(sp)
far = mk([(0, 65, "RG", False, 3, None), (65, 80, "PP", False, 1, None)])
far.pid, far.lat = "far", 47.5                                                          # 80 km away: no match
profs.append(far)
rows, summ = S.compare(profs, wps, runs, results, ts, METS)
check("profiles far from any weather point are left out", len(rows) == 3, str(len(rows)))
check("north powder matches, north crust misses, south crust matches",
      [r["hit"] for r in rows] == [True, False, True], str([(r["obs"], r["mod"]) for r in rows]))
check("summary: hit rate, confusion, HS error", summ["profiles"] == 3 and abs(summ["hit"] - 2 / 3) < 1e-3
      and summ["confusion"]["crust"]["powder"] == 1 and summ["hs"]["bias_cm"] == 0.0, str(summ))
check("the model side uses the app's SKI6 rules", rows[0]["mod_k"] in (3, 4, 5, 8, 9) and rows[2]["mod_k"] == 2,
      str([r["mod_k"] for r in rows]))
old = mk([(0, 65, "RG", False, 3, None), (65, 80, "PP", False, 1, None)])
old.t = t0 - timedelta(days=2)
check("a profile before the model window is not compared", not S.compare([old], wps, runs, results, ts, METS)[0])

# map / rules / RF side by side (Vorschlag 10): the RF says crust everywhere
if "rf_crust" in METS:
    res_rf = {}
    for rid, (blk, *_r) in results.items():
        b = blk.copy()
        b[:, METS.index("rf_crust")] = 0.8
        b[:, METS.index("rf_powder")] = 0.2
        res_rf[rid] = (b, None, None, None)
    rows2, summ2 = S.compare(profs, wps, runs, res_rf, ts, METS)
    check("rows carry the rules class and the RF class",
          all(r["mod_rf"] == "crust" and r["mod_rules"] == r2["mod"] for r, r2 in zip(rows2, rows)),
          str([(r["mod_rules"], r["mod_rf"]) for r in rows2]))
    v = summ2["variants"]
    check("variants: RF hits both crusts, rules the north powder and the south crust",
          v["n"] == 3 and v["rf"]["hit"] == 0.667 and v["rules"]["hit"] == 0.667 and v["rf"]["balanced"] == 0.5,
          str(v))
    from variant_a import classify as _C
    _old = _C.RF_MAP
    _C.RF_MAP = 1.0
    try:
        rows3, _ = S.compare(profs, wps, runs, res_rf, ts, METS)
        check("with RF_MAP on, the map class follows the RF", all(r["mod"] == "crust" for r in rows3),
              str([r["mod"] for r in rows3]))
    finally:
        _C.RF_MAP = _old
else:
    check("METS carries the surface correction rf_*", False, "rf_crust missing")

# ── live (optional) ──────────────────────────────────────────────────────
if os.environ.get("SLF_LIVE") == "1":
    now = datetime.utcnow()
    got = S.fetch_profiles(now - timedelta(days=3), now, limit=8)
    check("live: profiles fetched and parsed", len(got) > 0, f"{len(got)}")
    ok = [p for p in got if p.layers]
    check("live: most have layers", len(ok) >= max(1, len(got) // 2), f"{len(ok)}/{len(got)}")
    for p in got:
        print(f"    {p.t} {p.place[:24]:24} {p.elev} m hs {p.hs} layers {len(p.layers)} scaled {p.scaled} -> {S.observed(p)}")

print("\nSLF PROFILES OK" if not fails else f"\n{fails} FAILED")
sys.exit(1 if fails else 0)
