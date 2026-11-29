"""Calibrate the snow-type thresholds (config/model_params.yaml, snow_type)
against SLF snow profiles and community reports.

Every live cycle stores its profile comparisons -- the observed surface type
and the model's metrics on the matching slope, plus the last days of melt and
depth for the sun-crust series -- in slf_profiles_hist.json, carried with the
state (variant_a/slf_profiles.py). This script re-classifies those samples
with candidate thresholds (variant_a.classify, exactly the map's rules) and
searches the set that matches the observations best.

* Score: balanced accuracy -- the mean hit rate over the observed types, so
  the many powder profiles do not decide alone. Community reports count half.
* Search: coordinate descent over a grid per threshold, two passes.
* Cross-validation: 5 folds by profile id. The search runs on 4/5, the gain is
  measured on the held-out 1/5. New values are only proposed (or written with
  --write) when the held-out score improves by --min-gain on average and in
  most folds; otherwise the current values stay.

    python tools/calibrate_snow_type.py --hist slf_profiles_hist.json
    python tools/calibrate_snow_type.py --hist h1.json --rows check.json \\
        --community https://gianio.github.io/snow-mapper-v17/data/variant_a_live/manifest.json --write
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from variant_a import classify as C  # noqa: E402
from variant_a.slf_profiles import CATS, SKI6_CAT  # noqa: E402

GRID = {
    "SK_POWDER_MIN": [3, 5, 8, 10],
    "SK_DENSE_MAX": [120, 140, 160, 180, 200, 230],
    "SK_SCOUR_PW": [5, 10, 15, 20, 25],
    "SK_CRUST_PW": [5, 10, 15, 20],
    "SK_FACET_SHARE": [0.3, 0.4, 0.5, 0.6, 0.7],
    "WIND_MIN": [0.3, 0.45, 0.6],
    "SK_WET_LWC": [0.5, 1.0, 2.0],
    "CRUST_FINE": [0.2, 0.25, 0.5, 1.0],
    "SUN_MELT_LW": [0.2, 0.3, 0.5, 0.8],
    "SUN_BURY_CM": [3, 5, 8, 12],
}
COMMUNITY_W = 0.5
MIN_SAMPLES = 30


# ── samples ─────────────────────────────────────────────────────────────

def _load_json(src):
    if re.match(r"https?://", str(src)):
        import requests
        return requests.get(src, timeout=60).json()
    return json.loads(Path(src).read_text())


def samples_from_rows(rows, source="slf"):
    out = []
    for r in rows:
        if not r.get("m") or r.get("obs") not in CATS:
            continue
        out.append({"id": str(r["id"]), "src": source, "obs": r["obs"], "m": r["m"],
                    "ser": r.get("ser"), "w": 1.0})
    return out


def samples_from_community(rows):
    """Community comparisons -> samples with a test of their own:
    powder (cm >= 5 or no cm) / no powder (cm < 5), crust, wet, no snow."""
    out = []
    for r in rows:
        k, m = r.get("kind"), r.get("m")
        if not m:
            continue
        if k == "powder":
            obs = "powder" if (r.get("rep_cm") is None or r["rep_cm"] >= 5) else "notpowder"
        elif k in ("crust", "wet"):
            obs = k
        elif k == "nosnow":
            obs = "none"
        else:
            continue                                   # wind reports: another layer
        out.append({"id": "c" + str(r.get("rid")), "src": "community", "obs": obs, "m": m,
                    "ser": None, "w": COMMUNITY_W})
    return out


# ── the model side, with a threshold set ────────────────────────────────

def model_cat(s):
    m = s["m"]
    g = lambda k: np.array([float(m.get(k, 0.0))])
    sun = g("sun_crust")
    ser = s.get("ser")
    if ser and ser.get("top_lw"):
        n = len(ser["top_lw"])
        t0 = datetime(2000, 1, 1)
        times = [t0 + timedelta(hours=ser.get("dt_h", 2.0) * i) for i in range(n)]
        sun = C.sun_crust_series(times, np.array(ser["top_lw"], float), np.array(ser["hs"], float))[-1:]
    k6 = int(C.classify_ski6(g("total_hs_cm"), g("powder_depth_cm"), g("crust_thick_cm"),
                             g("surface_density"), g("surface_lw"), g("soft_top_cm"), g("mf_base_cm"),
                             g("refrozen"), g("powder_facet"), g("wind_scour"), sun=sun)[0])
    return SKI6_CAT.get(k6, "hard")


def hit(obs, mod):
    if obs == "notpowder":
        return mod != "powder"
    if obs == "none":
        return mod in ("none", "thin")
    return obs == mod


def evaluate(samples, values):
    """(balanced accuracy, per observed type {n, hit}, confusion)."""
    C.apply_snow_type(values)
    try:
        per, conf = {}, {}
        for s in samples:
            mod = model_cat(s)
            h = hit(s["obs"], mod)
            p = per.setdefault(s["obs"], [0.0, 0.0])
            p[0] += s["w"]; p[1] += s["w"] * h
            conf.setdefault(s["obs"], {}).setdefault(mod, 0)
            conf[s["obs"]][mod] += 1
    finally:
        C.apply_snow_type()                            # back to the configured values
    rates = {k: (v[1] / v[0]) for k, v in per.items() if v[0] > 0}
    bal = float(np.mean(list(rates.values()))) if rates else 0.0
    return bal, {k: {"n": round(per[k][0], 1), "hit": round(r, 3)} for k, r in rates.items()}, conf


def search(samples, start, passes=2):
    best = dict(start)
    bs = evaluate(samples, best)[0]
    for _ in range(passes):
        for k, cand in GRID.items():
            for v in cand:
                trial = dict(best); trial[k] = float(v)
                sc = evaluate(samples, trial)[0]
                if sc > bs + 1e-9:
                    best, bs = trial, sc
    return best, bs


def fold_of(sid, k=5):
    return int(hashlib.sha1(sid.encode()).hexdigest()[:8], 16) % k


def calibrate(samples, current=None, k=5, min_gain=0.02):
    """Cross-validated search. Returns a report dict."""
    current = dict(current or C.apply_snow_type())
    base_all = evaluate(samples, current)
    folds = []
    for f in range(k):
        train = [s for s in samples if fold_of(s["id"], k) != f]
        test = [s for s in samples if fold_of(s["id"], k) == f]
        if not test or not train:
            continue
        fit, _ = search(train, current)
        folds.append({"fold": f, "n_test": len(test),
                      "before": round(evaluate(test, current)[0], 3),
                      "after": round(evaluate(test, fit)[0], 3)})
    gains = [x["after"] - x["before"] for x in folds]
    mean_gain = float(np.mean(gains)) if gains else 0.0
    better = sum(1 for g in gains if g > 0)
    fit_all, _ = search(samples, current)
    after_all = evaluate(samples, fit_all)
    accept = bool(folds) and mean_gain >= min_gain and better > len(folds) / 2
    changed = {kk: fit_all[kk] for kk in GRID if abs(fit_all[kk] - current[kk]) > 1e-9}
    return {"samples": len(samples), "slf": sum(1 for s in samples if s["src"] == "slf"),
            "community": sum(1 for s in samples if s["src"] == "community"),
            "before": {"balanced": round(base_all[0], 3), "per_obs": base_all[1], "confusion": base_all[2]},
            "after": {"balanced": round(after_all[0], 3), "per_obs": after_all[1], "confusion": after_all[2]},
            "cv": {"folds": folds, "mean_gain": round(mean_gain, 3), "folds_better": better},
            "accept": accept, "changed": changed, "values": fit_all if accept else current}


# ── config ──────────────────────────────────────────────────────────────

def write_config(changed, path=ROOT / "config" / "model_params.yaml"):
    """Replace the KEY: value lines of the snow_type section in place (keeps
    the comments)."""
    txt = path.read_text(encoding="utf-8")
    head, sep, sec = txt.partition("\nsnow_type:")
    if not sep:
        raise SystemExit("config has no snow_type section")
    for k, v in changed.items():
        sec, n = re.subn(rf"(^\s+{k}:\s*)([-\d.]+)", lambda mm: f"{mm.group(1)}{v:g}", sec, count=1, flags=re.M)
        if not n:
            raise SystemExit(f"{k} not in the snow_type section")
    path.write_text(head + sep + sec, encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hist", nargs="*", default=[], help="slf_profiles_hist.json (state artifact)")
    ap.add_argument("--rows", nargs="*", default=[], help="JSON with rows (tools/check_slf_profiles.py --json)")
    ap.add_argument("--community", default=None, help="live manifest.json (path or URL)")
    ap.add_argument("--min-gain", type=float, default=0.02)
    ap.add_argument("--write", action="store_true", help="write accepted values to config/model_params.yaml")
    ap.add_argument("--report", default=None, help="write the full report as JSON")
    a = ap.parse_args()
    samples, seen = [], set()
    for h in a.hist:
        for r in (_load_json(h).get("rows") or {}).values():
            if r.get("id") not in seen:
                seen.add(r.get("id")); samples += samples_from_rows([r])
    for f in a.rows:
        for r in _load_json(f).get("rows") or []:
            if r.get("id") not in seen:
                seen.add(r.get("id")); samples += samples_from_rows([r])
    if a.community:
        man = _load_json(a.community)
        samples += samples_from_community(((man.get("validation") or {}).get("community_rows")) or [])
    n_slf = sum(1 for s in samples if s["src"] == "slf")
    print(f"{len(samples)} samples ({n_slf} SLF profiles, {len(samples) - n_slf} community reports)")
    if n_slf < MIN_SAMPLES:
        print(f"too few SLF profiles for a calibration (< {MIN_SAMPLES}); the history grows with every live cycle")
        rep = {"samples": len(samples), "slf": n_slf, "accept": False,
               "before": dict(zip(("balanced", "per_obs", "confusion"), evaluate(samples, C.apply_snow_type())))}
    else:
        rep = calibrate(samples, min_gain=a.min_gain)
        print(f"balanced hit rate: {rep['before']['balanced']} -> {rep['after']['balanced']} (all samples)")
        print(f"held out: mean gain {rep['cv']['mean_gain']:+.3f}, better in {rep['cv']['folds_better']}/{len(rep['cv']['folds'])} folds")
        for k in sorted(set(rep["before"]["per_obs"]) | set(rep["after"]["per_obs"])):
            b, f = rep["before"]["per_obs"].get(k, {}), rep["after"]["per_obs"].get(k, {})
            print(f"  {k:10} n {b.get('n', '-'):>5}  {b.get('hit', '-')} -> {f.get('hit', '-')}")
        print("confusion before:", rep["before"]["confusion"])
        print("confusion after: ", rep["after"]["confusion"])
        if rep["accept"] and rep["changed"]:
            print("ACCEPTED:", rep["changed"])
            if a.write:
                write_config(rep["changed"])
                print("written to config/model_params.yaml")
        else:
            print("not accepted: the current values stay" + (f" (would change {rep['changed']})" if rep["changed"] else ""))
    if a.report:
        Path(a.report).write_text(json.dumps(rep, indent=1, default=str))


if __name__ == "__main__":
    main()
