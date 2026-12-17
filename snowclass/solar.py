"""Sonnenstand (NOAA-Naeherung, ~0.1 Grad) und Strahlung auf dem Hang."""
from __future__ import annotations

from datetime import datetime, timezone

import numpy as np


def sun_position(t_utc: datetime, lat: float, lon: float) -> tuple[float, float]:
    """(Zenitwinkel, Azimut) in Grad; Azimut 0 = N, im Uhrzeigersinn."""
    t = t_utc.astimezone(timezone.utc)
    doy = t.timetuple().tm_yday
    hour = t.hour + t.minute / 60 + t.second / 3600
    g = 2 * np.pi / 365.0 * (doy - 1 + (hour - 12) / 24)
    eqt = 229.18 * (0.000075 + 0.001868 * np.cos(g) - 0.032077 * np.sin(g)
                    - 0.014615 * np.cos(2 * g) - 0.040849 * np.sin(2 * g))
    decl = (0.006918 - 0.399912 * np.cos(g) + 0.070257 * np.sin(g)
            - 0.006758 * np.cos(2 * g) + 0.000907 * np.sin(2 * g)
            - 0.002697 * np.cos(3 * g) + 0.00148 * np.sin(3 * g))
    tst = hour * 60 + eqt + 4 * lon
    ha = np.radians(tst / 4 - 180)
    la = np.radians(lat)
    cz = np.sin(la) * np.sin(decl) + np.cos(la) * np.cos(decl) * np.cos(ha)
    zen = np.arccos(np.clip(cz, -1, 1))
    az = np.degrees(np.arctan2(np.sin(ha),
                               np.cos(ha) * np.sin(la) - np.tan(decl) * np.cos(la))) + 180
    return float(np.degrees(zen)), float(az % 360)


def slope_irradiance(direct_h, diffuse_h, zen_deg, az_deg, slope_deg, aspect_deg,
                     horizon, svf, albedo_ground=0.7):
    """Globalstrahlung auf dem geneigten, evtl. beschatteten Hang [W/m2].

    direct_h/diffuse_h: horizontale Komponenten (pro Zelle oder skalar).
    horizon: (N_AZ, ...) Horizontwinkel; Schatten, wenn Sonne darunter steht.
    """
    elev = 90.0 - zen_deg
    if elev <= 0.5:
        return diffuse_h * svf
    n_az = horizon.shape[0]
    pos = (az_deg % 360) / (360.0 / n_az)
    k0 = int(np.floor(pos)) % n_az
    k1 = (k0 + 1) % n_az
    w = pos - np.floor(pos)
    h = horizon[k0] * (1 - w) + horizon[k1] * w
    sunlit = elev > h
    z = np.radians(zen_deg)
    s = np.radians(slope_deg)
    cos_i = (np.cos(z) * np.cos(s)
             + np.sin(z) * np.sin(s) * np.cos(np.radians(az_deg - aspect_deg)))
    beam = direct_h / max(np.cos(z), 0.087) * np.clip(cos_i, 0, None) * sunlit
    refl = albedo_ground * (direct_h + diffuse_h) * (1 - svf)
    return beam + diffuse_h * svf + refl
