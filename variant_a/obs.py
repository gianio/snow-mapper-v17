"""Measured weather for the hours that are already past (live forcing).

Until now the past days of a live cycle were driven by the archived ICON-CH
short-range forecasts (pipeline/wx_archive.py): a forecast, only a few hours
old, but still a forecast. Here the past hours are replaced by what was
measured, and the forecast continues from that measured state:

* Precipitation: CombiPrecip (MeteoSwiss OGD, ch.meteoschweiz.ogd-radar-precip),
  the radar composite adjusted to the rain gauges in real time, 1 km, hourly
  sums, the last 14 days. Sampled as the 3x3 km mean around the weather point
  (a single radar pixel is noisy).
* Temperature, humidity, wind: SwissMetNet (OGD, hourly) and the SLF IMIS
  stations (measurement-api.slf.ch, CC BY 4.0, 30 min), interpolated to the
  weather point's reference height: inverse distance, weighted down by the
  height difference, temperature carried along the standard lapse rate.
* Shortwave: SwissMetNet global radiation (IMIS measures only the reflected).

Timestamps: hourly values are stamped at the END of their hour, as Open-Meteo
and the forcing expect (checked against the 10-min series: the hourly 12:00
value is the mean of 11:10..12:00). CombiPrecip files are named by their end
time as well.

An hour only replaces the forecast where the measurement is there; a variable
without a nearby station keeps the forecast. The IMIS precipitation factor
(imis.py) keeps working on top -- it learns from snow-height gains and now
corrects CombiPrecip's known undercatch in the high Alps instead of the
forecast's error.

Switch off with OBS_FORCING=0.
"""
from __future__ import annotations

import io
import math
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import requests

ENABLED = os.environ.get("OBS_FORCING", "1") != "0"

CPC_ITEM = ("https://data.geo.admin.ch/api/stac/v1/collections/"
            "ch.meteoschweiz.ogd-radar-precip/items/{day}-ch")
CPC_X0, CPC_Y0, CPC_DX = 2255000.0, 1480000.0, 1000.0   # LV95 upper-left corner, 1 km
CPC_DAYS = 14                                           # what OGD keeps

SMN_META = "https://data.geo.admin.ch/ch.meteoschweiz.ogd-smn/ogd-smn_meta_stations.csv"
SMN_CSV = "https://data.geo.admin.ch/ch.meteoschweiz.ogd-smn/{a}/ogd-smn_{a}_h_{kind}.csv"
SMN_TAIL_BYTES = 120_000      # ~20 days of hourly rows; the file holds the whole year
SMN_COLS = {"ta": "tre200h0", "rh": "ure200h0", "vw": "fkl010h0", "dw": "dkl010h0",
            "sw": "gre000h0", "pr": "rre150h0", "hs": "htoauths"}

LAPSE = -0.0065               # K/m, station -> weather point
R_KM = 40.0                   # stations farther away do not count
D0_KM = 3.0                   # distance softening
DZ_SCALE = {"ta": 400.0, "rh": 400.0, "vw": 300.0, "dw": 300.0, "sw": 700.0}
DZ_MAX = {"ta": 700.0, "rh": 700.0, "vw": 500.0, "dw": 500.0, "sw": 1200.0}
K_NEAR = 6

# forcing variable <- station quantity
VARMAP = {"temperature_2m": "ta", "relative_humidity_2m": "rh",
          "wind_speed_10m": "vw", "wind_direction_10m": "dw",
          "shortwave_radiation": "sw"}


def _hk(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:00")


def _hours(t0: datetime, t1: datetime):
    t = t0.replace(minute=0, second=0, microsecond=0)
    if t < t0:
        t += timedelta(hours=1)
    while t <= t1:
        yield t
        t += timedelta(hours=1)


# ---------------------------------------------------------------- CombiPrecip
def _lv95(lats, lons):
    from pyproj import Transformer
    tr = Transformer.from_crs(4326, 2056, always_xy=True)
    return tr.transform(np.asarray(lons, float), np.asarray(lats, float))


def cpc_cells(points):
    """{pid: (row, col)} of each point's CombiPrecip cell."""
    ids = [p["id"] for p in points]
    x, y = _lv95([p["lat"] for p in points], [p["lon"] for p in points])
    rows = np.floor((CPC_Y0 - np.asarray(y)) / CPC_DX).astype(int)
    cols = np.floor((np.asarray(x) - CPC_X0) / CPC_DX).astype(int)
    return {i: (int(r), int(c)) for i, r, c in zip(ids, rows, cols)}


def _cpc_read(raw: bytes):
    import h5py
    with h5py.File(io.BytesIO(raw), "r") as f:
        return np.array(f["dataset1/data1/data"][:], dtype=float)


def cpc_index(days, timeout=30.0):
    """{hour key: href} of the hourly CombiPrecip sums (cpcYYDDDHH00?_00060)
    of the given dates. The last digit of the name varies (0 or 9), so the
    names are taken from the day's STAC item instead of being built."""
    import re
    rx = re.compile(r"^cpc(\d{2})(\d{3})(\d{2})00\d_00060\.\d{3}\.h5$")
    out = {}
    for day in days:
        try:
            j = requests.get(CPC_ITEM.format(day=day.strftime("%Y%m%d")), timeout=timeout).json()
        except Exception:
            continue
        for name in sorted((j.get("assets") or {})):
            m = rx.match(name)
            if not m:
                continue
            yy, doy, hh = int(m.group(1)), int(m.group(2)), int(m.group(3))
            t = datetime(2000 + yy, 1, 1) + timedelta(days=doy - 1, hours=hh)
            out[_hk(t)] = j["assets"][name]["href"]     # later version wins
    return out


def cpc_series(points, t0: datetime, t1: datetime, cache_dir: Path | None = None,
               workers=8, timeout=40.0):
    """{pid: {hour: mm}} -- CombiPrecip hourly sums (hour = end of the hour),
    3x3 km mean around each point. Hours that cannot be fetched are missing."""
    t0 = max(t0, datetime.utcnow() - timedelta(days=CPC_DAYS) + timedelta(hours=2))
    cells = cpc_cells(points)
    hours = list(_hours(t0, t1))
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
    days = sorted({t.date() for t in hours})
    idx = cpc_index([datetime(d.year, d.month, d.day) for d in days])

    def one(t):
        f = cache_dir / f"cpc_{t:%Y%m%d%H}.npy" if cache_dir is not None else None
        if f is not None and f.exists():
            try:
                return t, np.load(f)
            except Exception:
                pass
        url = idx.get(_hk(t))
        if url is None:
            return t, None
        try:
            r = requests.get(url, timeout=timeout)
            if r.status_code != 200:
                return t, None
            a = _cpc_read(r.content).astype(np.float32)
        except Exception:
            return t, None
        if f is not None:
            try:
                np.save(f, a)
            except Exception:
                pass
        return t, a

    out = {pid: {} for pid in cells}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for t, a in ex.map(one, hours):
            if a is None:
                continue
            ny, nx = a.shape
            k = _hk(t)
            for pid, (r, c) in cells.items():
                if not (1 <= r < ny - 1 and 1 <= c < nx - 1):
                    continue
                win = a[r - 1:r + 2, c - 1:c + 2]
                win = win[np.isfinite(win)]          # NaN: outside the composite
                if win.size >= 5:
                    out[pid][k] = round(float(win.mean()), 3)
    return out


# ---------------------------------------------------------------- stations
class Obs:
    """One station's hourly series: {quantity: {hour: value}}."""
    __slots__ = ("code", "lat", "lon", "elev", "net", "s")

    def __init__(self, code, lat, lon, elev, net):
        self.code, self.lat, self.lon, self.elev, self.net = code, lat, lon, elev, net
        self.s = {}


def _num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _smn_meta(timeout=30.0):
    r = requests.get(SMN_META, timeout=timeout)
    r.raise_for_status()
    txt = r.content.decode("latin-1")
    lines = txt.splitlines()
    h = lines[0].split(";")
    ix = {k: h.index(k) for k in ("station_abbr", "station_height_masl",
                                  "station_coordinates_wgs84_lat", "station_coordinates_wgs84_lon")}
    out = []
    for ln in lines[1:]:
        c = ln.split(";")
        if len(c) < len(h):
            continue
        z, la, lo = (_num(c[ix["station_height_masl"]]), _num(c[ix["station_coordinates_wgs84_lat"]]),
                     _num(c[ix["station_coordinates_wgs84_lon"]]))
        if None in (z, la, lo):
            continue
        out.append(Obs(c[ix["station_abbr"]].strip(), la, lo, z, "SMN"))
    return out


def parse_smn_csv(text: str, header: str | None = None):
    """{quantity: {hour: value}} from an OGD SMN hourly CSV (or its tail,
    with the header line passed separately)."""
    lines = text.splitlines()
    if header is None:
        header, lines = lines[0], lines[1:]
    h = header.split(";")
    if "reference_timestamp" not in h:
        return {}
    it = h.index("reference_timestamp")
    cols = {q: h.index(c) for q, c in SMN_COLS.items() if c in h}
    out = {q: {} for q in cols}
    for ln in lines:
        c = ln.split(";")
        if len(c) <= it:
            continue
        try:
            t = datetime.strptime(c[it].strip(), "%d.%m.%Y %H:%M")
        except ValueError:
            continue                                   # a cut first line of a tail
        k = _hk(t)
        for q, i in cols.items():
            v = _num(c[i]) if i < len(c) else None
            if v is not None:
                out[q][k] = v
    return {q: v for q, v in out.items() if v}


def _smn_series(st: Obs, t0: datetime, timeout=30.0):
    a = st.code.lower()
    rec = SMN_CSV.format(a=a, kind="recent")
    now = SMN_CSV.format(a=a, kind="now")
    try:
        head = requests.get(rec, headers={"Range": "bytes=0-4095"}, timeout=timeout)
        if head.status_code not in (200, 206):
            return st
        header = head.content.decode("latin-1").splitlines()[0]
        tail = requests.get(rec, headers={"Range": f"bytes=-{SMN_TAIL_BYTES}"}, timeout=timeout)
        s = parse_smn_csv(tail.content.decode("latin-1"), header) if tail.status_code in (200, 206) else {}
        n = requests.get(now, timeout=timeout)
        if n.status_code == 200:
            for q, d in parse_smn_csv(n.content.decode("latin-1")).items():
                s.setdefault(q, {}).update(d)
    except Exception:
        return st
    k0 = _hk(t0)
    st.s = {q: {k: v for k, v in d.items() if k >= k0} for q, d in s.items()}
    return st


def fetch_smn(t0: datetime, workers=12):
    try:
        sts = _smn_meta()
    except Exception as e:                                  # noqa: BLE001
        print(f"  obs: SwissMetNet stations unavailable: {e}")
        return []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return [s for s in ex.map(lambda s: _smn_series(s, t0), sts) if s.s]


def fetch_imis(t0: datetime, workers=8):
    from data_connectors import slf_stations as S
    try:
        sts = S.get_stations()
    except Exception as e:                                  # noqa: BLE001
        print(f"  obs: IMIS stations unavailable: {e}")
        return []
    days = max(1, math.ceil((datetime.utcnow() - t0).total_seconds() / 86400))
    k0 = _hk(t0)

    def one(s):
        o = Obs(s.code, s.lat, s.lon, s.elevation, "IMIS")
        try:
            ser = S.fetch_series(s.code, days)
        except Exception:
            ser = {}
        # IMIS keys are 'YYYY-MM-DDTHH' holding the half hour ending HH:30
        for q in ("ta", "rh", "vw", "dw"):
            d = ser.get(q) or {}
            o.s[q] = {f"{k}:00": v for k, v in d.items() if f"{k}:00" >= k0}
        o.s = {q: d for q, d in o.s.items() if d}
        return o
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return [o for o in ex.map(one, sts) if o.s]


def _km(lat1, lon1, lat2, lon2):
    return math.hypot((lon2 - lon1) * 111.2 * math.cos(math.radians((lat1 + lat2) / 2)),
                      (lat2 - lat1) * 111.2)


def _neighbours(w, stations):
    """[(station, distance km, dz m)] within R_KM, nearest first."""
    out = []
    for s in stations:
        d = _km(w["lat"], w["lon"], s.lat, s.lon)
        if d <= R_KM:
            out.append((s, d, w["ref_elev"] - s.elev))
    out.sort(key=lambda x: x[1])
    return out


def interp_hour(nb, q, k):
    """Value of quantity q in hour k at the weather point, or None."""
    num = den = 0.0
    sx = sy = 0.0
    used = 0
    for s, d, dz in nb:
        if abs(dz) > DZ_MAX[q]:
            continue
        v = s.s.get(q, {}).get(k)
        if v is None:
            continue
        wgt = 1.0 / (d * d + D0_KM * D0_KM) * math.exp(-(dz / DZ_SCALE[q]) ** 2)
        if q == "ta":
            v = v + LAPSE * dz
        if q == "dw":
            sx += wgt * math.sin(math.radians(v)); sy += wgt * math.cos(math.radians(v))
        num += wgt * v
        den += wgt
        used += 1
        if used >= K_NEAR:
            break
    if not used:
        return None
    if q == "dw":
        return (math.degrees(math.atan2(sx, sy)) + 360.0) % 360.0
    v = num / den
    if q == "rh":
        v = min(100.0, max(1.0, v))
    if q in ("vw", "sw"):
        v = max(0.0, v)
    return v


def build(wps, t0: datetime, t1: datetime | None = None, cache_dir: Path | None = None,
          keep: dict | None = None):
    """{wp_id: {"time": [...], forcing var: [...]}} for the measured hours
    t0 < hour <= t1 (default: now). Variables without a measurement are None
    in that hour. Also returns a summary dict for the log/manifest."""
    t1 = t1 or datetime.utcnow().replace(minute=0, second=0, microsecond=0)
    summ = {"used": False}
    if not ENABLED or t1 <= t0 or not wps:
        return {}, summ
    hours = [_hk(t) for t in _hours(t0 + timedelta(hours=1), t1)]
    pts = [{"id": w["id"], "lat": w["lat"], "lon": w["lon"]} for w in wps]
    cpc = cpc_series(pts, t0 + timedelta(hours=1), t1, cache_dir=cache_dir)
    stations = fetch_smn(t0) + fetch_imis(t0)
    if keep is not None:                 # the calibration reuses the series (calib.py)
        keep["stations"] = stations
    out = {}
    n_cpc = n_ta = 0
    for w in wps:
        nb = _neighbours(w, stations)
        h = {"time": list(hours)}
        pr = cpc.get(w["id"], {})
        h["precipitation"] = [pr.get(k) for k in hours]
        n_cpc += sum(1 for v in h["precipitation"] if v is not None)
        for var, q in VARMAP.items():
            h[var] = [interp_hour(nb, q, k) for k in hours]
        n_ta += sum(1 for v in h["temperature_2m"] if v is not None)
        out[w["id"]] = h
    n = len(hours) * len(wps)
    summ = {"used": True, "hours": len(hours), "from": hours[0] if hours else None,
            "to": hours[-1] if hours else None,
            "stations": {"SMN": sum(1 for s in stations if s.net == "SMN"),
                         "IMIS": sum(1 for s in stations if s.net == "IMIS")},
            "cpc_share": round(n_cpc / n, 3) if n else 0.0,
            "ta_share": round(n_ta / n, 3) if n else 0.0}
    return out, summ


def overlay(h, ob):
    """Measured values over the hourly block `h`, hour by hour and variable by
    variable. Returns (merged, {var: hours replaced}, set of hours with a
    measured temperature)."""
    if not ob or not h or not h.get("time"):
        return h, {}, set()
    pos = {t: i for i, t in enumerate(h["time"])}
    out = {k: (list(v) if isinstance(v, list) else v) for k, v in h.items()}
    n = {}
    t_meas = set()
    for j, t in enumerate(ob["time"]):
        i = pos.get(t)
        if i is None:
            continue
        for var in ("precipitation",) + tuple(VARMAP):
            v = (ob.get(var) or [None] * len(ob["time"]))[j]
            if v is None:
                continue
            out.setdefault(var, [None] * len(out["time"]))[i] = v
            n[var] = n.get(var, 0) + 1
            if var == "temperature_2m":
                t_meas.add(t)
    return out, n, t_meas
