"""Precipitation calibrated on the last snowfalls, every cycle, at once.

The IMIS factor (imis.py) learns slowly, a step per cycle, and only from the
days inside the output window. Here the last REPLAY_DAYS days are replayed
in full every cycle, so a snowfall from last week counts right away:

1. Replay at the snow stations. SNOWPACK at every IMIS snow station (snow
   height from the API, older days from the season's drift history) and at
   every SwissMetNet station with a snow-height sensor, driven by the
   measured weather (obs.py: CombiPrecip at the station, station temperature
   etc.) and NOT by the measured snow height. Over the replay, the snowfall
   growth the measurement shows against the growth the replay produces is
   what CombiPrecip misses (or adds) there -- with SNOWPACK's own new-snow
   density on both sides, exactly as the grid will turn precipitation into
   snow.

2. CombiPrecip factor per weather point. Single snow sensors are noisy
   (4.12.: Grimsel x2.0 next to Guetsch x0.77), so the stations decide by
   leave-one-out what they support: no correction, one network-wide factor,
   or network-wide times a regional deviation (distance- and height-
   weighted, shrunk towards the network value). Applied to the measured
   hours.

3. Forecast factor per weather point: the corrected CombiPrecip of the
   replay days against what the archived ICON-CH forecast (wx_archive.py)
   said for the same hours. Applied to the forecast hours -- so the
   forecast inherits the bias the last snowfalls revealed.

Held-out stations (imis.is_holdout) are replayed but never fitted; their
ratio before and after the correction is the honest check, reported in the
manifest. CALIB=0 switches it off (factors 1).
"""
from __future__ import annotations

import math
import os
import shutil
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from . import config

ENABLED = os.environ.get("CALIB", "1") != "0"

REPLAY_DAYS = 13          # CombiPrecip keeps 14 days; one spare
SMN_MIN_ELEV = 1000.0     # SwissMetNet snow sensors below this see little snow
GAIN_MIN_CM = 8.0         # a snowfall worth learning from (measured or replay)
DAMP_CM = 5.0
R_MIN, R_MAX = 0.5, 2.0   # one station's ratio
F_MIN, F_MAX = 0.67, 1.5  # factor per weather point
R_KM = 40.0
D0_KM = 3.0
DZ_SCALE = 600.0
FC_MIN_MM = 5.0           # forecast factor only with this much precipitation
FC_PRIOR_MM = 15.0        # ... and shrunk with this many mm of prior


def _km(lat1, lon1, lat2, lon2):
    return math.hypot((lon2 - lon1) * 111.2 * math.cos(math.radians((lat1 + lat2) / 2)),
                      (lat2 - lat1) * 111.2)


# ---------------------------------------------------------------- stations
def points():
    """[{id, code, net, lat, lon, ref_elev}] of the replay stations: IMIS snow
    stations and SwissMetNet stations high enough to see snow. The ids are
    prefixed so they can ride along in obs.build with the weather points."""
    out = []
    try:
        from . import station_runs
        for s in station_runs.stations():
            out.append({"id": f"st_{s.code}", "code": s.code, "net": "IMIS", "lat": s.lat,
                        "lon": s.lon, "ref_elev": s.elevation})
    except Exception as e:                                  # noqa: BLE001
        print(f"  calib: IMIS stations unavailable: {e}")
    try:
        from . import obs
        for s in obs._smn_meta():
            if s.elev >= SMN_MIN_ELEV:
                out.append({"id": f"st_{s.code}", "code": s.code, "net": "SMN", "lat": s.lat,
                            "lon": s.lon, "ref_elev": s.elev})
    except Exception as e:                                  # noqa: BLE001
        print(f"  calib: SwissMetNet stations unavailable: {e}")
    return out


HS_FILE = "calib_hs.json"   # daily IMIS snow height, carried in the state
HS_KEEP_DAYS = 20
MIN_REPLAY_DAYS = 5          # a station's replay needs at least this many days


def load_hs(state_dir, season):
    """{code: {date: HS cm}} carried from earlier cycles (same season)."""
    import json
    f = Path(state_dir) / HS_FILE if state_dir else None
    if not f or not f.exists():
        return {}
    try:
        d = json.loads(f.read_text())
    except Exception:
        return {}
    return d.get("stations", {}) if d.get("season") == season else {}


def save_hs(hs, season, now: datetime, path: Path | None = None):
    import json
    cut = (now - timedelta(days=HS_KEEP_DAYS)).strftime("%Y-%m-%d")
    keep = {c: {k: round(v, 1) for k, v in sorted(d.items()) if k >= cut} for c, d in hs.items()}
    path = path or (config.WORK_DIR / "calib_state" / HS_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"season": season, "stations": {c: d for c, d in keep.items() if d}}))
    return path


def measured_daily(pts, obs_stations, state_dir, season, hs_store=None):
    """{point id: {date: HS cm}} -- daily mean snow height. IMIS: the API's
    7 days, older days from our own carried daily history (`hs_store`, updated
    in place) and the drift history; SwissMetNet: its own hourly series."""
    from . import drift
    hist = drift.load(state_dir, season) if state_dir else {"stations": {}}
    hst = (hist or {}).get("stations", {})
    hs_store = {} if hs_store is None else hs_store
    by_code = {s.code: s for s in obs_stations or []}
    out = {}
    for p in pts:
        d = {}
        if p["net"] == "IMIS":
            for day, v in (hst.get(p["code"], {}).get("days") or {}).items():
                d[day] = float(v[0])
            d.update(hs_store.get(p["code"]) or {})
            hourly = _imis_hs(p["code"])
        else:
            s = by_code.get(p["code"])
            hourly = (s.s.get("hs") or {}) if s is not None else {}
        days = {}
        for k, v in hourly.items():
            if v is not None:
                days.setdefault(k[:10], []).append(v)
        fresh = {day: float(np.mean(vs)) for day, vs in days.items() if len(vs) >= 12}
        d.update(fresh)
        if p["net"] == "IMIS" and fresh:
            hs_store.setdefault(p["code"], {}).update(fresh)
        if d:
            out[p["id"]] = d
    return out


def _imis_hs(code):
    from data_connectors import slf_stations as S
    try:
        return {f"{k}:00": v for k, v in S.fetch_hs_series(code, 7).items()}
    except Exception:
        return {}


# ---------------------------------------------------------------- replay
def _replay_one(args):
    """SNOWPACK over the replay with measured weather; {date: HS cm}."""
    pid, d, end = args
    from . import snowpack_runner, classify
    name, rc, err = snowpack_runner._run_one((str(d / "ini" / f"{pid}.ini"), end))
    pro = sorted((d / "runs" / pid).glob("*.pro"))
    if rc != 0 or not pro:
        return pid, None, (err or "no .pro")[:160]
    days = {}
    for t in classify.parse_pro(str(pro[0])):
        hs = float(t["heights"][-1]) if t.get("n") else 0.0
        days.setdefault(t["dt"].strftime("%Y-%m-%d"), []).append(hs)
    shutil.rmtree(d / "runs" / pid, ignore_errors=True)
    return pid, {k: float(np.mean(v)) for k, v in days.items()}, ""


def replay(pts, blocks, meas, t0: datetime, t1: datetime, work: Path | None = None, workers=None):
    """{point id: {date: HS cm}} of the replay runs."""
    from . import forcing, snowpack_runner, station_runs
    work = work or (config.WORK_DIR / "calib")
    if work.exists():
        shutil.rmtree(work)
    for sub in ("meteo", "sno", "ini", "runs"):
        (work / sub).mkdir(parents=True, exist_ok=True)
    day0 = t0.strftime("%Y-%m-%d")
    last_start = (t1 - timedelta(days=MIN_REPLAY_DAYS)).strftime("%Y-%m-%d")
    jobs = []
    for p in pts:
        b, m = blocks.get(p["id"]), meas.get(p["id"])
        if not b or not m:
            continue
        # from the first measured day in the replay (IMIS without history:
        # the API's 7 days)
        sd = min((k for k in m if k >= day0), default=None)
        if sd is None or sd > last_start:
            continue
        ok = sum(1 for v in b.get("temperature_2m", []) if v is not None)
        if ok < 0.8 * len(b.get("time") or [1]):
            continue
        i0 = next((i for i, t in enumerate(b["time"]) if t[:10] >= sd), None)
        if i0 is None:
            continue
        b = {k: (v[i0:] if isinstance(v, list) else v) for k, v in b.items()}
        b["precipitation"] = [0.0 if v is None else v for v in b["precipitation"]]
        forcing.hourly_to_smet(p["id"], p["lat"], p["lon"], p["ref_elev"], b,
                               work / "meteo" / f"{p['id']}.smet")

        class _S:
            code, lat, lon, elevation = p["id"], p["lat"], p["lon"], p["ref_elev"]
        # SNOWPACK starts one step before the profile date: start an hour in
        tf = datetime.strptime(b["time"][0], "%Y-%m-%dT%H:%M")
        station_runs.write_cold_sno(_S, tf + timedelta(hours=1), m[sd] / 100.0,
                                    work / "sno" / f"{p['id']}.sno")
        rp = {"id": p["id"], "lat": p["lat"], "lon": p["lon"], "elev": p["ref_elev"],
              "slope": 0.0, "aspect": 0.0}
        snowpack_runner.write_ini(rp, work / "ini", work / "sno", work / "meteo", work / "runs",
                                  0.0, 1, day=tf)
        jobs.append((p["id"], work, t1.strftime("%Y-%m-%dT%H:%M")))
    out, fails = {}, []
    with ProcessPoolExecutor(max_workers=workers or (os.cpu_count() or 4)) as ex:
        for pid, days, err in ex.map(_replay_one, jobs):
            if days is None:
                fails.append((pid, err))
            else:
                out[pid] = days
    for pid, e in fails[:3]:
        print(f"  calib replay {pid} failed: {e}")
    return out


def growth(series):
    """Sum of the positive day-to-day changes of a {date: HS} series."""
    ks = sorted(series)
    return float(sum(max(0.0, series[b] - series[a]) for a, b in zip(ks, ks[1:])))


def station_ratios(pts, meas, rep):
    """[{id, code, net, lat, lon, elev, holdout, g_meas, g_rep, ratio}] for
    the stations with a snowfall in the replay."""
    from . import imis
    rows = []
    for p in pts:
        m, r = meas.get(p["id"]), rep.get(p["id"])
        if not m or not r:
            continue
        days = sorted(set(m) & set(r))
        if len(days) < 3:
            continue
        gm = growth({k: m[k] for k in days})
        gr = growth({k: r[k] for k in days})
        if max(gm, gr) < GAIN_MIN_CM:
            continue
        ratio = min(R_MAX, max(R_MIN, (gm + DAMP_CM) / (gr + DAMP_CM)))
        rows.append({"id": p["id"], "code": p["code"], "net": p["net"], "lat": p["lat"],
                     "lon": p["lon"], "elev": round(p["ref_elev"]),
                     "holdout": bool(imis.is_holdout(p["code"])),
                     "g_meas": round(gm, 1), "g_rep": round(gr, 1), "ratio": round(ratio, 3)})
    return rows


GLOBAL_PRIOR_N = 5        # stations' worth of prior on the network-wide factor
SHRINK_CHOICES = (10.0, 25.0)


def global_factor(rows):
    """Network-wide factor: geometric mean of the fitted ratios, shrunk
    towards 1 by GLOBAL_PRIOR_N stations' worth of prior."""
    fit = [r for r in rows if not r["holdout"]]
    if not fit:
        return 1.0
    lg = sum(math.log(r["ratio"]) for r in fit) / (len(fit) + GLOBAL_PRIOR_N)
    return float(min(F_MAX, max(F_MIN, math.exp(lg))))


def factor_at(lat, lon, elev, rows, base=1.0, shrink_km=None):
    """`base` times the local deviation: weighted geometric mean of the fitted
    stations' ratio / base, shrunk towards 1 (a station at `shrink_km` weighs
    as much as the prior). `shrink_km` None: base alone."""
    if shrink_km is None:
        return float(base)
    w0 = 1.0 / (shrink_km ** 2 + D0_KM ** 2)
    num = den = 0.0
    for r in rows:
        if r["holdout"]:
            continue
        d = _km(lat, lon, r["lat"], r["lon"])
        if d > R_KM:
            continue
        w = 1.0 / (d * d + D0_KM ** 2) * math.exp(-((elev - r["elev"]) / DZ_SCALE) ** 2)
        num += w * math.log(r["ratio"] / base)
        den += w
    loc = math.exp(num / (den + w0)) if den > 0 else 1.0
    return float(min(F_MAX, max(F_MIN, base * loc)))


def choose(rows):
    """Which correction the stations support, by leave-one-out over the
    fitted stations: none, network-wide, or network-wide x regional (with
    each SHRINK_CHOICES). Returns (mode, base, shrink_km, {mode: loo error})."""
    fit = [r for r in rows if not r["holdout"]]
    err = {}
    if len(fit) < 4:
        return "none", 1.0, None, err

    def loo(fn):
        e = 0.0
        for i, r in enumerate(fit):
            rest = fit[:i] + fit[i + 1:]
            e += abs(math.log(r["ratio"] / fn(r, rest)))
        return round(e / len(fit), 4)
    err["none"] = loo(lambda r, rest: 1.0)
    err["global"] = loo(lambda r, rest: global_factor(rest))
    for sk in SHRINK_CHOICES:
        err[f"regional{int(sk)}"] = loo(lambda r, rest, sk=sk: factor_at(
            r["lat"], r["lon"], r["elev"], rest, global_factor(rest), sk))
    mode = min(err, key=err.get)
    base = 1.0 if mode == "none" else global_factor(fit)
    sk = float(mode[len("regional"):]) if mode.startswith("regional") else None
    return mode, base, sk, err


def forecast_factor(cpc_hours, fc_hours, f_cpc):
    """Corrected CombiPrecip against the archived forecast over the same
    hours: {time: mm} each. 1.0 without enough precipitation."""
    common = [t for t in cpc_hours if t in fc_hours and cpc_hours[t] is not None
              and fc_hours[t] is not None]
    so = sum(cpc_hours[t] for t in common) * f_cpc
    sf = sum(fc_hours[t] for t in common)
    if max(so, sf) < FC_MIN_MM:
        return 1.0, round(so, 1), round(sf, 1)
    r = (so + 2.0) / (sf + 2.0)
    w = max(so, sf) / (max(so, sf) + FC_PRIOR_MM)
    return float(min(F_MAX, max(F_MIN, r ** w))), round(so, 1), round(sf, 1)


# ---------------------------------------------------------------- cycle
def build(wps, pts, blocks, obs_stations, state_dir, season, now: datetime,
          archive_dir=None, files=None):
    """Returns ({wp id: (f_measured, f_forecast)}, summary, station rows).
    The carried daily IMIS snow height file is appended to `files`."""
    if not ENABLED:
        return {}, {"used": False}, []
    t0 = (now - timedelta(days=REPLAY_DAYS)).replace(hour=0, minute=0, second=0, microsecond=0)
    hs_store = load_hs(state_dir, season)
    meas = measured_daily(pts, obs_stations, state_dir, season, hs_store)
    if files is not None:
        files.append(save_hs(hs_store, season, now))
    rep = replay(pts, blocks, meas, t0, now)
    rows = station_ratios(pts, meas, rep)
    fit = [r for r in rows if not r["holdout"]]
    ho = [r for r in rows if r["holdout"]]
    mode, base, sk, loo = choose(rows)
    for r in ho:          # what the fitted stations would have corrected there
        f = factor_at(r["lat"], r["lon"], r["elev"], fit, base, sk)
        r["factor_here"] = round(f, 3)
        r["ratio_after"] = round(r["ratio"] / f, 3)
    scale, fc_rows = {}, []
    for w in wps:
        fm = factor_at(w["lat"], w["lon"], w["ref_elev"], fit, base, sk)
        ff, so, sf = 1.0, None, None
        b = blocks.get(w["id"])
        if archive_dir and b:
            try:
                from pipeline import wx_archive
                a = wx_archive.series(Path(archive_dir), w["id"], t0.strftime("%Y-%m-%d"),
                                      now.strftime("%Y-%m-%dT%H:%M"))
            except Exception:
                a = None
            if a:
                ff, so, sf = forecast_factor(dict(zip(b["time"], b["precipitation"])),
                                             dict(zip(a["time"], a["precipitation"])), fm)
        if abs(fm - 1) >= 0.005 or abs(ff - 1) >= 0.005:
            scale[w["id"]] = (round(fm, 3), round(ff, 3))
        if so is not None:
            fc_rows.append((so, sf))

    def gmean(xs):
        return round(float(math.exp(np.mean([math.log(x) for x in xs]))), 3) if xs else None
    summ = {"used": True, "from": t0.strftime("%Y-%m-%d"), "stations_replayed": len(rep),
            "stations_with_snowfall": len(rows), "fitted": len(fit), "held_out": len(ho),
            "mode": mode, "network_factor": round(base, 3), "loo_error": loo,
            "ratio_fitted_gmean": gmean([r["ratio"] for r in fit]),
            "holdout_ratio_before": gmean([r["ratio"] for r in ho]),
            "holdout_ratio_after": gmean([r["ratio_after"] for r in ho]),
            "wp_cpc_factor_gmean": gmean([v[0] for v in scale.values()]) if scale else 1.0,
            "wp_forecast_factor_gmean": gmean([v[1] for v in scale.values()]) if scale else 1.0,
            "forecast_vs_obs_mm": [round(sum(x[1] for x in fc_rows), 1),
                                   round(sum(x[0] for x in fc_rows), 1)] if fc_rows else None}
    return scale, summ, rows
