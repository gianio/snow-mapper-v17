"""Gelaende fuer den Ausschnitt: Hoehe, Neigung, Exposition, Horizont,
Himmelssicht und Windexposition (Winstral Sx) -- einmal pro Ausschnitt.

DEM: swissALTIRegio (swisstopo, 10 m, LV95) als Cloud-Optimized GeoTIFF,
auf die Zielaufloesung gemittelt. Der Ausschnitt wird mit Rand gelesen,
damit Horizont und Windexposition auch am Kartenrand stimmen.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .config import Region

DEM_URL = ("/vsicurl/https://data.geo.admin.ch/ch.swisstopo.swissaltiregio/"
           "swissaltiregio/swissaltiregio_2056_5728.tif")

N_AZ = 24              # Horizont in 15-Grad-Schritten
WIND_DIRS = 8          # Windexposition fuer 8 Richtungen
SX_DIST_M = 300.0      # Winstral: Suchdistanz luvseitig
SX_NEAR_M = 100.0      # kleinraeumig: Rinnen, Gelaendekanten


@dataclass
class Terrain:
    region: Region
    elev: np.ndarray        # (ny, nx) m, Zeile 0 = Norden
    slope: np.ndarray       # Grad
    aspect: np.ndarray      # Grad, 0 = N, im Uhrzeigersinn
    horizon: np.ndarray     # (N_AZ, ny, nx) Horizontwinkel in Grad
    svf: np.ndarray         # Himmelssicht 0..1
    sx: np.ndarray          # (WIND_DIRS, ny, nx) Grad; >0 geschuetzt (Lee), <0 exponiert (300 m)
    sx_near: np.ndarray     # (WIND_DIRS, ny, nx) dasselbe auf 100 m: Rinnen, Wechten, Kanten
    tpi_s: np.ndarray       # m, r = 100 m: Rinne/Mulde < 0, Rippe/Kuppe > 0
    tpi_l: np.ndarray       # m, r = 500 m: Kamm/Gipfel > 0, Kessel/Tal < 0
    rough: np.ndarray       # m, Rauigkeit in der Zelle (Restschwankung des 10-m-DEM)
    lat: np.ndarray         # WGS84 Zellmitte
    lon: np.ndarray
    transform: object       # rasterio Affine (LV95) des Ausschnitts

    @property
    def shape(self):
        return self.elev.shape


def _read_dem(region: Region, cache_dir: Path) -> np.ndarray:
    e0, n0, e1, n1 = region.bounds
    b = region.horizon_buffer_m
    big = (e0 - b, n0 - b, e1 + b, n1 + b)
    ny = int(round((big[3] - big[1]) / region.res))
    nx = int(round((big[2] - big[0]) / region.res))
    cache = cache_dir / f"dem_{region.key}_{int(region.res)}m_b{int(b)}.npy"
    if cache.exists():
        return np.load(cache)
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.windows import from_bounds
    with rasterio.open(DEM_URL) as src:
        win = from_bounds(*big, transform=src.transform)
        dem = src.read(1, window=win, out_shape=(ny, nx),
                       resampling=Resampling.average).astype(np.float32)
    cache_dir.mkdir(parents=True, exist_ok=True)
    np.save(cache, dem)
    return dem


def _roughness(region: Region, cache_dir: Path) -> np.ndarray:
    """Rauigkeit pro Zelle: Standardabweichung des 10-m-DEM um die in der Zelle
    eingepasste Ebene. Wiese ~0.1-0.3 m, Blockgelaende/Fels 1-3 m. Bestimmt,
    wie viel Schnee es braucht, bis Steine und Buckel zugedeckt sind."""
    cache = cache_dir / f"rough_{region.key}_{int(region.res)}m.npy"
    if cache.exists():
        return np.load(cache)
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.windows import from_bounds
    ny, nx = region.shape
    k = max(1, int(round(region.res / 10.0)))
    with rasterio.open(DEM_URL) as src:
        win = from_bounds(*region.bounds, transform=src.transform)
        z = src.read(1, window=win, out_shape=(ny * k, nx * k),
                     resampling=Resampling.bilinear).astype(np.float64)
    b = z.reshape(ny, k, nx, k).transpose(0, 2, 1, 3)          # (ny, nx, k, k)
    off = np.arange(k) - (k - 1) / 2
    X, Y = np.meshgrid(off, off)
    m = b.mean(axis=(2, 3), keepdims=True)
    bx = (b * X).sum(axis=(2, 3), keepdims=True) / (X ** 2).sum()
    by = (b * Y).sum(axis=(2, 3), keepdims=True) / (Y ** 2).sum()
    res = b - m - bx * X - by * Y
    rough = res.std(axis=(2, 3)).astype(np.float32)
    cache_dir.mkdir(parents=True, exist_ok=True)
    np.save(cache, rough)
    return rough


def synthetic_dem(region: Region) -> np.ndarray:
    """Prozedurales Tal mit Bergflanken -- nur fuer --offline ohne Cache."""
    e0, n0, e1, n1 = region.bounds
    b = region.horizon_buffer_m
    ny = int(round((n1 - n0 + 2 * b) / region.res))
    nx = int(round((e1 - e0 + 2 * b) / region.res))
    y, x = np.mgrid[0:ny, 0:nx].astype(np.float32)
    y /= ny
    x /= nx
    valley = 600 + 2200 * np.abs(y - 0.45) ** 1.2 * 2
    ridges = 250 * np.sin(x * 14) * np.cos(y * 9) + 120 * np.sin(x * 37 + y * 23)
    return np.clip(valley + ridges, 450, 3000).astype(np.float32)


def _shift_max_angle(z: np.ndarray, inner: tuple[slice, slice], az_deg: float,
                     dists: np.ndarray, res: float, init: float) -> np.ndarray:
    """Max. Hoehenwinkel (Grad) vom Zellpunkt in Richtung az bis max(dists)."""
    s_y, s_x = inner
    zc = z[s_y, s_x]
    a = np.radians(az_deg)
    out = np.full(zc.shape, init, dtype=np.float32)
    for d in dists:
        di = int(round(-np.cos(a) * d / res))      # Norden = Zeile nach oben
        dj = int(round(np.sin(a) * d / res))
        if di == 0 and dj == 0:
            continue
        zz = z[s_y.start + di:s_y.stop + di, s_x.start + dj:s_x.stop + dj]
        ang = np.degrees(np.arctan((zz - zc) / d))
        np.maximum(out, ang, out=out)
    return out


def build_terrain(region: Region, cache_dir: Path, offline: bool = False) -> Terrain:
    import rasterio.transform
    from pyproj import Transformer

    cache_dir = Path(cache_dir)
    cache = cache_dir / f"dem_{region.key}_{int(region.res)}m_b{int(region.horizon_buffer_m)}.npy"
    if offline and not cache.exists():
        z = synthetic_dem(region)
    else:
        z = _read_dem(region, cache_dir)

    res = region.res
    bc = int(round(region.horizon_buffer_m / res))
    ny, nx = region.shape
    inner = (slice(bc, bc + ny), slice(bc, bc + nx))

    # Neigung & Exposition (zentrale Differenzen, Zeile 0 = Norden)
    gy, gx = np.gradient(z, res)
    dz_de = gx
    dz_dn = -gy
    slope = np.degrees(np.arctan(np.hypot(dz_de, dz_dn)))
    aspect = (np.degrees(np.arctan2(-dz_de, -dz_dn)) + 360.0) % 360.0   # Hangrichtung (abwaerts)

    # Horizont: geometrische Distanzen bis zum Rand des Puffers
    max_d = region.horizon_buffer_m - res
    dists = np.unique(np.round(np.geomspace(res, max_d, 48) / res) * res)
    horizon = np.stack([_shift_max_angle(z, inner, k * 360.0 / N_AZ, dists, res, -90.0)
                        for k in range(N_AZ)])
    svf = np.mean(np.cos(np.radians(np.clip(horizon, 0, 90))) ** 2, axis=0)

    # Winstral Sx: max. Winkel zur Luvseite (Richtung, AUS der der Wind kommt)
    sx_d = np.arange(res, SX_DIST_M + res / 2, res)
    sx = np.stack([_shift_max_angle(z, inner, k * 360.0 / WIND_DIRS, sx_d, res, -90.0)
                   for k in range(WIND_DIRS)])
    sxn_d = np.arange(res, SX_NEAR_M + res / 2, res)
    sx_near = np.stack([_shift_max_angle(z, inner, k * 360.0 / WIND_DIRS, sxn_d, res, -90.0)
                        for k in range(WIND_DIRS)])

    # TPI klein (Rinne/Rippe) und gross (Kamm/Kessel)
    from scipy.ndimage import uniform_filter
    tpi_s = (z - uniform_filter(z, size=int(round(200 / res)) | 1, mode="nearest"))[inner]
    tpi_l = (z - uniform_filter(z, size=int(round(1000 / res)) | 1, mode="nearest"))[inner]

    if offline and not (cache_dir / f"rough_{region.key}_{int(region.res)}m.npy").exists():
        rough = np.full((ny, nx), 0.4, np.float32) + 0.03 * np.clip(slope[inner] - 30, 0, None)
    else:
        rough = _roughness(region, cache_dir)

    e0, n0, e1, n1 = region.bounds
    tr = rasterio.transform.from_origin(e0, n1, res, res)
    jj, ii = np.meshgrid(np.arange(nx), np.arange(ny))
    E = e0 + (jj + 0.5) * res
    N = n1 - (ii + 0.5) * res
    lon, lat = Transformer.from_crs(2056, 4326, always_xy=True).transform(E, N)

    return Terrain(region=region, elev=z[inner].astype(np.float32),
                   slope=slope[inner].astype(np.float32),
                   aspect=aspect[inner].astype(np.float32),
                   horizon=horizon.astype(np.float32), svf=svf.astype(np.float32),
                   sx=sx.astype(np.float32), sx_near=sx_near.astype(np.float32),
                   tpi_s=tpi_s.astype(np.float32), tpi_l=tpi_l.astype(np.float32),
                   rough=rough.astype(np.float32),
                   lat=np.asarray(lat, np.float64), lon=np.asarray(lon, np.float64),
                   transform=tr)
