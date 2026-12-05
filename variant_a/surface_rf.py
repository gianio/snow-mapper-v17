"""Oberflächenklasse mit Wahrscheinlichkeiten: Random-Forest-Korrektur (reines Python).

Trainiert in gianio/snow-research-2 (hindcast/surface_rf_train.py) auf 3713 SLF-Beobachterprofilen
der Winter 2022/23-2025/26, gerechnet mit genau dieser Kette (SNOWPACK auf virtuellen Hängen,
classify.assess_ski_quality) und dem Antrieb dieser App (ILWR aus Bewölkung k=0.8 mit Gelände-
Gegenstrahlung, Niederschlag x1.2). Jeder Winter einmal als Test: App-Label 47 % / balanciert 0.31,
mit dieser Korrektur 51 % / 0.38; hart erkannt 0 -> 14 %, Harsch 30 -> 44 %, nass 36 -> 44 %.
Keine Abhängigkeiten (kein numpy, kein scikit-learn); das Modell ist variant_a/data/surface_rf.json.gz.
Neu trainieren: jedes Frühjahr in snow-research-2, dann Datei hier ersetzen.

Gebrauch in der App, je Zeitschritt eines Hangs:

    from variant_a import classify, surface_rf
    MODEL = surface_rf.load(config.DATA_DIR / "surface_rf.json.gz")     # einmal
    q = classify.assess_ski_quality(ts)                                  # wie bisher
    cls, proba = surface_rf.predict(MODEL, ts, q, elev, slope, aspect, month)
    # cls: "powder" | "crust" | "wet" | "hard" | "faceted" | "thin" | "none"
    # proba: {"powder": 0.55, "hard": 0.25, ...} -- kalibriert (isotonisch)

Voraussetzung: parse_pro liest 0503 (Temperatur), 0505 (Alter) und 0534 (Härte, von SNOWPACK
negativ geschrieben -- so wurde auch trainiert). Fehlen sie, rechnet das Modell trotzdem, aber schlechter.

Die Merkmale werden HIER berechnet, für Training und App gleich -- das Trainingsskript ruft
dieselbe Funktion features() auf. Diese Datei nicht ändern, ohne neu zu trainieren.
"""
from __future__ import annotations

import gzip
import json
import math
import struct

CLASSES = ["powder", "crust", "wet", "hard", "faceted", "thin", "none"]

# App-Label (classify.SKI_LABELS) -> Beobachterklasse (slf_profiles.observed)
APP_TO_CLASS = {
    "deep_powder": "powder", "good_powder": "powder", "powder": "powder", "thin_powder": "powder",
    "wet_powder": "wet", "spring_corn": "wet",
    "fine_crust": "crust", "breaking_crust": "crust", "carrying_crust": "crust", "ice": "crust",
    "fine_crust_over_powder": "crust", "breaking_crust_over_powder": "crust",
    "fine_crust_over_weak": "crust", "breaking_crust_over_weak": "crust", "carrying_crust_over_weak": "crust",
    "hard_pack": "hard", "settled": "hard",
    "depth_hoar": "faceted", "surface_hoar": "faceted",
    "thin_cover": "thin", "no_snow": "none",
}

Q_KEYS = ["total_hs_cm", "powder_depth_cm", "powder_dd", "powder_lw", "crust_thick_cm", "weak_below_cm",
          "surface_density", "surface_lw", "surface_grain", "sh_surface", "weak_layer_depth_cm",
          "soft_top_cm", "mf_base_cm", "top_lw", "powder_facet"]

FEATURES = (Q_KEYS + ["surface_hardness_abs"] + [f"app_{c}" for c in CLASSES] +
            ["top_rg", "top_dd", "top_sp", "top_age", "top_temp", "top_thick",
             "top10_density", "top10_hardness", "top10_lw", "top10_rg", "top10_age",
             "elev", "slope", "asp_sin", "asp_cos", "month_sin", "month_cos"])

MISSING = -999.0


def _num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if v != v or v <= -998 else v       # NaN oder SNOWPACK-nodata


def _arr(ts, key, n):
    a = ts.get(key)
    if a is None:
        return [None] * n
    a = list(a)[:n]
    return [_num(x) for x in a] + [None] * (n - len(a))


def features(ts, q, elev, slope, aspect, month):
    """Merkmalsvektor (Liste in der Reihenfolge FEATURES). ts: geparster .pro-Zeitschritt
    (classify.parse_pro), q: classify.assess_ski_quality(ts)."""
    f = {k: _num(q.get(k)) for k in Q_KEYS}
    sh = _num(q.get("surface_hardness"))
    f["surface_hardness_abs"] = abs(sh) if sh is not None else None
    app = APP_TO_CLASS.get(q.get("label"))
    for c in CLASSES:
        f[f"app_{c}"] = 1.0 if app == c else 0.0
    n = int(ts.get("n") or 0)
    h = _arr(ts, "heights", n)
    if n and h[-1] is not None:
        hs = h[-1]
        tops = h
        bots = [0.0] + h[:-1]
        rg, dd, sp = _arr(ts, "rg", n), _arr(ts, "dd", n), _arr(ts, "sp", n)
        age, temp = _arr(ts, "age", n), _arr(ts, "temp", n)
        dens, lw, hard = _arr(ts, "density", n), _arr(ts, "lw", n), _arr(ts, "hardness", n)
        f.update({"top_rg": rg[-1], "top_dd": dd[-1], "top_sp": sp[-1], "top_age": age[-1],
                  "top_temp": temp[-1],
                  "top_thick": (tops[-1] - bots[-1]) if bots[-1] is not None else None})
        sel = [i for i in range(n) if tops[i] is not None and hs - tops[i] < 10 and tops[i] > 0]

        def mean(vals):
            xs = [vals[i] for i in sel if vals[i] is not None]
            return sum(xs) / len(xs) if xs else None
        f["top10_density"] = mean(dens)
        f["top10_hardness"] = mean([abs(x) if x is not None else None for x in hard])
        f["top10_lw"] = mean(lw)
        f["top10_rg"] = mean(rg)
        f["top10_age"] = mean(age)
    a = _num(aspect)
    s = _num(slope) or 0.0
    flat = s < 1.0 or a is None
    f.update({"elev": _num(elev), "slope": s,
              "asp_sin": 0.0 if flat else math.sin(math.radians(a)),
              "asp_cos": 0.0 if flat else math.cos(math.radians(a)),
              "month_sin": math.sin(2 * math.pi * month / 12), "month_cos": math.cos(2 * math.pi * month / 12)})
    return [MISSING if f.get(k) is None else float(f[k]) for k in FEATURES]


def load(path):
    op = gzip.open if str(path).endswith(".gz") else open
    with op(path, "rt", encoding="utf-8") as fh:
        m = json.load(fh)
    if m.get("features") != FEATURES:
        raise ValueError("surface_rf: Merkmalsliste des Modells passt nicht zu diesem Modul (Version?)")
    return m


def _tree_proba(t, x):
    i = 0
    left, right, feat, thr, leaf = t["l"], t["r"], t["f"], t["t"], t["v"]
    while left[i] != -1:
        i = left[i] if x[feat[i]] <= thr[i] else right[i]
    return leaf[str(i)]


def _interp(x, xs, ys):
    """wie numpy.interp (Randwerte festgehalten) -- so rechnet IsotonicRegression.predict."""
    if x <= xs[0]:
        return ys[0]
    if x >= xs[-1]:
        return ys[-1]
    lo, hi = 0, len(xs) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if xs[mid] <= x:
            lo = mid
        else:
            hi = mid
    if xs[hi] == xs[lo]:
        return ys[hi]
    return ys[lo] + (ys[hi] - ys[lo]) * (x - xs[lo]) / (xs[hi] - xs[lo])


def _f32(v):
    """scikit-learn vergleicht in float32: gleich runden, sonst kippen Grenzfälle auf die andere Seite."""
    return struct.unpack("f", struct.pack("f", v))[0]


def proba_raw(model, x):
    x = [_f32(v) for v in x]
    k = len(model["classes"])
    acc = [0.0] * k
    for t in model["trees"]:
        p = _tree_proba(t, x)
        for j in range(k):
            acc[j] += p[j]
    return [v / len(model["trees"]) for v in acc]


def proba_calibrated(model, x):
    raw = proba_raw(model, x)
    cal = model.get("calibration")
    if not cal:
        return raw
    p = [_interp(raw[j], cal[c]["x"], cal[c]["y"]) if c in cal else 0.0
         for j, c in enumerate(model["classes"])]
    s = sum(p)
    return [v / s for v in p] if s > 0 else raw


def predict(model, ts, q, elev, slope, aspect, month):
    """(Klasse, {Klasse: Wahrscheinlichkeit}) für einen Zeitschritt."""
    x = features(ts, q, elev, slope, aspect, month)
    p = proba_calibrated(model, x)
    proba = {c: round(v, 3) for c, v in zip(model["classes"], p)}
    return max(proba, key=proba.get), proba
