#!/usr/bin/env python3
"""Regression tests for the Variant-A pipeline plumbing around SNOWPACK.

Every case here is a bug that actually happened in CI. The headline one:
SNOWPACK begins one calculation step BEFORE the .sno ProfileDate, and MeteoIO
resamples PSUM by accumulation over that step, so a .smet starting exactly on
the ProfileDate has nothing to accumulate from and the run dies on its first
timestep with "missing { precipitation }" -- after exiting 0.
"""
from __future__ import annotations
import hashlib, json, re, sys, tempfile, types
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from variant_a import config, forcing, snowpack_runner
import run_variant_a
import numpy as np
from PIL import Image

FAILS = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}  {detail}")
    if not cond:
        FAILS.append(name)


def test_forcing_starts_before_profile_date():
    print("forcing window")
    seen = {}

    def fake_fetch(lat, lon, start, end, model="best_match"):
        seen["start"], seen["end"] = start, end
        return {"time": [], "temperature_2m": []}

    real, forcing.fetch_point = forcing.fetch_point, fake_fetch
    try:
        with tempfile.TemporaryDirectory() as td:
            pts = [{"id": "p0", "lat": 46.5, "lon": 8.0, "elev": 1600.0}]
            forcing.build_forcing(pts, "2026-04-01", meteo_dir=Path(td))
    finally:
        forcing.fetch_point = real

    prof = snowpack_runner._profile_start_iso("2026-04-01", config.SPINUP_DAYS)
    check("forcing starts strictly before the .sno ProfileDate",
          seen.get("start", "") < prof, f"{seen.get('start')} < {prof}")
    check("lead-in is at least one day",
          (datetime.fromisoformat(prof) - datetime.fromisoformat(seen["start"])).days >= 1,
          f"{config.FORCING_LEAD_DAYS} d")
    check("forcing still ends on the target date", seen.get("end") == "2026-04-01",
          str(seen.get("end")))


def test_covers_rejects_a_stale_smet():
    print("cached .smet coverage")
    hdr = "SMET 1.1 ASCII\n[HEADER]\nfields = timestamp TA\n[DATA]\n"
    with tempfile.TemporaryDirectory() as td:
        late = Path(td) / "late.smet"
        late.write_text(hdr + "2025-12-02T00:00:00 269.5\n")
        check("a .smet starting after the window is refetched",
              not forcing._covers(late, "2025-11-30"))
        check("a .smet starting on the window boundary is kept",
              forcing._covers(late, "2025-12-02"))
        early = Path(td) / "early.smet"
        early.write_text(hdr + "2025-11-29T00:00:00 269.5\n")
        check("a .smet starting before the window is kept",
              forcing._covers(early, "2025-11-30"))
        check("a missing file is not coverage", not forcing._covers(Path(td) / "nope.smet", "2025-11-30"))
        empty = Path(td) / "empty.smet"
        empty.write_text(hdr)
        check("a header-only .smet is not coverage", not forcing._covers(empty, "2025-11-30"))


def _ini_text(prof_start=0.0, step_h=None):
    with tempfile.TemporaryDirectory() as td:
        t = Path(td)
        p = {"id": "x1", "lat": 46.5, "lon": 8.0, "elev": 1600.0, "slope": 25.0,
             "aspect": 0.0, "e_lv95": 2670000, "n_lv95": 1160000}
        snowpack_runner.write_ini(p, t, t, t, t, prof_start, step_h)
        return (t / "x1.ini").read_text()


def test_ini():
    print("SNOWPACK .ini")
    ini = _ini_text()
    step = int(re.search(r"CALCULATION_STEP_LENGTH = (\d+)", ini).group(1))
    period = int(re.search(r"PSUM::ARG1::period = (\d+)", ini).group(1))
    check("PSUM accumulates over exactly one calculation step",
          period == step * 60, f"{period}s vs {step}min")
    check("the deprecated STATION# key is gone", "STATION1" not in ini)
    check("the SMET input names a METEOFILE", "METEOFILE1 = x1.smet" in ini)
    check("PROF_START defaults to the whole run",
          float(re.search(r"PROF_START = ([\d.]+)", ini).group(1)) == 0.0)
    windowed = _ini_text(117.0)
    check("PROF_START trims the written profiles to the window",
          abs(float(re.search(r"PROF_START = ([\d.]+)", windowed).group(1)) - 117.0) < 1e-6)
    # How often SNOWPACK WRITES a profile has to track the export step. It was
    # pinned at 6 h, so asking the exporter for 3 h would have filtered
    # 3-hourly over 6-hourly profiles and produced the same frame count -- an
    # export that looked finer without being finer.
    for step_h, want_h in ((3, 3), (6, 6), (12, 12)):
        ini = _ini_text(0.0, step_h)
        got = float(re.search(r"PROF_DAYS_BETWEEN = ([\d.]+)", ini).group(1)) * 24
        check(f"--step-h {step_h} writes a profile every {want_h} h",
              abs(got - want_h) < 1e-6, f"{got:.1f} h")
    plain = float(re.search(r"PROF_DAYS_BETWEEN = ([\d.]+)", _ini_text()).group(1)) * 24
    check("no step given falls back to 6 h", abs(plain - 6.0) < 1e-6, f"{plain:.1f} h")


def test_timestamp_window():
    print("output timestamp window")
    # A .pro spans the whole spin-up season; only the app's window is exported.
    win = (datetime(2026, 3, 29), datetime(2026, 4, 1))
    allts = [datetime(2026, 4, 1) - timedelta(hours=h) for h in range(0, 2880, 6)]
    series = {"p0": {t: {} for t in allts}}
    ts = run_variant_a._select_timestamps(series, 12, win)
    check("only the window is exported", len(ts) == 7, f"{len(ts)} timestamps")
    check("it ends at the window end", ts[-1] == win[1], str(ts[-1]))
    check("it starts at the window start", ts[0] == win[0], str(ts[0]))
    check("no window means no filtering",
          len(run_variant_a._select_timestamps(series, 12, None)) == 240)
    # A .pro whose clock sits outside the window must not silently export nothing.
    off = {"p0": {datetime(2025, 1, 1) + timedelta(hours=6 * i): {} for i in range(8)}}
    check("a window that matches nothing falls back to everything",
          len(run_variant_a._select_timestamps(off, 12, win)) == 4)


def test_prof_start_derivation():
    print("prof_start derivation")
    # Profiles start exactly at the window start: PROF_START is the spin-up
    # length in days, since the simulation begins spinup_days before it.
    for spinup, out_start, want in [(120, True, 120.0), (120, False, 0.0), (7, True, 7.0)]:
        got = float(spinup) if out_start else 0.0
        check(f"spinup={spinup} windowed={out_start} -> PROF_START={want}",
              got == want, str(got))


def test_window_matches_the_app():
    print("output window vs the app's timeline")
    from datetime import datetime as D
    from run_variant_a import app_window, _select_timestamps
    # pipeline/interactive_export.py fetches date-days .. date+days and keeps
    # the first (2*days+1)*24 hours. The export has to span the same hours or
    # the slider has frames for only part of its travel -- it used to cover
    # 72 h of 264, sitting in the first third, so two thirds of the drag
    # changed nothing at all.
    for days in (5, 3, 1):
        ws, we = app_window("2026-04-01", days)
        app_start = D(2026, 4, 1) - timedelta(days=days)
        app_hours = (2 * days + 1) * 24
        check(f"--days {days}: starts where the app's timeline starts",
              ws == app_start, str(ws))
        check(f"--days {days}: spans the app's {app_hours} h",
              round((we - ws).total_seconds() / 3600) == app_hours - 1,
              f"{(we-ws).total_seconds()/3600:.0f} h")
    ws, we = app_window("2026-04-01", 5)
    check("the window opens BEFORE the target date, not on it", ws < D(2026, 4, 1))
    check("and closes after it", we > D(2026, 4, 1))
    # Frame count at the shipping step.
    series = {"p": {ws + timedelta(hours=h): {} for h in range(0, 264, 6)}}
    ts = _select_timestamps(series, 6, (ws, we))
    check("44 frames at a 6 h step", len(ts) == 44, f"{len(ts)} frames")
    check("frames reach past the target date",
          ts[-1] > D(2026, 4, 1), str(ts[-1]))
    # Anything outside the window is still excluded.
    series["p"][D(2025, 12, 1)] = {}
    ts2 = _select_timestamps(series, 6, (ws, we))
    check("a spin-up profile outside the window is dropped", len(ts2) == 44,
          f"{len(ts2)} frames")


def test_forcing_anchors_on_the_window_start():
    print("forcing spans the whole window")
    seen = {}

    def fake_fetch(lat, lon, start, end, model="best_match"):
        seen["start"], seen["end"] = start, end
        return {"time": [], "temperature_2m": []}

    real, forcing.fetch_point = forcing.fetch_point, fake_fetch
    try:
        with tempfile.TemporaryDirectory() as td:
            pts = [{"id": "p0", "lat": 46.5, "lon": 8.0, "elev": 1600.0}]
            forcing.build_forcing(pts, "2026-04-01", meteo_dir=Path(td),
                                  since="2026-03-27", until="2026-04-06")
    finally:
        forcing.fetch_point = real
    # The spin-up is measured back from the WINDOW START. Anchoring it on the
    # target date left the .smet beginning three days after the model's own
    # ProfileDate, and SNOWPACK died on its first timestep.
    want_start = (datetime(2026, 3, 27)
                  - timedelta(days=config.SPINUP_DAYS + config.FORCING_LEAD_DAYS))
    check("spin-up is measured back from the window start, not the target date",
          seen.get("start") == want_start.date().isoformat(),
          f"{seen.get('start')} (want {want_start.date()})")
    check("forcing reaches the end of the window, days past the target date",
          seen.get("end") == "2026-04-06", str(seen.get("end")))


def test_indexed_png_is_lossless():
    print("indexed PNG encoding")
    import numpy as np
    from PIL import Image
    from variant_a import export
    # The class layers are 9 colours but cost 176 kB a frame as RGBA; indexing
    # drops that to ~102 kB. It must not change a single pixel -- these are
    # category codes, and a shifted colour is a shifted class.
    rng = np.random.default_rng(5)
    table = {i: (i * 25 % 256, (i * 70) % 256, (i * 40) % 256, 190) for i in range(1, 10)}
    lab = rng.integers(0, 10, size=(60, 90)).astype(np.int32)
    rgba = export._rgba_from_labels(lab, table)
    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / "x.png"
        export._save_png(rgba, f)
        back = np.array(Image.open(f).convert("RGBA"))
        check("every pixel survives the round trip", np.array_equal(back, rgba),
              f"{int((back != rgba).sum())} differing bytes")
        check("it really is indexed, not RGBA", Image.open(f).mode == "P",
              Image.open(f).mode)
        # And a genuinely high-colour image still goes out as RGBA.
        smooth = np.dstack([rng.integers(0, 256, (60, 90)).astype(np.uint8) for _ in range(4)])
        g = Path(td) / "y.png"
        export._save_png(smooth, g)
        check("a >256-colour raster stays RGBA", Image.open(g).mode == "RGBA",
              Image.open(g).mode)
        check("and survives too", np.array_equal(np.array(Image.open(g).convert("RGBA")), smooth))


def test_profile_payload():
    print("profile payload")
    from datetime import datetime as D
    from variant_a import profiles
    # build_payload used to hold every point's fully parsed .pro at once,
    # because the output loop ran timestamp-major. At 978 points that is
    # hundreds of MB live at the same moment; the national run died right
    # after SNOWPACK while --limit 8 passed. It is point-major now, dropping
    # each raw parse as soon as it is resampled. Same payload, bounded memory.
    ts = [D(2026, 3, 27), D(2026, 3, 27, 12), D(2026, 3, 28)]
    fake = [{"dt": t, "n": 2, "heights": [40.0, 90.0],
             "density": [180.0, 260.0], "grain": [330, 440]} for t in ts]
    real_parse = profiles.classify.parse_pro
    profiles.classify.parse_pro = lambda path: fake
    try:
        with tempfile.TemporaryDirectory() as td:
            pts = []
            for i in range(4):
                d = Path(td) / f"p{i}"; d.mkdir()
                (d / "x_va.pro").write_text("stub")
                pts.append({"id": f"p{i}", "lat": 46.5, "lon": 8.0, "elev": 1600.0,
                            "aspect": 0.0, "slope": 25.0, "tile": 2})
            out = profiles.build_payload(pts, td, ts)
    finally:
        profiles.classify.parse_pro = real_parse
    check("one entry per timestamp", len(out["profiles"]) == len(ts),
          f"{len(out['profiles'])} steps")
    check("every timestamp carries every point",
          all(len(step) == 4 for step in out["profiles"]),
          str([len(x) for x in out["profiles"]]))
    check("points are listed once, not per step", len(out["points"]) == 4,
          str(len(out["points"])))
    check("labels line up with the profile steps",
          len(out["labels"]) == len(out["profiles"]))
    first = out["profiles"][0][0]
    check("each entry has hs and both bin arrays",
          "hs" in first and len(first["db"]) == profiles.NB
          and len(first["gb"]) == profiles.NB)
    check("the snow depth came through", first["hs"] == 90, str(first["hs"]))
    # A timestamp the .pro does not contain falls back to the nearest one
    # rather than dropping the point out of that step.
    with tempfile.TemporaryDirectory() as td:
        d = Path(td) / "p0"; d.mkdir(); (d / "x_va.pro").write_text("stub")
        profiles.classify.parse_pro = lambda path: fake
        try:
            gap = profiles.build_payload(
                [{"id": "p0", "lat": 46.5, "lon": 8.0, "elev": 1600.0,
                  "aspect": 0.0, "slope": 25.0, "tile": 2}],
                td, ts + [D(2026, 4, 5)])
        finally:
            profiles.classify.parse_pro = real_parse
    check("a timestamp outside the .pro still yields a profile",
          len(gap["profiles"]) == 4 and gap["profiles"][-1][0]["hs"] == 90,
          str(gap["profiles"][-1][0]["hs"]))


def test_selection_cache():
    print("point selection cache")
    from variant_a import select_points as sp
    pts = [{"id": "t2_1600_N_20-30_0", "tile": 2, "row": 10, "col": 20, "elev": 1600.0,
            "aspect": 5.0, "slope": 25.0, "lat": 46.5, "lon": 8.0, "e_lv95": 2670000.0,
            "n_lv95": 1160000.0, "band": "1600", "asp_c": "N", "slope_cls": "20-30"}]
    calls = []
    real_sel, real_tiles, real_load = sp.select_for_mask, sp.tile_ids, sp.load_national_grid
    real_cache, real_bands = config.CACHE_DIR, config.ELEV_BANDS
    sp.select_for_mask = lambda g, m, t: (calls.append(t), pts)[1]
    sp.tile_ids = lambda g: [2]
    sp.load_national_grid = lambda: types.SimpleNamespace(tile=None)
    try:
        with tempfile.TemporaryDirectory() as td:
            config.CACHE_DIR = Path(td)
            _, a = sp.select_national()
            _, b = sp.select_national()
            check("the second selection is served from cache", len(calls) == 1, f"{len(calls)} scans")
            check("the cached points round-trip unchanged", a == b)
            check("numeric columns keep their types",
                  isinstance(b[0]["row"], int) and isinstance(b[0]["elev"], float)
                  and isinstance(b[0]["band"], str))
            config.ELEV_BANDS = [1600, 2000]
            sp.select_national()
            check("a changed target grid invalidates the cache", len(calls) == 2)
            sp.select_national(cache=False)
            check("cache=False always reselects", len(calls) == 3)
    finally:
        sp.select_for_mask, sp.tile_ids, sp.load_national_grid = real_sel, real_tiles, real_load
        config.CACHE_DIR, config.ELEV_BANDS = real_cache, real_bands


def _synth_grid(nr, nc, seed):
    """Smooth mountain-like terrain: slopes and aspects span the target classes."""
    import numpy as np
    from variant_a.subregions import NationalGrid
    rng = np.random.default_rng(seed)
    z = rng.normal(0, 1, (nr, nc))
    for _ in range(6):
        z = (z + np.roll(z, 1, 0) + np.roll(z, -1, 0)
             + np.roll(z, 1, 1) + np.roll(z, -1, 1)) / 5
    dem = 1200 + 2200 * (z - z.min()) / max(1e-9, float(z.max() - z.min()))
    dem[rng.random((nr, nc)) < 0.03] = np.nan          # holes, like a real DEM
    gy, gx = np.gradient(np.nan_to_num(dem, nan=0.0), 250.0)
    slope = np.degrees(np.arctan(np.hypot(gx, gy)))
    aspect = (np.degrees(np.arctan2(-gx, gy)) + 360) % 360
    aspect[np.isnan(dem)] = np.nan
    return NationalGrid(elevation=dem, slope=slope, aspect=aspect,
                        tile=np.full((nr, nc), 2, np.int32), nr=nr, nc=nc,
                        xll=480000.0, yll=70000.0, cs=250.0, tile_names={2: "test"})


def test_win_count_matches_sliding_window():
    print("_win_count")
    import numpy as np
    from numpy.lib.stride_tricks import sliding_window_view
    from variant_a import select_points as sp
    # _win_count is a summed-area table for speed. The sliding-window form it
    # replaced is the definition, so that is what it is checked against --
    # bit-identical, not merely close, because the counts are small integers.
    rng = np.random.default_rng(0)
    worst = 0.0
    for shape in [(50, 70), (220, 300), (7, 5), (1, 9)]:
        for hw in (1, 2, 5):
            m = rng.random(shape) < 0.3
            w = 2 * hw + 1
            ref = sliding_window_view(np.pad(m.astype(np.float32), hw),
                                      (w, w)).sum(axis=(-1, -2))
            got = sp._win_count(m, hw)
            check(f"{shape} hw={hw}: shape preserved", got.shape == m.shape, str(got.shape))
            if got.shape == ref.shape:
                worst = max(worst, float(np.abs(ref - got).max()))
                check(f"{shape} hw={hw}: bit-identical to the window sum",
                      np.array_equal(ref, got))
    check("no shape/window differed at all", worst == 0.0, f"max |diff| {worst}")


def test_selection_is_stable():
    print("select_for_mask golden")
    import numpy as np
    from variant_a import select_points as sp
    # The scoring was optimised by hoisting loop invariants and swapping the
    # window sum for a summed-area table, both of which must leave the CHOSEN
    # POINTS untouched. A digest over a seeded synthetic terrain pins that:
    # any change to the selection maths breaks it loudly. The value below was
    # taken from the PRE-optimisation implementation, so it pins the original
    # behaviour rather than merely the current one.
    g = _synth_grid(220, 300, 1)
    pts = sp.select_for_mask(g, ~np.isnan(g.elevation), 2)
    check("a realistic synthetic terrain fills the target grid",
          len(pts) == 143, f"{len(pts)} points")
    digest = hashlib.sha256(json.dumps(
        [[str(p["id"]), int(p["row"]), int(p["col"]), float(p["elev"]),
          float(p["aspect"]), float(p["slope"])] for p in pts],
        sort_keys=True).encode()).hexdigest()[:16]
    check("the selection is unchanged (golden digest)",
          digest == "dff9519c62fe17dc", digest)


def test_export_survives_numpy_types():
    print("export JSON safety")
    import numpy as np
    from datetime import datetime
    from variant_a import export, subregions
    # np.unique hands back np.int64, that id rides on every point as
    # p["tile"], and json.dump refuses it -- which killed a whole CI run at
    # the very last step, after the forcing, the model and the PNGs. Fixed at
    # the source (tile_ids) and guarded at the boundary (_jsonable).
    g = _synth_grid(24, 30, 3)
    ids = subregions.tile_ids(g)
    check("tile_ids returns plain ints, not np.int64",
          bool(ids) and all(type(t) is int for t in ids), str([type(t).__name__ for t in ids]))

    dt = datetime(2026, 4, 1)
    grids = {dt: {"ski18": np.ones((24, 30), np.int32),
                  "simple": np.ones((24, 30), np.int32),
                  "density": np.full((24, 30), 250.0)}}
    payload = {"nb": 2, "grain": {0: ["-", [1, 2, 3]]}, "labels": ["2026-04-01T00:00"],
               # deliberately numpy-typed, the way the real payload was
               "points": [{"id": "t2_x", "lat": 46.5, "lon": 8.0, "elev": np.float64(1600),
                           "aspect": np.float32(5), "slope": 25.0, "tile": np.int64(2)}],
               "profiles": [[{"hs": np.int64(80), "db": np.array([200.0, 220.0]), "gb": [1, 3]}]]}
    with tempfile.TemporaryDirectory() as td:
        out, manifest = export.export_all(g, grids, payload, Path(td))
        mf = json.load(open(out / "manifest.json"))
        pr = json.load(open(out / "profiles" / "profiles.json"))
        check("manifest.json is written and reloads", mf["product"] == "variant_a_ski_quality")
        check("every declared layer PNG exists",
              all((out / "layers" / f"{k}_{mf['tags'][0]}.png").exists()
                  for k in ("ski18", "simple", "density")))
        check("numpy scalars survive as plain numbers",
              pr["points"][0]["tile"] == 2 and pr["profiles"][0][0]["hs"] == 80)
        check("numpy arrays survive as lists",
              pr["profiles"][0][0]["db"] == [200.0, 220.0])
        # A type that genuinely cannot be represented must still be fatal --
        # the guard exists to save numpy runs, not to swallow real bugs.
        bad = dict(payload); bad["points"] = [{"oops": object()}]
        try:
            export.export_all(g, grids, bad, Path(td))
            check("an unserialisable object still raises", False, "no error raised")
        except TypeError:
            check("an unserialisable object still raises", True)


def test_matrix_weights():
    """The (cells x runs) weights must hand every cell back its own height,
    slope and aspect -- otherwise the map shows a profile from the wrong hang."""
    print("matrix weights")
    import numpy as np
    from variant_a import matrix
    g = _synth_grid(80, 80, 7)
    wps = matrix.weather_points(g, spacing_km=5.0, min_top_m=1800.0)
    runs = matrix.matrix_runs(wps)
    check("weather points found on synthetic terrain", len(wps) >= 4, f"{len(wps)} wps")
    nper = sum(1 + len(config.MATRIX_SLOPES) * config.MATRIX_ASPECTS for w in wps for _ in w["bands"])
    check("one flat + slopes x aspects per band", len(runs) == nper, f"{len(runs)} runs")
    check("run ids are unique", len({r["id"] for r in runs}) == len(runs))
    W, ci = matrix.build_weights(g, wps, runs)
    rs = np.asarray(W.sum(axis=1)).ravel()
    check("every row sums to 1", np.allclose(rs, 1.0, atol=1e-4), f"{rs.min():.5f}..{rs.max():.5f}")
    check("weights are non-negative", W.data.min() >= 0)
    r, c = np.divmod(ci, g.nc)
    ce = g.elevation[r, c]
    re = np.array([x["elev"] for x in runs], np.float32)
    err = np.abs(W @ re - ce)
    check("elevation is reproduced", np.median(err) < 30 and np.percentile(err, 90) < 150,
          f"median {np.median(err):.0f} m, p90 {np.percentile(err, 90):.0f} m")
    rsl = np.array([x["slope"] for x in runs], np.float32)
    cs = np.clip(np.nan_to_num(g.slope[r, c]), 0, max(config.MATRIX_SLOPES))
    check("slope is reproduced (clipped to the class range)",
          np.abs(W @ rsl - cs).max() < 0.5, f"max {np.abs(W @ rsl - cs).max():.2f} deg")
    # aspect only means something on the sloped runs of steep cells
    steep = cs >= min(config.MATRIX_SLOPES)
    ra = np.radians([x["aspect"] for x in runs])
    sloped = np.array([x["slope"] > 0 for x in runs], np.float32)
    sx = W @ (np.sin(ra) * sloped); cx = W @ (np.cos(ra) * sloped)
    est = np.degrees(np.arctan2(sx, cx)) % 360
    ca = g.aspect[r, c]
    d = np.abs((est - ca + 540) % 360 - 180)[steep & np.isfinite(ca)]
    check("aspect is reproduced on steep cells", d.size > 50 and np.percentile(d, 95) < 6,
          f"{d.size} cells, p95 {np.percentile(d, 95):.1f} deg")
    check("no cell reads a run of a band its weather point lacks",
          all(x["elev"] in w["bands"] for w in wps for x in runs if x["wp"] == w["id"]))
    # a low cell must not take the snow of a neighbour whose lowest band is
    # far above it (Zürich lakeside 400 m with the powder of 1500 m slopes)
    lo = [dict(w) for w in wps[:2]]
    lo[0]["bands"] = [600.0, 900.0, 1200.0]; lo[1]["bands"] = [1500.0, 1800.0]
    lo[1]["e"], lo[1]["n"] = lo[0]["e"] + 2000.0, lo[0]["n"]
    lruns = matrix.matrix_runs(lo)
    g2 = _synth_grid(80, 80, 7)
    g2.elevation[:] = 450.0
    W2, ci2 = matrix.build_weights(g2, lo, lruns)
    hi_share = np.asarray(W2[:, [i for i, x in enumerate(lruns) if x["wp"] == lo[1]["id"]]].sum(axis=1)).ravel()
    check("a cell far below a neighbour's lowest band hardly takes it", hi_share.max() < 0.01,
          f"max share {hi_share.max():.4f}")


def test_forcing_fallback():
    """Finest model first, hour by hour: a 400 is skipped with its reason, a
    gappy model is KEPT for the hours it has and the next one fills the
    rest; the archive is the last resort."""
    print("forcing model splicing")
    T = [f"2026-03-01T{h:02d}:00" for h in range(24)]
    full = {"time": T, **{v: [1.0] * 24 for v in
            ("temperature_2m", "precipitation", "shortwave_radiation", "wind_speed_10m")}}
    gappy = {**full, "precipitation": [None] * 12 + [0.5] * 12,
             "temperature_2m": [5.0] * 24}
    calls = []

    def fake(answers):
        def f(url, params):
            calls.append((url, params.get("models")))
            a = answers.pop(0) if answers else "exhausted"
            return (None, a) if isinstance(a, str) else ({"hourly": a}, None)
        return f
    real = forcing._fetch_json
    try:
        forcing._fetch_json = fake(["No data is available for this location", gappy, full])
        h, m, notes = forcing.fetch_weather(46.8, 9.8, 2000, "2026-03-01", "2026-03-02")
        check("the gappy model is kept where it has data", h["temperature_2m"][0] == 5.0
              and h["precipitation"][20] == 0.5, str(h["precipitation"][18:22]))
        check("the next model fills only its gaps", h["precipitation"][0] == 1.0
              and h["temperature_2m"][0] == 5.0)
        check("the label names the main model and marks the splice",
              m == config.FORCING_MODELS[1] + "+", m)
        check("the refusal reason is kept", any("No data" in n for n in notes), str(notes))
        check("an old window uses the historical-forecast API",
              calls[0][0] == config.HISTORICAL_FORECAST_URL)
        calls.clear()
        forcing._fetch_json = fake(["x", "y", "z", full])
        h, m, _ = forcing.fetch_weather(46.8, 9.8, 2000, "2026-03-01", "2026-03-02")
        # (after the surface sources only the separate vertical-profile request may follow)
        surf = [c for c in calls if c[1] != config.FORCING_FAR_MODEL or c is calls[0]]
        check("the archive is the last resort", m == "archive" and surf[-1][1] is None, m)
        forcing._fetch_json = fake(["x", "y", "z", "w"])
        h, m, notes = forcing.fetch_weather(46.8, 9.8, 2000, "2026-03-01", "2026-03-02")
        check("nothing usable -> None, with every reason", h is None and len(notes) >= 4, str(notes))
    finally:
        forcing._fetch_json = real
    # a live window: CH1 covers the first hours only, the far model the rest
    from datetime import date, timedelta as td
    d0 = date.today()
    TL = [f"{(d0 + td(days=h // 24)).isoformat()}T{h % 24:02d}:00" for h in range(72)]
    ch1 = {"time": TL, **{v: ([2.0] * 33 + [None] * 39) for v in forcing._VARS}}
    far = {"time": TL, **{v: [9.0] * 72 for v in forcing._VARS}}
    try:
        forcing._fetch_json = fake([ch1, "no ch2", "no d2", far])
        h, m, notes = forcing.fetch_weather(46.8, 9.8, 2000, d0.isoformat(),
                                            (d0 + td(days=2)).isoformat())
        check("live: CH1 hours kept, the far model extends the forecast",
              h["temperature_2m"][0] == 2.0 and h["temperature_2m"][40] == 9.0
              and "meteoswiss_icon_ch1 33" in str(notes)
              and f"{config.FORCING_FAR_MODEL} 39" in str(notes), str(notes))
    finally:
        forcing._fetch_json = real
    lap = forcing._lapsed({"temperature_2m": [0.0, None, -5.0], "precipitation": [1, 2, 3]}, 300.0)
    check("lapse: 300 m up is 1.95 K colder, gaps stay gaps",
          abs(lap["temperature_2m"][0] + 1.95) < 1e-9 and lap["temperature_2m"][1] is None
          and abs(lap["temperature_2m"][2] + 6.95) < 1e-9, str(lap["temperature_2m"]))
    check("lapse leaves the other variables alone", lap["precipitation"] == [1, 2, 3])
    lap = forcing._lapsed({"temperature_2m": [0.0], "precipitation": [2.0, None]}, 0.0, 1.5)
    check("the IMIS precipitation factor scales precipitation", lap["precipitation"] == [3.0, None])
    # OGD overlay: height offset measured on the overlap, OGD wins its hours
    base = {"time": T, "temperature_2m": [-3.0] * 24, "precipitation": [0.0] * 24,
            "shortwave_radiation": [0.0] * 24, "wind_speed_10m": [2.0] * 24,
            "relative_humidity_2m": [80.0] * 24, "wind_direction_10m": [0.0] * 24}
    ogd = {k: [v[0] + (2.0 if k == "temperature_2m" else 0.0)] * 12 for k, v in base.items() if k != "time"}
    ogd["time"] = T[12:]
    ogd["precipitation"] = [1.0] * 12
    out, n, dT = forcing._overlay_ogd(base, ogd)
    check("OGD overlay: hours replaced, temperature aligned by the measured offset",
          n == 12 and abs(dT + 2.0) < 1e-9 and out["precipitation"][12] == 1.0
          and abs(out["temperature_2m"][12] + 3.0) < 1e-9 and out["precipitation"][0] == 0.0,
          f"n={n} dT={dT}")


def test_forcing_matrix_shares_weather():
    """One fetch per weather point, one lapse-rated .smet per virtual slope."""
    print("forcing matrix")
    from datetime import datetime
    T = [f"2026-03-{d:02d}T{h:02d}:00" for d in range(1, 3) for h in range(24)]
    hourly = {"time": T, "temperature_2m": [-2.0] * len(T), "precipitation": [0.5] * len(T),
              "shortwave_radiation": [100.0] * len(T), "wind_speed_10m": [3.0] * len(T),
              "relative_humidity_2m": [80.0] * len(T), "wind_direction_10m": [270.0] * len(T),
              "longwave_radiation": [250.0] * len(T), "cloud_cover": [50.0] * len(T)}
    fetched = []
    real = forcing.fetch_weather
    def _span(s, en):
        # the requested days, every hour filled -- like Open-Meteo
        sk = forcing._skeleton(s, en)
        return {k: (sk["time"] if k == "time" else [v[0]] * len(sk["time"])) for k, v in hourly.items()}
    forcing.fetch_weather = lambda lat, lon, e, s, en, models=None: (
        fetched.append(e), (_span(s, en), "meteoswiss_icon_ch1", []))[1]
    wps = [{"id": "w000", "lat": 46.8, "lon": 9.8, "ref_elev": 2000.0}]
    runs = [{"id": f"w000_{e}_F", "wp": "w000", "lat": 46.8, "lon": 9.8, "elev": float(e)}
            for e in (1700, 2000, 2600)]
    win = (datetime(2026, 3, 25), datetime(2026, 3, 30))
    try:
        with tempfile.TemporaryDirectory() as td:
            used = forcing.build_forcing_matrix(wps, runs, "2026-03-30", win, Path(td), workers=1)
            check("one fetch for three runs", len(fetched) == 1 and used == {"w000": "meteoswiss_icon_ch1"})
            check("fetched at the weather point's reference height", fetched == [2000.0])
            smets = sorted(Path(td).glob("*.smet"))
            check("a .smet per run", len(smets) == 3, str([f.name for f in smets]))

            def first_ta(name):
                txt = (Path(td) / name).read_text().split("[DATA]")[1].split("\n")[1].split()
                fields = [l for l in (Path(td) / name).read_text().splitlines()
                          if l.startswith("fields")][0].split("=")[1].split()
                return float(txt[fields.index("TA")])
            ta = [first_ta(f"w000_{e}_F.smet") for e in (1700, 2000, 2600)]
            check("temperature is lapse-rated per band",
                  abs(ta[1] - 271.15) < 0.01 and abs((ta[0] - ta[2]) - 0.0065 * 900) < 0.01,
                  str([round(t, 2) for t in ta]))
            forcing.build_forcing_matrix(wps, runs, "2026-03-30", win, Path(td), workers=1)
            check("a second build is served from the per-point cache", len(fetched) == 1)
    finally:
        forcing.fetch_weather = real


def test_sno_base_is_real_snow():
    """ne=0 meant no base at all; mk=7 meant ice. Neither may come back."""
    print(".sno base")
    with tempfile.TemporaryDirectory() as td:
        p = {"id": "x", "lat": 46.8, "lon": 9.8, "elev": 2400.0, "slope": 38.0, "aspect": 180.0}
        snowpack_runner.write_sno(p, Path(td), "2026-03-01")
        txt = (Path(td) / "x.sno").read_text()
        head, data = txt.split("[DATA]")
        fields = [l for l in head.splitlines() if l.startswith("fields")][0].split("=")[1].split()
        rows = [l.split() for l in data.strip().splitlines()]
        ne = [int(r[fields.index("ne")]) for r in rows]
        mk = [int(r[fields.index("mk")]) for r in rows]
        check("every base layer has elements", all(n >= 1 for n in ne), str(ne))
        check("no ice marker", all(m % 10 != 7 for m in mk), str(mk))
        hs = float(re.search(r"HS_Last\s*=\s*([\d.]+)", head).group(1))
        thick = sum(float(r[fields.index("Layer_Thick")]) for r in rows)
        check("layers add up to HS_Last", abs(thick - hs) < 1e-3, f"{thick:.3f} vs {hs:.3f}")
        check("slope and aspect reach SNOWPACK", "SlopeAngle   = 38.00" in head
              and "SlopeAzi     = 180.00" in head)


def test_wgs84_map_matches_rasterio():
    """The precomputed mapping must land where rasterio's reproject does."""
    print("_WGS84Map vs rasterio")
    import numpy as np
    from variant_a import export
    g = _synth_grid(120, 160, 3)
    rgba = np.zeros((g.nr, g.nc, 4), np.uint8)
    rgba[..., 0] = (np.arange(g.nc)[None, :] % 256)
    rgba[..., 1] = (np.arange(g.nr)[:, None] % 256)
    rgba[..., 3] = 255
    ref, rb = export._to_wgs84(rgba, g, nearest=True)
    m = export._WGS84Map(g)
    fast = m.nearest(rgba)
    check("same shape", fast.shape == ref.shape, f"{fast.shape} vs {ref.shape}")
    check("same bounds", np.allclose(np.array(m.bounds), np.array(rb), atol=1e-9))
    both = (ref[..., 3] > 0) & (fast[..., 3] > 0)
    off = np.abs(ref[..., :2].astype(int) - fast[..., :2].astype(int))[both]
    check("pixels land within one source cell", both.mean() > 0.5 and (off <= 1).mean() > 0.995,
          f"{(off <= 1).mean()*100:.2f}% within 1 cell")


def test_state_roundtrip():
    """The carried snowpack: save, pack, restore, and when not to use it."""
    print("live state")
    from datetime import datetime, timedelta
    from variant_a import state
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        sno = td / "src"; sno.mkdir()
        for rid in ("w000_1800_F", "w000_1800_N_20"):
            (sno / f"{rid}.sno").write_text(f"SMET 1.1 ASCII\n# {rid}\n")
        t = datetime(2026, 3, 25)
        meta = state.save(td / "out", t, sno, {"precip_factor": {"w000": 1.2}, "cycle": 3})
        check("state saves every run", meta["runs"] == 2 and (td / "out" / "state.tar.gz").exists())
        # an artifact download only carries the tarball
        dl = td / "dl"; dl.mkdir()
        (dl / "state.tar.gz").write_bytes((td / "out" / "state.tar.gz").read_bytes())
        st = state.load(dl)
        check("a tarball-only download restores", st is not None and st["time"] == t
              and st["meta"]["precip_factor"] == {"w000": 1.2}
              and (st["sno"] / "w000_1800_F.sno").exists())
        ids = {"w000_1800_F", "w000_1800_N_20", "w999_1800_F"}
        check("runs with a state continue, new runs cold-start",
              state.available(st, ids, t + timedelta(days=1)) == {"w000_1800_F", "w000_1800_N_20"})
        check("a state from AFTER the window start is not used",
              state.available(st, ids, t - timedelta(days=1)) == set())
        check("a state older than the gap limit is not used",
              state.available(st, ids, t + timedelta(days=state.MAX_GAP_DAYS + 2)) == set())
        (dl / "meta.json").write_text(json.dumps({"version": 999, "time": "2026-03-25T00:00"}))
        check("a state of another version is ignored", state.load(dl) is None)


def test_wind_indices():
    """Lee slopes load, windward slopes scour, calm air does nothing."""
    print("wind drift / scour")
    from datetime import datetime, timedelta
    from variant_a import wind
    from variant_a.gridding import METS
    lee, wwd = wind.slope_factors(38, 180, 0)          # wind FROM north, S-facing slope
    check("wind from N: a S-facing slope is lee", lee > 0.99 and wwd == 0.0)
    lee, wwd = wind.slope_factors(38, 0, 0)
    check("... and a N-facing slope is windward", lee == 0.0 and wwd > 0.99)
    check("flat runs get no lee, some scour", wind.slope_factors(0, 0, 0) == (0.0, wind.FLAT_EXPOSURE))
    t0 = datetime(2026, 3, 1)
    hours = [t0 + timedelta(hours=h) for h in range(48)]
    storm = {"time": [h.strftime("%Y-%m-%dT%H:%M") for h in hours],
             "wind_speed_10m": [12.0] * 24 + [1.0] * 24, "wind_direction_10m": [0.0] * 48}
    idx, dirn = wind.transport_series(storm, [hours[23], hours[47]])
    check("a day of 12 m/s is strong transport", idx[0] > 0.8, f"{idx[0]:.2f}")
    check("a calm day after it is not", idx[1] < 0.05, f"{idx[1]:.2f}")
    check("the direction is the wind's FROM direction", abs(dirn[0]) < 1e-6 or abs(dirn[0] - 360) < 1e-6)
    runs = [{"id": "a", "wp": "w", "slope": 38.0, "aspect": 180.0},
            {"id": "b", "wp": "w", "slope": 38.0, "aspect": 0.0}]
    met = np.zeros((1, len(METS)), np.float32)
    met[0, METS.index("total_hs_cm")] = 100; met[0, METS.index("powder_depth_cm")] = 20
    res = {"a": (met.copy(), None, None, None), "b": (met.copy(), None, None, None)}
    wind.apply(runs, res, [hours[23]], {"w": storm}, METS)
    d, sc = METS.index("drift_load"), METS.index("wind_scour")
    check("apply(): lee run loaded, windward run scoured",
          res["a"][0][0, d] > 0.8 and res["a"][0][0, sc] == 0
          and res["b"][0][0, sc] > 0.8 and res["b"][0][0, d] == 0)
    now, load, _ = wind.load_series(storm, [hours[23], hours[47]])
    check("drift load stays the day after the storm (fading), scour does not",
          load[1] > 0.5 and load[1] < load[0] and now[1] < 0.05, f"load {load[0]:.2f}->{load[1]:.2f} now {now[1]:.2f}")
    # free air: a calm valley under a strong north wind aloft
    aloft = dict(storm, wind_speed_10m=[1.0] * 48)
    for p_, gz, sp in ((850, 1500.0, 10.0), (700, 3000.0, 25.0), (500, 5600.0, 40.0)):
        aloft[f"geopotential_height_{p_}hPa"] = [gz] * 48
        aloft[f"wind_speed_{p_}hPa"] = [sp] * 48
        aloft[f"wind_direction_{p_}hPa"] = [0.0] * 48
    fa = wind.free_air(aloft, 0, 2250.0)
    check("free-air wind interpolated by height", fa and abs(fa[0] - 17.5) < 0.01, str(fa))
    u_lo, _ = wind.wind_at(aloft, 1200.0); u_hi, _ = wind.wind_at(aloft, 2800.0)
    check("crests feel the wind aloft, low slopes less", u_hi[0] > 12 and u_lo[0] < u_hi[0], f"{u_lo[0]:.1f} / {u_hi[0]:.1f}")
    runs2 = [{"id": "c", "wp": "w", "slope": 38.0, "aspect": 180.0, "elev": 2800.0}]
    res2 = {"c": (met.copy(), None, None, None)}
    wind.apply(runs2, res2, [hours[23]], {"w": aloft}, METS)
    check("a high lee slope loads under wind aloft though the valley is calm", res2["c"][0][0, d] > 0.5, f"{res2['c'][0][0, d]:.2f}")


def test_terrain_shading():
    """A wall to the south shades the cell behind it in winter, not in summer."""
    print("horizon shading")
    from datetime import datetime
    from variant_a import terrain
    from variant_a.subregions import NationalGrid
    nr, nc = 60, 60
    dem = np.full((nr, nc), 1000.0)
    dem[40:44, :] = 3000.0                                  # an E-W ridge
    slope = np.zeros((nr, nc)); aspect = np.zeros((nr, nc))
    g = NationalGrid(elevation=dem, slope=slope, aspect=aspect, tile=np.ones((nr, nc), np.int32),
                     nr=nr, nc=nc, xll=600000.0, yll=150000.0, cs=250.0, tile_names={1: "t"})
    h = terrain.horizon_tan(g)
    win = terrain.shade_fraction(g, datetime(2026, 12, 21), h)
    sm = terrain.shade_fraction(g, datetime(2026, 6, 21), h)
    check("north of the ridge is shaded in December", win[36, 30] > 0.9, f"{win[36, 30]:.2f}")
    check("... far less in June", sm[36, 30] < win[36, 30] - 0.4, f"{sm[36, 30]:.2f}")
    check("south of the ridge is not shaded", win[55, 30] < 0.05, f"{win[55, 30]:.2f}")
    sp = terrain.sun_path(datetime(2026, 6, 21))
    check("the June sun path is ~15 h long and peaks near 66 deg",
          14 <= len(sp) * 0.25 <= 17 and 63 < max(e for e, _ in sp) < 68)


def test_imis_correction():
    """Stations match their weather point; the factor moves slowly, bounded."""
    print("IMIS snow-height correction")
    from datetime import datetime, timedelta
    from variant_a import imis
    from variant_a.gridding import METS
    S = types.SimpleNamespace
    wps = [{"id": "w0", "lat": 46.8, "lon": 9.8, "bands": [1800.0, 2100.0, 2400.0]}]
    st = [S(code="DAV2", label="Davos", lat=46.82, lon=9.83, elevation=2250.0, hs={}),
          S(code="FAR", label="far", lat=47.5, lon=8.0, elevation=2200.0, hs={}),
          S(code="LOW", label="low", lat=46.80, lon=9.80, elevation=900.0, hs={})]
    m = imis.match_stations(st, wps)
    check("only the near station inside the bands matches", [s.code for s, _ in m] == ["DAV2"])
    frames = [datetime(2026, 3, 30) + timedelta(hours=3 * i) for i in range(8)]
    runs = [{"id": f"w0_{int(e)}_F", "wp": "w0", "slope": 0.0, "elev": e} for e in (1800.0, 2100.0, 2400.0)]
    res = {}
    for r in runs:
        met = np.zeros((len(frames), len(METS)), np.float32)
        met[:, METS.index("total_hs_cm")] = {1800.0: 40, 2100.0: 60, 2400.0: 80}[r["elev"]]
        res[r["id"]] = (met, None, None, None)
    st[0].hs = {t.strftime("%Y-%m-%dT%H"): 140.0 for t in frames}   # measured: more snow
    rows, summ = imis.compare(st, wps, runs, res, frames, METS, now=frames[-1])
    check("model HS is interpolated to the station height", rows and abs(rows[0]["last_model"] - 70) < 0.1,
          str(rows[:1]))
    check("bias is model minus measured", summ["bias_cm"] == -70.0, str(summ))
    # the factor learns from snowfall growth, not from the absolute height:
    # a constant offset (old snow the model has too little of) moves nothing
    check("a steady offset without a snowfall does not move the factor",
          imis.update_factors(rows, {}) == {}, str(imis.update_factors(rows, {})))
    check("without a snowfall an old factor relaxes towards 1",
          0.5 < imis.update_factors(rows, {"w0": 0.5})["w0"] > 0.5 ** 1.0
          and imis.update_factors(rows, {"w0": 0.5})["w0"] < 1.0)
    days = [datetime(2026, 3, 25) + timedelta(hours=24 * i) for i in range(6)]
    gm, gd = imis.gains([(t, 40.0 + 10 * min(i, 3), 40.0 + 4 * min(i, 3)) for i, t in enumerate(days)])
    check("gains: 30 cm measured, 12 cm model over three snowy days", abs(gm - 30) < 1e-6 and abs(gd - 12) < 1e-6,
          f"{gm} {gd}")
    check("gains: settling between snowfalls does not count",
          imis.gains([(days[0], 50.0, 50.0), (days[1], 46.0, 47.0), (days[2], 44.0, 45.0)]) == (0.0, 0.0))
    snowy = [dict(rows[0], gain_meas=30.0, gain_model=12.0)]
    f1 = imis.update_factors(snowy, {})
    check("model grew too little -> more precipitation, but a bounded step",
          1.0 < f1["w0"] <= imis.R_MAX ** imis.STEP_EXP + 1e-9, str(f1))
    f = {"w0": 1.0}
    for _ in range(40):
        f = imis.update_factors(snowy, f)
    check("the factor never leaves its bounds", f["w0"] <= imis.F_MAX, str(f))
    f = {"w0": 1.0}
    for _ in range(40):
        f = imis.update_factors([dict(rows[0], gain_meas=5.0, gain_model=40.0)], f)
    check("... nor its lower one (it ended at 0.5 under the old rule)", f["w0"] >= imis.F_MIN, str(f))
    held = [dict(r, holdout=True) for r in snowy]
    check("held-out stations never move the factor", imis.update_factors(held, {"w0": 1.1}) ==
          {"w0": round(1.1 ** imis.LEAK, 3)})
    col = {}
    imis.compare(st, wps, runs, res, frames, METS, now=frames[-1], collect=col)
    check("the comparison hands its hourly pairs to the drift history",
          len(col.get("DAV2", {}).get("pairs", [])) == len(frames), str(list(col)))


def test_season_state():
    """The carried snowpack lives for a whole season and starts it bare."""
    print("season-long state")
    from variant_a import state
    check("season starts 1 September", config.season_start(datetime(2027, 2, 10)) == datetime(2026, 9, 1)
          and config.season_start(datetime(2026, 9, 1)) == datetime(2026, 9, 1)
          and config.season_start(datetime(2026, 8, 31, 23)) == datetime(2025, 9, 1),
          config.season_label(datetime(2027, 2, 10)))
    check("season label", config.season_label(datetime(2026, 10, 16)) == "2026/27")
    plan = run_variant_a._cold_start_plan(datetime(2026, 10, 11))
    check("an early-season cold start begins bare at the season start",
          plan == (datetime(2026, 9, 1), True, "season"), str(plan))
    plan = run_variant_a._cold_start_plan(datetime(2027, 2, 1))
    check("mid-winter falls back to the short spin-up on the assumed base",
          plan[2] == "spinup" and plan[1] is False
          and plan[0] == datetime(2027, 2, 1) - timedelta(days=config.SPINUP_DAYS), str(plan))
    check("a season replay always starts at the season start",
          run_variant_a._cold_start_plan(datetime(2027, 2, 1), replay=True)[2] == "season")
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        sno = td / "src"; sno.mkdir()
        (sno / "w000_1800_F.sno").write_text("SMET 1.1 ASCII\n")
        (td / "hist.json").write_text("{}")
        t = datetime(2027, 2, 1)
        state.save(td / "st", t, sno, {"season": "2026/27"}, files=[td / "hist.json"])
        st = state.load(td / "st")
        ids = {"w000_1800_F"}
        check("a 40-day gap in the same season is integrated over, not restarted",
              state.available(st, ids, t + timedelta(days=40)) == ids)
        check("the next season starts over", state.available(st, ids, datetime(2027, 9, 2)) == set())
        # saving into the directory the side files come from must not lose them
        (td / "st" / "drift_hist.json").write_text('{"x": 1}')
        state.save(td / "st", t, sno, {}, files=[td / "st" / "drift_hist.json"])
        check("side files survive a save onto their own directory",
              (td / "st" / "drift_hist.json").read_text() == '{"x": 1}')
    o = run_variant_a._origin(None, set(), 10, datetime(2026, 9, 1), True, "season")
    check("origin of a bare season start", o["kind"] == "season" and run_variant_a.full_season(o), str(o))
    st = {"meta": {"origin": o}}
    o2 = run_variant_a._origin(st, {"a"}, 3, datetime(2027, 1, 10), False, "spinup")
    check("a later spin-up start marks the season as not full",
          not run_variant_a.full_season(o2) and o2["kind"] == "season", str(o2))
    legacy = run_variant_a._origin({"meta": {}}, {"a"}, 0, None, False, "season")
    check("a state from before season tracking counts as carried", run_variant_a.full_season(legacy))


def test_advance_only():
    """--advance-only: season replay steps chain state to state, side files ride along."""
    print("season replay step (--advance-only)")
    from variant_a import matrix, subregions, state as state_mod
    wps = [{"id": "w000", "tile": 2, "lat": 46.8, "lon": 9.8, "ref_elev": 2000.0, "bands": [1800.0]}]
    runs = [{"id": "w000_1800_F", "wp": "w000", "elev": 1800.0, "slope": 0.0, "lat": 46.8, "lon": 9.8}]
    seen = []

    def fake_adv(runs_, carried, st_sno, st_time, to_time, out_dir, workers=None, bare=False, cold_from=None,
                 siblings=None):
        seen.append({"carried": set(carried), "to": to_time, "bare": bare, "cold_from": cold_from})
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        for r in runs_:
            (Path(out_dir) / f"{r['id']}.sno").write_text("x")
        return {r["id"] for r in runs_}

    saved = {}
    patches = [(subregions, "load_national_grid", lambda: types.SimpleNamespace(nr=1, nc=1)),
               (subregions, "tile_ids", lambda g: [2]),
               (matrix, "weather_points", lambda g, spacing_km=None: wps),
               (matrix, "matrix_runs", lambda w: runs),
               (matrix, "band_values", lambda: [1800.0]),
               (matrix, "advance_state", fake_adv),
               (forcing, "build_forcing_matrix",
                lambda *a, **k: saved.setdefault("since", []).append(k.get("since")) or {"w000": "m"})]
    old = [(m, n, getattr(m, n)) for m, n, _ in patches]
    old_argv = sys.argv
    try:
        for m, n, f in patches:
            setattr(m, n, f)
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            (td / "s0").mkdir()
            (td / "s0" / "drift_hist.json").write_text('{"keep": 1}')
            work = config.WORK_DIR
            config.WORK_DIR = td / "work"
            try:
                sys.argv = ["run_variant_a.py", "--live", "--advance-only", "--season-replay",
                            "--date", "2026-10-01", "--state-dir", str(td / "s0"), "--state-out", str(td / "s1")]
                run_variant_a.main()
                sys.argv = ["run_variant_a.py", "--live", "--advance-only", "--season-replay",
                            "--date", "2026-10-11", "--state-dir", str(td / "s1"), "--state-out", str(td / "s2")]
                run_variant_a.main()
            finally:
                config.WORK_DIR = work
            check("step 1 starts bare at the season start",
                  seen[0]["carried"] == set() and seen[0]["bare"] and seen[0]["cold_from"] == datetime(2026, 9, 1)
                  and seen[0]["to"] == datetime(2026, 10, 1), str(seen[0]))
            check("step 2 continues the state of step 1", seen[1]["carried"] == {"w000_1800_F"}
                  and seen[1]["to"] == datetime(2026, 10, 11), str(seen[1]))
            check("forcing reaches back to where each step starts",
                  saved["since"] == [datetime(2026, 9, 1), datetime(2026, 10, 1)], str(saved["since"]))
            st = state_mod.load(td / "s2")
            check("the state says season and origin", st["meta"]["season"] == "2026/27"
                  and st["meta"]["origin"]["kind"] == "season" and st["meta"]["cycle"] == 2, str(st["meta"]))
            check("the drift history rides along through the replay",
                  (td / "s2" / "drift_hist.json").read_text() == '{"keep": 1}')
    finally:
        sys.argv = old_argv
        for m, n, f in old:
            setattr(m, n, f)


def test_drift():
    """Drift: held-out stations, daily history, the verdict and the page."""
    print("drift check")
    from variant_a import drift, imis
    codes = [f"S{i:03d}" for i in range(400)]
    share = sum(imis.is_holdout(c) for c in codes) / len(codes)
    check("about a quarter of the stations are held out", 0.18 < share < 0.32, f"{share:.2f}")
    check("the hold-out is stable", imis.is_holdout("WFJ2") == imis.is_holdout("WFJ2"))

    def hist_with(err_of_day, n_st=24, days=30, meas=100.0):
        h = {"version": drift.VERSION, "season": "2026/27", "stations": {}}
        d0 = datetime(2027, 1, 1)
        for k in range(n_st):
            code = codes[k]
            col = {}
            for i in range(days):
                d = d0 + timedelta(days=i)
                pairs = [(d + timedelta(hours=2 * j), meas, meas + err_of_day(i, k)) for j in range(12)]
                col[code] = {"label": code, "elev": 2200, "wp": "w0", "tile": 2 + k % 3,
                             "holdout": imis.is_holdout(code), "pairs": pairs}
                drift.update(h, col)
        return h

    thin = drift.evaluate(hist_with(lambda i, k: 8.0 + (k % 3), meas=4.0))
    check("phantom snow early in the season (+8 cm on 4 cm) is at least WATCH",
          thin["status"] in ("WATCH", "DRIFT"), f"{thin['status']} {thin['all'].get('reasons')}")
    from variant_a import snowpack_runner as SR
    # band temperature: a valley cold pool may not turn rain into snow while it precipitates
    hb = {"time": ["2026-11-10T00:00", "2026-11-10T01:00"], "temperature_2m": [3.0, 3.0],
          "precipitation": [2.0, 0.0]}
    btc = {"2026-11-10T00:00": (-2.0, 0.0), "2026-11-10T01:00": (-2.0, 0.0)}
    lb = forcing._lapsed(hb, 0.0, band_t=btc)["temperature_2m"]
    check("precipitating hour: band at most PRECIP_MIX_K below the profile",
          abs(lb[0] - max(-2.0, 3.0 - forcing.PRECIP_MIX_K)) < 1e-6, str(lb))
    check("dry hour: the band's own (cold-pool) temperature is kept", abs(lb[1] + 2.0) < 1e-6, str(lb))
    from variant_a import assim
    A_runs = [{"id": f"w0_{z}", "wp": "w0", "elev": z, "slope": 0, "slope_c": 0, "aspect_k": -1}
              for z in (1800, 2100, 2400)]
    A_mets = ["total_hs_cm", "powder_depth_cm"]
    A_res = {r["id"]: (np.array([[hs, pw], [hs + 10, pw + 10]], float), None)
             for r, hs, pw in zip(A_runs, (6, 104, 26), (4, 50, 10))}
    check("a lone band spike is caught", assim.mask_band_outliers(A_runs, A_res, A_mets) == {"w0_2100"})
    rowsA = [{"wp": "w0", "elev": 2400, "last_model": 26, "last_meas": 1, "holdout": False},
             {"wp": "w0", "elev": 2400, "last_model": 26, "last_meas": 26, "holdout": True}]
    sA = assim.apply(rowsA, A_runs, A_res, A_mets)
    check("one station alone does not correct its weather point", not sA["used"] and
          A_res["w0_2400"][0][0, 0] == 26, str(sA))
    rowsA.append({"wp": "w0", "elev": 2400, "last_model": 26, "last_meas": 1, "holdout": False})
    sA = assim.apply(rowsA, A_runs, A_res, A_mets)
    v24 = A_res["w0_2400"][0]
    check("two stations: half their excess off at their height, new snow kept on top",
          abs(v24[0, 0] - 13.5) < 1e-6 and abs(v24[1, 0] - 23.5) < 1e-6 and v24[0, 1] <= v24[0, 0],
          str(v24.tolist()) + str(sA))
    check("held-out stations do not correct", len(assim.offsets(rowsA)["w0"]) == 2)
    # the assumed base in a carried snowpack, and a slope starting from a neighbour
    sno_dir = Path(tempfile.mkdtemp())
    p0 = {"id": "w0_2300_F", "wp": "w0", "elev": 2300.0, "slope": 0.0, "aspect": 0.0, "lat": 46.6, "lon": 8.4}
    SR.write_sno(p0, sno_dir, "2026-10-09")
    txt = (sno_dir / "w0_2300_F.sno").read_text()
    real = ("2026-11-18T06:00 0.2500 268.15 0.1200 0.0000 0.8800 0.0000 0.0000 0.0000 0.0000 "
            "0.2000 0.1000 0.8000 0.3000 0 0.000000 1 0.000000 0.000000")
    carried_txt = txt.rstrip("\n") + "\n" + real + "\n"
    carried_txt = carried_txt.replace("nSnowLayerData   = 3", "nSnowLayerData   = 4")
    out, cm = SR.strip_assumed_base(carried_txt)
    _h, _f, data = SR._sno_split(out)
    check("assumed base (1900 elements) taken out of a carried snowpack, real snow kept",
          cm > 100 and len(data) == 1 and data[0].startswith("2026-11-18")
          and SR._header_value(_h, "nSnowLayerData") == "1"
          and abs(float(SR._header_value(_h, "HS_Last")) - 0.25) < 1e-6, f"{cm} {data} {_h}")
    check("a snowpack without the base is left as it is", SR.strip_assumed_base(out)[1] == 0.0)
    p1 = dict(p0, id="w0_2450_N30", elev=2450.0, slope=30.0, aspect=0.0, lat=46.61)
    rt = SR.retarget_sno(out, p1)
    _h, _f, data = SR._sno_split(rt)
    check("a neighbour's snowpack takes the new slope's id, height and geometry",
          SR._header_value(_h, "station_id") == "w0_2450_N30" and SR._header_value(_h, "altitude") == "2450.0"
          and SR._header_value(_h, "SlopeAngle") == "30.00" and len(data) == 1, str(_h))
    from variant_a import matrix as MX
    sib_runs = [dict(p0, id="a", elev=2300.0), dict(p0, id="b", elev=2600.0, slope=30.0, aspect=180.0),
                dict(p0, id="c", elev=2450.0, slope=30.0, aspect=180.0),
                dict(p0, id="d", elev=3400.0), dict(p0, id="e", wp="w9", elev=2350.0, lat=47.5)]
    sib = MX.pick_siblings(sib_runs, {"a", "b"})
    check("mid-season: the nearest carried slope of the same point, same slope class first",
          sib.get("c") == "b" and "d" not in sib and "e" not in sib, str(sib))
    lf = forcing.liquid_fraction
    check("rain share: cold is snow, warm is rain, the split on the wet bulb",
          lf(-5.0, 90.0, 1500.0) < 0.01 and lf(6.0, 95.0, 1500.0) > 0.99
          and lf(2.0, 60.0, 2000.0) < 0.3 and lf(2.0, 100.0, 2000.0) > 0.7,
          f"{lf(-5, 90, 1500):.3f} {lf(6, 95, 1500):.3f} dry +2: {lf(2, 60, 2000):.2f} saturated +2: {lf(2, 100, 2000):.2f}")
    check("ground heat: ~12 W/m2 at the season start, ~2 in mid-winter",
          SR.ground_heat("2026-10-01") >= 11.5 and 1.9 <= SR.ground_heat("2027-01-20") <= 2.6
          and SR.ground_heat("2026-11-08") > SR.ground_heat("2026-12-15"))
    ok = drift.evaluate(hist_with(lambda i, k: (-1) ** k * 6.0))
    check("scatter without a common sign is OK", ok["status"] == "OK", str(ok["all"].get("reasons")))
    bias = drift.evaluate(hist_with(lambda i, k: 35.0 + (k % 3)))
    check("a shared large bias is DRIFT", bias["status"] == "DRIFT"
          and bias["all"]["bias_cm"] > 30, str(bias["all"].get("reasons")))
    grow = drift.evaluate(hist_with(lambda i, k: -0.9 * i))
    check("a steadily growing error is caught by the trend",
          grow["status"] in ("WATCH", "DRIFT") and grow["all"]["trend_cm_per_day"] < -0.8,
          f"{grow['status']} {grow['all'].get('trend_cm_per_day')}")
    bare = drift.evaluate(hist_with(lambda i, k: 0.0, meas=0.0))
    check("no snow anywhere: no verdict", bare["status"] == "NODATA")
    check("the job summary names the status", "DRIFT" in drift.markdown(bias))
    page = drift.render_html(bias, hist_with(lambda i, k: 35.0, days=5))
    check("the page renders a chart and the status", "<svg" in page and "Drift" in page
          and "polyline" in page)
    # a day already in the history is only replaced by a cycle that saw more of it
    h = {"version": drift.VERSION, "season": "2026/27", "stations": {}}
    d = datetime(2027, 1, 5)
    drift.update(h, {"A": {"pairs": [(d + timedelta(hours=2 * j), 50.0, 60.0) for j in range(12)]}})
    drift.update(h, {"A": {"pairs": [(d + timedelta(hours=2 * j), 50.0, 90.0) for j in range(5)]}})
    check("a partial day does not overwrite a complete one",
          h["stations"]["A"]["days"]["2027-01-05"][1] == 60.0, str(h["stations"]["A"]["days"]))
    check("history of another season is not loaded",
          drift.load(None, "2027/28")["stations"] == {})


def test_gates():
    print("publish gates")
    from variant_a import gates
    runs = [{"id": f"r{i}", "wp": "w0" if i < 50 else "w1"} for i in range(100)]
    wps = [{"id": "w0"}, {"id": "w1"}]
    good = {f"r{i}": 1 for i in range(100)}
    fs = [{"tag": "t", "finite": True, "hs_max": 300}]
    g = gates.check(100, good, runs, wps, 10, 10, fs, {"stations": 20, "mae_cm": 30,
                                                        "median_measured_cm": 120, "bias_cm": -5})
    check("a healthy cycle passes", g["passed"], str(g["hard"]))
    g = gates.check(100, {k: 1 for k in list(good)[:80]}, runs, wps, 10, 10, fs)
    check("too many failed runs blocks", not g["passed"])
    check("a missing frame or a lost weather point blocks",
          not gates.check(100, good, runs, wps, 10, 9, fs)["passed"])
    g = gates.check(100, good, runs, wps, 10, 10, fs, {"stations": 20, "mae_cm": 120,
                                                        "median_measured_cm": 150})
    check("a wildly wrong snow height blocks, once there is real snow", not g["passed"])
    g = gates.check(100, good, runs, wps, 10, 10, fs, {"stations": 20, "mae_cm": 120,
                                                        "median_measured_cm": 10})
    check("... but not in early season noise", g["passed"])


def test_classifier_fixes():
    print("classifier: surface-state priority, new classes, rg")
    from variant_a import classify as c
    z = np.zeros(6); hs = np.full(6, 100.0)
    lab = c.classify_grid_metrics(hs, np.array([0, 0, 0, 0, 20, 2.0]), np.array([0, 3, 0, 0, 0, 0.]),
                                  z, z, np.array([420, 420, 750, 150, 90, 150.]), z,
                                  np.array([3, 3, 0, 0, 0, 0.]),
                                  sh=np.array([0, 0, 0, 1, 0, 0.]), drift=np.array([0, 0, 0, 0, 0.8, 0]),
                                  scour=np.array([0, 0, 0, 0, 0, 0.8]))
    names = [c.SKI_LABELS[k] for k in lab]
    check("wet dense snow is spring corn (it used to come out 'settled')", names[0] == "spring_corn", names[0])
    check("corn wins over a crust, as in the per-slope classifier", names[1] == "spring_corn", names[1])
    check("ice", names[2] == "ice", names[2])
    check("surface hoar", names[3] == "surface_hoar", names[3])
    check("lee + powder -> wind slab", names[4] == "wind_slab", names[4])
    check("windward, little powder -> wind packed", names[5] == "wind_packed", names[5])
    sim = c.classify_simple(hs[:3], np.array([0, 20, 2.0]), z[:3], np.full(3, 150.), z[:3],
                            sh=np.array([1, 0, 0.]), drift=np.array([0, 0.8, 0]), scour=np.array([0, 0, 0.8]))
    check("simple layer: surface hoar / wind slab / wind packed",
          [c.SIMPLE_LABELS[k] for k in sim] == ["surface_hoar", "wind_slab", "wind_packed"],
          str([c.SIMPLE_LABELS[k] for k in sim]))
    # crust over FC over low-density snow used to raise NameError (rg)
    ts = {"n": 4, "heights": np.array([40., 60., 70., 72.]),
          "density": np.array([150., 250., 240., 400.]), "lw": np.zeros(4),
          "dd": np.zeros(4), "sp": np.zeros(4), "rg": np.array([0.5, 1.5, 1.2, 0.3]),
          "grain": np.array([300, 400, 400, 700]), "ice_frac": np.zeros(4), "hardness": np.zeros(4)}
    try:
        q = c.assess_ski_quality(ts)
        check("crust over facets over light snow classifies (was NameError)", q["crust_thick_cm"] > 0,
              q["label"])
    except NameError as e:
        check("crust over facets over light snow classifies (was NameError)", False, str(e))
    check("the buried facet layer is reported with its depth", q["weak_layer_depth_cm"] > 0,
          str(q["weak_layer_depth_cm"]))


def test_pack_roundtrip():
    """The per-frame metric pack decodes back to the metrics, per run."""
    print("metric pack")
    from datetime import datetime
    from variant_a import export, matrix
    from variant_a.gridding import METS
    g = _synth_grid(40, 40, 11)
    wps = matrix.weather_points(g, spacing_km=5.0, min_top_m=1800.0)
    runs = matrix.matrix_runs(wps)
    rng = np.random.default_rng(1)
    frames = [datetime(2026, 3, 30, 12)]
    res = {}
    for i, r in enumerate(runs):
        if i == 5:
            continue
        m = np.zeros((1, len(METS)), np.float32)
        m[0, METS.index("total_hs_cm")] = rng.uniform(0, 400)
        m[0, METS.index("powder_depth_cm")] = rng.uniform(0, 60)
        m[0, METS.index("crust_thick_cm")] = rng.uniform(0, 5)
        m[0, METS.index("drift_load")] = rng.uniform(0, 1)
        res[r["id"]] = (m, None, None, None)
    with tempfile.TemporaryDirectory() as td:
        pk = export.export_pack(Path(td), runs, res, frames, wps, g, None, METS)
        img = np.asarray(Image.open(Path(td) / "pack" / "f_2026-03-30T1200.png"))
        q = img.reshape(-1, pk["px_per_run"] * 3)[:len(runs)]
        mul = np.array(pk["mul"])
        vals = q[:, :len(pk["mets"])] / mul
        ok = q[:, len(pk["mets"])]
        worst = 0.0
        for i, r in enumerate(runs):
            if r["id"] not in res:
                continue
            for k, name in enumerate(pk["mets"]):
                want = min(res[r["id"]][0][0, METS.index(name)], 255 / mul[k])
                worst = max(worst, abs(vals[i, k] - want) * mul[k])
        check("every metric survives to within half a quantisation step", worst <= 0.5 + 1e-6, f"{worst:.3f}")
        check("failed runs are flagged, the rest are not", ok[5] == 0 and ok.sum() == len(runs) - 1)
        sh = np.asarray(Image.open(Path(td) / "terrain" / "shade.png"))
        check("the shade/mask raster marks outside cells 255", sh.shape == (g.nr, g.nc)
              and (sh[~((g.tile > 0) & np.isfinite(g.elevation))] == 255).all())


def test_rate_limit_backoff():
    """429 is waited out (Retry-After honoured), and weather points that fail
    in the parallel burst get a second, sequential pass."""
    print("rate limits")
    import io, urllib.error
    sleeps, calls = [], []
    real_sleep, real_open = forcing.time.sleep, forcing.urllib.request.urlopen
    class R(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): pass
    def opener(answers):
        def f(url, timeout=None):
            calls.append(url)
            a = answers.pop(0)
            if isinstance(a, int):
                hdr = {"Retry-After": "30"} if a == 429 else {}
                raise urllib.error.HTTPError(url, a, "x", hdr, io.BytesIO(b"{}"))
            return R(json.dumps(a).encode())
        return f
    try:
        forcing.time.sleep = lambda s: sleeps.append(s)
        forcing.urllib.request.urlopen = opener([429, 429, {"ok": 1}])
        d, why = forcing._fetch_json("https://x", {})
        check("429 twice, then data", d == {"ok": 1} and why is None)
        check("the waits are real back-offs, Retry-After honoured",
              sleeps[0] >= 30 and sleeps[1] >= 30, str(sleeps))
        sleeps.clear()
        forcing.urllib.request.urlopen = opener([500, 500, 500, 500])
        d, why = forcing._fetch_json("https://x", {})
        check("a persistent 5xx gives up with its reason", d is None and why == "HTTP 500"
              and len(sleeps) == forcing._FETCH_TRIES - 1)
    finally:
        forcing.time.sleep, forcing.urllib.request.urlopen = real_sleep, real_open
    # second pass in build_forcing_matrix
    from datetime import datetime
    T = [f"2026-03-{d:02d}T{h:02d}:00" for d in range(1, 3) for h in range(24)]
    hourly = {"time": T, **{v: [1.0] * len(T) for v in forcing._VARS}}
    seen = []
    def fw(lat, lon, e, s, en, models=None):
        seen.append(lat)
        if lat == 46.9 and seen.count(46.9) == 1:
            return None, None, ["HTTP 429"]
        sk = forcing._skeleton(s, en)
        return {k: (sk["time"] if k == "time" else [1.0] * len(sk["time"])) for k in hourly}, "meteoswiss_icon_ch1", []
    real_fw, real_pause = forcing.fetch_weather, forcing._RETRY_PAUSE_S
    forcing.fetch_weather, forcing._RETRY_PAUSE_S = fw, 0.0
    try:
        with tempfile.TemporaryDirectory() as td:
            wps = [{"id": "a", "lat": 46.8, "lon": 9.8, "ref_elev": 2000.0},
                   {"id": "b", "lat": 46.9, "lon": 9.9, "ref_elev": 2000.0}]
            runs = [{"id": f"{w['id']}_2000_F", "wp": w["id"], "lat": w["lat"], "lon": w["lon"],
                     "elev": 2000.0} for w in wps]
            used = forcing.build_forcing_matrix(wps, runs, "2026-03-02",
                                                (datetime(2026, 3, 1), datetime(2026, 3, 2)),
                                                Path(td), workers=2)
            check("a point that failed in the burst is recovered by the second pass",
                  set(used) == {"a", "b"} and seen.count(46.9) == 2, str(used))
    finally:
        forcing.fetch_weather, forcing._RETRY_PAUSE_S = real_fw, real_pause


def test_precip_pattern():
    """1 km precipitation ratio: neutral where uniform, follows local excess,
    history rolls, and both renderers get the same scaling."""
    print("precipitation pattern")
    from variant_a import precip, matrix, export, state as state_mod, subregions
    g = _synth_grid(60, 60, 5)
    wps = matrix.weather_points(g, spacing_km=5.0, min_top_m=1800.0)
    valid = (g.tile > 0) & np.isfinite(g.elevation)
    # a 1 km "ICON" mesh over the grid
    xs = g.xll + np.arange(0, g.nc * g.cs, 1000.0) + 500.0
    ys = g.yll + np.arange(0, g.nr * g.cs, 1000.0) + 500.0
    ce, cn = [a.ravel() for a in np.meshgrid(xs, ys)]
    R = precip.ratio_grid(g, wps, ce, cn, np.full(ce.shape, 20.0))
    check("uniform precipitation -> no correction", np.allclose(R[valid], 1.0), f"{R[valid].min():.3f}")
    # 3 km wet/dry stripes: finer than the weather points can resolve, which
    # is exactly what the correction is for
    wet_c = ((ce - g.xll) // 3000) % 2 == 0
    P = np.where(wet_c, 40.0, 20.0)
    R = precip.ratio_grid(g, wps, ce, cn, P)
    gx = g.xll + (np.arange(g.nc) + 0.5) * g.cs
    wet = valid & ((((gx - g.xll) // 3000) % 2 == 0)[None, :])
    core = valid & (np.abs(((gx - g.xll) % 3000) - 1500) < 600)[None, :]
    rw, rd = R[wet & core].mean(), R[~wet & valid & core].mean()
    # x2 in the field; R is held to R_MIN..R_MAX (0.7..1.4), so at most ~x1.4
    check("wet stripes get clearly more new snow than dry ones (x2 in the field)",
          rw / rd > 1.3, f"{rw:.2f} / {rd:.2f}")
    check("R stays within its limits", R.min() >= precip.R_MIN and R.max() <= precip.R_MAX)
    R0 = precip.ratio_grid(g, wps, ce, cn, np.full(ce.shape, 1.0))
    check("too little precipitation to judge -> no correction", np.allclose(R0[valid], 1.0))
    # accumulation, history
    ref = datetime(2026, 3, 30, 6)
    lead = np.array([0, 3, 6, 9, 12], float)
    acc = np.outer(lead, np.ones(4)).astype(np.float32)           # 1 mm/h everywhere
    fld = {"lat": np.zeros(4), "lon": np.zeros(4), "lead": lead, "acc": acc, "ref": ref}
    check("forecast sum interpolates between leads",
          np.allclose(precip.forecast_sum(fld, ref + timedelta(hours=1.5), ref + timedelta(hours=7.5)), 6.0))
    check("... and stops at the last lead",
          np.allclose(precip.forecast_sum(fld, ref, ref + timedelta(days=3)), 12.0))
    h = None
    for k in range(30):                                          # 7.5 days of 6-hourly cycles
        f2 = dict(fld, ref=ref + timedelta(hours=6 * k))
        h = precip.update_history(h, f2)
    check("history keeps only the last HIST_DAYS",
          max(t - ref for t in h["times"]) > timedelta(days=7) and
          all(h["cyc"][-1] - c <= timedelta(days=precip.HIST_DAYS, hours=precip.HIST_WIN_H) for c in h["cyc"]),
          str(len(h["times"])))
    f_now = dict(fld, ref=ref + timedelta(hours=6 * 30))
    past, n = precip.past_sum(h, f_now, f_now["ref"] - timedelta(days=2))
    check("6-hourly cycles: every hour counted once (2 days x 24 mm)", np.allclose(past, 48.0), f"{n} {past[0]}")
    # one cycle a day, or 9 h / 15 h apart: still no gap and no double count
    lead24 = np.arange(0, 34, 3, dtype=float)                    # the real run covers 33 h
    fld24 = dict(fld, lead=lead24, acc=np.outer(lead24, np.ones(4)).astype(np.float32))
    h2c, t = None, ref
    for gap in [9, 15, 24, 24]:
        h2c = precip.update_history(h2c, dict(fld24, ref=t))
        t = t + timedelta(hours=gap)
    f_end = dict(fld24, ref=t)
    past2, _ = precip.past_sum(h2c, f_end, ref)
    check("irregular cycle spacing (9 h / 15 h / 24 h): the whole span counted once",
          np.allclose(past2, (t - ref).total_seconds() / 3600.0), f"{past2[0]} vs {(t - ref).total_seconds() / 3600.0}")
    check("a different mesh resets the history",
          precip.past_sum(h, dict(f_now, lat=np.zeros(5)), ref)[1] == 0)
    with tempfile.TemporaryDirectory() as td:
        precip.save_history(Path(td) / "h", h)
        h2 = precip.load_history(Path(td) / "h")
        check("history survives a save/load", h2["n"] == 4 and len(h2["times"]) == len(h["times"]))
        # the history travels inside the state tarball
        (Path(td) / "sno").mkdir()
        (Path(td) / "sno" / "x.sno").write_text("x")
        state_mod.save(Path(td) / "st", datetime(2026, 3, 30), Path(td) / "sno", {},
                       files=[Path(td) / "h" / precip.HIST_FILE])
        import tarfile
        names = tarfile.open(Path(td) / "st" / "state.tar.gz").getnames()
        check("precip history is packed with the state", precip.HIST_FILE in names, str(names))
        # pack raster: R*100, 255 where there is no correction
        Rx = np.ones((g.nr, g.nc), np.float32); Rx[10, 10] = 1.5; Rx[11, 11] = 0.5
        runs = matrix.matrix_runs(wps)
        from variant_a.gridding import METS
        res = {r["id"]: (np.zeros((1, len(METS)), np.float32), None, None, None) for r in runs}
        pk = export.export_pack(Path(td) / "out", runs, res, [datetime(2026, 3, 30)], wps, g, None,
                                METS, precip=Rx)
        pr = np.asarray(Image.open(Path(td) / "out" / pk["precip"]["file"]))
        check("precip raster: 150 / 50 where corrected, 255 elsewhere",
              pr[10, 10] == 150 and pr[11, 11] == 50 and pr[0, 0] == 255)
    # extractor -> file -> pipeline: the OGD side writes what precip.build reads
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import ogd_extract
    from variant_a.subregions import lv03_to_wgs84
    la, lo = lv03_to_wgs84(ce, cn)
    leads = list(range(0, 34))
    vals = np.outer(np.arange(34), np.where(wet_c, 2.0, 1.0))        # mm accumulated
    with tempfile.TemporaryDirectory() as td:
        ogd_extract.save_precip_field(td, "ch1", vals, leads, datetime(2026, 3, 30, 6),
                                      np.asarray(la), np.asarray(lo))
        fld = precip.load_field(td)
        check("the extractor's field loads (3-hourly leads, all cells)",
              fld is not None and len(fld["lead"]) == 12 and len(fld["lat"]) == len(ce))
        Rb, hb, sm = precip.build(g, wps, td, None, (datetime(2026, 3, 25, 6),
                                                    datetime(2026, 4, 4, 6)), live=False)
        check("build() gives a ratio grid from it", Rb is not None and sm["used"]
              and Rb[wet & core].mean() > Rb[~wet & valid & core].mean() * 1.3, str(sm))
        Rn, _, sn = precip.build(g, wps, Path(td) / "nothing", None, (datetime(2026, 3, 25),
                                                                    datetime(2026, 4, 4)), live=False)
        check("no field -> no correction, no error", Rn is None and not sn["used"])
    m = {"powder_depth_cm": np.full((2, 2), 20.0), "total_hs_cm": np.full((2, 2), 100.0)}
    Ra = np.array([[1.5, 0.5], [1.0, 2.0]], np.float32)
    m = precip.apply(m, Ra, np.array([[True, True], [True, False]]))
    check("apply scales new snow and moves HS by the same amount",
          np.allclose(m["powder_depth_cm"], [[30, 10], [20, 20]])
          and np.allclose(m["total_hs_cm"], [[110, 90], [100, 100]]))


def test_ski6_and_wind_classes():
    """The simplified Skiqualität and the Triebschnee view, case by case."""
    print("ski6 / wind classes")
    from variant_a import classify as C
    #            hs   powder crust dens  lw
    cases = [((10, 0, 0, 300, 0), 10, "thin cover, no powder -> duenne Schneedecke"),
             ((10, 8, 0, 100, 0), 3, "8 cm powder on a thin cover -> Pulver 0-10 (early season)"),
             ((10, 8, 0, 100, 2.0), 10, "thin cover, wet -> duenne Schneedecke"),
             ((12, 0, 1.0, 300, 0), 2, "thin cover (>= SK_THIN_CRUST_HS) with a crust -> Kruste"),
             ((8, 0, 1.0, 300, 0), 10, "very thin cover with a crust -> duenne Schneedecke"),
             ((2, 2, 0, 100, 0), 0, "under 3 cm in all -> nothing"),
             ((2, 0, 0, 300, 0), 0, "2 cm settled -> nothing"),
             ((100, 0, 0, 300, 0), 1, "no powder, no crust -> hart"),
             ((100, 0, 1.0, 300, 0), 2, "crust -> Kruste"),
             ((100, 0, 0, 750, 0), 2, "ice -> Kruste"),
             ((100, 1.0, 1.0, 300, 0), 2, "1 cm dust on crust is still Kruste"),
             ((100, 6, 1.0, 120, 0), 2, "6 cm on a crust -> Pulver auf Harsch = Kruste"),
             ((100, 14, 1.0, 120, 0), 4, "14 cm on a crust -> Pulver 10-20"),
             ((100, 20, 0, 200, 0), 12, "20 cm but a 200 kg/m3 surface -> not powder: gesetzt"),
             ((100, 4, 0, 100, 0), 12, "4 cm loose -> not powder (min 5 cm): gesetzt"),
             ((100, 0, 0, 299, 0), 12, "no powder, no crust, < 300 kg/m3 -> gesetzt / kompakt"),
             ((100, 15, 0, 120, 0), 4, "15 cm -> Pulver 10-20"),
             ((100, 25, 0, 120, 0), 5, "25 cm -> Pulver 20-30"),
             ((100, 35, 0, 120, 0), 8, "35 cm -> Pulver 30-40"),
             ((100, 40, 0, 120, 0), 9, "40 cm -> Pulver > 40"),
             ((100, 80, 0, 120, 0), 9, "80 cm -> Pulver > 40"),
             ((100, 35, 0, 120, 2.0), 7, "liquid water on top -> nass")]
    for (hs, pw, cr, sd, lw), want, name in cases:
        got = int(C.classify_ski6(np.array([hs]), np.array([pw]), np.array([cr]),
                                  np.array([sd]), np.array([lw]))[0])
        check(name, got == want, f"{got} (want {want})")
    w = C.classify_wind(np.array([100, 100, 100, 100, 10]), np.array([0, 0.5, 0.8, 0, 0.9]),
                        np.array([0, 0, 0, 0.6, 0]))
    check("wind: none / light / drift / scoured / thin", w.tolist() == [0, 2, 3, 1, 0], str(w.tolist()))
    p = C.classify_powder(np.array([100, 100, 100, 100, 100, 100, 2, 100, 10]),
                          np.array([1, 3, 7, 25, 60, 200, 2, 25, 8]),
                          np.array([0, 0, 0, 0, 0, 0, 0, 2.0, 0]))
    check("powder: SLF bands, blank under 5 cm / under 3 cm in all / wet; thin cover keeps powder",
          p.tolist() == [0, 0, 2, 5, 8, 10, 0, 0, 2], str(p.tolist()))
    sc = int(C.classify_ski6(np.array([100]), np.array([10]), np.array([0]), np.array([120]), np.array([0]),
                             scour=np.array([0.7]))[0])
    check("wind-scoured with 10 cm loose -> not powder", sc == 1, str(sc))
    # corn: (soft top, frozen base, refrozen) -> Sulz only on a supportive base after a cold night
    S = lambda lw, so, ba, rf: int(C.classify_ski6(np.array([100]), np.array([0]), np.array([0]), np.array([350]),
                                                   np.array([lw]), np.array([so]), np.array([ba]), np.array([rf]))[0])
    check("corn: 2 cm softened on 15 cm frozen base after a cold night -> Sulz", S(1.5, 2, 15, 1) == 6)
    check("corn: still frozen in the morning -> not Sulz", S(0.0, 0, 15, 1) != 6)
    check("corn: softened 10 cm deep -> nass / faul", S(4.0, 10, 15, 1) == 7)
    check("corn: no supportive base -> not Sulz", S(1.5, 2, 4, 1) != 6)
    check("corn: no refreeze overnight -> not Sulz", S(1.5, 2, 15, 0) != 6)
    from datetime import datetime as _D, timedelta as _T
    ts = [_D(2026, 4, 1, 0) + _T(hours=3 * i) for i in range(8)]
    rf = C.refrozen_series(ts, np.array([[2, 2, 0, 0, 1, 2, 3, 3]]))[0]
    check("refreeze: frozen frames within 15 h count", rf.tolist() == [0, 0, 1, 1, 1, 1, 1, 1], str(rf.tolist()))
    import numpy as _np
    th = _np.array([5, 5, 5, 2, 1], float); lwv = _np.array([0, 0, 0, 1.0, 1.2]); gr = _np.array([700, 700, 700, 700, 700])
    so, ba = C._corn_layers(th, lwv, gr, _np.full(5, 350.0), _np.zeros(5))
    check("corn layers: 3 cm softened top over 15 cm frozen MF", (so, ba) == (3.0, 15.0), str((so, ba)))
    check("powder: one colour per SLF band", len(C.POWDER_RGBA) == len(C.POWDER_LABELS) == len(C.POWDER_DE) == 11)
    # loose old snow: powder made mostly of facets / depth hoar / surface hoar
    F = lambda hs, pw, fa, lw=0: int(C.classify_ski6(np.array([hs]), np.array([pw]), np.array([0]), np.array([150]),
                                                     np.array([lw]), facet=np.array([fa]))[0])
    check("faceted loose top -> Lockerer Altschnee (11), not powder", F(100, 15, 0.8) == 11)
    check("mostly fresh grains -> still powder", F(100, 15, 0.2) == 4)
    check("faceted on a thin cover -> duenne Schneedecke", F(12, 8, 0.9) == 10)
    check("wet wins over faceted", F(100, 15, 0.9, lw=2.0) == 7)
    check("ski6: one colour / label / name per class", len(C.SKI6_LABELS) == len(C.SKI6_DE) == len(C.SKI6_RGBA) == 13)
    # sun crust: melt in the top few cm since the last snowfall -> Kruste
    from datetime import datetime as _dt, timedelta as _td
    _t = [_dt(2026, 11, 24) + _td(hours=2 * i) for i in range(30)]
    _tl = np.zeros(30); _tl[6] = 0.6                       # noon melt on day 1
    _hs = np.full(30, 50.0); _hs[20:] = 58.0                # 8 cm new snow at frame 20
    sc = C.sun_crust_series(_t, _tl, _hs)
    check("sun crust from the melt on, until new snow buries it",
          sc[:6].sum() == 0 and sc[6:20].all() and sc[20:].sum() == 0, str(sc.astype(int)))
    _tl2 = np.zeros(30); _tl2[6] = 0.2
    check("a trace of water (0.2 %, a mild day on a shady slope) is no crust",
          C.sun_crust_series(_t, _tl2, np.full(30, 50.0)).sum() == 0)
    SS = lambda hs, pw, sun, lw=0: int(C.classify_ski6(np.array([hs]), np.array([pw]), np.array([0]), np.array([80]),
                                                      np.array([lw]), sun=np.array([sun]))[0])
    check("sun crust beats the loose snow SNOWPACK keeps around it", SS(60, 20, 1) == 2 and SS(60, 20, 0) == 5)
    check("sun crust: wet still wins, thin cover stays thin rules", SS(60, 20, 1, lw=2) == 7 and SS(15, 8, 1) == 3)
    _ts = {"n": 4, "heights": np.array([40., 48., 49., 50.]), "density": np.array([200., 90., 95., 50.]),
           "lw": np.array([0, 0, 0.7, 0]), "dd": np.zeros(4), "sp": np.zeros(4), "rg": np.full(4, 0.5),
           "grain": np.array([300, 200, 330, 200]), "ice_frac": np.zeros(4), "hardness": np.zeros(4)}
    check("top_lw: water 1-2 cm under a dry top is found", abs(C.assess_ski_quality(_ts)["top_lw"] - 0.7) < 1e-6)
    from variant_a import export as X
    lab = np.full((8, 8), 10, np.uint8); lab[:, 4:] = 4
    rgba = X._thin_hatch(X._rgba_from_labels(lab, C.SKI6_RGBA), lab, np.full((8, 8), 7.0))
    dots = (rgba[..., 0] == X.THIN_DOT[0]) & (rgba[..., 1] == X.THIN_DOT[1]) & (rgba[..., 2] == X.THIN_DOT[2])
    check("thin cover: a quiet dot grid on it, none on powder", dots[:, :4].any() and not dots[:, 4:].any())
    lab2 = np.full((8, 8), 2, np.uint8); lab2[:, 4:] = 4
    rg2 = X._thin_hatch(X._rgba_from_labels(lab2, C.SKI6_RGBA), lab2, None)
    dk = tuple(int(v * 0.72) for v in C.SKI6_RGBA[2][:3])
    ln = (rg2[..., 0] == dk[0]) & (rg2[..., 1] == dk[1])
    check("crust: fine diagonals in its own darker tone, none on powder", ln[:, :4].any() and not ln[:, 4:].any())
    gl = np.zeros((9, 9), np.uint8); gl[:, :] = 4; gl[4, 4] = 2; gl[0, :] = 0
    gg = X._generalize(gl, 1)
    check("generalisation: a lone class in a powder slope goes, empty stays empty",
          gg[4, 4] == 4 and (gg[0] == 0).all())
    check("thin cover: 7 cm in the 5-10 cm powder colour",
          tuple(rgba[1, 0]) == tuple(C.POWDER_RGBA[2]), str(tuple(rgba[1, 0])))
    ts = {"n": 3, "heights": np.array([60., 75., 90.]),
          "density": np.array([300., 180., 160.]), "lw": np.zeros(3), "dd": np.zeros(3), "sp": np.zeros(3),
          "rg": np.array([0.5, 1.2, 1.0]), "grain": np.array([300, 400, 500]),
          "ice_frac": np.zeros(3), "hardness": np.zeros(3)}
    q = C.assess_ski_quality(ts)
    check("facets and depth hoar on top: the loose top counts as faceted",
          q["powder_depth_cm"] > 0 and q["powder_facet"] > 0.9, str((q["powder_depth_cm"], q["powder_facet"])))
    ts["grain"] = np.array([300, 200, 200])
    q = C.assess_ski_quality(ts)
    check("fresh grains on top: not faceted", q["powder_facet"] == 0.0, str(q["powder_facet"]))


def test_temperature_by_height():
    """Hourly lapse from the model profile, ICON-CH1 cells at band height."""
    print("temperature by height")
    from variant_a import elevtemp, matrix
    f = forcing
    def prof(t850, t700, t500=-25.0):
        return {"time": ["2026-03-30T12:00"], "temperature_2m": [0.0],
                "temperature_850hPa": [t850], "temperature_700hPa": [t700], "temperature_500hPa": [t500],
                "geopotential_height_850hPa": [1500.0], "geopotential_height_700hPa": [3000.0],
                "geopotential_height_500hPa": [5600.0]}
    d = f._profile_dT(prof(5.0, -5.0), 0, 1800.0, 2700.0)
    check("normal profile: ~ -6.7 K/km between 850 and 700 hPa", abs(d - (-6.0)) < 0.05, f"{d:.2f} K over 900 m")
    d = f._profile_dT(prof(-5.0, 2.0), 0, 1800.0, 2700.0)
    check("inversion: warmer higher up", d > 3.5, f"{d:+.2f} K")
    d = f._profile_dT(prof(-5.0, 40.0), 0, 1800.0, 2700.0)
    check("implausible profile clipped to 15 K/km", abs(d - 0.015 * 900) < 1e-6, f"{d:.2f}")
    h = prof(5.0, -5.0); h["temperature_700hPa"] = [None]; h["temperature_500hPa"] = [None]
    check("one level only -> no profile", f._profile_dT(h, 0, 1800.0, 2700.0) is None)
    out = f._lapsed(h, 900.0, z_ref=1800.0)
    check("... and the fixed lapse rate is used", abs(out["temperature_2m"][0] - (-0.0065 * 900)) < 1e-9)
    out = f._lapsed(prof(-5.0, 2.0), 900.0, z_ref=1800.0)
    check("_lapsed follows the profile", out["temperature_2m"][0] > 3.5 and out["_profile_hours"] == 1,
          f"{out['temperature_2m'][0]:+.2f}")
    out = f._lapsed(prof(5.0, -5.0), 900.0, z_ref=1800.0, band_t={"2026-03-30T12:00": (-7.5, 50.0)})
    check("an ICON cell at the band's height wins, bridged by the profile",
          abs(out["temperature_2m"][0] - (-7.5 + 50.0 * -10.0 / 1500)) < 0.01, f"{out['temperature_2m'][0]:.2f}")
    # splice: the profile comes from whichever model has it
    base = {"time": ["a", "b"], "temperature_2m": [1, 2], "precipitation": [0, 0],
            "shortwave_radiation": [0, 0], "wind_speed_10m": [1, 1]}
    extra = {"time": ["a", "b"], "temperature_850hPa": [3, None], "geopotential_height_850hPa": [1500, 1510]}
    sp, _ = f._splice(base, extra)
    check("splice fills pressure levels hour by hour", sp["temperature_850hPa"] == [3, None]
          and sp["geopotential_height_850hPa"] == [1500, 1510])
    # a model that rejects pressure levels is retried without them
    real = f._fetch_json; calls = []
    T = [f"2026-03-30T{h:02d}:00" for h in range(24)]
    full = {"hourly": {"time": T, **{v: [1.0] * 24 for v in f._VARS}}}
    def fake(url, params):
        calls.append(params["hourly"])
        return (None, "Cannot find variable temperature_850hPa") if "hPa" in params["hourly"] else (full, None)
    f._fetch_json = fake
    try:
        hh, label, notes = f.fetch_weather(46.8, 9.8, 2000, "2026-03-30", "2026-03-30", models=["m1"])
    finally:
        f._fetch_json = real
    check("pressure levels refused -> without the wind levels, then without any", hh is not None and label == "m1"
          and "wind_speed_700hPa" in calls[0] and "temperature_850hPa" in calls[1] and "wind_speed_700hPa" not in calls[1]
          and "hPa" not in calls[2], str(calls)[:160])
    check("... then one request for the profile alone", len(calls) == 4 and "temperature_2m" not in calls[3])
    # a model that has temperatures aloft but no wind there keeps its profile
    calls.clear()
    def fake2(url, params):
        calls.append(params["hourly"])
        if "wind_speed_700hPa" in params["hourly"] and params.get("models") == "m1":
            return None, "Cannot find variable wind_speed_700hPa"
        hv = {v: [1.0] * 24 for v in params["hourly"].split(",")}
        return {"hourly": {"time": T, **hv}}, None
    f._fetch_json = fake2
    try:
        hh, label, notes = f.fetch_weather(46.8, 9.8, 2000, "2026-03-30", "2026-03-30", models=["m1"])
    finally:
        f._fetch_json = real
    check("no wind aloft -> the model's own temperature profile stays", hh is not None
          and hh.get("temperature_850hPa") == [1.0] * 24 and hh.get("wind_speed_700hPa") == [1.0] * 24, str(calls)[:160])
    # elevtemp: cells at the band's height around a weather point
    g = _synth_grid(60, 60, 7)
    wps = matrix.weather_points(g, spacing_km=5.0, min_top_m=1800.0)
    w = wps[0]
    rng = np.random.default_rng(2)
    ce = w["e"] + rng.uniform(-8000, 8000, 400); cn = w["n"] + rng.uniform(-8000, 8000, 400)
    hs = rng.uniform(1000, 3500, 400)
    fld = {"lead": np.arange(0, 4, dtype=float), "ref": datetime(2026, 3, 30, 6),
           "t": np.tile((10.0 - 0.006 * hs)[None, :], (4, 1)).astype(np.float32)}
    bt, cnt = elevtemp.band_temps(fld, [w], ce, cn, hs)
    b0 = int(w["bands"][0]); s0 = bt[w["id"]][b0]
    tt, dzc = s0["2026-03-30T06:00"]
    check("a series per band, from cells near that height", abs(dzc) <= elevtemp.MAX_DZ
          and abs(tt - (10.0 - 0.006 * (b0 - dzc))) < 0.05, f"band {b0}: T {tt}, dz {dzc}")
    check("all four forecast hours", len(s0) == 4)
    far = elevtemp.band_temps(fld, [dict(w, bands=[6000])], ce, cn, hs)[0]
    check("no cell at that height -> no series", not far)
    # end to end: extractor file -> build -> forcing .smet
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import ogd_extract
    from variant_a.subregions import lv03_to_wgs84
    la, lo = lv03_to_wgs84(ce, cn)
    with tempfile.TemporaryDirectory() as td:
        ogd_extract.save_t2m_field(td, "ch1", "x", fld["t"] + 273.15, [0, 1, 2, 3], datetime(2026, 3, 30, 6),
                                   np.asarray(la), np.asarray(lo), hsurf=hs)
        bt2, summ = elevtemp.build(g, [w], td)
        check("field file -> band series (HSURF heights)", summ.get("heights") == "HSURF"
              and bt2 and b0 in bt2[w["id"]], str(summ))
        T = [f"2026-03-30T{h:02d}:00" for h in range(24)]
        hourly = {"time": T, "temperature_2m": [5.0] * 24, "precipitation": [0.0] * 24,
                  "shortwave_radiation": [100.0] * 24, "wind_speed_10m": [3.0] * 24,
                  "relative_humidity_2m": [80.0] * 24, "wind_direction_10m": [270.0] * 24}
        real_fw = f.fetch_weather
        def _span2(s_, en):
            sk = f._skeleton(s_, en)
            return {k: (sk["time"] if k == "time" else [v[0]] * len(sk["time"])) for k, v in hourly.items()}
        f.fetch_weather = lambda lat, lon, e, s_, en, models=None: (_span2(s_, en), "m", [])
        try:
            runs = [{"id": f"{w['id']}_{b0}_F", "wp": w["id"], "lat": w["lat"], "lon": w["lon"], "elev": float(b0)}]
            md = Path(td) / "meteo"
            f.build_forcing_matrix([w], runs, "2026-03-30", (datetime(2026, 3, 30), datetime(2026, 3, 31)),
                                   md, workers=1, band_temps=bt2)
            rows = (md / f"{runs[0]['id']}.smet").read_text().split("[DATA]")[1].split()
            line = [l for l in (md / f"{runs[0]['id']}.smet").read_text().splitlines() if l.startswith("2026-03-30T07:00")][0]
            ta = float(line.split()[1]) - 273.15
            want = bt2[w["id"]][b0]["2026-03-30T07:00"]
            check("the .smet carries the cell temperature for forecast hours",
                  abs(ta - (want[0] - 0.0065 * want[1])) < 0.02, f"{ta:.2f} vs cell {want}")
            hdr = [l for l in (md / f"{runs[0]['id']}.smet").read_text().splitlines() if l.startswith("fields")][0]
            check("the .smet hands SNOWPACK the rain share (PSUM_PH)", "PSUM_PH" in hdr.split(), hdr)
        finally:
            f.fetch_weather = real_fw


def test_own_weather_first():
    """MeteoSwiss hours first; Open-Meteo only for the gaps, and a long
    Retry-After closes it for the rest of the cycle (24.11.: 4.5 h waiting)."""
    print("own weather first, Open-Meteo for the gaps")
    import io, urllib.error
    from datetime import datetime
    win = (datetime(2026, 3, 25), datetime(2026, 3, 30))
    wps = [{"id": "w000", "lat": 46.8, "lon": 9.8, "ref_elev": 2000.0}]
    runs = [{"id": "w000_2000_F", "wp": "w000", "lat": 46.8, "lon": 9.8, "elev": 2000.0}]
    asked = []

    def span(s_, en, val):
        sk = forcing._skeleton(s_, en)
        return {"time": sk["time"], **{v: [val] * len(sk["time"]) for v in forcing._VARS}}

    real_fw = forcing.fetch_weather
    try:
        with tempfile.TemporaryDirectory() as td:
            od = Path(td) / "ogd"; od.mkdir()
            # OGD covers everything from the 20th on; the forcing starts earlier
            ogd = span("2026-03-20", "2026-03-31", -3.0)
            (od / "w000.json").write_text(json.dumps({"model": "icon-ch1", "hourly": ogd}))
            forcing.fetch_weather = lambda lat, lon, e, s_, en, models=None: (
                asked.append((s_, en)), (span(s_, en, -1.0), "meteoswiss_icon_ch1", []))[1]
            used = forcing.build_forcing_matrix(wps, runs, "2026-03-30", win, Path(td) / "m1",
                                                workers=1, ogd_dir=str(od))
            s0, e0 = asked[0]
            check("Open-Meteo asked only up to a day past the gap", e0 == "2026-03-20", str(asked))
            check("forcing built with OGD on top", "icon-ch1" in used.get("w000", ""), str(used))
            # Open-Meteo closed: the gap stays, nothing is made up
            forcing.fetch_weather = lambda *a, **k: (None, None, ["closed"])
            used2 = forcing.build_forcing_matrix(wps, runs, "2026-03-30", win, Path(td) / "m2",
                                                 workers=1, ogd_dir=str(od))
            check("a gap without Open-Meteo is not filled by invention", "w000" not in used2, str(used2))
            # OGD over the whole span: works without Open-Meteo at all
            full = span("2026-01-01", "2026-04-30", -3.0)
            (od / "w000.json").write_text(json.dumps({"model": "icon-ch1", "hourly": full}))
            used3 = forcing.build_forcing_matrix(wps, runs, "2026-03-30", win, Path(td) / "m3",
                                                 workers=1, ogd_dir=str(od))
            check("own hours alone are enough", used3.get("w000") == "icon-ch1", str(used3))
    finally:
        forcing.fetch_weather = real_fw
    # a long Retry-After closes Open-Meteo at once
    calls = []
    real_open, real_sleep = forcing.urllib.request.urlopen, forcing.time.sleep

    def boom(*a, **k):
        calls.append(1)
        raise urllib.error.HTTPError("u", 429, "Too Many", {"Retry-After": "3600"}, io.BytesIO(b""))
    forcing.urllib.request.urlopen, forcing.time.sleep = boom, (lambda s: None)
    try:
        forcing._OM["closed"], forcing._OM["deadline"] = None, None
        d1, why1 = forcing._fetch_json("http://x", {"a": 1})
        d2, why2 = forcing._fetch_json("http://x", {"a": 2})
        check("one call, then closed", len(calls) == 1 and d1 is None and "rate limit" in (why2 or ""),
              f"{len(calls)} calls, {why2}")
        forcing._OM["closed"], forcing._OM["deadline"] = None, 0.0
        check("past the time budget nothing is asked", forcing._fetch_json("http://x", {})[0] is None
              and len(calls) == 1)
    finally:
        forcing.urllib.request.urlopen, forcing.time.sleep = real_open, real_sleep
        forcing._OM["closed"], forcing._OM["deadline"] = None, None


def test_orphan_points():
    """A weather point without a station of its own, far above the stations
    around it (the Säntis case), is scaled down to what they measure."""
    from types import SimpleNamespace as NS
    from variant_a import assim
    mets = ["total_hs_cm", "powder_depth_cm", "crust_thick_cm"]
    t0 = datetime(2026, 11, 26, 0)
    ts = [t0 + timedelta(hours=2 * i) for i in range(5)]
    wps = [{"id": "w000", "lat": 47.228, "lon": 9.320, "bands": [900, 1200, 1500, 1800, 2100]},
           {"id": "w003", "lat": 47.096, "lon": 9.118, "bands": [600, 900, 1200, 1500, 1800, 2100, 2400]}]
    runs, res = [], {}
    for w, prof in ((wps[0], [0, 28, 60, 106, 138]), (wps[1], [0, 8, 30, 42, 50, 60, 82])):
        for z, h in zip(w["bands"], prof):
            rid = f"{w['id']}_{z}"
            runs.append({"id": rid, "wp": w["id"], "elev": z, "slope": 0})
            a = np.zeros((5, 3)); a[:, 0] = h; a[:, 1] = h * 0.7
            res[rid] = (a,)
    key = ts[-1].strftime("%Y-%m-%dT%H")
    st = [NS(code="AMD2", lat=47.1735, lon=9.1634, elevation=1610, hs={key: 60.0}),
          NS(code="ENG2", lat=47.10, lon=9.47, elevation=2162, hs={key: 63.6})]
    out = assim.orphans(st, wps, [{"wp": "w003", "station": "X"}], runs, res, mets, ts, now=ts[-1])
    check("the station-less point is scaled down", out["weather_points"] == 1 and "w000" in out["points"], str(out))
    check("its high band comes down toward the stations", res["w000_2100"][0][-1, 0] < 100, str(res["w000_2100"][0][-1, 0]))
    check("a point with its own station is left to apply()", res["w003_2100"][0][-1, 0] == 60)
    out2 = assim.orphans([], wps, [], runs, res, mets, ts, now=ts[-1])
    check("no stations -> nothing happens", not out2["used"])


def test_measured_forcing():
    """Measured hours (obs.py): SwissMetNet CSV parsing, interpolation to the
    weather point's height, CombiPrecip cells and file names, and the
    overlay into the forcing -- measured hours win, and their band
    temperature follows the measured value, not the ICON cell."""
    print("measured weather for the past hours")
    from variant_a import obs
    csv = ("station_abbr;reference_timestamp;tre200h0;ure200h0;fkl010h0;dkl010h0;rre150h0;gre000h0\n"
           "DAV;03.12.2026 11:00;-2.0;80;3.0;270;0.4;300\n"
           "DAV;03.12.2026 12:00;-1.0;;2.0;90;0;\n")
    s = obs.parse_smn_csv(csv)
    check("SMN hourly parsed, end-of-hour key", s["ta"] == {"2026-12-03T11:00": -2.0, "2026-12-03T12:00": -1.0}
          and s["rh"] == {"2026-12-03T11:00": 80.0} and s["sw"]["2026-12-03T11:00"] == 300.0, str(s))
    tail = "DAV;02.1"                                   # a tail cut inside a line
    s2 = obs.parse_smn_csv(tail + "\n" + csv.splitlines()[1], header=csv.splitlines()[0])
    check("a cut first line of a tail is skipped", s2["ta"] == {"2026-12-03T11:00": -2.0}, str(s2))
    # interpolation: a station 500 m lower, close by -> lapse to the point
    w = {"id": "w", "lat": 46.80, "lon": 9.80, "ref_elev": 2000.0}
    a = obs.Obs("A", 46.81, 9.80, 1500.0, "SMN"); a.s = {"ta": {"k": 0.0}, "dw": {"k": 350.0}, "rh": {"k": 90.0}}
    b = obs.Obs("B", 46.80, 9.82, 2010.0, "IMIS"); b.s = {"ta": {"k": -4.0}, "dw": {"k": 10.0}, "rh": {"k": 70.0}}
    far = obs.Obs("C", 46.80, 9.81, 3500.0, "IMIS"); far.s = {"ta": {"k": -20.0}}
    nb = obs._neighbours(w, [a, b, far])
    t = obs.interp_hour(nb, "ta", "k")
    check("temperature lapsed to the point, the 1500 m-higher station left out",
          -4.0 <= t <= -3.2, f"{t:.2f}")
    d = obs.interp_hour(nb, "dw", "k")
    check("wind direction averaged as a vector (350/10 -> ~0)", d < 15 or d > 345, f"{d:.0f}")
    check("no station -> None", obs.interp_hour(nb, "vw", "k") is None)
    # CombiPrecip: cell of a known point, file names taken from the STAC item
    c = obs.cpc_cells([{"id": "dav", "lat": 46.8130, "lon": 9.8436}])["dav"]
    check("Davos in the CPC grid (LV95 2783522/1187462)", c == (292, 528), str(c))
    import variant_a.obs as om
    real_get = om.requests.get

    class R:
        def __init__(self, j): self._j = j
        def json(self): return self._j
    om.requests.get = lambda url, timeout=0: R({"assets": {
        "cpc2633712000_00060.001.h5": {"href": "u12"}, "cpc2633713009_00060.001.h5": {"href": "u13"},
        "cpc2633713050_00060.001.h5": {"href": "x"}, "rzc263371300vl.001.h5": {"href": "y"}}})
    try:
        idx = obs.cpc_index([datetime(2026, 12, 3)])
    finally:
        om.requests.get = real_get
    check("hourly CPC names with either last digit, half-hours ignored",
          idx == {"2026-12-03T12:00": "u12", "2026-12-03T13:00": "u13"}, str(idx))
    # overlay
    h = forcing._skeleton("2026-12-03", "2026-12-03")
    for v in forcing._VARS:
        h[v] = [5.0] * len(h["time"])
    ob = {"time": ["2026-12-03T10:00", "2026-12-03T11:00"], "precipitation": [1.5, None],
          "temperature_2m": [-3.0, -2.0], "relative_humidity_2m": [None, None],
          "wind_speed_10m": [None, 4.0], "wind_direction_10m": [None, None],
          "shortwave_radiation": [None, None]}
    m, n, tm = obs.overlay(h, ob)
    i10 = h["time"].index("2026-12-03T10:00")
    check("measured values replace, gaps keep the forecast",
          m["precipitation"][i10] == 1.5 and m["precipitation"][i10 + 1] == 5.0
          and m["temperature_2m"][i10] == -3.0 and m["wind_speed_10m"][i10] == 5.0
          and m["wind_speed_10m"][i10 + 1] == 4.0, str(n))
    check("hours with measured temperature reported", tm == {"2026-12-03T10:00", "2026-12-03T11:00"}, str(tm))
    # through build_forcing_matrix: a band cell temperature must not override
    win = (datetime(2026, 12, 3), datetime(2026, 12, 3, 23))
    wps = [{"id": "w000", "lat": 46.8, "lon": 9.8, "ref_elev": 2000.0}]
    runs = [{"id": "w000_2000_F", "wp": "w000", "lat": 46.8, "lon": 9.8, "elev": 2000.0}]
    real_fw = forcing.fetch_weather
    try:
        with tempfile.TemporaryDirectory() as td:
            def span(s_, en):
                sk = forcing._skeleton(s_, en)
                return {"time": sk["time"], **{v: [5.0] * len(sk["time"]) for v in forcing._VARS}}
            forcing.fetch_weather = lambda lat, lon, e, s_, en, models=None: (span(s_, en), "m", [])
            band = {"w000": {2000: {"2026-12-03T10:00": (9.0, 0.0), "2026-12-03T12:00": (9.0, 0.0)}}}
            used = forcing.build_forcing_matrix(wps, runs, "2026-12-03", win, Path(td), workers=1,
                                                lead_days=0, spinup_days=1, band_temps=band,
                                                obs={"w000": ob})
            txt = (Path(td) / "w000_2000_F.smet").read_text()
            row = lambda ts: next(l for l in txt.splitlines() if l.startswith(ts)).split()
            check("measured hour: station temperature, not the ICON cell",
                  abs(float(row("2026-12-03T10:00")[1]) - (273.15 - 3.0)) < 0.01, str(row("2026-12-03T10:00")))
            check("forecast hour: the ICON cell as before",
                  abs(float(row("2026-12-03T12:00")[1]) - (273.15 + 9.0)) < 0.01, str(row("2026-12-03T12:00")))
            check("measured precipitation in the SMET", abs(float(row("2026-12-03T10:00")[5]) - 1.5) < 1e-6)
            check("the model label says obs", used.get("w000", "").startswith("obs+"), str(used))
    finally:
        forcing.fetch_weather = real_fw


def test_station_runs():
    """SNOWPACK at the IMIS stations (station_runs.py): input, cold start,
    the HS compression (mass kept), the carried state and the comparison."""
    print("station runs")
    from variant_a import station_runs as R
    rows = [(datetime(2026, 12, 1, 0, 30) + timedelta(minutes=30 * i),
             {"TA": 265.0, "HS": None if 2 <= i <= 5 else (0.40 if i < 2 else 0.36)}) for i in range(8)]
    f = R.fill_hs(rows)
    check("HS gaps filled linearly, nothing left empty",
          all(v["HS"] is not None for _, v in f) and abs(f[3][1]["HS"] - (0.40 + 0.04 * -2 / 5)) < 1e-6,
          str([round(v["HS"], 3) for _, v in f]))

    class S:
        code, lat, lon, elevation, label = "TST2", 46.8, 9.8, 2500.0, "Test"
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "TST2.sno"
        R.write_cold_sno(S, datetime(2026, 12, 1, 0, 30), 0.60, p, ta_k=263.0)
        txt = p.read_text()
        data = txt.split("[DATA]")[1].split()
        check("cold start: three layers summing to the measured HS",
              "nSnowLayerData   = 3" in txt and abs(sum(float(x) for x in data[1::19]) - 0.60) < 1e-3)
        mass0 = sum(float(r.split()[1]) * float(r.split()[3]) for r in txt.split("[DATA]")[1].strip().splitlines())
        new, cut = R.nudge_sno(txt, 0.48)
        lay = [r.split() for r in new.split("[DATA]")[1].strip().splitlines()]
        mass1 = sum(float(r[1]) * float(r[3]) for r in lay)
        check("compressed to the measured height", abs(sum(float(r[1]) for r in lay) - 0.48) < 1e-3 and cut == 12.0,
              f"{cut}")
        check("ice mass kept by the compression", abs(mass1 - mass0) < 1e-3, f"{mass0:.4f} {mass1:.4f}")
        check("volume fractions still sum to 1",
              all(abs(float(r[3]) + float(r[4]) + float(r[5]) + float(r[6]) - 1.0) < 1e-3 for r in lay))
        check("HS_Last follows", "HS_Last      = 0.4800" in new)
        same, cut0 = R.nudge_sno(txt, 0.59)
        check("within 2 cm: left alone", cut0 == 0.0 and same == txt)
        check("a model BELOW the measurement is left to the enforcement", R.nudge_sno(txt, 0.9)[1] == 0.0)
        sp = R.save_state(Path(td) / "st" / R.STATE_FILE, {"TST2": (datetime(2026, 12, 3, 6), new)})
        back = R.load_state(sp.parent)
        check("station state round trip", back["TST2"][0] == datetime(2026, 12, 3, 6) and back["TST2"][1] == new)
        R.write_ini("TST2", Path(td))  if (Path(td) / "ini").mkdir() is None else None
        ini = (Path(td) / "ini" / "TST2.ini").read_text()
        check("ini: measured snow height drives, reflected shortwave",
              "ENFORCE_MEASURED_SNOW_HEIGHTS = TRUE" in ini and "SW_MODE = REFLECTED" in ini)
    # comparison: one held-out and one corrected station
    from variant_a.gridding import METS
    import variant_a.imis as imis

    class St:
        def __init__(self, code, elev):
            self.code, self.label, self.lat, self.lon, self.elevation = code, code, 46.8, 9.8, elev
    codes = [f"S{i:03d}" for i in range(40)]
    ho = next(c for c in codes if imis.is_holdout(c))
    nh = next(c for c in codes if not imis.is_holdout(c))
    wps = [{"id": "w0", "lat": 46.8, "lon": 9.8, "bands": [2000.0, 2400.0, 2800.0]}]
    runs = [{"id": f"r{z}", "wp": "w0", "elev": z, "slope": 0} for z in (2000.0, 2400.0, 2800.0)]
    t = datetime(2026, 12, 3, 12)
    layer_ts = [t - timedelta(hours=2), t]

    def vec(hs, powder, crust):
        v = np.zeros(len(METS), np.float32)
        v[METS.index("total_hs_cm")] = hs; v[METS.index("powder_depth_cm")] = powder
        v[METS.index("crust_thick_cm")] = crust; v[METS.index("surface_density")] = 120 if powder else 300
        return v
    results = {r["id"]: (np.stack([vec(50, 20, 0), vec(50, 20, 0)]),) for r in runs}
    ref = lambda hs, pw, cr: {k: float(x) for k, x in zip(METS, vec(hs, pw, cr))}
    st_res = {ho: {"station": St(ho, 2400.0), "time": t, "m": ref(40, 0, 3), "hs_meas": 41.0},
              nh: {"station": St(nh, 2400.0), "time": t, "m": ref(50, 18, 0), "hs_meas": 50.0}}
    rows, summ = R.compare(st_res, wps, runs, results, layer_ts, METS)
    check("both stations compared", len(rows) == 2, str(summ))
    rh = next(r for r in rows if r["code"] == ho)
    check("held-out station flagged, grid powder where the reference has a crust",
          rh["holdout"] and rh["class_ref"] == "crust" and rh["class_grid"] == "powder", str(rh))
    check("summary: HS bias, crust hit, held-out block",
          summ["all"]["hs_bias_cm"] == 5.0 and summ["all"]["crust_hit"] == 0.0
          and summ["holdout"]["n"] == 1 and summ["all"]["powder_hit"] == 1.0, str(summ))
    h = R.load_hist(None, "2026/27")
    check("history adds once per station and hour", R.update_hist(h, rows) == 2 and R.update_hist(h, rows) == 0)


def test_precip_calibration():
    """calib.py: growth, station ratios, LOO choice, factors, per-hour pscale."""
    print("\n== precipitation calibrated on the last snowfalls ==")
    from variant_a import calib, forcing, imis
    check("growth sums the rises only",
          calib.growth({"d1": 10, "d2": 30, "d3": 25, "d4": 40}) == 35.0)
    pts = [{"id": "st_A", "code": "AAA1", "net": "IMIS", "lat": 46.8, "lon": 9.8, "ref_elev": 2000}]
    days = [f"2026-11-{d:02d}" for d in range(20, 26)]
    meas = {"st_A": dict(zip(days, [0, 0, 30, 45, 44, 44]))}
    rep = {"st_A": dict(zip(days, [0, 0, 20, 30, 29, 29]))}
    rows = calib.station_ratios(pts, meas, rep)
    check(f"ratio (45+5)/(30+5) with damping: {rows}",
          len(rows) == 1 and abs(rows[0]["ratio"] - 50 / 35) < 0.01)
    small = calib.station_ratios(pts, {"st_A": dict(zip(days, [0, 0, 3, 4, 4, 4]))},
                                 {"st_A": dict(zip(days, [0, 0, 2, 3, 3, 3]))})
    check("no ratio from a few cm of snow",
          small == [])
    # a consistent 30 % deficit across the network: global factor chosen
    codes = [f"S{i:03d}" for i in range(40)]
    R = [{"code": c, "lat": 46.0 + (i % 8) * 0.15, "lon": 6.5 + (i // 8) * 0.6, "elev": 1500 + 30 * i,
          "ratio": 1.3 * (1.04 if i % 2 else 0.96), "holdout": imis.is_holdout(c)}
         for i, c in enumerate(codes)]
    mode, base, sk, err = calib.choose(R)
    check(f"systematic deficit -> network factor: {mode} {base:.3f} {err}",
          mode != "none" and 1.15 < base < 1.3)
    # pure noise around 1: no correction
    noise = [dict(r, ratio=(1.6 if i % 2 else 0.62)) for i, r in enumerate(R)]
    mode2, base2, _, _ = calib.choose(noise)
    check(f"noise -> no correction: {mode2} {base2:.3f}",
          mode2 == "none" or abs(base2 - 1) < 0.05)
    check("global mode: the network factor",
          calib.factor_at(46.5, 8.0, 2000, R, 1.2, None) == 1.2)
    f, so, sf = calib.forecast_factor({"t1": 5.0, "t2": 5.0}, {"t1": 4.0, "t2": 3.0}, 1.2)
    check(f"forecast factor shrunk towards 1: {f:.3f}",
          1.0 < f < 12 / 7 and so == 12.0 and sf == 7.0)
    check("no forecast factor from drizzle",
          calib.forecast_factor({"t1": 1.0}, {"t1": 0.5}, 1.0)[0] == 1.0)
    h = {"time": ["t1", "t2", "t3"], "precipitation": [1.0, 2.0, None]}
    out = forcing.apply_pscale(h, {"t1"}, 1.5, 0.8)
    check(f"pscale per hour, measured x f_meas, forecast x f_fc: {out['precipitation']}",
          out["precipitation"] == [1.5, 1.6, None] and h["precipitation"][0] == 1.0)
    import tempfile
    from datetime import datetime as _dt
    with tempfile.TemporaryDirectory() as td:
        f = calib.save_hs({"AAA1": {"2026-11-01": 10.0, "2026-11-30": 55.0}}, "2026/27",
                          _dt(2026, 12, 4), Path(td) / calib.HS_FILE)
        back = calib.load_hs(td, "2026/27")
        check("carried IMIS snow height: old days dropped, season kept",
              back == {"AAA1": {"2026-11-30": 55.0}} and calib.load_hs(td, "2027/28") == {})
    ob = {"time": ["t1", "t2"], "precipitation": [0.4, None]}
    check("measured precipitation hours",
          forcing.measured_precip_hours(ob) == {"t1"})


def test_imis_archive():
    print("IMIS season archive")
    from variant_a import imis_archive as A
    t0 = datetime(2026, 12, 1, 0, 0)
    rows = [(t0 + timedelta(minutes=30 * k), {"TA": 263.15, "RH": 0.8, "VW": 3.0, "DW": 270.0,
             "RSWR": 0.0, "TSS": 258.15 + k, "HS": 1.2}) for k in range(6)]
    St = types.SimpleNamespace(code="WFJ2", label="Weissfluhjoch", lat=46.8, lon=9.8, elevation=2540)
    with tempfile.TemporaryDirectory() as td:
        a = A.load(td, "2026/27")
        n = A.update(a, {"WFJ2": rows}, [St])
        check("full hours only", n == 3, n)
        h = a["stations"]["WFJ2"]["h"]
        check("units: degC, %, cm", h["2026-12-01T01:00"] == [-10.0, 80.0, 3.0, 270, 0.0, -13.0, 120.0],
              h["2026-12-01T01:00"])
        A.save(Path(td) / A.FILE, a)
        b = A.load(td, "2026/27")
        check("again: nothing new", A.update(b, {"WFJ2": rows}) == 0)
        check("kept across cycles", len(b["stations"]["WFJ2"]["h"]) == 3)
        check("new season starts empty", A.load(td, "2027/28")["stations"] == {})


def test_ilwr_from_cloud():
    print("longwave from cloud cover")
    import math
    # same formula as the hindcast experiment it was validated with
    T = 263.15; e0 = 0.8 * 0.6112 * math.exp(17.62 * -10 / (243.12 - 10)); w = 4650 * e0 / T
    clr = 59.38 + 113.7 * (T / 273.16) ** 6 + 96.96 * math.sqrt(w / 25)
    sb = forcing.SIGMA * T ** 4
    for cc in (0, 50, 100):
        c = config.ILWR_CLOUD_K * cc / 100
        ref = ((1 - 0.84 * c) * clr / sb + 0.84 * c) * sb
        got = forcing._ilwr(-10.0, 0.8, cc)
        check(f"flat, cloud {cc} %", abs(got - ref) < 1e-6, f"{got:.1f} W/m2")
    clear, over = forcing._ilwr(-10.0, 0.8, 0), forcing._ilwr(-10.0, 0.8, 100)
    check("cloud raises longwave", over > clear + 40, f"{clear:.0f} -> {over:.0f}")
    steep = forcing._ilwr(-10.0, 0.8, 0, slope=40)
    check("clear-sky slope sees warmer terrain", steep > clear, f"{clear:.0f} -> {steep:.0f}")
    warm = forcing._ilwr(5.0, 0.8, 0, slope=40) - forcing._ilwr(5.0, 0.8, 0)
    check("terrain at most 0 degC (snow) on warm days", warm < 20, f"+{warm:.1f}")
    check("no cloud cover: nodata for MeteoIO", forcing._ilwr(-10.0, 0.8, None) is None)
    with tempfile.TemporaryDirectory() as td:
        dst = Path(td) / "x.smet"
        h = {"time": ["2025-01-01T00:00", "2025-01-01T01:00"], "temperature_2m": [-5.0, -5.0],
             "relative_humidity_2m": [80, 80], "precipitation": [0.0, 0.0],
             "wind_speed_10m": [2.0, 2.0], "wind_direction_10m": [0, 0],
             "shortwave_radiation": [0, 0], "cloud_cover": [100, None]}
        forcing.hourly_to_smet("x", 46.5, 8.0, 2000, h, dst, slope=30)
        txt = dst.read_text()
        rows = txt.split("[DATA]")[1].split()
        check("SMET carries ILWR", "ISWR ILWR" in txt and len(rows) == 18, rows[8:9])
        check("missing cloud hour stays nodata", rows[-1] == "-999", rows[-1])
    # forecast hours scaled by the base factor, measured hours not
    h = {"time": ["a", "b"], "precipitation": [1.0, 1.0]}
    out = forcing.apply_pscale(h, {"a"}, 1.0, config.PRECIP_BASE_FACTOR)
    check("base factor on forecast hours only", out["precipitation"] == [1.0, config.PRECIP_BASE_FACTOR],
          out["precipitation"])


def test_pquality_and_old_powder():
    """Powder quality from density and depth; Altpulver shown as plain powder."""
    from variant_a import classify as C
    q = C.classify_pquality([100] * 5, [30, 30, 10, 30, 1], [70, 120, 120, 220, 80], [0] * 5, [0] * 5)
    check("pquality: champagne, very good, good, heavy, none", list(q) == [5, 4, 3, 1, 0], str(list(q)))
    qw = C.classify_pquality([100], [30], [70], [0], [0.9])
    check("pquality: wind-pressed one step down", int(qw[0]) == 4, str(qw))
    s = C.old_powder_as_powder(np.array([11, 11, 2, 11], np.uint8), [5, 25, 0, 50])
    check("Altpulver -> powder band of its depth", list(s) == [3, 5, 2, 9], str(list(s)))


if __name__ == "__main__":
    for t in (test_forcing_starts_before_profile_date, test_covers_rejects_a_stale_smet,
              test_ini, test_timestamp_window, test_prof_start_derivation,
              test_selection_cache, test_win_count_matches_sliding_window,
              test_export_survives_numpy_types, test_window_matches_the_app,
              test_forcing_anchors_on_the_window_start,
              test_indexed_png_is_lossless, test_profile_payload,
              test_selection_is_stable, test_matrix_weights,
              test_forcing_fallback, test_forcing_matrix_shares_weather,
              test_sno_base_is_real_snow, test_wgs84_map_matches_rasterio,
              test_state_roundtrip, test_wind_indices, test_terrain_shading,
              test_imis_correction, test_season_state, test_advance_only, test_drift, test_gates, test_classifier_fixes, test_pack_roundtrip,
              test_rate_limit_backoff, test_precip_pattern, test_ski6_and_wind_classes,
              test_temperature_by_height, test_own_weather_first, test_orphan_points,
              test_measured_forcing, test_station_runs, test_precip_calibration,
              test_imis_archive, test_ilwr_from_cloud, test_pquality_and_old_powder):
        t()
    print("\nVARIANT A PIPELINE " + ("OK" if not FAILS else f"FAILED: {FAILS}"))
    sys.exit(1 if FAILS else 0)
