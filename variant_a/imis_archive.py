"""Season archive of what the IMIS snow stations measured, hour by hour.

The SLF measurement API reaches 7 days back, and station_runs.py keeps only
those 7 days for the station runs. To check the model's snow surface over a
whole winter -- above all its surface temperature, which the observers' hand
readings cannot settle on their own -- the measurements have to be kept as
they come. Every cycle adds the hours it fetched (station_runs.series) to a
season file that travels with the live state, like drift_hist.json:

  {"season": "2026/27", "fields": [...], "units": {...},
   "stations": {code: {"name", "lat", "lon", "elev", "h": {"YYYY-MM-DDTHH:00": [values]}}}}

One value per field and full hour (the 30-min step at :00), in degC, %, m/s,
deg, W/m2, degC and cm, rounded; None where the station had nothing. A new
season starts a new file. IMIS_ARCHIVE=0 switches it off.
"""
from __future__ import annotations

import gzip
import json
import os
from pathlib import Path

ENABLED = os.environ.get("IMIS_ARCHIVE", "1") != "0"
FILE = "imis_archive.json.gz"
FIELDS = ("TA", "RH", "VW", "DW", "RSWR", "TSS", "HS")
UNITS = {"TA": "degC", "RH": "%", "VW": "m/s", "DW": "deg", "RSWR": "W/m2", "TSS": "degC", "HS": "cm"}


def _conv(k, v):
    """station_runs.series units (K, 0..1, m) -> archive units, rounded."""
    if v is None:
        return None
    if k in ("TA", "TSS"):
        return round(v - 273.15, 2)
    if k == "RH":
        return round(v * 100.0, 1)
    if k == "HS":
        return round(v * 100.0, 1)
    if k == "DW":
        return round(v)
    return round(v, 2)


def load(state_dir, season):
    f = Path(state_dir) / FILE if state_dir else None
    if f is None or not f.exists():
        return {"season": season, "fields": list(FIELDS), "units": UNITS, "stations": {}}
    try:
        a = json.loads(gzip.decompress(f.read_bytes()))
    except Exception:                                   # noqa: BLE001
        return {"season": season, "fields": list(FIELDS), "units": UNITS, "stations": {}}
    if a.get("season") != season or a.get("fields") != list(FIELDS):
        return {"season": season, "fields": list(FIELDS), "units": UNITS, "stations": {}}
    return a


def update(arch, data, stations=None):
    """Add the full hours of `data` ({code: [(datetime, {field: value})]}).
    Returns the number of new station-hours."""
    meta = {s.code: s for s in (stations or [])}
    st = arch.setdefault("stations", {})
    n = 0
    for code, rows in (data or {}).items():
        rec = st.get(code)
        if rec is None:
            s = meta.get(code)
            rec = st[code] = {"name": getattr(s, "label", None), "lat": getattr(s, "lat", None),
                              "lon": getattr(s, "lon", None), "elev": getattr(s, "elevation", None),
                              "h": {}}
        h = rec["h"]
        for t, v in rows or []:
            if t.minute != 0:
                continue
            k = t.strftime("%Y-%m-%dT%H:00")
            vals = [_conv(f, v.get(f)) for f in FIELDS]
            if all(x is None for x in vals):
                continue
            if k not in h:
                n += 1
            h[k] = vals
    return n


def save(path: Path, arch):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(json.dumps(arch, separators=(",", ":")).encode(), 6))
    return path
