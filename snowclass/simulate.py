"""Laeuft die Engine durch alle Stunden und haelt die Kartenzeitpunkte fest."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import numpy as np

from . import rulebook
from .engine import CellForcing, SurfaceState, ramp, step
from .solar import slope_irradiance, sun_position
from .terrain import WIND_DIRS


@dataclass
class Frame:
    time: datetime              # UTC
    cls: np.ndarray             # (ny, nx) uint8
    conf: np.ndarray            # (ny, nx) float32
    second: np.ndarray          # (ny, nx) uint8
    rule: np.ndarray            # (ny, nx) uint8, Regel-ID der Begruendung
    probes: dict                # name -> explain()


def terrain_forms(terrain, pt: dict) -> dict:
    """Rinne/Mulde und Kamm/Rippe als 0..1, Rauigkeit in m (flach)."""
    gully = np.maximum(ramp(-terrain.tpi_s, *pt["gully_tpi_s"]),
                       0.8 * ramp(-terrain.tpi_l, *pt["bowl_tpi_l"]))
    ridge = np.maximum(ramp(terrain.tpi_s, *pt["ridge_tpi_s"]),
                       ramp(terrain.tpi_l, *pt["ridge_tpi_l"]))
    return {"gully": gully.ravel().astype(np.float32), "ridge": ridge.ravel().astype(np.float32),
            "rough": terrain.rough.ravel().astype(np.float32)}


def run(terrain, source, params: dict, frame_times: set[datetime],
        probes: dict[str, int] | None = None, start: datetime | None = None,
        progress: bool = True) -> list[Frame]:
    pe, pr, pt = params["engine"], params["rules"], params["terrain"]
    ny, nx = terrain.shape
    n = ny * nx
    state = SurfaceState.empty(n)
    slope, aspect = terrain.slope.ravel(), terrain.aspect.ravel()
    horizon = terrain.horizon.reshape(terrain.horizon.shape[0], -1)
    svf = terrain.svf.ravel()
    z = terrain.elev.ravel()
    forms = terrain_forms(terrain, pt)
    # Exposition je Windrichtung: Winstral 300 m + 100 m, Kamm +, Rinne/Mulde -
    sx = 0.5 * terrain.sx.reshape(WIND_DIRS, -1) + 0.5 * terrain.sx_near.reshape(WIND_DIRS, -1)
    expo_dir = np.clip(-sx / pt["sx_scale"], -1, 1) + 0.35 * forms["ridge"] - 0.35 * forms["gully"]
    expo_dir = np.clip(expo_dir, -1, 1).astype(np.float32)
    cells = np.arange(n)
    valid = slope <= pe["max_slope_snow"]
    lat0, lon0 = float(terrain.lat.mean()), float(terrain.lon.mean())

    frames: list[Frame] = []
    T = len(source.times)
    for h, t in enumerate(source.times):
        if start is not None and t <= start:
            continue
        w = source.hour(h)
        zen, az = sun_position(t - timedelta(minutes=30), lat0, lon0)
        G = slope_irradiance(w["dir"], w["dif"], zen, az, slope, aspect, horizon, svf)
        k = np.round(w["wdir"] / (360.0 / WIND_DIRS)).astype(int) % WIND_DIRS
        f = CellForcing(T=w["T"], RH=w["RH"], P=w["P"], wind=w["wind"], expo=expo_dir[k, cells],
                        dz_wind=w["dz_wind"], G=G, cloud=w["cloud"], svf=svf, z=z,
                        shelter=forms["gully"])
        step(state, f, pe)
        if t in frame_times:
            cls, conf, sec, rid, act = rulebook.evaluate(state, forms, pr, valid)
            frames.append(Frame(
                time=t, cls=cls.reshape(ny, nx), conf=conf.reshape(ny, nx),
                second=sec.reshape(ny, nx), rule=rid.reshape(ny, nx),
                probes={name: {**rulebook.explain(state, act, i), "class": int(cls[i]),
                               "rule": int(rid[i]), "conf": round(float(conf[i]), 2)}
                        for name, i in (probes or {}).items()}))
        if progress and h % 240 == 0:
            print(f"  {t:%Y-%m-%d %H} UTC  ({h}/{T})")
    return frames


def pick_probes(terrain, extra_lv95: dict[str, tuple[float, float]] | None = None) -> dict[str, int]:
    """Kontrollpunkte fuer die Tabelle: Nord-/Suedhang, Rinne, Kamm, Tal (+ benannte)."""
    ny, nx = terrain.shape
    z, sl, asp = terrain.elev.ravel(), terrain.slope.ravel(), terrain.aspect.ravel()
    tpi_s, tpi_l = terrain.tpi_s.ravel(), terrain.tpi_l.ravel()
    out: dict[str, int] = {}
    e0, n0, e1, n1 = terrain.region.bounds
    res = terrain.region.res
    for name, (E, N) in (extra_lv95 or {}).items():
        j, i = int((E - e0) // res), int((n1 - N) // res)
        if 0 <= i < ny and 0 <= j < nx:
            out[name] = i * nx + j
    band = (z > 1800) & (z < 2150) & (sl > 25) & (sl < 42)
    if band.any():
        idx = np.flatnonzero(band)
        d_n = np.minimum(asp, 360 - asp)[idx]
        d_s = np.abs(asp - 180)[idx]
        out["Nordhang ~2000 m"] = int(idx[np.argmin(d_n - 0.01 * sl[idx])])
        out["Südhang ~2000 m, steil"] = int(idx[np.argmin(d_s - 0.3 * np.clip(sl[idx] - 35, 0, None))])
        g = idx[np.argsort(tpi_s[idx])[:20]]
        out["Rinne ~2000 m"] = int(g[np.argmin(d_n[np.searchsorted(idx, g)])])
    ok = sl < 35
    ridge = np.flatnonzero(ok & (z > np.percentile(z, 95)))
    if ridge.size:
        out["Kamm (oben)"] = int(ridge[np.argmax(tpi_l[ridge])])
    mid = (z > 1400) & (z < 1600) & (sl < 15)
    if mid.any():
        out["Flach ~1500 m"] = int(np.flatnonzero(mid)[0])
    return out
