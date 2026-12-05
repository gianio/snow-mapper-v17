"""SNOWPACK at the IMIS snow stations, driven by what they measure.

This is how SLF runs SNOWPACK operationally: at each IMIS snow station, with
the station's own air temperature, humidity, wind, reflected shortwave and
surface temperature, and with ENFORCE_MEASURED_SNOW_HEIGHTS -- the measured
snow height decides when and how much new snow falls, so precipitation (the
weakest forcing in the mountains) is not needed at all. What SNOWPACK adds is
the inside of the pack: layering, settling, crusts, wetness, the surface.

These runs are the reference the grid is checked against: same SNOWPACK,
same classifier (classify.assess_ski_quality, the app's ski classes), but
forced by measurements at the station instead of by a weather model at a
weather point. Per cycle: snow height, powder depth, crust and the ski class
at the station, grid vs station run, written to the manifest and a season
history (for calibrating the grid's surface rules later). The stations held
out of the IMIS precipitation correction (imis.is_holdout) are reported on
their own -- the grid was never nudged towards them.

Each station carries its own snowpack between cycles (station_state.tar.gz,
a side file of the live state). The API reaches 7 days back; a station
without a state that young starts 7 days ago from its measured snow height
(a settled, rounded-grain pack -- the layering of the 7 days that follow is
SNOWPACK's).
"""
from __future__ import annotations

import io
import json
import math
import os
import shutil
import tarfile
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from . import config

STATE_FILE = "station_state.tar.gz"
HIST_FILE = "station_hist.json"
HIST_MAX = 6000                 # rows kept per season
LAST_SERIES: dict = {}          # what run() fetched, for the season archive (imis_archive.py)
LAST_STATIONS: list = []
TYPES = ("SNOW_FLAT",)          # the stations with a snow-height field
API_DAYS = 7
MAX_STATE_AGE = timedelta(days=6, hours=12)   # older: the API cannot bridge it
WIND_HEIGHT_M = 6.0             # IMIS anemometers stand ~6 m above ground
INIT_RHO = (300.0, 250.0, 200.0)   # bottom -> top, cold-start pack
ISO = "%Y-%m-%dT%H:%M"


# ---------------------------------------------------------------- data
def _num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def stations():
    from data_connectors import slf_stations as S
    return [s for s in S.get_stations() if s.type in TYPES]


def series(code, days=API_DAYS):
    """[(datetime, {TA,RH,VW,DW,RSWR,TSS,HS})] at the stations' 30-min steps,
    SI units as SNOWPACK reads them (K, 1, m/s, deg, W/m2, K, m)."""
    from data_connectors import slf_stations as S
    out = []
    for r in S.fetch_rows(code, days):
        d = r.get("measure_date", "")
        try:
            t = datetime.strptime(d[:16], "%Y-%m-%dT%H:%M")
        except ValueError:
            continue
        ta, rh = _num(r.get("TA_30MIN_MEAN")), _num(r.get("RH_30MIN_MEAN"))
        if ta is None:
            continue
        v = {"TA": ta + 273.15,
             "RH": None if rh is None else max(0.01, min(1.0, rh / 100.0)),
             "VW": _num(r.get("VW_30MIN_MEAN")), "DW": _num(r.get("DW_30MIN_MEAN")),
             "RSWR": _num(r.get("RSWR_30MIN_MEAN")),
             "TSS": None if _num(r.get("TSS_30MIN_MEAN")) is None else _num(r.get("TSS_30MIN_MEAN")) + 273.15,
             "HS": None if _num(r.get("HS")) is None else max(0.0, _num(r.get("HS")) / 100.0)}
        out.append((t, v))
    return out


FIELDS = ("TA", "RH", "VW", "DW", "RSWR", "TSS", "HS")


def fill_hs(rows):
    """HS at every step: linear across gaps, held at the ends. With
    ENFORCE_MEASURED_SNOW_HEIGHTS SNOWPACK stops at the first step without
    one (a sensor outage of a few hours is common)."""
    known = [(i, v["HS"]) for i, (_, v) in enumerate(rows) if v.get("HS") is not None]
    if not known:
        return rows
    xs = np.array([k for k, _ in known], float)
    ys = np.array([h for _, h in known], float)
    full = np.interp(np.arange(len(rows)), xs, ys)
    return [(t, dict(v, HS=float(full[i]))) for i, (t, v) in enumerate(rows)]


def write_smet(s, rows, dst: Path):
    lines = ["SMET 1.1 ASCII", "[HEADER]", f"station_id   = {s.code}",
             f"station_name = {s.code}", f"latitude     = {s.lat:.6f}",
             f"longitude    = {s.lon:.6f}", f"altitude     = {s.elevation:.1f}",
             "nodata       = -999", "tz           = 0",
             "fields       = timestamp " + " ".join(FIELDS), "[DATA]"]
    for t, v in rows:
        vals = []
        for f in FIELDS:
            x = v.get(f)
            vals.append("-999" if x is None else (f"{x:.4f}" if f in ("RH", "HS") else f"{x:.2f}"))
        lines.append(f"{t:%Y-%m-%dT%H:%M} " + " ".join(vals))
    dst.write_text("\n".join(lines) + "\n")


def write_cold_sno(s, t0: datetime, hs_m: float, dst: Path, ta_k=None):
    """A plain settled pack of the measured height: three layers, rounded
    grains, densest at the bottom."""
    nl = 3 if hs_m >= 0.06 else (1 if hs_m > 0.0 else 0)
    th = hs_m / nl if nl else 0.0
    T = min(272.15, ta_k if ta_k is not None else 270.15)
    rows = []
    for k in range(nl):
        rho = INIT_RHO[k] if nl == 3 else 250.0
        ti = min(0.9, rho / 917.0)
        tk = T + (273.15 - 0.5 - T) * (1 - (k + 0.5) / nl)   # warmer at the ground
        ne = max(1, int(round(th / 0.02)))
        rows.append(f"{t0:%Y-%m-%dT%H:%M} {th:.4f} {tk:.2f} {ti:.4f} 0.0000 {1 - ti:.4f} 0.0000 "
                    f"0.0000 0.0000 0.0000 0.5000 0.2500 0.0000 0.5000 0 0.000000 {ne} 0.000000 0.000000")
    c = (f"SMET 1.1 ASCII\n[HEADER]\nstation_id   = {s.code}\nstation_name = {s.code}\n"
         f"latitude     = {s.lat:.6f}\nlongitude    = {s.lon:.6f}\naltitude     = {s.elevation:.1f}\n"
         f"nodata       = -999\nProfileDate  = {t0:%Y-%m-%dT%H:%M}:00\nHS_Last      = {hs_m:.4f}\n"
         f"SlopeAngle   = 0.00\nSlopeAzi     = 0.00\n"
         f"nSoilLayerData   = 0\nnSnowLayerData   = {nl}\nSoilAlbedo       = 0.20\n"
         f"BareSoil_z0      = 0.020\nCanopyHeight     = 0.00\nCanopyLeafAreaIndex = 0.00\n"
         f"CanopyDirectThroughfall = 1.00\nWindScalingFactor = 1.00\nErosionLevel     = 0\n"
         f"TimeCountDeltaHS = 0.000000\n"
         f"fields = timestamp Layer_Thick T Vol_Frac_I Vol_Frac_W Vol_Frac_V Vol_Frac_S "
         f"Rho_S Conduc_S HeatCapac_S rg rb dd sp mk mass_hoar ne CDot metamo\n[DATA]\n"
         + "".join(r + "\n" for r in rows))
    dst.write_text(c)


def write_ini(code, d: Path, prof_hours=1.0):
    from .snowpack_runner import CALC_STEP_MIN
    c = f"""[GENERAL]
BUFFER_SIZE = 370
BUFF_BEFORE = 1.5
[INPUT]
COORDSYS = CH1903
TIME_ZONE = 0
METEO = SMET
METEOPATH = {d / 'meteo'}
METEOFILE1 = {code}.smet
SNOW = SMET
SNOWPATH = {d / 'sno'}
SNOWFILE1 = {code}
[OUTPUT]
COORDSYS = CH1903
TIME_ZONE = 0
METEOPATH = {d / 'runs' / code}
EXPERIMENT = st
PROF_WRITE = TRUE
PROF_FORMAT = PRO
PROF_START = 0.0
PROF_DAYS_BETWEEN = {prof_hours / 24.0:.6f}
PROF_AGE_OR_DATE = AGE
PROF_ID_OR_MK = ID
TS_WRITE = FALSE
SNOW_WRITE = TRUE
SNOWPATH = {d / 'out_sno'}
[SNOWPACK]
CALCULATION_STEP_LENGTH = {CALC_STEP_MIN}
ATMOSPHERIC_STABILITY = MO_MICHLMAYR
SW_MODE = REFLECTED
HEIGHT_OF_WIND_VALUE = {WIND_HEIGHT_M}
HEIGHT_OF_METEO_VALUES = {WIND_HEIGHT_M}
ROUGHNESS_LENGTH = 0.002
MEAS_TSS = FALSE
ENFORCE_MEASURED_SNOW_HEIGHTS = TRUE
SNP_SOIL = FALSE
SOIL_FLUX = FALSE
CANOPY = FALSE
CHANGE_BC = FALSE
[FILTERS]
TA::filter1 = min_max
TA::arg1::min = 233
TA::arg1::max = 310
RH::filter1 = min_max
RH::arg1::min = 0.01
RH::arg1::max = 1.2
VW::filter1 = min_max
VW::arg1::min = 0.2
VW::arg1::max = 70
RSWR::filter1 = min_max
RSWR::arg1::min = 0
RSWR::arg1::max = 1500
HS::filter1 = min_max
HS::arg1::min = 0
HS::arg1::max = 8
HS::filter2 = rate
HS::arg2::max = 5.55e-5
[INTERPOLATIONS1D]
MAX_GAP_SIZE = 43200
HS::resample1 = linear
[GENERATORS]
TSG::generator1 = CST
TSG::arg1::value = 273.15
RH::generator1 = CST
RH::arg1::value = 0.7
VW::generator1 = CST
VW::arg1::value = 1.0
ISWR::generator1 = ISWR_ALBEDO
ILWR::generator1 = ALLSKY_LW
ILWR::arg1::type = Unsworth
ILWR::generator2 = CLEARSKY_LW
ILWR::arg2::type = Dilley
"""
    (d / "ini" / f"{code}.ini").write_text(c)


# ---------------------------------------------------------------- nudge
NUDGE_CM = 2.0          # model above the measured height by more: compress


def nudge_sno(text: str, hs_meas_m: float):
    """Compress the carried pack to the measured snow height, mass kept.

    ENFORCE_MEASURED_SNOW_HEIGHTS only ever ADDS snow (when the measurement
    is above the model). Where SNOWPACK settles slower than the real pack --
    typically a cold start whose assumed layers are older and denser than
    the snow really was -- the excess would stay all season. So after each
    run every layer is thinned by the same factor and made denser by its
    inverse (ice and water fractions scale, air fills the rest). Returns
    (text, removed cm)."""
    head, sep, data = text.partition("[DATA]")
    if not sep:
        return text, 0.0
    hdr = {}
    for ln in head.splitlines():
        if "=" in ln:
            k, v = ln.split("=", 1)
            hdr[k.strip()] = v.strip()
    fields = hdr.get("fields", "").split()
    try:
        it, ii, iw, iv = (fields.index(k) for k in ("Layer_Thick", "Vol_Frac_I", "Vol_Frac_W", "Vol_Frac_V"))
        isoil = fields.index("Vol_Frac_S")
    except ValueError:
        return text, 0.0
    rows = [ln.split() for ln in data.strip().splitlines() if ln.strip()]
    if not rows:
        return text, 0.0
    hs = sum(float(r[it]) for r in rows)
    if hs <= 0 or (hs - hs_meas_m) * 100.0 <= NUDGE_CM or hs_meas_m <= 0:
        return text, 0.0
    f = max(0.5, hs_meas_m / hs)          # at most halve in one cycle
    out = []
    for r in rows:
        ice, w, so = float(r[ii]), float(r[iw]), float(r[isoil])
        ni = min(0.9, ice / f)
        k = ni / ice if ice > 0 else 1.0
        nw = min(1.0 - ni - so, w * k)
        r[it] = f"{float(r[it]) * f:.4f}"
        r[ii] = f"{ni:.4f}"
        r[iw] = f"{max(0.0, nw):.4f}"
        r[iv] = f"{max(0.0, 1.0 - ni - nw - so):.4f}"
        out.append(" ".join(r))
    new_hs = sum(float(r.split()[it]) for r in out)
    lines = []
    for ln in head.splitlines():
        if ln.strip().startswith("HS_Last"):
            ln = f"HS_Last      = {new_hs:.4f}"
        lines.append(ln)
    return "\n".join(lines) + "\n[DATA]\n" + "\n".join(out) + "\n", round((hs - new_hs) * 100.0, 1)


# ---------------------------------------------------------------- state
def load_state(state_dir):
    """{code: (time, sno text)} from the carried station state."""
    if not state_dir:
        return {}
    f = Path(state_dir) / STATE_FILE
    if not f.exists():
        return {}
    out = {}
    try:
        with tarfile.open(f) as tf:
            meta = json.loads(tf.extractfile("meta.json").read())
            for m in tf.getmembers():
                if m.name.startswith("sno/") and m.name.endswith(".sno"):
                    code = Path(m.name).stem
                    t = meta.get("time", {}).get(code)
                    if t:
                        out[code] = (datetime.strptime(t, ISO), tf.extractfile(m).read().decode())
    except Exception as e:                                  # noqa: BLE001
        print(f"  station runs: state unreadable ({e}), cold start")
        return {}
    return out


def save_state(path: Path, snos: dict):
    """snos: {code: (time, sno text)}."""
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {"time": {c: t.strftime(ISO) for c, (t, _) in snos.items()}}
    with tarfile.open(path, "w:gz") as tf:
        def add(name, data: bytes):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        add("meta.json", json.dumps(meta).encode())
        for c, (_, txt) in snos.items():
            add(f"sno/{c}.sno", txt.encode())
    return path


# ---------------------------------------------------------------- run
def _run(args):
    code, d, end = args
    from . import snowpack_runner, matrix
    name, rc, err = snowpack_runner._run_one((str(d / "ini" / f"{code}.ini"), end))
    pro = sorted((d / "runs" / code).glob("*.pro"))
    if rc != 0 or not pro:
        return code, None, None, (err or "no .pro")[:200]
    t_end = datetime.strptime(end, ISO)
    try:
        dig = matrix._digest(str(pro[0]), [t_end], [t_end])
    except Exception as e:                                  # noqa: BLE001
        return code, None, None, f"digest: {e}"
    sno = sorted((d / "out_sno").glob(f"{code}*.sno"))
    txt = sno[-1].read_text() if sno else None
    shutil.rmtree(d / "runs" / code, ignore_errors=True)
    return code, dig, txt, ""


def run(state_dir=None, now: datetime | None = None, work: Path | None = None, workers=None,
        only=None):
    """Run every IMIS snow station up to `now`. Returns
    ({code: {"station": s, "m": metrics dict at now, "hs_meas": cm}}, new state dict, summary)."""
    from .gridding import METS
    now = (now or datetime.utcnow()).replace(minute=0, second=0, microsecond=0)
    work = work or (config.WORK_DIR / "stations")
    if work.exists():
        shutil.rmtree(work)
    for sub in ("meteo", "sno", "ini", "runs", "out_sno"):
        (work / sub).mkdir(parents=True, exist_ok=True)
    st = load_state(state_dir)
    sts = stations()
    if only:
        sts = [s for s in sts if s.code in only]
    with ThreadPoolExecutor(max_workers=8) as ex:
        data = dict(zip([s.code for s in sts], ex.map(lambda s: series(s.code), sts)))
    LAST_SERIES.clear(); LAST_SERIES.update(data)
    LAST_STATIONS[:] = sts
    jobs, meta, n_cold, n_carried = [], {}, 0, 0
    for s in sts:
        rows = data.get(s.code) or []
        hs_rows = [(t, v["HS"]) for t, v in rows if v.get("HS") is not None]
        if len(rows) < 48 or not hs_rows:
            continue
        carried = st.get(s.code)
        if carried and now - carried[0] <= MAX_STATE_AGE and carried[0] >= rows[0][0]:
            t0 = carried[0]
            (work / "sno" / f"{s.code}.sno").write_text(carried[1])
            n_carried += 1
        else:
            t0 = rows[0][0]
            first = next(((t, v) for t, v in rows if v.get("HS") is not None), None)
            write_cold_sno(s, t0, first[1]["HS"], work / "sno" / f"{s.code}.sno",
                           ta_k=first[1]["TA"])
            n_cold += 1
        use = [(t, v) for t, v in rows if t >= t0 and t <= now]
        if len(use) < 4:
            continue
        write_smet(s, fill_hs(use), work / "meteo" / f"{s.code}.smet")
        write_ini(s.code, work)
        end = min(now, use[-1][0]).replace(minute=0)
        jobs.append((s.code, work, end.strftime(ISO)))
        meta[s.code] = (s, end, hs_rows[-1][1] * 100.0)
    results, new_state, fails = {}, {}, []
    workers = workers or (os.cpu_count() or 4)
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for code, dig, txt, err in ex.map(_run, jobs):
            if dig is None:
                fails.append((code, err))
                continue
            s, end, hs_meas = meta[code]
            vec = dig[0][0]
            results[code] = {"station": s, "time": end,
                             "m": {k: float(vec[i]) for i, k in enumerate(METS)},
                             "hs_meas": hs_meas}
            if txt:
                txt, cut = nudge_sno(txt, hs_meas / 100.0)
                results[code]["nudged_cm"] = cut
                new_state[code] = (end, txt)
    # stations that did not run keep their old state while it is still young
    for c, v in st.items():
        if c not in new_state and now - v[0] <= MAX_STATE_AGE:
            new_state[c] = v
    summ = {"stations": len(sts), "ran": len(results), "carried": n_carried,
            "cold": n_cold, "failed": len(fails)}
    for c, e in fails[:3]:
        print(f"  station run {c} failed: {e}")
    return results, new_state, summ


# ---------------------------------------------------------------- compare
def _flat_run_at(runs, results, wp_id, elev):
    """The weather point's flat run nearest to `elev` with a result."""
    fl = [r for r in runs if r["wp"] == wp_id and r["slope"] == 0 and r["id"] in results]
    return min(fl, key=lambda r: abs(r["elev"] - elev)) if fl else None


def compare(st_results, wps, runs, results, layer_ts, mets):
    """Grid (flat run at the station's height, at its weather point) against
    the station run, at the station run's last hour. Returns (rows, summary)."""
    from . import imis
    from .slf_profiles import model_class, SKI6_CAT
    ts = list(layer_ts)
    rows = []
    if not ts:
        return rows, {"rows": 0}
    pairs = imis.match_stations([v["station"] for v in st_results.values()], wps)
    for s, w in pairs:
        ref = st_results[s.code]
        t = ref["time"]
        if t < ts[0] or t > ts[-1]:
            continue
        fi = max(i for i, x in enumerate(ts) if x <= t)
        run = _flat_run_at(runs, results, w["id"], s.elevation)
        if run is None:
            continue
        vec = results[run["id"]][0][fi]
        g = {k: float(vec[i]) for i, k in enumerate(mets)}
        hs_grid = imis.model_hs_at(runs, results, w["id"], s.elevation, fi, mets.index("total_hs_cm"))
        r = ref["m"]
        kg, kr = model_class(g), model_class(r)
        rows.append({
            "code": s.code, "name": s.label, "lat": round(s.lat, 5), "lon": round(s.lon, 5),
            "elev": round(s.elevation), "wp": w["id"], "run_elev": run["elev"],
            "t": t.strftime(ISO), "holdout": bool(imis.is_holdout(s.code)),
            "hs_meas": round(ref["hs_meas"], 1), "nudged_cm": ref.get("nudged_cm", 0.0),
            "hs_ref": round(r["total_hs_cm"], 1), "hs_grid": None if hs_grid is None else round(hs_grid, 1),
            "powder_ref": round(r["powder_depth_cm"], 1), "powder_grid": round(g["powder_depth_cm"], 1),
            "crust_ref": round(r["crust_thick_cm"], 1), "crust_grid": round(g["crust_thick_cm"], 1),
            "sun_crust_ref": round(r.get("sun_crust", 0.0), 2), "sun_crust_grid": round(g.get("sun_crust", 0.0), 2),
            "surf_rho_ref": round(r["surface_density"]), "surf_rho_grid": round(g["surface_density"]),
            "class_ref": SKI6_CAT.get(kr, "hard"), "class_grid": SKI6_CAT.get(kg, "hard"),
            "ski6_ref": kr, "ski6_grid": kg,
        })
    return rows, summarize(rows)


def summarize(rows):
    def block(rs):
        if not rs:
            return {"n": 0}
        hs = [(x["hs_grid"], x["hs_ref"]) for x in rs if x["hs_grid"] is not None]
        d = np.array([a - b for a, b in hs]) if hs else np.array([0.0])
        pw = np.array([x["powder_grid"] - x["powder_ref"] for x in rs])
        agree = sum(x["class_ref"] == x["class_grid"] for x in rs) / len(rs)
        cr = [x for x in rs if x["class_ref"] == "crust"]
        pr = [x for x in rs if x["class_ref"] == "powder"]
        return {"n": len(rs), "hs_bias_cm": round(float(d.mean()), 1),
                "hs_mae_cm": round(float(np.abs(d).mean()), 1),
                "powder_bias_cm": round(float(pw.mean()), 1),
                "class_agree": round(agree, 3),
                "crust_n": len(cr), "crust_hit": round(sum(x["class_grid"] == "crust" for x in cr) / len(cr), 3) if cr else None,
                "powder_n": len(pr), "powder_hit": round(sum(x["class_grid"] == "powder" for x in pr) / len(pr), 3) if pr else None,
                "ref_hs_vs_meas_mae_cm": round(float(np.mean([abs(x["hs_ref"] - x["hs_meas"]) for x in rs])), 1)}
    from collections import Counter
    conf = Counter(f"{x['class_ref']}>{x['class_grid']}" for x in rows)
    return {"rows": len(rows), "all": block(rows),
            "holdout": block([x for x in rows if x["holdout"]]),
            "confusion": dict(conf.most_common(12))}


# ---------------------------------------------------------------- history
def load_hist(state_dir, season):
    f = Path(state_dir) / HIST_FILE if state_dir else None
    if f is None or not f.exists():
        return {"season": season, "rows": []}
    try:
        h = json.loads(f.read_text())
    except Exception:
        return {"season": season, "rows": []}
    return h if h.get("season") == season else {"season": season, "rows": []}


def update_hist(h, rows):
    seen = {(r["code"], r["t"]) for r in h["rows"]}
    new = [r for r in rows if (r["code"], r["t"]) not in seen]
    h["rows"] = (h["rows"] + new)[-HIST_MAX:]
    return len(new)


def save_hist(path: Path, h):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(h))
    return path


def cycle(state_dir, wps, runs, results, layer_ts, mets, season, now=None):
    """Station runs + comparison + history. Returns (rows, summary, files to
    carry in the new state)."""
    st_res, new_state, run_summ = run(state_dir, now=now)
    rows, summ = compare(st_res, wps, runs, results, layer_ts, mets)
    summ["runs"] = run_summ
    work = config.WORK_DIR / "station_state"
    files = [save_state(work / STATE_FILE, new_state)]
    h = load_hist(state_dir, season)
    summ["history_added"] = update_hist(h, rows)
    summ["history_rows"] = len(h["rows"])
    files.append(save_hist(work / HIST_FILE, h))
    from . import imis_archive
    if imis_archive.ENABLED:
        try:
            a = imis_archive.load(state_dir, season)
            summ["archive_added"] = imis_archive.update(a, LAST_SERIES, LAST_STATIONS)
            summ["archive_stations"] = len(a["stations"])
            files.append(imis_archive.save(work / imis_archive.FILE, a))
        except Exception as e:                          # noqa: BLE001
            print(f"  imis archive: {type(e).__name__}: {e}")
            old = Path(state_dir) / imis_archive.FILE if state_dir else None
            if old is not None and old.exists():
                files.append(old)
    return rows, summ, files
