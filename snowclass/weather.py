"""Stuendliches Wetter fuer den Ausschnitt.

Quelle: Open-Meteo (Forecast-API mit past_days -> Analyse/Kurzfrist der
Vergangenheit, danach Prognose). Ein Request fuer alle Wetterpunkte, Antwort
im Cache, damit ein zweiter Lauf am selben Tag nichts abruft. --offline:
synthetisches Wetter (Schneefall, Wind, Sonnentage), um die Engine ohne Netz
durchzuspielen.

Pro Stunde wird das Wetter auf jede Zelle gebracht: inverse Distanzgewichtung
der Punkte, Temperatur ueber den Hoehengradienten auf die Zellhoehe.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

URL = "https://api.open-meteo.com/v1/forecast"
VARS = ["temperature_2m", "relative_humidity_2m", "precipitation", "wind_speed_10m",
        "wind_direction_10m", "shortwave_radiation", "direct_radiation",
        "diffuse_radiation", "cloud_cover"]


@dataclass
class PointWeather:
    lat: np.ndarray         # (P,)
    lon: np.ndarray
    elev: np.ndarray        # Modell-/Punkthoehe m
    times: list[datetime]   # UTC, Ende der Stunde (Open-Meteo: Werte der Vorstunde)
    data: dict              # var -> (P, T)
    source: str


def weather_points(terrain, n: int) -> tuple[np.ndarray, np.ndarray]:
    ny, nx = terrain.shape
    ii = np.linspace(ny / (2 * n), ny - ny / (2 * n), n).astype(int)
    jj = np.linspace(nx / (2 * n), nx - nx / (2 * n), n).astype(int)
    I, J = np.meshgrid(ii, jj, indexing="ij")
    return terrain.lat[I, J].ravel(), terrain.lon[I, J].ravel()


def fetch_open_meteo(lat, lon, past_days: int, forecast_days: int, model: str,
                     cache_dir: Path) -> PointWeather:
    params = {
        "latitude": ",".join(f"{v:.4f}" for v in lat),
        "longitude": ",".join(f"{v:.4f}" for v in lon),
        "hourly": ",".join(VARS), "past_days": past_days,
        "forecast_days": forecast_days, "timezone": "GMT",
        "wind_speed_unit": "ms", "models": model,
    }
    day = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")
    key = hashlib.sha1(json.dumps(params, sort_keys=True).encode()).hexdigest()[:12]
    cache = Path(cache_dir) / f"om_{day}_{key}.json"
    if cache.exists():
        js = json.loads(cache.read_text())
    else:
        import requests
        js, wait = None, 10
        for attempt in range(4):
            try:
                r = requests.get(URL, params=params, timeout=120)
            except requests.ConnectionError as e:
                print(f"  Open-Meteo: {e.__class__.__name__}, neuer Versuch in {wait} s")
                time.sleep(wait)
                wait = min(wait * 2, 120)
                continue
            if r.status_code == 429 and "Daily" in r.text:
                raise RuntimeError("Open-Meteo: Tageslimit erreicht (429)")
            if r.status_code == 429:
                print(f"  Open-Meteo: 429, neuer Versuch in {wait} s")
                time.sleep(wait)
                wait = min(wait * 2, 120)
                continue
            r.raise_for_status()
            js = r.json()
            break
        if js is None:
            raise RuntimeError("Open-Meteo nicht erreichbar (429/Verbindung)")
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(js))
    if isinstance(js, dict):
        js = [js]
    times = [datetime.fromisoformat(t).replace(tzinfo=timezone.utc)
             for t in js[0]["hourly"]["time"]]
    data = {}
    for v in VARS:
        arr = np.array([[np.nan if x is None else x for x in p["hourly"][v]] for p in js],
                       dtype=np.float32)
        # Luecken (z.B. letzte Prognosestunden) zeitlich auffuellen
        for row in arr:
            bad = np.isnan(row)
            if bad.all():
                row[:] = 0
            elif bad.any():
                row[bad] = np.interp(np.flatnonzero(bad), np.flatnonzero(~bad), row[~bad])
        data[v] = arr
    return PointWeather(lat=np.array([p["latitude"] for p in js]),
                        lon=np.array([p["longitude"] for p in js]),
                        elev=np.array([p["elevation"] for p in js], dtype=np.float32),
                        times=times, data=data, source=f"open-meteo:{model}")


def synthetic_weather(lat, lon, start: datetime, hours: int, seed: int = 7) -> PointWeather:
    """Plausibler Winterverlauf: Stoerungen mit Schnee und Wind, Hochdruck
    mit Sonne und Tagesgang, ein Foehn-/Regenereignis."""
    from .solar import sun_position
    rng = np.random.default_rng(seed)
    P = len(lat)
    times = [start + timedelta(hours=h + 1) for h in range(hours)]
    t = np.arange(hours)
    day = t / 24.0
    # Wetterlagen in Tagen: Stoerung (Schnee), Hochdruck, warm/Regen
    regime = np.zeros(hours, dtype=int)                       # 0 = Hochdruck
    for d0, d1, r in [(5, 8, 1), (15, 17, 1), (24, 25, 2), (31, 34, 1), (42, 44, 1),
                      (52, 53, 2), (60, 63, 1), (70, 72, 1), (78, 80, 1), (86, 88, 1),
                      (93, 95, 1)]:
        regime[(day >= d0) & (day < d1)] = r
    hod = np.array([tt.hour for tt in times])
    diurnal = -np.cos(2 * np.pi * (hod - 2) / 24)            # Max ~14 UTC
    trend = -2.0 - 4.0 * np.clip(day / 60, 0, 1) + 1.5 * np.sin(day / 9)
    T = trend + np.where(regime == 0, 4.5, 1.5) * diurnal
    T = T + np.where(regime == 1, -3.0, 0) + np.where(regime == 2, 6.0, 0)
    pr = np.where(regime == 1, rng.gamma(2.0, 0.9, hours), 0.0)
    pr += np.where(regime == 2, rng.gamma(2.0, 0.6, hours), 0.0)
    ws = np.where(regime == 1, 7 + 4 * rng.random(hours), 2.5 + 2 * rng.random(hours))
    ws = np.where(regime == 2, 9 + 3 * rng.random(hours), ws)
    wd = np.where(regime == 1, 290.0, np.where(regime == 2, 190.0, 30.0)) + rng.normal(0, 15, hours)
    cc = np.where(regime == 0, 10.0, 95.0)
    sw = np.zeros(hours)
    dirh = np.zeros(hours)
    for h, tt in enumerate(times):
        zen, _ = sun_position(tt - timedelta(minutes=30), float(lat.mean()), float(lon.mean()))
        cz = max(0.0, np.cos(np.radians(zen)))
        clear = 1100 * cz ** 1.15 * 0.75
        sw[h] = clear * (1 - 0.75 * cc[h] / 100)
        dirh[h] = sw[h] * (0.8 if cc[h] < 50 else 0.1)
    data = {
        "temperature_2m": np.tile(T, (P, 1)).astype(np.float32),
        "relative_humidity_2m": np.tile(np.where(regime > 0, 95.0, 60.0), (P, 1)).astype(np.float32),
        "precipitation": np.tile(pr, (P, 1)).astype(np.float32),
        "wind_speed_10m": np.tile(ws, (P, 1)).astype(np.float32),
        "wind_direction_10m": np.tile(wd % 360, (P, 1)).astype(np.float32),
        "shortwave_radiation": np.tile(sw, (P, 1)).astype(np.float32),
        "direct_radiation": np.tile(dirh, (P, 1)).astype(np.float32),
        "diffuse_radiation": np.tile(sw - dirh, (P, 1)).astype(np.float32),
        "cloud_cover": np.tile(cc, (P, 1)).astype(np.float32),
    }
    return PointWeather(lat=np.asarray(lat), lon=np.asarray(lon),
                        elev=np.full(P, 1500.0, np.float32), times=times, data=data,
                        source="synthetisch")


class Downscaler:
    """Bringt das Punktwetter einer Stunde auf alle Zellen."""

    def __init__(self, pw: PointWeather, terrain, lapse: float):
        self.pw = pw
        self.times = pw.times
        self.source = pw.source
        self.lapse = lapse
        lat, lon = terrain.lat.ravel(), terrain.lon.ravel()
        dy = (lat[:, None] - pw.lat[None, :]) * 111.2
        dx = (lon[:, None] - pw.lon[None, :]) * 111.2 * np.cos(np.radians(lat.mean()))
        d = np.hypot(dx, dy) + 0.3
        w = 1.0 / d ** 2
        self.w = (w / w.sum(axis=1, keepdims=True)).astype(np.float32)   # (C, P)
        self.dz = (terrain.elev.ravel()[:, None] - pw.elev[None, :]).astype(np.float32)
        self.z_w = (self.w * pw.elev[None, :]).sum(axis=1)
        self.dz_wind = (terrain.elev.ravel() - self.z_w).astype(np.float32)
        d = pw.data
        rad = np.radians(d["wind_direction_10m"])
        self.u = -d["wind_speed_10m"] * np.sin(rad)
        self.v = -d["wind_speed_10m"] * np.cos(rad)

    def hour(self, h: int) -> dict:
        d, w = self.pw.data, self.w
        T = ((d["temperature_2m"][:, h][None, :] + self.lapse * self.dz) * w).sum(axis=1)
        mix = lambda v: w @ d[v][:, h]            # noqa: E731
        u, v = w @ self.u[:, h], w @ self.v[:, h]
        speed_pts = w @ d["wind_speed_10m"][:, h]
        return {
            "T": T, "RH": mix("relative_humidity_2m"), "P": mix("precipitation"),
            "wind": speed_pts, "wdir": (np.degrees(np.arctan2(-u, -v)) + 360) % 360,
            "sw": mix("shortwave_radiation"), "dir": mix("direct_radiation"),
            "dif": mix("diffuse_radiation"), "cloud": mix("cloud_cover") / 100.0,
            "dz_wind": self.dz_wind,
        }


class Composite:
    """Gemessen bis zur letzten Messstunde, danach Prognose."""

    def __init__(self, past, future=None):
        self.parts = [(past, list(range(len(past.times))))]
        self.times = list(past.times)
        self.last_measured = past.times[-1]
        self.source = past.source
        if future is not None:
            idx = [k for k, t in enumerate(future.times) if t > self.last_measured]
            self.parts.append((future, idx))
            self.times += [future.times[k] for k in idx]
            self.source += " + Prognose " + future.source
        self._map = [(p, k) for p, ks in self.parts for k in ks]

    def hour(self, h: int) -> dict:
        p, k = self._map[h]
        return p.hour(k)
