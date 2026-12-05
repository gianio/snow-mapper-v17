"""Variant-A configuration: paths, external SNOWPACK binary, targets, thresholds.

Variant A = representative-point SNOWPACK ski-quality pipeline. It runs OFFLINE
inside this repo and exports a ski-quality layer + snow-profile data for the app.
SNOWPACK/MeteoIO are external C++ binaries (path via env), not part of the
deployed app runtime.
"""
from __future__ import annotations
import os
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent
DATA_DIR = PKG_DIR / "data"
SUBREGION_DIR = DATA_DIR / "subregions"
# Surface correction (surface_rf.py): calibrated probabilities of the observed surface
# class per slope and frame, as metrics rf_<class>. Off: SURFACE_RF=0.
SURFACE_RF = os.environ.get("SURFACE_RF", "1") != "0"
SURFACE_RF_PATH = DATA_DIR / "surface_rf.json.gz"
DEM_DIR = DATA_DIR / "dem"
PROJECT_ROOT = PKG_DIR.parent
OUTPUT_DIR = PROJECT_ROOT / "outputs" / "variant_a"
CACHE_DIR = PROJECT_ROOT / "data" / "variant_a_cache"
WORK_DIR = CACHE_DIR / "work"           # per-point .sno/.ini/.pro live here

# National reference DEM (LV03 / EPSG:21781, 250 m) shipped with the module.
# The app's own LV95 Copernicus DEM can be passed in instead via the runner.
NATIONAL_DEM = DEM_DIR / "ch_lv03_250m.dem"
DEM_EPSG = 21781                         # LV03; app uses LV95 (2056) — see subregions.py

# External SNOWPACK binary (offline compute). Override with SNOWPACK_BIN env.
SNOWPACK_BIN = os.environ.get(
    "SNOWPACK_BIN",
    "/Users/gianimorf/slf-zivi-work copy/snowpack/bin/snowpack",
)
SNOWPACK_LIBS = os.environ.get(
    "SNOWPACK_LIBS",
    "/Users/gianimorf/slf-zivi-work copy/snowpack/lib:"
    "/Users/gianimorf/slf-zivi-work copy/meteoio/lib",
)

# ── Representative-point target grid (per subregion) ─────────────────────────
ELEV_BANDS = [1600, 2000, 2400, 2800]           # m
N_ASPECTS = 12                                    # every 30°
SLOPE_CLASSES = [("20-30", 20.0, 30.0), ("30-42", 30.0, 42.0), ("42-55", 42.0, 55.0)]

# ── KNN gridding (subregion-local interpolation) ─────────────────────────────
KNN_K = 8
KNN_DX = 25000.0        # horizontal scale [m]  (locality)
KNN_DE = 350.0          # elevation scale [m]
KNN_WASP = 0.9          # aspect weight

# ── Old-snow base at the start of the spin-up (linear interp by elevation) ───
# An ASSUMED settled base, not a measurement. With the short spin-up below it
# only has to be plausible: what decides skiing is the top ~60 cm, and that is
# built by the recent snowfalls on top of it. HS shown in the popup still
# includes it, so it is a guess there too.
#
# Until now this table did nothing at all: the .sno layers were written with
# ne=0 finite elements, so SNOWPACK built zero nodes and every run -- national
# ones included -- started from bare ground. See snowpack_runner._BASE_ELEM_M.
# Below ~800 m no assumed base at all: the valley runs (MATRIX_ELEV_MIN) start
# bare and carry only what their own forcing brings.
INIT_ELEV = [800, 1000, 1400, 1800, 2200, 2600, 3000, 3400]
INIT_HS = [0.0, 0.10, 0.40, 0.80, 1.20, 1.70, 2.20, 2.60]     # m
INIT_RHO = [300, 300, 300, 310, 320, 330, 340, 350]           # kg/m3

# Spin-up before the output window opens. SHORT on purpose: for ski quality
# the last few snowfalls and what the weather did to them since are what
# matter -- roughly the top 60 cm -- so three weeks of real forcing on an
# assumed base covers the layers the classifier reads (it works surface-down,
# with powder tiers at 15/30/50 cm). A full season was 4x more expensive per
# run (2.7 s vs 0.7 s) and mostly bought a deep pack the ski classes ignore.
# The price: deep weak layers from early winter are not modelled.
SPINUP_DAYS = 21

# ── The season: one continuous snowpack from bare ground ─────────────────────
# Live mode does not spin up: it carries every virtual slope from the start
# of the season, so the November crust and the December depth hoar are still
# in the column in March. The season starts on 1 September (snow at the high
# bands often arrives in September and belongs to the coming winter) on bare
# ground, and the carried state is dropped at the next 1 September.
#
# A slope that has to start cold (no carried state, or a run added to the
# matrix) starts at the season start too, as long as that is at most
# SEASON_COLD_MAX_DAYS before the window: integrating that far costs roughly
# 50 s per simulated day for the national matrix. Later in the winter an
# inline cold start would not fit a cycle; it then falls back to the short
# SPINUP_DAYS spin-up on the assumed base above, the manifest says so, and
# the "Variant A season replay" workflow rebuilds the whole season.
SEASON_START_MONTH = 9
SEASON_START_DAY = 1
SEASON_COLD_MAX_DAYS = 75


def season_start(t):
    """Start (naive datetime, 00 UTC) of the snow season containing `t`."""
    from datetime import datetime
    y = t.year if (t.month, t.day) >= (SEASON_START_MONTH, SEASON_START_DAY) else t.year - 1
    return datetime(y, SEASON_START_MONTH, SEASON_START_DAY)


def season_label(t):
    """'2026/27' for the season containing `t`."""
    y = season_start(t).year
    return f"{y}/{(y + 1) % 100:02d}"

# ── Weather-point matrix (the Disentis design, nationally) ──────────────────
# Weather is sampled at a FEW points; around each one SNOWPACK runs a full
# matrix of virtual slopes that SHARE that weather, so the only differences
# between them are height, aspect and slope angle. The grid then takes each
# cell's values from the runs of similar height/aspect/slope at the nearest
# weather points.
#
# The previous design did the opposite -- one best-matching DEM cell per
# height x aspect x slope anywhere in a ~50 km subregion, each with its own
# weather -- so "north vs south at 2400 m" was also "grid cell A vs grid cell
# B". On a 10 km grid those points left a median of 3 per weather cell and
# only 40% of cells with three aspect sectors.
WEATHER_SPACING_KM = 15.0          # 135 weather points over the Swiss Alps
WEATHER_MIN_TOP_M = 1800.0         # skip cells whose terrain never reaches this
# Down to 600 m: below the lowest band a cell takes that band's values, and
# with 1200 m as the floor the Zürich lakeside (400 m) showed the powder of
# the 1200 m slopes at +5 °C. The 600/900 m runs carry the snow the valley
# weather really leaves (ICON-CH1 temperature at their own height, elevtemp).
MATRIX_ELEV_MIN = 600.0
MATRIX_ELEV_MAX = 3300.0
MATRIX_ELEV_STEP = 300.0           # up to 8 bands ...
MATRIX_ASPECTS = 8                 # ... x 8 aspects: the 8x8
# moderate, steep and very steep; plus one flat run per band. Without the
# 45 deg node everything steeper than 38 deg was read as 38 deg, so couloirs
# and steep north faces got too much snow and too little sun.
MATRIX_SLOPES = (20.0, 38.0, 45.0)
MATRIX_NEIGHBOURS = 3              # weather points blended per grid cell (IDW)
# A weather point whose lowest band is far ABOVE a cell knows nothing about
# that height: its weight there falls off by exp(-(lowest band - cell) / this)
# once the cell is more than half a band below it.
MATRIX_BELOW_FADE_M = 150.0

# Temperature lapse from a weather point's reference elevation to each run.
TA_LAPSE_K_PER_M = -0.0065

# Forcing: 1-2 km models first, tried in order, via Open-Meteo's historical-
# forecast API; the ~9-25 km archive is the last resort. The coarse archive
# is what produced near-constant drizzle and near-calm wind in the national
# runs, which kept resetting every surface to new snow.
FORCING_MODELS = ("meteoswiss_icon_ch1", "meteoswiss_icon_ch2", "icon_d2")
HISTORICAL_FORECAST_URL = "https://historical-forecast-api.open-meteo.com/v1/forecast"
# Fills the far end of a live forecast once the MeteoSwiss models run out
# (ICON-CH2 reaches 5 days; the app's window ends ~6 days ahead).
FORCING_FAR_MODEL = "icon_seamless"
FORCING_MIN_COVERAGE = 0.95        # share of hours a model must actually fill

# Incoming longwave (forcing._ilwr): computed hour by hour from the model's total
# cloud cover (Dilley clear sky + Unsworth cloud, as the ini's generators) instead
# of MeteoIO's cloud guessed from shortwave, which has none at night. The cloud
# effect is damped by ILWR_CLOUD_K; slopes also see warm terrain (TERRAIN_LW).
# Checked against 2'069 SLF observer profiles, winters 2024/25 + 2025/26
# (snow-research-2, part C): snow surface too cold by 5.9 degC with the old
# forcing, 4.1 degC with k 0.8 + terrain; MAE -1.5 degC, 10 cm -0.6 degC, surface
# class hit rate +5 points. Station check (37 SwissMetNet stations >= 1500 m):
# k 0.7..0.9 brackets zero bias / lowest error. Hours without cloud cover (the
# MeteoSwiss archive does not keep it) stay nodata: MeteoIO generates them as before.
ILWR_FROM_CLOUD = os.environ.get("ILWR_FROM_CLOUD", "1") != "0"
ILWR_CLOUD_K = float(os.environ.get("ILWR_CLOUD_K", "0.8"))
TERRAIN_LW = os.environ.get("TERRAIN_LW", "1") != "0"
# Forecast precipitation times this where nothing better is known: the warmer,
# more realistic surface above settles and melts more, and the same profiles
# then showed the model forecast short of snow (HS -16 cm at x1.0, -9 at x1.1,
# -2 at x1.2). Live, calib.py's per-point factors replace it (they already
# compare the forecast with the corrected CombiPrecip), and measured hours are
# never scaled by it. PRECIP_BASE_FACTOR=1 switches it off.
PRECIP_BASE_FACTOR = float(os.environ.get("PRECIP_BASE_FACTOR", "1.2"))

# The popup profile shows the top of the pack at fine resolution rather
# than the whole column coarsely; see profiles.resample.
PROFILE_TOP_CM = 60

# The forcing has to START EARLIER than the .sno ProfileDate. SNOWPACK begins
# one CALCULATION_STEP_LENGTH *before* the profile date, and MeteoIO resamples
# PSUM by accumulation over that step -- which needs a sample at or before the
# start of the accumulation window. With the .smet beginning exactly on the
# profile date there is nothing before it, and the very first timestep dies
# with "missing { precipitation }". A couple of lead-in days costs nothing
# (same single Open-Meteo request) and removes the edge case entirely.
FORCING_LEAD_DAYS = 2
