"""The published SNOWPACK forecast against the SLF snow profiles, now.

Reads the live export the app uses (manifest + per-frame metric packs) and
the SLF profiles of the model window, and prints how often the snow type on
the map matches the observed surface (variant_a/slf_profiles.py does the
same inside the live cycle; this runs it without SNOWPACK, on the published
numbers -- e.g. to check a classification change before it ships).

    python tools/check_slf_profiles.py
    python tools/check_slf_profiles.py --limit 60 --json out.json
"""
from __future__ import annotations

import argparse
import io
import json
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import requests
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from variant_a import slf_profiles as S  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--base", default="https://gianio.github.io/snow-mapper-v17/data/variant_a_live")
ap.add_argument("--limit", type=int, default=S.MAX_PROFILES)
ap.add_argument("--cache", default="data/variant_a_cache/slf_profiles")
ap.add_argument("--json", default=None, help="write summary + rows here")
a = ap.parse_args()

sess = requests.Session()
man = sess.get(f"{a.base}/manifest.json", timeout=60).json()
pk = sess.get(f"{a.base}/{man['pack']}?v={man.get('generated', '')}", timeout=120).json()
mets, mul, per, rp = pk["mets"], pk["mul"], pk["px_per_run"], pk["runs_per_row"]
tags = pk["tags"]
ts = [datetime.strptime(t, "%Y-%m-%dT%H%M") for t in tags]

wps = []
for w in pk["wps"]:
    wps.append({"id": w["id"], "lat": w["lat"], "lon": w["lon"],
                "bands": [w["b0"] + k * pk["elev_step"] for k in range(w["nb"])]})
runs = []
for i, (wi, bi, sc, ak) in enumerate(pk["runs"]):
    w = wps[wi]
    runs.append({"id": i, "wp": w["id"], "elev": w["bands"][bi], "slope": float(pk["slopes"][sc]),
                 "aspect": 0.0 if ak < 0 else ak * 360.0 / pk["aspects"]})

_frames = {}


def frame(fi):
    if fi not in _frames:
        url = f"{a.base}/{pk['file'].replace('{tag}', tags[fi])}?v={man.get('generated', '')}"
        im = np.asarray(Image.open(io.BytesIO(sess.get(url, timeout=120).content)).convert("RGB"))
        _frames[fi] = im
    return _frames[fi]


class Run:
    """results[run][0][frame] -> metric vector, decoded on demand."""
    def __init__(self, r):
        self.r = r

    def __getitem__(self, fi):
        im, r = frame(fi), self.r
        row, col = r // rp, (r % rp) * per
        b = im[row, col:col + per].reshape(-1)
        return np.array([b[m] / mul[m] for m in range(len(mets))], np.float32)


# a run SNOWPACK could not finish is all zeros in the pack (its ok byte is 0):
# the live cycle never has it in `results`, so neither does this
_last = frame(len(tags) - 1)
_ok = lambda r: _last[r // rp, (r % rp) * per:(r % rp) * per + per].reshape(-1)[len(mets)] > 0
results = {r["id"]: (Run(r["id"]),) for r in runs if _ok(r["id"])}
now = datetime.utcnow()
profs = S.fetch_profiles(ts[0], min(now, ts[-1]), Path(a.cache), limit=a.limit)
rows, summ = S.compare(profs, wps, runs, results, ts, mets)
summ["fetched"] = len(profs)
print(json.dumps(summ, indent=1, ensure_ascii=False))
for r in rows:
    print(f"  {r['t']} {r['place'][:24]:24} {r['elev']} m asp {r['aspect']} sl {r['slope']}: "
          f"profile {r['obs']:8} {r['obs_pw'] or '':>5} | model {r['mod']:8} {r['mod_pw']:>5}  "
          f"HS {r['obs_hs']}/{r['mod_hs']}  {'ok' if r['hit'] else 'MISS'}{'' if r['scaled'] else '  (heights estimated)'}")
if a.json:
    Path(a.json).write_text(json.dumps({"summary": summ, "rows": rows}, indent=1, ensure_ascii=False))
