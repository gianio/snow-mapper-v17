"""Ausgabe: GeoTIFF (LV95), PNG-Overlays (WGS84), manifest.json, preview.html.

Pro Kartenzeitpunkt:
    class_<YYYY-MM-DD>_<HH>.tif   uint8 Klassen-ID, LV95, mit Farbtabelle (QGIS)
    class_<...>.png               RGBA-Overlay in WGS84 (Leaflet imageOverlay)
    data_<...>.png                R = Klasse | 2.Klasse<<3, G = Regel-ID, B = Konfidenz*255
manifest.json haelt Bounds, Zeitpunkte, Legende -- die App liest nur das.
"""
from __future__ import annotations

import base64
import io
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from PIL import Image

from . import classes as C
from .rulebook import rules_table

ZRH = ZoneInfo("Europe/Zurich")


def _warp_setup(terrain):
    from rasterio.warp import calculate_default_transform
    ny, nx = terrain.shape
    dst_tr, w, h = calculate_default_transform(
        "EPSG:2056", "EPSG:4326", nx, ny, *terrain.region.bounds)
    west, north = dst_tr.c, dst_tr.f
    east, south = west + w * dst_tr.a, north + h * dst_tr.e
    return dst_tr, w, h, (south, west, north, east)


def _warp(arr, terrain, dst, nodata):
    from rasterio.warp import Resampling, reproject
    dst_tr, w, h, _ = dst
    out = np.full((h, w), nodata, dtype=arr.dtype)
    reproject(arr, out, src_transform=terrain.transform, src_crs="EPSG:2056",
              dst_transform=dst_tr, dst_crs="EPSG:4326", resampling=Resampling.nearest,
              src_nodata=nodata, dst_nodata=nodata)
    return out


def _png(img: np.ndarray, mode: str) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(img, mode).save(buf, "PNG", optimize=True)
    return buf.getvalue()


def class_rgba(cls: np.ndarray) -> np.ndarray:
    lut = np.zeros((256, 4), np.uint8)
    for i, (_, _, _, rgb) in enumerate(C.CLASSES):
        lut[i] = (*rgb, 255)
    return lut[cls]


def write_all(terrain, frames, out_dir: Path, meta: dict) -> Path:
    import rasterio
    out_dir = Path(out_dir)
    (out_dir / "layers").mkdir(parents=True, exist_ok=True)
    dst = _warp_setup(terrain)
    south, west, north, east = dst[3]
    cmap = {i: (*rgb, 255) for i, (_, _, _, rgb) in enumerate(C.CLASSES)}
    cmap[C.NODATA] = (0, 0, 0, 0)
    ny, nx = terrain.shape

    entries, embedded = [], []
    for fr in frames:
        loc = fr.time.astimezone(ZRH)
        tag = f"{loc:%Y-%m-%d}_{loc:%H}"
        with rasterio.open(out_dir / "layers" / f"class_{tag}.tif", "w", driver="GTiff",
                           width=nx, height=ny, count=1, dtype="uint8", crs="EPSG:2056",
                           transform=terrain.transform, nodata=C.NODATA,
                           compress="deflate") as ds:
            ds.write(fr.cls, 1)
            ds.write_colormap(1, cmap)
        cls_w = _warp(fr.cls, terrain, dst, C.NODATA)
        packed = np.where(fr.cls == C.NODATA, C.NODATA,
                          (fr.cls & 7) | ((fr.second & 7) << 3)).astype(np.uint8)
        pk_w = _warp(packed, terrain, dst, C.NODATA)
        rule_w = _warp(fr.rule, terrain, dst, 0)
        conf_w = _warp((fr.conf * 255).astype(np.uint8), terrain, dst, 0)
        png_cls = _png(class_rgba(cls_w), "RGBA")
        png_dat = _png(np.dstack([pk_w, rule_w, conf_w]), "RGB")
        (out_dir / "layers" / f"class_{tag}.png").write_bytes(png_cls)
        (out_dir / "layers" / f"data_{tag}.png").write_bytes(png_dat)
        valid = fr.cls != C.NODATA
        share = {C.KEYS[i]: round(float((fr.cls[valid] == i).mean()), 4)
                 for i in range(len(C.CLASSES))}
        vr = fr.rule[valid]
        rule_share = {int(k): round(float((vr == k).mean()), 4) for k in np.unique(vr)}
        e = {"tag": tag, "rule_share": rule_share, "time_utc": fr.time.isoformat(), "local": loc.isoformat(),
             "kind": "forecast" if fr.time > meta["now_utc"] else "past",
             "file": f"layers/class_{tag}.png", "data": f"layers/data_{tag}.png",
             "geotiff": f"layers/class_{tag}.tif", "share": share, "probes": fr.probes}
        entries.append(e)
        embedded.append({**e, "img": base64.b64encode(png_cls).decode(),
                         "dat": base64.b64encode(png_dat).decode()})

    # statisches Gelaende fuer das Popup: R,G = Hoehe, B = Exposition(8)*32 + Neigung/2
    z = np.clip(terrain.elev, 0, 65535).astype(np.uint16)
    octant = (np.round(terrain.aspect / 45) % 8).astype(np.uint8)
    slope2 = np.clip(terrain.slope // 2, 0, 31).astype(np.uint8)
    terr = np.dstack([(z >> 8).astype(np.uint8), (z & 255).astype(np.uint8),
                      (octant * 32 + slope2).astype(np.uint8)])
    terr_w = np.dstack([_warp(terr[..., k], terrain, dst, 0) for k in range(3)])
    png_terr = _png(terr_w, "RGB")
    (out_dir / "layers" / "terrain.png").write_bytes(png_terr)

    manifest = {
        "engine": "snowclass", "version": meta["version"], "region": terrain.region.key,
        "region_name": terrain.region.name, "res_m": terrain.region.res,
        "bounds_lv95": list(terrain.region.bounds),
        "bounds_wgs84": [[south, west], [north, east]],
        "created_utc": meta["now_utc"].isoformat(), "weather": meta["weather_source"],
        "legend": C.legend(), "rules": rules_table(), "nodata": C.NODATA, "frames": entries,
        "notes": "class_*.png: Farbe der Klasse. data_*.png: R = Klasse | 2.Klasse<<3 "
                 "(255 = keine Aussage), G = Regel-ID (rules), B = Konfidenz*255. "
                 "'past' = aus Messungen rekonstruiert, 'forecast' = Prognose.",
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1))

    html = (Path(__file__).parent / "preview_template.html").read_text(encoding="utf-8")
    payload = {**{k: v for k, v in manifest.items() if k != "frames"},
               "frames": embedded, "terrain": base64.b64encode(png_terr).decode()}
    html = html.replace("/*__DATA__*/null", json.dumps(payload, ensure_ascii=False))
    (out_dir / "preview.html").write_text(html, encoding="utf-8")
    return out_dir / "preview.html"
