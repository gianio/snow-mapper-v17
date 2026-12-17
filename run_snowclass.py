#!/usr/bin/env python3
"""Schneeklassen-Karte fuer einen Ausschnitt rechnen.

    python run_snowclass.py                         # Grüsch, 50 m, 7 Tage zurueck, 5 vor
    python run_snowclass.py --past 14 --forecast 5
    python run_snowclass.py --weather openmeteo     # nur Open-Meteo (Analyse + Prognose)
    python run_snowclass.py --offline               # synthetisches Wetter, kein Netz noetig

Wetter (Standard --weather auto): Vergangenheit GEMESSEN an SwissMetNet-
Stationen (MeteoSwiss OGD) ab Saisonbeginn, ab der letzten Messstunde die
Prognose von Open-Meteo. Ist Open-Meteo nicht erreichbar, endet die Karte
bei der letzten Messung.

Ausgabe: outputs/snowclass/<region>/  (manifest.json, layers/, preview.html)
"""
from __future__ import annotations

import argparse
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from snowclass import classes as C
from snowclass.config import load_params, load_region
from snowclass.export import write_all
from snowclass.simulate import pick_probes, run
from snowclass.terrain import build_terrain
from snowclass.stations import StationDownscaler, load_stations
from snowclass.weather import (Composite, Downscaler, fetch_open_meteo, synthetic_weather,
                               weather_points)

VERSION = "0.1.0"
ZRH = ZoneInfo("Europe/Zurich")
ROOT = Path(__file__).resolve().parent

NAMED = {"gruesch": {"Grüsch Dorf": (2767926, 1205543)}}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--region", default="gruesch")
    ap.add_argument("--past", type=int, default=7, help="Tage zurueck auf der Karte")
    ap.add_argument("--forecast", type=int, default=5, help="Tage Prognose")
    ap.add_argument("--season-start", default=None,
                    help="Beginn des Saisonaufbaus (YYYY-MM-DD), Standard 1. Oktober")
    ap.add_argument("--weather", choices=["auto", "smn", "openmeteo", "synthetic"], default="auto")
    ap.add_argument("--model", default="best_match", help="Open-Meteo-Modell")
    ap.add_argument("--offline", action="store_true", help="= --weather synthetic, DEM aus Cache")
    ap.add_argument("--out", default=str(ROOT / "outputs" / "snowclass"))
    ap.add_argument("--cache", default=str(ROOT / "data" / "snowclass_cache"))
    a = ap.parse_args()

    t0 = time.time()
    params = load_params()
    region = load_region(a.region)
    print(f"Ausschnitt {region.name}: {region.shape[1]} x {region.shape[0]} Zellen à {region.res:.0f} m")

    terrain = build_terrain(region, Path(a.cache), offline=a.offline)
    print(f"Gelaende: {terrain.elev.min():.0f}-{terrain.elev.max():.0f} m  ({time.time()-t0:.0f} s)")

    pe = params["engine"]
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    if a.season_start:
        season = datetime.fromisoformat(a.season_start).replace(tzinfo=timezone.utc)
    else:
        y = now.year if now.month >= 10 else now.year - 1
        season = datetime(y, 10, 1, tzinfo=timezone.utc)
    mode = "synthetic" if a.offline else a.weather
    lat, lon = weather_points(terrain, region.weather_grid)
    forecast = None
    if mode in ("auto", "openmeteo"):
        past_days = 92 if mode == "openmeteo" else 1
        try:
            pw = fetch_open_meteo(lat, lon, past_days, a.forecast + 1, a.model, Path(a.cache))
            forecast = Downscaler(pw, terrain, pe["lapse_rate"])
        except Exception as e:                                      # noqa: BLE001
            if mode == "openmeteo":
                raise
            print(f"  ! Prognose nicht verfuegbar ({e}) -- Karte endet bei der letzten Messung")
    if mode == "synthetic":
        days = (now - season).days + a.forecast + 1
        source = Downscaler(synthetic_weather(lat, lon, season, days * 24), terrain, pe["lapse_rate"])
    elif mode == "openmeteo":
        source = forecast
    else:
        sts = load_stations(sorted({s for v in region.stations.values() for s in v}), Path(a.cache))
        past = StationDownscaler(sts, terrain, region.stations, pe, season)
        source = Composite(past, forecast) if mode == "auto" else past
        print(f"Messungen bis {past.last:%Y-%m-%d %H:%M} UTC")
    print(f"Wetter: {source.source}, {source.times[0]:%Y-%m-%d} bis {source.times[-1]:%Y-%m-%d %H} UTC")

    today = now.astimezone(ZRH).date()
    hours = params["output"]["local_hours"]
    frame_times = set()
    for d in range(-a.past, a.forecast):
        day = today + timedelta(days=d)
        for hh in hours:
            t = datetime(day.year, day.month, day.day, hh, tzinfo=ZRH).astimezone(timezone.utc)
            if source.times[0] < t <= source.times[-1]:
                frame_times.add(t)

    probes = pick_probes(terrain, NAMED.get(region.key))
    frames = run(terrain, source, params, frame_times, probes)
    print(f"{len(frames)} Kartenzeitpunkte gerechnet  ({time.time()-t0:.0f} s)")

    out = Path(a.out) / region.key
    preview = write_all(terrain, frames, out, {
        "version": VERSION, "now_utc": getattr(source, "last_measured", now),
        "weather_source": source.source})

    last_past = [f for f in frames if f.time <= now][-1:] or frames[:1]
    if last_past:
        fr = last_past[0]
        v = fr.cls[fr.cls != C.NODATA]
        print(f"Verteilung {fr.time.astimezone(ZRH):%d.%m. %H:%M}: " + ", ".join(
            f"{C.CLASSES[i][1]} {100 * (v == i).mean():.0f}%" for i in range(len(C.CLASSES))
            if (v == i).any()))
    print(f"Fertig in {time.time()-t0:.0f} s -> {preview}")


if __name__ == "__main__":
    main()
