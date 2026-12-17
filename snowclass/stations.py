"""Gemessenes Wetter fuer die Vergangenheit: SwissMetNet (MeteoSwiss OGD).

Stuendliche Werte (Zeitstempel = ENDE der Stunde, UTC) aus
``ogd-smn_<abbr>_h_recent.csv`` (Jahresbeginn bis gestern) und ``_h_now.csv``
(heute). Quelle: MeteoSwiss, Open Government Data.

Auf die Zellen gebracht wird nach Rollen, nicht nach Distanz -- die naechste
Station (Talboden) sagt wenig ueber einen Grat:

    Temperatur, Feuchte   Hoehenprofil aus allen Stationen, pro Stunde,
                          linear in der Hoehe (faengt Inversionen ein),
                          ausserhalb mit Standardgradient
    Niederschlag          naechste Niederschlagsstation(en), + Hoehenzuschlag
    Wind                  Bergstationen, linear in der Hoehe
    Strahlung             Mittel der Strahlungsstationen, Direkt/Diffus
                          ueber den Klarheitsindex (Erbs 1982)
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from .solar import sun_position

URL = "https://data.geo.admin.ch/ch.meteoschweiz.ogd-smn/{a}/ogd-smn_{a}_h_{kind}.csv"
META = "https://data.geo.admin.ch/ch.meteoschweiz.ogd-smn/ogd-smn_meta_stations.csv"
COLS = {"T": "tre200h0", "RH": "ure200h0", "P": "rre150h0", "wind": "fkl010h0",
        "wdir": "dkl010h0", "sw": "gre000h0"}


@dataclass
class StationSeries:
    abbr: str
    elev: float
    east: float
    north: float
    data: dict          # var -> {datetime: value}


def _get(url: str, cache: Path, max_age_h: float) -> str:
    import requests
    if cache.exists() and (datetime.now().timestamp() - cache.stat().st_mtime) < max_age_h * 3600:
        return cache.read_text(encoding="latin-1")
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(r.content)
    return r.content.decode("latin-1")


def load_stations(abbrs: list[str], cache_dir: Path) -> list[StationSeries]:
    cache_dir = Path(cache_dir) / "smn"
    meta = {r["station_abbr"]: r for r in csv.DictReader(
        io.StringIO(_get(META, cache_dir / "meta.csv", 24 * 7)), delimiter=";")}
    out = []
    for a in abbrs:
        m = meta[a.upper()]
        data = {k: {} for k in COLS}
        for kind, age in (("recent", 6), ("now", 0.5)):
            txt = _get(URL.format(a=a.lower(), kind=kind), cache_dir / f"{a.lower()}_{kind}.csv", age)
            for r in csv.DictReader(io.StringIO(txt), delimiter=";"):
                try:
                    t = datetime.strptime(r["reference_timestamp"], "%d.%m.%Y %H:%M").replace(tzinfo=timezone.utc)
                except (KeyError, ValueError):
                    continue
                for k, c in COLS.items():
                    v = (r.get(c) or "").strip()
                    if v:
                        data[k][t] = float(v)
        out.append(StationSeries(abbr=a.upper(), elev=float(m["station_height_masl"]),
                                 east=float(m["station_coordinates_lv95_east"]),
                                 north=float(m["station_coordinates_lv95_north"]), data=data))
    return out


def _series(st: StationSeries, var: str, times: list[datetime]) -> np.ndarray:
    d = st.data[var]
    x = np.array([d.get(t, np.nan) for t in times], dtype=np.float32)
    ok = ~np.isnan(x)
    if ok.sum() == 0:
        return x
    if var == "P":                       # fehlender Niederschlag = 0, nicht interpolieren
        x[~ok] = 0.0
    elif not ok.all():
        x[~ok] = np.interp(np.flatnonzero(~ok), np.flatnonzero(ok), x[ok])
    return x


class StationDownscaler:
    """Gleiche Schnittstelle wie weather.Downscaler: .times, .hour(h)."""

    def __init__(self, stations: list[StationSeries], terrain, roles: dict, params: dict,
                 start: datetime):
        last = min(max(st.data["T"]) for st in stations if st.data["T"])
        n = int((last - start).total_seconds() // 3600)
        self.times = [start + timedelta(hours=k + 1) for k in range(n)]
        self.last = self.times[-1]
        self.source = "MeteoSwiss SMN " + ",".join(st.abbr for st in stations)
        self.lapse = params["lapse_rate"]
        self.pgrad = params.get("precip_gradient_per_100m", 0.06)
        self.pcap = params.get("precip_factor_max", 2.0)
        self.z = terrain.elev.ravel()
        self.lat0, self.lon0 = float(terrain.lat.mean()), float(terrain.lon.mean())
        by = {st.abbr: st for st in stations}

        def stack(role, var):
            ss = [by[a.upper()] for a in roles[role] if any(by[a.upper()].data[var].values())]
            ss.sort(key=lambda s: s.elev)
            return np.array([s.elev for s in ss]), np.stack([_series(s, var, self.times) for s in ss])

        self.zT, self.T = stack("temperature", "T")
        self.zRH, self.RH = stack("temperature", "RH")
        zP, P = stack("precipitation", "P")
        self.P, self.zP = P.mean(axis=0), float(zP.mean())
        self.zW, self.W = stack("wind", "wind")
        _, D = stack("wind", "wdir")
        rad = np.radians(D)
        self.U, self.V = -self.W * np.sin(rad), -self.W * np.cos(rad)
        _, SW = stack("radiation", "sw")
        self.SW = np.clip(SW.mean(axis=0), 0, None)
        pf = 1 + self.pgrad * (self.z - self.zP) / 100.0
        self.pfac = np.clip(pf, 1.0, self.pcap).astype(np.float32)

    def _profile(self, zs, vals):
        """lineare Interpolation in der Hoehe, ausserhalb Standardgradient."""
        v = np.interp(self.z, zs, vals)
        v = np.where(self.z > zs[-1], vals[-1] + self.lapse * (self.z - zs[-1]), v)
        v = np.where(self.z < zs[0], vals[0] + self.lapse * (self.z - zs[0]), v)
        return v

    def hour(self, h: int) -> dict:
        t = self.times[h]
        T = self._profile(self.zT, self.T[:, h])
        RH = np.clip(np.interp(self.z, self.zRH, self.RH[:, h]), 5, 100)
        U = np.interp(self.z, self.zW, self.U[:, h])
        V = np.interp(self.z, self.zW, self.V[:, h])
        wind = np.interp(self.z, self.zW, self.W[:, h])
        # Strahlung: Direkt/Diffus ueber den Klarheitsindex
        zen, _ = sun_position(t - timedelta(minutes=30), self.lat0, self.lon0)
        cz = np.cos(np.radians(zen))
        g = float(self.SW[h])
        if cz > 0.05 and g > 5:
            doy = t.timetuple().tm_yday
            g0 = 1361 * (1 + 0.033 * np.cos(2 * np.pi * doy / 365)) * cz
            kt = min(g / g0, 1.0)
            kd = (1 - 0.09 * kt if kt <= 0.22 else
                  0.9511 - 0.1604 * kt + 4.388 * kt ** 2 - 16.638 * kt ** 3 + 12.336 * kt ** 4
                  if kt <= 0.8 else 0.165)
            cloud = float(np.clip((0.75 - kt) / 0.55, 0, 1))
        else:
            kd, cloud = 1.0, self._night_cloud(h, RH)
        n = self.z.size
        return {"T": T, "RH": RH, "P": self.P[h] * self.pfac, "wind": wind,
                "wdir": (np.degrees(np.arctan2(-U, -V)) + 360) % 360,
                "sw": np.full(n, g), "dir": np.full(n, g * (1 - kd)), "dif": np.full(n, g * kd),
                "cloud": cloud if np.ndim(cloud) else np.full(n, cloud),
                "dz_wind": np.zeros(n, np.float32)}

    def _night_cloud(self, h, RH):
        """Nachts keine Strahlung: Bewoelkung aus Niederschlag/Feuchte schaetzen."""
        if self.P[max(0, h - 3):h + 1].sum() > 0.1:
            return 1.0
        return np.clip((RH - 70) / 25, 0, 1)
