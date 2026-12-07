"""
Script 7: Ski quality classification from 12 representative SNOWPACK .pro files.

Reads all codes from each .pro file (heights, density, LWC, DD, SP, grain type,
ice fraction, hand hardness), applies an 18-label ski quality algorithm surface→down,
interpolates the continuous metrics over the 5 km × 5 km Alpine3D grid using
elevation + aspect IDW weights, and saves per-timestep grid arrays.

18 labels:
  no_snow, thin_cover, ice, carrying_crust, breaking_crust, fine_crust,
  fine_crust_over_powder, breaking_crust_over_powder, hard_pack, settled,
  spring_corn, depth_hoar, surface_hoar, thin_powder, powder,
  good_powder, deep_powder, wet_powder

Output:
  output/ski_quality/ski_metrics.json  — per-point ski quality + metrics time series
  output/ski_quality/ski_grid.npy      — dict: timestamps (list) + grid (ntime×nrows×ncols uint8)
"""

import os, json
import numpy as np
from datetime import datetime
from pathlib import Path

# ── Ported into snow-mapper-v17/variant_a from the SNOWPACK sandbox script
#    07_ski_quality.py. Pure classification logic only; paths / IDW gridding /
#    point loading live in variant_a.gridding / variant_a.snowpack_runner. ──────

# ── 18(+3) ski quality labels ───────────────────────────────────────────────────
SKI_LABELS = [
    "no_snow",                    # 0
    "thin_cover",                 # 1
    "ice",                        # 2
    "carrying_crust",             # 3
    "breaking_crust",             # 4
    "fine_crust",                 # 5
    "fine_crust_over_powder",     # 6
    "breaking_crust_over_powder", # 7
    "hard_pack",                  # 8
    "settled",                    # 9
    "spring_corn",                # 10
    "depth_hoar",                 # 11
    "surface_hoar",               # 12
    "thin_powder",                # 13
    "powder",                     # 14
    "good_powder",                # 15
    "deep_powder",                # 16
    "wet_powder",                 # 17
    "fine_crust_over_weak",       # 18  crust on facets / depth hoar (collapsy)
    "breaking_crust_over_weak",   # 19
    "carrying_crust_over_weak",   # 20  slab on a weak layer (avalanche-relevant)
    "wind_packed",                # 21  scoured / wind-pressed windward surface
    "wind_slab",                  # 22  fresh wind-deposited snow on a lee slope
]
LABEL_INDEX = {l: i for i, l in enumerate(SKI_LABELS)}

# ── Representative points (must match 06_run_point_snowpacks.py) ─────────────
# Defaults are target values; load_real_point_params() updates them with actual
# DEM-derived slope / aspect / elevation read from the .sno files.
# POINTS is set by the caller (gridding) when the legacy build_weight_matrix is used.
POINTS = []


def load_real_point_params():
    """Update POINTS with real slope/aspect/elevation from .sno files if present."""
    updated = 0
    for pt in POINTS:
        sno_path = os.path.join(SNO_PT, f"{pt['label']}.sno")
        if not os.path.exists(sno_path):
            continue
        with open(sno_path) as f:
            for line in f:
                s = line.strip()
                if s.startswith("SlopeAngle"):
                    pt["slope"]  = float(s.split("=")[1].strip())
                elif s.startswith("SlopeAzi"):
                    pt["aspect"] = float(s.split("=")[1].strip())
                elif s.startswith("altitude"):
                    pt["elev"]   = float(s.split("=")[1].strip())
                elif s == "[DATA]":
                    break
        updated += 1
    return updated

# ── Classification thresholds ─────────────────────────────────────────────────
CRUST_DENSITY_MIN  = 380.0   # kg/m³ — wind crust / high-density MF crust
MF_CRUST_DENSITY_MIN = 130.0 # kg/m³ — minimum density for MF-grain layer to count as crust
ICE_DENSITY_MIN    = 700.0   # kg/m³ — ice layer
CRUST_HARD_MIN     = 3.5     # hand hardness index (Rammsonde)
POWDER_DENSITY_MAX = 200.0   # kg/m³ — true low-density snow; 200–280 is settled, not powder
POWDER_DD_MIN      = 0.01    # DD threshold for "still dendritic"
WET_LWC_MIN        = 1.0     # % LWC → wet snow
THIN_COVER_HS      = 20.0    # cm — HS below this → thin_cover label
CRUST_TRACE        = 0.2     # cm — minimum interpolated crust thickness to register
                             # as a crust (was 0.02; raised so trace IDW-smearing of a
                             # single crusted point does not count as a crust everywhere)
CRUST_FINE         = 0.25    # cm — crust thickness classes
CRUST_BREAKING     = 2.0     # cm
CRUST_GATE         = 0.5     # min fraction of a grid cell's IDW weight that must come
                             # from actually-crusted points before ANY crust is assigned;
                             # prevents one crusted slope from smearing crust across the
                             # whole domain (a crust exists on a slope or it does not)
POWDER_THIN        = 5.0     # cm
POWDER_GOOD        = 15.0    # cm
POWDER_DEEP        = 30.0    # cm
WEAK_BELOW_MIN     = 3.0     # cm — min faceted/depth-hoar layer under a crust to flag "_over_weak"
WEAK_MIN_THICK     = 1.0     # cm — a buried FC/DH/SH layer thinner than this is not reported
WEAK_MIN_BURIAL    = 5.0     # cm — ... nor one that is still (almost) at the surface
WIND_MIN           = 0.45    # 0..1 drift/scour index above which the surface is wind-affected


# ─────────────────────────────────────────────────────────────────────────────
#  .pro parser
# ─────────────────────────────────────────────────────────────────────────────

# 0503 temperature, 0505 age and 0534 hardness feed the surface correction (surface_rf.py).
# Hardness is written negative by SNOWPACK; every test on it here is "> 0", so reading it
# changes none of the labels or metrics below.
CODES_NEEDED = {"0501", "0502", "0503", "0505", "0506", "0508", "0509", "0512", "0513", "0515", "0534"}


def _parse_floats(parts, n):
    """Parse n float values from parts list; fill missing with np.nan."""
    vals = []
    for p in parts[2 : 2 + n]:
        try:
            vals.append(float(p))
        except ValueError:
            vals.append(np.nan)
    while len(vals) < n:
        vals.append(np.nan)
    return np.array(vals, dtype=np.float32)


def parse_pro(pro_path):
    """
    Parse a SNOWPACK .pro file.

    Returns list of timestep dicts, each with:
      'dt'      : datetime
      'heights' : np.array cm, cumulative from bottom (top of each element)
      'density' : np.array kg/m³
      'lw'      : np.array % LWC
      'dd'      : np.array dendricity 0-1
      'sp'      : np.array sphericity 0-1
      'rg'      : np.array grain size mm
      'grain'   : np.array Swiss grain code F1F2F3 (int)
      'ice_frac': np.array ice volume %
      'hardness': np.array hand hardness index (negative, as SNOWPACK writes it)
      'temp'    : np.array temperature degC
      'age'     : np.array layer age, days
    """
    timesteps = []
    current = {}

    with open(pro_path) as f:
        in_data = False
        for raw_line in f:
            line = raw_line.strip()

            if line == "[DATA]":
                in_data = True
                continue
            if not in_data:
                continue

            parts = line.split(",")
            if len(parts) < 2:
                continue
            code = parts[0].strip()

            if code == "0500":
                # Save previous timestep if it has layer heights
                if current.get("dt") and "heights" in current:
                    timesteps.append(current)
                current = {}
                try:
                    current["dt"] = datetime.strptime(parts[1].strip(), "%d.%m.%Y %H:%M:%S")
                except ValueError:
                    pass

            elif code in CODES_NEEDED and "dt" in current:
                try:
                    n = int(parts[1])
                except (ValueError, IndexError):
                    continue

                arr = _parse_floats(parts, n)

                if code == "0501":
                    current["heights"] = arr
                    current["n"] = n
                elif code == "0502":
                    current["density"] = arr[:current.get("n", n)]
                elif code == "0503":
                    current["temp"] = arr[:current.get("n", n)]
                elif code == "0505":
                    current["age"] = arr[:current.get("n", n)]
                elif code == "0506":
                    current["lw"] = arr[:current.get("n", n)]
                elif code == "0508":
                    current["dd"] = arr[:current.get("n", n)]
                elif code == "0509":
                    current["sp"] = arr[:current.get("n", n)]
                elif code == "0512":
                    current["rg"] = arr[:current.get("n", n)]
                elif code == "0513":
                    n_snow = current.get("n", n)
                    # 0513 sometimes has n_snow+1 entries (extra soil marker)
                    current["grain"] = arr[:n_snow].astype(np.int32)
                elif code == "0515":
                    current["ice_frac"] = arr[:current.get("n", n)]
                elif code == "0534":
                    current["hardness"] = arr[:current.get("n", n)]

    if current.get("dt") and "heights" in current:
        timesteps.append(current)

    return timesteps


def _ensure(ts, key, n, default=0.0):
    """Return array from timestep or fill with default."""
    if key in ts:
        arr = ts[key]
        if len(arr) < n:
            return np.concatenate([arr, np.full(n - len(arr), default, dtype=np.float32)])
        return arr[:n]
    return np.full(n, default, dtype=np.float32)


def _buried_weak_depth(heights, thicks, grain, total_hs, top_cm=60.0):
    """Burial depth [cm] of the uppermost buried weak layer in the top `top_cm`.

    Weak = faceted (4), depth hoar (5) or buried surface hoar (6), at least
    WEAK_MIN_THICK thick and covered by at least WEAK_MIN_BURIAL of snow. That
    is the layer a skier's load reaches through the slab -- the one that
    decides "collapsy" and, deeper, avalanche-relevant. 0 means none found.
    """
    n = len(grain)
    for i in range(n - 1, -1, -1):
        top = float(heights[i])
        depth = total_hs - top
        if depth > top_cm:
            break
        if int(grain[i]) // 100 in (4, 5, 6) and float(thicks[i]) >= WEAK_MIN_THICK \
                and depth >= WEAK_MIN_BURIAL:
            return max(depth, 0.1)
    return 0.0


# ── Sulz / corn snow ─────────────────────────────────────────────────────────
# Corn ("Sulz", firn snow for skiing) is a melt-freeze surface:
#   * a supportive base of refrozen melt-freeze snow (ICSSG grain class MF /
#     melt-freeze crust MFcr, Fierz et al. 2009) -- here at least
#     SULZ_BASE_MIN cm of frozen (dry) MF or well-bonded snow, so you ride ON
#     it and do not break through;
#   * refrozen during the night (clear, cold night: radiative cooling below
#     0 degC), so the whole surface was hard in the early morning;
#   * during the day the top 1-2 cm (up to SULZ_SOFT_MAX) thaw: liquid water
#     in the "moist" range of the ICSSG wetness index (0 < theta_w < 3 %).
# More water (theta_w >= 3 %, "wet") or softening that has gone deeper than a
# few cm means the base is losing strength: slush / rotten snow, and the
# time when wet-snow avalanches become likely (Mitterer & Schweizer 2013;
# Techel & Pielmeier 2011). Still frozen = too early (hard crust).
SOFT_LWC = 0.3          # % -- a layer counts as softened above this
# Sun crust. A sunny slope melts a little in its top few cm at midday and
# refreezes in the afternoon: a thin melt-freeze crust (mm to ~1 cm). SNOWPACK
# computes that melt -- with penetrating shortwave mostly 1-2 cm under a dry,
# light top element -- but its ~1 cm layers barely densify and do not become
# MF grains, so the crust test (MF >= 130 kg/m3, or >= 380 kg/m3, or hard)
# never fired and sunny slopes stayed "Pulver" (Nov 2026, checked with the
# pipeline's own SNOWPACK setup: S 38 deg, 2000 m, +4 degC: 0.4-0.7 % water at
# 1-2 cm depth, refrozen at 90-100 kg/m3, grain not MF). So the melt itself
# is the evidence: water in the top TOP_MELT_CM since the last snowfall and
# less than SUN_BURY_CM of new snow on top since.
TOP_MELT_CM = 5.0
SUN_MELT_LW = 0.3       # % liquid water: the top melted (0.2 already wets
                        # shady slopes on a mild day; 0.3 keeps them dry)
SUN_BURY_CM = 5.0       # cm of new snow that buries a crust (powder on top)
SUN_DAYS = 7.0          # a crust older than this without new melt is not kept
SULZ_LWC_MAX = 3.0      # % -- ICSSG moist/wet boundary
SULZ_SOFT_MIN = 0.5     # cm softened before it skis as corn
SULZ_SOFT_MAX = 5.0     # cm -- deeper is past the corn window
SULZ_BASE_MIN = 10.0    # cm of supportive frozen base


def _corn_layers(thicks, lw, grain, density, hardness, look_cm=40.0):
    """(softened top cm, frozen melt-freeze base cm right beneath it)."""
    n = len(thicks)
    i = n - 1
    soft = 0.0
    while i >= 0 and float(lw[i]) > SOFT_LWC and soft < look_cm:
        soft += float(thicks[i]); i -= 1
    base = 0.0
    while i >= 0 and base < look_cm:
        g = int(grain[i]) // 100
        frozen = float(lw[i]) <= SOFT_LWC
        supportive = g in (7, 8, 9) or float(density[i]) >= 300.0 or float(hardness[i]) >= 3.0
        if not (frozen and supportive):
            break
        base += float(thicks[i]); i -= 1
    return round(soft, 1), round(base, 1)


# ─────────────────────────────────────────────────────────────────────────────
#  Ski quality classifier (per point, per timestep)
# ─────────────────────────────────────────────────────────────────────────────

def assess_ski_quality(ts):
    """
    Classify one timestep from a parsed .pro record.

    Returns dict with:
      label            : str (one of 18 SKI_LABELS)
      total_hs_cm      : float
      powder_depth_cm  : float (0 if no powder at/near surface)
      powder_dd        : float (mean DD of powder layers)
      powder_lw        : float (mean LWC% of powder layers)
      crust_thick_cm   : float (crust at surface; 0 if none)
      surface_density  : float
      surface_hardness : float
      surface_lw       : float
      surface_grain    : int   (primary grain type digit 1-9)
    """
    n = ts.get("n", 0)

    result = {
        "label":           "no_snow",
        "total_hs_cm":     0.0,
        "powder_depth_cm": 0.0,
        "powder_dd":       0.0,
        "powder_lw":       0.0,
        "crust_thick_cm":  0.0,
        "weak_below_cm":   0.0,
        "surface_density": 0.0,
        "surface_hardness":0.0,
        "surface_lw":      0.0,
        "surface_grain":   0,
        "sh_surface":      0.0,   # 1 when surface hoar sits AT the surface
        "weak_layer_depth_cm": 0.0,  # burial depth of the top buried weak layer
                                     # (FC/DH/SH) within the profile's top; 0 = none
        "soft_top_cm":     0.0,   # moist/wet layers from the surface down (corn: the softened top)
        "mf_base_cm":      0.0,   # frozen, supportive melt-freeze base right under it
        "top_lw":          0.0,   # most liquid water [%] in the top TOP_MELT_CM: the
                                  # sun warms the snow a few cm deep (shortwave
                                  # penetrates), so a slope melts under a dry top
        # mean density [kg/m3] of the snow 0-20, 20-40 and 40-60 cm below the
        # surface (thickness-weighted; 0 where the pack does not reach)
        "dens_0_20":       0.0,
        "dens_20_40":      0.0,
        "dens_40_60":      0.0,
        "powder_facet":    0.0,   # share (0-1) of the loose top made of facets,
                                  # depth hoar or surface hoar (FC/DH/SH): old
                                  # loose snow, not fresh powder
    }

    if n == 0:
        return result

    heights  = ts["heights"]
    total_hs = float(heights[-1]) if len(heights) > 0 else 0.0
    result["total_hs_cm"] = total_hs

    if total_hs < 0.5:
        return result   # no_snow

    density  = _ensure(ts, "density",  n)
    lw       = _ensure(ts, "lw",       n)
    dd       = _ensure(ts, "dd",       n)
    ice_frac = _ensure(ts, "ice_frac", n)
    hardness = _ensure(ts, "hardness", n)
    grain    = _ensure(ts, "grain",    n).astype(np.int32)
    # Grain size [mm]. The weak-layer walk below reads it; it was never
    # defined in this function, so any crust over FC over low-density snow
    # raised NameError -- and _digest then dropped the whole run.
    rg       = _ensure(ts, "rg",       n)

    # Layer thicknesses (bottom→top, i=0 is deepest)
    thicks = np.empty(n, dtype=np.float32)
    thicks[0] = heights[0]
    thicks[1:] = np.diff(heights)
    thicks = np.maximum(thicks, 0.0)

    # Top layer = surface (index n-1)
    surf_density  = float(density[-1])
    surf_lw       = float(lw[-1])
    surf_dd       = float(dd[-1])
    surf_hard     = float(hardness[-1])
    surf_grain    = int(grain[-1]) // 100    # primary digit F1

    result["surface_density"]  = surf_density
    result["surface_hardness"] = surf_hard
    result["surface_lw"]       = surf_lw
    result["surface_grain"]    = surf_grain
    result["sh_surface"]       = 1.0 if surf_grain == 6 else 0.0
    result["weak_layer_depth_cm"] = _buried_weak_depth(heights, thicks, grain, total_hs)
    for key, a, b in DENS_BANDS:
        result[key] = depth_band_density(heights, thicks, density, total_hs, a, b)
    result["soft_top_cm"], result["mf_base_cm"] = _corn_layers(thicks, lw, grain, density, hardness)
    d, tl = 0.0, 0.0
    for i in range(n - 1, -1, -1):
        tl = max(tl, float(lw[i]))
        d += float(thicks[i])
        if d >= TOP_MELT_CM:
            break
    result["top_lw"] = tl

    thin = total_hs < THIN_COVER_HS

    # ── Special surface states ───────────────────────────────────────────────

    if surf_density >= ICE_DENSITY_MIN or float(ice_frac[-1]) > 90:
        result["label"] = "thin_cover" if thin else "ice"
        return result

    if surf_grain == 6:                         # SH — surface hoar
        result["label"] = "thin_cover" if thin else "surface_hoar"
        return result

    if surf_grain == 7 and surf_lw > WET_LWC_MIN:  # MF + wet → spring corn
        result["label"] = "thin_cover" if thin else "spring_corn"
        return result

    # ── Crust at surface? ───────────────────────────────────────────────────
    # Crust = density ≥ CRUST_DENSITY_MIN, OR hardness ≥ CRUST_HARD_MIN (code 0532),
    # OR MF-type grain (F1=7) with density ≥ MF_CRUST_DENSITY_MIN
    # (excludes negative hardness which are SNOWPACK placeholders)

    def _is_crust(i):
        hard = float(hardness[i])
        g1 = int(grain[i]) // 100
        return (float(density[i]) >= CRUST_DENSITY_MIN or
                (hard > 0 and hard >= CRUST_HARD_MIN) or
                (g1 == 7 and float(density[i]) >= MF_CRUST_DENSITY_MIN))

    if _is_crust(n - 1):
        crust_cm = 0.0
        i = n - 1
        while i >= 0 and _is_crust(i):
            crust_cm += float(thicks[i])
            i -= 1

        # Powder below the crust?
        powder_below = 0.0
        while i >= 0:
            d_i = float(dd[i])
            rho_i = float(density[i])
            if d_i >= POWDER_DD_MIN or rho_i < POWDER_DENSITY_MAX:
                powder_below += float(thicks[i])
                i -= 1
            else:
                break

        # Weak layer (facets FC=4 / depth hoar DH=5) directly below the crust?
        weak_below = 0.0
        j = i
        while j >= 0:
            g1 = int(grain[j]) // 100
            if g1 in (4, 5) or (float(density[j]) < POWDER_DENSITY_MAX and float(rg[j]) >= 1.0):
                weak_below += float(thicks[j]); j -= 1
            else:
                break

        result["crust_thick_cm"]  = crust_cm
        result["powder_depth_cm"] = powder_below
        result["weak_below_cm"]   = weak_below

        if crust_cm < CRUST_FINE:
            base = "fine_crust"
        elif crust_cm < CRUST_BREAKING:
            base = "breaking_crust"
        else:
            base = "carrying_crust"

        if powder_below >= POWDER_THIN and base != "carrying_crust":
            lbl = base + "_over_powder"
        elif weak_below >= WEAK_BELOW_MIN:
            lbl = base + "_over_weak"
        else:
            lbl = base

        result["label"] = "thin_cover" if thin else lbl
        return result

    # ── Powder at surface? ──────────────────────────────────────────────────
    # MF-grain layers with sufficient density are crusts, not powder — stop there.
    def _is_powder(i):
        g1 = int(grain[i]) // 100
        if g1 == 7 and float(density[i]) >= MF_CRUST_DENSITY_MIN:
            return False
        return float(dd[i]) >= POWDER_DD_MIN or float(density[i]) < POWDER_DENSITY_MAX

    if _is_powder(n - 1):
        powder_cm = 0.0
        dd_vals   = []
        lw_vals   = []
        i = n - 1
        while i >= 0 and _is_powder(i):
            powder_cm += float(thicks[i])
            dd_vals.append(float(dd[i]))
            lw_vals.append(float(lw[i]))
            i -= 1

        mean_dd = float(np.nanmean(dd_vals)) if dd_vals else 0.0
        mean_lw = float(np.nanmean(lw_vals)) if lw_vals else 0.0
        facet_cm = sum(float(thicks[k]) for k in range(i + 1, n) if int(grain[k]) // 100 in (4, 5, 6))

        result["powder_depth_cm"] = powder_cm
        result["powder_facet"]    = facet_cm / powder_cm if powder_cm > 0 else 0.0
        result["powder_dd"]       = mean_dd
        result["powder_lw"]       = mean_lw

        # Buried crust directly below thin powder → dominated by crust experience
        if i >= 0 and _is_crust(i) and powder_cm < POWDER_THIN:
            crust_cm = 0.0
            j = i
            while j >= 0 and _is_crust(j):
                crust_cm += float(thicks[j])
                j -= 1
            result["crust_thick_cm"] = crust_cm
            if crust_cm >= CRUST_BREAKING:
                lbl = "carrying_crust"
            elif crust_cm >= CRUST_FINE:
                lbl = "breaking_crust_over_powder" if powder_cm >= 0.5 else "breaking_crust"
            else:
                lbl = "fine_crust_over_powder" if powder_cm >= 0.5 else "fine_crust"
            result["label"] = "thin_cover" if thin else lbl
            return result

        if mean_lw > WET_LWC_MIN:
            lbl = "wet_powder"
        elif powder_cm < POWDER_THIN:
            lbl = "thin_powder"
        elif powder_cm < POWDER_GOOD:
            lbl = "powder"
        elif powder_cm < POWDER_DEEP:
            lbl = "good_powder"
        else:
            lbl = "deep_powder"

        result["label"] = "thin_cover" if thin else lbl
        return result

    # ── Settled / faceted / depth hoar (no powder, no crust at surface) ─────
    if surf_grain == 5:                         # DH — depth hoar at surface
        result["label"] = "thin_cover" if thin else "depth_hoar"
        return result

    if surf_hard > 0 and surf_hard >= CRUST_HARD_MIN:
        lbl = "hard_pack"
    else:
        lbl = "settled"

    result["label"] = "thin_cover" if thin else lbl
    return result


# ─────────────────────────────────────────────────────────────────────────────
#  Parse all 12 .pro files
# ─────────────────────────────────────────────────────────────────────────────

def find_pro(label):
    run_dir = os.path.join(RUNS_OUT, label)
    if not os.path.isdir(run_dir):
        return None
    for fname in os.listdir(run_dir):
        if fname.endswith(".pro"):
            return os.path.join(run_dir, fname)
    return None


def parse_all_points():
    """Returns dict label → list of (datetime, ski_quality_dict)."""
    result = {}
    for pt in POINTS:
        label = pt["label"]
        pro_path = find_pro(label)
        if pro_path is None:
            print(f"  {label:12s}  MISSING .pro — skipping")
            continue

        timesteps = parse_pro(pro_path)
        series = []
        for ts in timesteps:
            q = assess_ski_quality(ts)
            series.append((ts["dt"], q))

        result[label] = series
        n   = len(series)
        if n:
            labels = [s[1]["label"] for s in series]
            from collections import Counter
            top3 = Counter(labels).most_common(3)
            top3_str = ", ".join(f"{l}:{c}" for l, c in top3)
            print(f"  {label:12s}  {n} steps  top: {top3_str}")
        else:
            print(f"  {label:12s}  0 steps (empty .pro?)")

    return result


# ─────────────────────────────────────────────────────────────────────────────
#  DEM reader + aspect computation
# ─────────────────────────────────────────────────────────────────────────────

def read_dem(dem_path):
    """Return (elevation 2D array, header dict)."""
    header = {}
    with open(dem_path) as f:
        for _ in range(6):
            key, val = f.readline().split()
            header[key.lower()] = float(val)
    data = np.loadtxt(dem_path, skiprows=6)
    nodata = header.get("nodata_value", -999.0)
    data = np.where(data == nodata, np.nan, data)
    return data, header


def compute_aspect(dem):
    """
    Compute aspect in degrees (0=N, 90=E, 180=S, 270=W).
    Uses numpy gradient; flat pixels → 0°.
    """
    dy, dx = np.gradient(dem)
    asp = np.degrees(np.arctan2(-dx, dy)) % 360
    asp = np.where(np.isnan(dem), np.nan, asp)
    return asp


def compute_slope(dem, cellsize=50.0):
    """Return slope angle in degrees (0–90)."""
    dy, dx = np.gradient(dem, cellsize)
    sl = np.degrees(np.arctan(np.sqrt(dx**2 + dy**2)))
    return np.where(np.isnan(dem), np.nan, sl)


# ─────────────────────────────────────────────────────────────────────────────
#  IDW weight matrix  (nrows × ncols × 12)
# ─────────────────────────────────────────────────────────────────────────────

def build_weight_matrix(dem, asp, slope):
    """
    IDW weights in normalised (elevation, aspect, slope-angle) space.

      d_elev  = |z_cell − z_pt|        / 900   (elev range 1800–2700 m)
      d_asp   = circ_dist(a, a_pt)     / 180
      d_slope = |slope_cell − slope_pt| / 38   (slope range 12–50°)
      d       = sqrt(d_elev² + d_asp² + d_slope²)
      w       = 1 / (d + ε)²

    Adding slope angle ensures a steep couloir does not contaminate a flat
    plateau at the same elevation and aspect, and vice versa.
    Returns W of shape (nrows, ncols, npts), each row sums to 1.
    """
    nrows, ncols = dem.shape
    npts = len(POINTS)
    W = np.zeros((nrows, ncols, npts), dtype=np.float32)

    pt_elevs  = np.array([p["elev"]            for p in POINTS], dtype=np.float32)
    pt_aspects = np.array([p["aspect"]          for p in POINTS], dtype=np.float32)
    pt_slopes  = np.array([p.get("slope", 30.0) for p in POINTS], dtype=np.float32)

    ELEV_RANGE  = 2400.0  # 3400 − 1000 (national bands)
    SLOPE_RANGE = 38.0    # 50 − 12

    for pi in range(npts):
        d_elev = np.abs(dem - pt_elevs[pi]) / ELEV_RANGE

        raw_diff  = asp - pt_aspects[pi]
        circ_diff = np.abs(raw_diff % 360)
        circ_diff = np.where(circ_diff > 180, 360 - circ_diff, circ_diff)
        d_asp = circ_diff / 180.0

        d_slope = np.abs(slope - pt_slopes[pi]) / SLOPE_RANGE

        d = np.sqrt(d_elev**2 + d_asp**2 + d_slope**2)
        W[:, :, pi] = 1.0 / (d + 0.02) ** 2

    W_sum = W.sum(axis=2, keepdims=True)
    W_sum = np.where(W_sum == 0, 1.0, W_sum)
    W /= W_sum
    W[np.isnan(dem)] = 0.0
    return W


# ─────────────────────────────────────────────────────────────────────────────
#  Grid-level classification from interpolated continuous metrics
# ─────────────────────────────────────────────────────────────────────────────

def classify_grid_metrics(hs, powder, crust, pdd, plw, sdens, shard, slw, weak=None,
                          sh=None, drift=None, scour=None):
    """
    Element-wise classification from interpolated scalar fields.
    `weak` = interpolated faceted/depth-hoar thickness below a surface crust (cm);
    where present it routes crust cells to the *_over_weak labels.
    Returns uint8 array with LABEL_INDEX values.
    """
    out = np.full(hs.shape, LABEL_INDEX["no_snow"], dtype=np.uint8)
    if weak is None:
        weak = np.zeros_like(hs)
    has_weak = weak >= WEAK_BELOW_MIN
    thin = hs < THIN_COVER_HS

    # no_snow
    out[hs < 0.5] = LABEL_INDEX["no_snow"]

    # has snow
    snow = hs >= 0.5

    has_pow = powder >= POWDER_THIN

    # carrying crust — weak substrate (slab on weak) vs plain
    mask = snow & (crust >= CRUST_BREAKING) & (sdens < ICE_DENSITY_MIN)
    out[mask & has_weak]  = np.where(thin[mask & has_weak],
                                     LABEL_INDEX["thin_cover"], LABEL_INDEX["carrying_crust_over_weak"])
    out[mask & ~has_weak] = np.where(thin[mask & ~has_weak],
                                     LABEL_INDEX["thin_cover"], LABEL_INDEX["carrying_crust"])

    # breaking crust — substrate priority: powder > weak > plain
    mask = snow & (crust >= CRUST_FINE) & (crust < CRUST_BREAKING)
    m_p = mask & has_pow; m_w = mask & ~has_pow & has_weak; m_h = mask & ~has_pow & ~has_weak
    out[m_p] = np.where(thin[m_p], LABEL_INDEX["thin_cover"], LABEL_INDEX["breaking_crust_over_powder"])
    out[m_w] = np.where(thin[m_w], LABEL_INDEX["thin_cover"], LABEL_INDEX["breaking_crust_over_weak"])
    out[m_h] = np.where(thin[m_h], LABEL_INDEX["thin_cover"], LABEL_INDEX["breaking_crust"])

    # fine crust — substrate priority: powder > weak > plain
    mask = snow & (crust > CRUST_TRACE) & (crust < CRUST_FINE)
    m_p = mask & has_pow; m_w = mask & ~has_pow & has_weak; m_h = mask & ~has_pow & ~has_weak
    out[m_p] = np.where(thin[m_p], LABEL_INDEX["thin_cover"], LABEL_INDEX["fine_crust_over_powder"])
    out[m_w] = np.where(thin[m_w], LABEL_INDEX["thin_cover"], LABEL_INDEX["fine_crust_over_weak"])
    out[m_h] = np.where(thin[m_h], LABEL_INDEX["thin_cover"], LABEL_INDEX["fine_crust"])

    # powder (no significant crust)
    no_crust = snow & (crust <= CRUST_TRACE)
    wet_pow  = no_crust & (powder >= 0.5) & (plw > WET_LWC_MIN)
    out[wet_pow] = np.where(thin[wet_pow], LABEL_INDEX["thin_cover"], LABEL_INDEX["wet_powder"])

    dry_pow = no_crust & (powder >= 0.5) & (plw <= WET_LWC_MIN)
    deep_p  = dry_pow & (powder >= POWDER_DEEP)
    good_p  = dry_pow & (powder >= POWDER_GOOD) & (powder < POWDER_DEEP)
    med_p   = dry_pow & (powder >= POWDER_THIN)  & (powder < POWDER_GOOD)
    thin_p  = dry_pow & (powder <  POWDER_THIN)

    for mask2, lbl in [(deep_p, "deep_powder"), (good_p, "good_powder"),
                       (med_p, "powder"), (thin_p, "thin_powder")]:
        out[mask2] = np.where(thin[mask2], LABEL_INDEX["thin_cover"], LABEL_INDEX[lbl])

    # settled / hard pack (no crust, no powder)
    settled_zone = no_crust & (powder < 0.5)
    hard_p = settled_zone & (shard > 0) & (shard >= CRUST_HARD_MIN)
    out[hard_p] = np.where(thin[hard_p], LABEL_INDEX["thin_cover"], LABEL_INDEX["hard_pack"])
    soft_s = settled_zone & ~hard_p & (hs >= 0.5)
    out[soft_s] = np.where(thin[soft_s], LABEL_INDEX["thin_cover"], LABEL_INDEX["settled"])

    # Surface states that take priority, as in assess_ski_quality (which
    # checks them before crusts and powder). They used to be assigned FIRST
    # here and were then overwritten by the crust / powder / settled masks
    # below them -- a wet 420 kg/m3 surface came out "settled", so spring
    # corn and ice essentially never reached the map.
    mask = snow & (sdens < ICE_DENSITY_MIN) & (slw > WET_LWC_MIN) & (sdens > 350)
    out[mask] = np.where(thin[mask], LABEL_INDEX["thin_cover"], LABEL_INDEX["spring_corn"])
    mask = snow & (sdens >= ICE_DENSITY_MIN)
    out[mask] = np.where(thin[mask], LABEL_INDEX["thin_cover"], LABEL_INDEX["ice"])

    # Surface-state overrides, in order of what a skier meets first. None of
    # these apply on thin cover, wet snow or a real crust.
    ok = snow & ~thin & (slw <= WET_LWC_MIN) & (crust < CRUST_BREAKING) & (sdens < ICE_DENSITY_MIN)
    if sh is not None:
        m = ok & (sh >= 0.5) & (powder < POWDER_THIN)
        out[m] = LABEL_INDEX["surface_hoar"]
    if scour is not None:
        m = ok & (scour >= WIND_MIN) & (powder < POWDER_GOOD)
        out[m] = LABEL_INDEX["wind_packed"]
    if drift is not None:
        m = ok & (drift >= WIND_MIN) & (powder >= POWDER_THIN)
        out[m] = LABEL_INDEX["wind_slab"]
    return out


# ─────────────────────────────────────────────────────────────────────────────
#  Build common time axis from representative point data
# ─────────────────────────────────────────────────────────────────────────────

def common_timestamps(all_series):
    """Return sorted list of datetimes present in ALL point series."""
    sets = []
    for series in all_series.values():
        sets.append(set(dt for dt, _ in series))
    if not sets:
        return []
    common = sets[0].intersection(*sets[1:])
    return sorted(common)


# ─────────────────────────────────────────────────────────────────────────────
#  Main
# ─────────────────────────────────────────────────────────────────────────────

def main():
    os.makedirs(SKI_OUT, exist_ok=True)

    print("Parsing .pro files ...\n")
    all_series = parse_all_points()

    if not all_series:
        print("No .pro files found. Run 06_run_point_snowpacks.py first.")
        return

    # ── Save per-point JSON ──────────────────────────────────────────────────
    json_out = {}
    for label, series in all_series.items():
        rows = []
        for dt, q in series:
            row = {"dt": dt.isoformat()}
            row.update(q)
            rows.append(row)
        json_out[label] = rows

    json_path = os.path.join(SKI_OUT, "ski_metrics.json")
    with open(json_path, "w") as f:
        json.dump(json_out, f, indent=2)
    print(f"\nSaved: {json_path}")

    # ── Load DEM and compute aspect ──────────────────────────────────────────
    print("\nLoading DEM and computing aspect ...")
    dem, hdr = read_dem(DEM_PATH)
    asp = compute_aspect(dem)
    slope = compute_slope(dem, hdr.get("cellsize", 50.0))
    nrows, ncols = dem.shape
    print(f"  DEM: {nrows}×{ncols}, elev range {np.nanmin(dem):.0f}–{np.nanmax(dem):.0f} m")

    # ── Build IDW weight matrix ─────────────────────────────────────────────
    print("Building IDW weight matrix ...")
    W = build_weight_matrix(dem, asp, slope)    # (nrows, ncols, 12)
    W_flat = W.reshape(-1, len(POINTS))  # (nrows*ncols, 12)
    print(f"  Weight matrix shape: {W.shape}")

    # ── Build common time axis ───────────────────────────────────────────────
    timestamps = common_timestamps(all_series)
    if not timestamps:
        # Use union of all timestamps if no point has complete coverage
        all_ts = set()
        for series in all_series.values():
            all_ts.update(dt for dt, _ in series)
        timestamps = sorted(all_ts)
    print(f"\nTime axis: {len(timestamps)} steps  "
          f"({timestamps[0].isoformat()} → {timestamps[-1].isoformat()})")

    # Build per-label lookup: label → dt → metrics dict
    series_idx = {}
    for label, series in all_series.items():
        series_idx[label] = {dt: q for dt, q in series}

    # Metric order: [powder_depth, crust_thick, powder_dd, powder_lw,
    #                surface_density, surface_hardness, surface_lw, total_hs]
    N_METRICS = 8
    IDX_POWDER = 0; IDX_CRUST = 1; IDX_PDD = 2; IDX_PLW = 3
    IDX_SDENS = 4;  IDX_SHARD = 5; IDX_SLW = 6; IDX_HS = 7

    # ── Grid interpolation per timestep ────────────────────────────────────
    ntime = len(timestamps)
    ski_grid = np.zeros((ntime, nrows, ncols), dtype=np.uint8)

    print("\nInterpolating to grid ...")
    for ti, dt in enumerate(timestamps):
        # Collect per-point metric vector (12 × 8)
        metrics_pt = np.zeros((len(POINTS), N_METRICS), dtype=np.float32)
        for pi, pt in enumerate(POINTS):
            label = pt["label"]
            q = series_idx.get(label, {}).get(dt)
            if q is None:
                # Find nearest timestep
                available = series_idx.get(label, {})
                if available:
                    nearest = min(available.keys(), key=lambda d: abs((d - dt).total_seconds()))
                    q = available[nearest]
                else:
                    continue
            metrics_pt[pi, IDX_POWDER] = q["powder_depth_cm"]
            metrics_pt[pi, IDX_CRUST]  = q["crust_thick_cm"]
            metrics_pt[pi, IDX_PDD]    = q["powder_dd"]
            metrics_pt[pi, IDX_PLW]    = q["powder_lw"]
            metrics_pt[pi, IDX_SDENS]  = q["surface_density"]
            metrics_pt[pi, IDX_SHARD]  = q["surface_hardness"]
            metrics_pt[pi, IDX_SLW]    = q["surface_lw"]
            metrics_pt[pi, IDX_HS]     = q["total_hs_cm"]

        # Interpolate: (nrows*ncols, 12) @ (12, 8) → (nrows*ncols, 8)
        metrics_grid = (W_flat @ metrics_pt).reshape(nrows, ncols, N_METRICS)

        hs    = metrics_grid[:, :, IDX_HS]
        powd  = metrics_grid[:, :, IDX_POWDER]
        crust = metrics_grid[:, :, IDX_CRUST]
        pdd   = metrics_grid[:, :, IDX_PDD]
        plw   = metrics_grid[:, :, IDX_PLW]
        sdens = metrics_grid[:, :, IDX_SDENS]
        shard = metrics_grid[:, :, IDX_SHARD]
        slw   = metrics_grid[:, :, IDX_SLW]

        # Gate crust: crust thickness is a spatially discontinuous, slope-specific
        # quantity, so a plain IDW blend smears one crusted point over the whole
        # domain (its weights sum to 1, giving every cell a fraction of its crust).
        # Keep crust only where enough of the cell's weight comes from points that
        # actually have a crust; elsewhere force it to zero.
        crusted_pt = (metrics_pt[:, IDX_CRUST] > 0.0).astype(np.float32)   # (12,)
        crust_wt   = (W_flat @ crusted_pt).reshape(nrows, ncols)           # fraction 0..1
        crust      = np.where(crust_wt >= CRUST_GATE, crust, 0.0)

        ski_grid[ti] = classify_grid_metrics(hs, powd, crust, pdd, plw, sdens, shard, slw)

        if (ti + 1) % 24 == 0 or ti == ntime - 1:
            print(f"  {ti+1}/{ntime}  {dt.strftime('%Y-%m-%d %H:00')}")

    # ── Save grid ───────────────────────────────────────────────────────────
    grid_path = os.path.join(SKI_OUT, "ski_grid.npy")
    np.save(grid_path, {
        "timestamps": [dt.isoformat() for dt in timestamps],
        "grid":       ski_grid,
        "labels":     SKI_LABELS,
        "dem_header": hdr,
    })
    print(f"\nSaved: {grid_path}  shape={ski_grid.shape}")
    print("Done. Run 05_make_html_map.py to add the Ski Quality layer to the map.")


# ═════════════════════════════════════════════════════════════════════════════
#  Colour tables + simplified skier layer (ported from sandbox 73_ski_simple.py)
# ═════════════════════════════════════════════════════════════════════════════

# RGBA for the 18(+3) ski labels (used when rendering the detailed layer)
SKI_RGBA = {0:(0,0,0,0),1:(200,200,200,150),2:(80,100,180,220),3:(160,20,20,220),
 4:(220,70,0,210),5:(255,150,30,190),6:(255,200,50,190),7:(255,120,0,200),
 8:(120,80,40,200),9:(160,150,130,190),10:(240,100,120,200),11:(200,170,100,200),
 12:(200,190,240,200),13:(180,220,250,200),14:(80,160,240,220),15:(20,110,220,230),
 16:(0,50,180,240),17:(80,200,220,200),18:(210,130,210,215),19:(170,50,170,220),
 20:(120,15,120,230),21:(120,130,150,215),22:(60,200,160,225)}

# Display names for the app legend (German, like the rest of the UI). The
# manifest carries them so the client never keeps its own copy of the list.
SKI_DE = ["kein Schnee", "wenig Schnee", "Eis", "tragender Harsch", "Bruchharsch",
          "dünner Harsch", "dünner Harsch auf Pulver", "Bruchharsch auf Pulver",
          "hart gepresst", "gesetzt", "Sulz", "Schwimmschnee", "Oberflächenreif",
          "wenig Pulver", "Pulver", "guter Pulver", "tiefer Pulver", "nasser Pulver",
          "dünner Harsch auf Schwachschicht", "Bruchharsch auf Schwachschicht",
          "Harsch auf Schwachschicht", "windgepresst / verblasen", "Triebschnee"]

# Simplified, skier-oriented scheme (Powder depth tiers / crusts / compact / dust / wet)
SIMPLE_LABELS = ["none","thin","powder_5_15","powder_15_30","powder_30_50","powder_gt_50",
 "dust_on_crust","dust_on_compact","thin_crust","breaking_crust","carrying_crust","compact","wet",
 "wind_packed","wind_slab","surface_hoar"]
SIMPLE_DE = ["kein Schnee", "wenig Schnee", "Pulver 5–15 cm", "Pulver 15–30 cm",
             "Pulver 30–50 cm", "Pulver > 50 cm", "Pulverauflage auf Harsch",
             "Pulverauflage auf Altschnee", "dünner Harsch", "Bruchharsch",
             "tragender Harsch", "kompakt", "nass / Sulz", "windgepresst",
             "Triebschnee", "Oberflächenreif"]
SIMPLE_RGBA = {0:(0,0,0,0),1:(205,205,205,140),2:(155,210,248,215),3:(90,165,235,225),
 4:(35,105,215,235),5:(10,45,150,245),6:(206,160,232,220),7:(140,205,195,215),
 8:(250,222,120,215),9:(236,130,40,220),10:(165,25,25,225),11:(150,150,120,205),
 12:(150,90,210,215),13:(120,130,150,215),14:(60,200,160,225),15:(250,250,210,230)}
# simplified thresholds
S_THIN_HS=15.0; S_DUST=5.0; S_PT1=15.0; S_PT2=30.0; S_PT3=50.0
S_CRUST_TRACE=0.3; S_THIN_CRUST=1.5; S_CARRY=4.0; S_WET_LWC=1.0

def classify_simple(hs, powder, crust, sdens, slw, sh=None, drift=None, scour=None):
    """Vectorised simplified skier classification from interpolated metric fields.
    Inputs are numpy arrays (same shape). Returns uint8 SIMPLE_LABELS indices."""
    hs=np.asarray(hs,float); powder=np.asarray(powder,float); crust=np.asarray(crust,float)
    slw=np.asarray(slw,float)
    lab=np.zeros(hs.shape,np.uint8); snow=hs>=1.0; thin=hs<S_THIN_HS
    lab[snow]=11                                             # default compact
    cs=snow&(crust>=S_CRUST_TRACE)&(powder<1.0)             # surface crust
    lab[cs&(crust<S_THIN_CRUST)]=8
    lab[cs&(crust>=S_THIN_CRUST)&(crust<S_CARRY)]=9
    lab[cs&(crust>=S_CARRY)]=10
    du=snow&(powder>=1.0)&(powder<S_DUST)                   # dust on a base
    lab[du&(crust>=S_CRUST_TRACE)]=6
    lab[du&(crust<S_CRUST_TRACE)]=7
    pw=snow&(powder>=S_DUST)                                 # powder tiers
    lab[pw&(powder<S_PT1)]=2; lab[pw&(powder>=S_PT1)&(powder<S_PT2)]=3
    lab[pw&(powder>=S_PT2)&(powder<S_PT3)]=4; lab[pw&(powder>=S_PT3)]=5
    dry=snow&~thin&(slw<=S_WET_LWC)&(crust<S_CARRY)
    if sh is not None:
        lab[dry&(np.asarray(sh,float)>=0.5)&(powder<S_DUST)]=15
    if scour is not None:
        lab[dry&(np.asarray(scour,float)>=WIND_MIN)&(powder<S_PT1)]=13
    if drift is not None:
        lab[dry&(np.asarray(drift,float)>=WIND_MIN)&(powder>=S_DUST)]=14
    lab[snow&(slw>S_WET_LWC)]=12                             # wet/spring overrides
    lab[snow&thin]=1; lab[~snow]=0
    return lab


# ── Skiqualität, simplified (the default SNOWPACK view in the app) ──────────
# Six things a skier decides on, nothing else. A thin snow cover
# (< THIN_COVER_HS) is one class of its own, "dünne Schneedecke" (10), unless
# it carries dry powder; it used to be left blank, which read as "no snow" as
# soon as an early-season cover had settled, crusted or got moist.
#   nass   the top layer holds liquid water: SNOWPACK's volumetric liquid
#          water content (theta_w) of the surface layer > SK_WET_LWC %. It is
#          computed from the energy balance (melt) and rain; above ~1 % the
#          snow is moist, above ~3 % wet (ICSSG "moist"/"wet" classes).
#   Pulver dry powder on top, by depth: 2-10, 10-20, > 20 cm.
#   Kruste any crust or ice on the surface (thin crust, Bruchharsch, tragend).
#   hart   everything else: settled / wind-pressed / hard old snow.
# Deep powder is split further (20-30, 30-40, > 40 cm). The two new classes
# take the next free ids (8, 9) so 6 and 7 keep their meaning in older
# exports; class 5 was "> 20 cm" there and is "20-30 cm" now. The thin cover
# took the next one after that (10).
SKI6_LABELS = ["none", "hard", "crust", "powder_0_10", "powder_10_20", "powder_20_30", "corn", "wet",
               "powder_30_40", "powder_gt_40", "thin_cover", "loose_faceted", "settled"]
SKI6_DE = ["kein / wenig Schnee", "durchgehend hart", "Kruste", "Pulver 0–10 cm",
           "Pulver 10–20 cm", "Pulver 20–30 cm", "Sulz (aufgefirnt)", "nass / faul",
           "Pulver 30–40 cm", "Pulver > 40 cm", "dünne Schneedecke (< 20 cm)",
           "Lockerer Altschnee (kantig)", "gesetzt / kompakt"]
# Powder in the SLF snow-depth colours of the Neuschnee / Schneehöhe layers
# (White Risk snow-map colours: mint .. green .. blue, the class's band); the surfaces you would
# rather avoid are the warm/neutral ones: cool grey for hard, muted coral
# for crust, honey for wet / Sulz. The app carries the same table
# (VA_PALETTE) so older exports are shown in it as well.
SKI6_RGBA = {0: (0, 0, 0, 0),
             # Material 3 tones, told apart also with colour-vision deficiency
             # (lightness and hue both differ): hard a neutral slate, crust a
             # deep raspberry, corn amber, wet a dark umber, old loose snow
             # lavender; powder keeps the SLF / White Risk depth greens-blues
             1: (72, 82, 100, 190), 2: (219, 39, 119, 220),
             3: (215, 253, 209, 245), 4: (173, 238, 183, 240), 5: (112, 186, 160, 240),
             6: (245, 166, 35, 225), 7: (146, 84, 44, 230),
             # thin cover: the frames colour it by depth with a dot grid
             # (export._thin_hatch); this is the plain fallback
             8: (80, 148, 177, 240), 9: (48, 110, 171, 240), 10: (226, 220, 206, 235),
             11: (164, 148, 214, 225),
             # settled / compact: no powder, no crust, not hard yet -- a light
             # cool blue-grey between powder and the slate of "hart"
             12: (160, 174, 194, 215)}
SK_POWDER_MIN = 5.0      # cm -- less loose snow than this skis like what is under it (was 2)
SK_DENSE_MAX = 180.0     # kg/m3 -- a denser surface is settled or wind-packed, not powder
DENS_BANDS = (("dens_0_20", 0.0, 20.0), ("dens_20_40", 20.0, 40.0), ("dens_40_60", 40.0, 60.0))


def depth_band_density(heights, thicks, density, total_hs, a, b):
    """Thickness-weighted mean density of the snow between a and b cm below
    the surface; 0 when the pack does not reach a."""
    h = np.asarray(heights, float); t = np.asarray(thicks, float); d = np.asarray(density, float)
    top = total_hs - h                    # depth of each layer's upper face
    bot = top + t                         # ... and of its lower face
    w = np.clip(np.minimum(bot, b) - np.maximum(top, a), 0.0, None)
    sw = float(w.sum())
    return float((w * d).sum() / sw) if sw > 0.5 else 0.0


DENS_HS_MIN = 5.0        # cm -- the density map leaves thinner covers out
SK_HARD_DENS = 300.0     # kg/m3 -- no powder, no crust: below this "gesetzt / kompakt"
SK_THIN_CRUST_HS = 10.0  # cm -- a thin cover from here with a crust in it (little powder on top) is Kruste
                         # (12, still grippy), from here on (or wind-scoured) hard (1)
SK_SCOUR_PW = 15.0       # cm -- wind-scoured slopes with less loose snow are pressed
SK_CRUST_PW = 10.0       # cm -- less on a carrying crust is "Pulver auf Harsch" = Kruste
SK_THIN_POWDER_HS = 3.0  # cm -- early season: a cover thinner than THIN_COVER_HS
                         # is drawn once the whole pack reaches this -- as powder
                         # when it carries dry powder (0-10 cm of fresh snow on
                         # grass is what a skier wants to know about), else as
                         # "dünne Schneedecke" (10)
SK_P1, SK_P2, SK_P3, SK_P4 = 10.0, 20.0, 30.0, 40.0
SK_FACET_SHARE = 0.5     # loose top at least half facets / depth hoar / surface
                         # hoar -> "Lockerer Altschnee (kantig)" (11), not powder
SK_WET_LWC = WET_LWC_MIN


def old_powder_as_powder(ski6, powder):
    """Altpulver (11) shown as plain powder: the powder band of its loose depth."""
    ski6 = np.asarray(ski6).copy(); pw = np.asarray(powder, float)
    old = ski6 == 11
    band = np.where(pw < SK_P1, 3, np.where(pw < SK_P2, 4, np.where(pw < SK_P3, 5, np.where(pw < SK_P4, 8, 9))))
    ski6[old] = band[old].astype(ski6.dtype)
    return ski6


def classify_ski6(hs, powder, crust, sdens, slw, soft=None, base=None, refrozen=None, facet=None, scour=None,
                  sun=None, rf=None):
    """Vectorised SKI6 class (uint8) from interpolated metric fields.

    With powder_facet (facet) loose snow that is mostly facets, depth hoar or
    surface hoar is 11 ("Lockerer Altschnee (kantig)") instead of powder; on a
    thin cover it is "dünne Schneedecke" (10) like every other old snow.

    With the corn metrics (soft top, frozen base, refrozen last night) a wet
    surface is split into Sulz (6: thin softened top on a supportive base
    that froze overnight) and nass / faul (7). Without them every wet surface
    is 7, as before the split.
    """
    rf_probs = rf                                           # `rf` is reused below (refrozen)
    hs = np.asarray(hs, float); pw = np.asarray(powder, float)
    cr = np.asarray(crust, float); sd = np.asarray(sdens, float); lw = np.asarray(slw, float)
    lab = np.ones(hs.shape, np.uint8)                       # hart
    lab[(cr >= CRUST_FINE) | (sd >= ICE_DENSITY_MIN)] = 2   # Kruste / Eis
    # neither powder nor crust: settled / compact while the surface is not
    # dense yet and the wind has not scoured it, else hard
    st = (lab == 1) & (sd < SK_HARD_DENS)
    if scour is not None:
        st &= ~(np.asarray(scour, float) >= WIND_MIN)
    lab[st] = 12
    p = pw >= SK_POWDER_MIN
    # stricter powder (28.11.): dense surface, wind-scoured, thin on a crust
    p &= ~(sd >= SK_DENSE_MAX) & ~((pw < SK_CRUST_PW) & (cr >= CRUST_FINE))
    if scour is not None:
        p &= ~((np.asarray(scour, float) >= WIND_MIN) & (pw < SK_SCOUR_PW))
    lab[p & (pw < SK_P1)] = 3
    lab[p & (pw >= SK_P1) & (pw < SK_P2)] = 4
    lab[p & (pw >= SK_P2) & (pw < SK_P3)] = 5
    lab[p & (pw >= SK_P3) & (pw < SK_P4)] = 8
    lab[p & (pw >= SK_P4)] = 9
    lo = np.zeros(hs.shape, bool)
    if facet is not None:
        lo = p & (np.asarray(facet, float) >= SK_FACET_SHARE)
        lab[lo] = 11
    # sun crust (sun_crust_series): what the ski meets, whatever loose snow
    # SNOWPACK keeps above and below the refrozen layer; thin cover stays as
    # it is, wet and corn below win
    if sun is not None:
        lab[(np.asarray(sun, float) >= 0.5) & (hs >= THIN_COVER_HS)] = 2
    if soft is not None and base is not None and refrozen is not None:
        so = np.asarray(soft, float); ba = np.asarray(base, float); rf = np.asarray(refrozen, float)
        softened = (so >= SULZ_SOFT_MIN) | (lw > SOFT_LWC)
        corn = softened & (so <= SULZ_SOFT_MAX) & (lw < SULZ_LWC_MAX) & (ba >= SULZ_BASE_MIN) & (rf >= 0.5)
        wet = (lw > SK_WET_LWC) & ~corn
        lab[wet] = 7
        lab[corn] = 6
    else:
        lab[lw > SK_WET_LWC] = 7                            # nass wins
    # thin cover: dry powder stays (early season), the rest is "dünne
    # Schneedecke"; below SK_THIN_POWDER_HS nothing is drawn
    thin = ~(hs >= THIN_COVER_HS)
    keep = p & ~lo & ~(lw > SK_WET_LWC) & (hs >= SK_THIN_POWDER_HS)
    lab[thin & ~keep] = 10
    # ... except where a crust lies in it under little powder (a rain or melt
    # crust below the snow line): that is what the ski meets, and drawn as
    # thin cover the crust stopped in a narrow band where the depth crosses
    # THIN_COVER_HS (Brail, 6.12.) -- dry, from SK_THIN_CRUST_HS on
    thin_cr = thin & ~keep & (cr >= CRUST_FINE) & (pw < SK_CRUST_PW) & ~(lw > SK_WET_LWC) & (hs >= SK_THIN_CRUST_HS)
    lab[thin_cr] = 2
    lab[~(hs >= SK_THIN_POWDER_HS)] = 0
    # rf: {"rf_powder": ..., ...} -- with RF_MAP on the surface correction decides
    if rf_probs is not None and RF_MAP >= 0.5:
        lab = ski6_rf(lab, rf_probs, pw, hs)
    return lab


# ── Kartenklasse aus der Oberflächen-Korrektur (surface_rf.py) ──────────────
# Die kalibrierten Wahrscheinlichkeiten rf_* treffen die SLF-Beobachter besser
# als die Regeln oben (Hindcast 4 Winter, 3713 Profile, je Winter einmal Test).
# Mit RF_MAP >= 0.5 bestimmt der RF die Klasse; die Regeln liefern, was der RF
# nicht kennt: die Pulverstufe (sagt der RF Pulver), Sulz gegen nass/faul (sagt
# er nass) und gesetzt gegen hart (sagt er hart). Unter SK_THIN_POWDER_HS
# Schneehöhe bleibt es leer wie bisher. RF_W_*: Entscheidungsgewichte je Klasse
# auf den Wahrscheinlichkeiten (1 = reine Wahrscheinlichkeit), im Hindcast nur
# aus Trainingswintern bestimmt; heben seltene Klassen (hart, kantig) an.
RF_MAP = 0.0
RF_CLASSES = ("powder", "crust", "wet", "hard", "faceted", "thin", "none")
RF_W_POWDER = RF_W_CRUST = RF_W_WET = RF_W_HARD = RF_W_FACETED = RF_W_THIN = RF_W_NONE = 1.0


def rf_weights():
    g = globals()
    return np.array([float(g[f"RF_W_{c.upper()}"]) for c in RF_CLASSES])


def rf_class(rf):
    """Index in RF_CLASSES der gewichteten RF-Wahrscheinlichkeiten, -1 wo der RF nicht lief.
    rf: {"rf_powder": array, ...} (fehlende Klassen zählen 0)."""
    arrs = [np.asarray(rf.get(f"rf_{c}", 0.0), float) for c in RF_CLASSES]
    shape = np.broadcast(*arrs).shape
    P = np.stack([np.broadcast_to(a, shape) for a in arrs], -1) * rf_weights()
    k = P.argmax(-1)
    return np.where(P.sum(-1) > 0, k, -1)


def ski6_rf(lab, rf, powder, hs):
    """SKI6-Klasse aus den RF-Wahrscheinlichkeiten; `lab` ist die Regel-Klasse
    (classify_ski6 ohne RF). Wo der RF nicht lief, bleibt die Regel."""
    lab = np.asarray(lab, np.uint8)
    pw = np.asarray(powder, float); h = np.asarray(hs, float)
    k = rf_class(rf)
    tiers = np.isin(lab, (3, 4, 5, 8, 9))
    tier_pw = np.where(pw < SK_P1, 3, np.where(pw < SK_P2, 4, np.where(pw < SK_P3, 5, np.where(pw < SK_P4, 8, 9))))
    out = np.select([k == 0, k == 1, k == 2, k == 3, k == 4, k == 5, k == 6],
                    [np.where(tiers, lab, tier_pw), 2, np.where(lab == 6, 6, 7), np.where(lab == 12, 12, 1),
                     11, np.where((lab == 2) & ~(h >= THIN_COVER_HS), 2, 10), 0], default=lab)
    use = (k >= 0) & (h >= SK_THIN_POWDER_HS)
    return np.where(use, out, lab).astype(np.uint8)


def sun_crust_series(times, top_lw, hs):
    """1.0 where a sun (melt-freeze) crust sits at or just under the surface:
    the top TOP_MELT_CM held >= SUN_MELT_LW % water at some frame in the last
    SUN_DAYS, and the snow depth has not grown by SUN_BURY_CM or more since
    that melt (no new snow on it).
    times: datetimes; top_lw, hs: (..., len(times))."""
    tl = np.asarray(top_lw, float); h = np.asarray(hs, float)
    shape = tl.shape
    tl2, h2 = tl.reshape(-1, shape[-1]), h.reshape(-1, shape[-1])
    out = np.zeros(tl2.shape, np.float32)
    secs = np.array([t.timestamp() for t in times])
    win = SUN_DAYS * 86400.0
    for r in range(tl2.shape[0]):
        last = None                                   # frame of the last melt
        for i in range(len(secs)):
            if tl2[r, i] >= SUN_MELT_LW:
                last = i
            if last is None or secs[i] - secs[last] > win:
                continue
            # from the first melt on: frozen it is a crust, softening at noon
            # still a crust under a moist film (wet / corn win on their own)
            if h2[r, last:i + 1].max() - h2[r, last] < SUN_BURY_CM:
                out[r, i] = 1.0
    return out.reshape(shape)


def refrozen_series(times, surface_lw, hours=15.0):
    """1.0 where the surface was frozen (theta_w <= SOFT_LWC) at some point in
    the `hours` before (and including) each time -- the overnight refreeze a
    corn cycle needs. times: datetimes; surface_lw: (..., len(times))."""
    lw = np.asarray(surface_lw, float)
    out = np.zeros(lw.shape, np.float32)
    secs = np.array([t.timestamp() for t in times])
    for i in range(len(times)):
        j = np.nonzero((secs <= secs[i]) & (secs >= secs[i] - hours * 3600.0))[0]
        out[..., i] = (lw[..., j] <= SOFT_LWC).any(axis=-1)
    return out


# ── Nur Pulver: dry powder depth in the SLF snow-depth classes ─────────────
# The same bands and colours as the app's Neuschnee / Schneehöhe layers
# (pipeline/overlay_export.py SLF_BOUNDS / SLF_COLORS), so a powder map can be
# read against the SLF new-snow map directly. Wet or thin cover, and loose
# snow under SK_POWDER_MIN, are left blank.
POWDER_BOUNDS = [1, 5, 10, 15, 20, 30, 40, 50, 75, 100]
POWDER_LABELS = ["none"] + [f"powder_{a}_{b}" for a, b in zip(POWDER_BOUNDS[:-1], POWDER_BOUNDS[1:])] + ["powder_gt_100"]
POWDER_DE = ["–"] + [f"Pulver {a}–{b} cm" for a, b in zip(POWDER_BOUNDS[:-1], POWDER_BOUNDS[1:])] + ["Pulver > 100 cm"]
# the SLF's snow-map colours (White Risk), per powder class as the app
_SLF_HEX = ["#D7FDD1", "#D7FDD1", "#ADEEB7", "#ADEEB7", "#70BAA0", "#5094B1", "#306EAB", "#204D87", "#580F31", "#460A11"]
POWDER_RGBA = {0: (0, 0, 0, 0), **{i + 1: (int(h[1:3], 16), int(h[3:5], 16), int(h[5:7], 16), 250 if i < 2 else 235)
                                    for i, h in enumerate(_SLF_HEX)}}


def classify_powder(hs, powder, slw):
    """Vectorised powder class (uint8): 0 none, 1..10 the snow-amount bands."""
    hs = np.asarray(hs, float); pw = np.asarray(powder, float); lw = np.asarray(slw, float)
    lab = np.zeros(hs.shape, np.uint8)
    ok = (hs >= min(THIN_COVER_HS, SK_THIN_POWDER_HS)) & (pw >= SK_POWDER_MIN) & ~(lw > SK_WET_LWC)
    lab[ok] = np.clip(np.searchsorted(POWDER_BOUNDS, pw[ok], side="right"), 1, len(POWDER_BOUNDS))
    return lab


# ── Pulverqualität: not how much powder, how good it skis ─────────────────
# Lightness of the top 20 cm decides most (80 kg/m3 = «Champagner», 230 =
# heavy), depth a little (a thin layer over crust skis worse), a wind-pressed
# surface takes a step off. Only where there is dry powder at all.
PQ_LABELS = ["none", "pq_heavy", "pq_fair", "pq_good", "pq_very_good", "pq_champagne"]
PQ_DE = ["–", "schwer", "mässig", "gut", "sehr gut", "Champagner"]
PQ_RGBA = {0: (0, 0, 0, 0), 1: (176, 190, 205, 225), 2: (125, 200, 230, 232), 3: (46, 150, 220, 238),
           4: (88, 70, 210, 242), 5: (200, 50, 200, 246)}
PQ_RHO_BEST, PQ_RHO_WORST = 80.0, 230.0   # kg/m3
PQ_DEPTH_FULL = 26.0                      # cm: from here depth no longer adds
PQ_STEPS = (0.2, 0.4, 0.6, 0.8)


def pquality_score(pw, rho, scour=None):
    """0..1 quality of dry powder from its depth [cm] and the density of the top 20 cm."""
    pw = np.asarray(pw, float); rho = np.asarray(rho, float)
    sd = np.clip((PQ_RHO_WORST - rho) / (PQ_RHO_WORST - PQ_RHO_BEST), 0, 1)
    dp = np.clip(0.35 + 0.65 * pw / PQ_DEPTH_FULL, 0, 1)
    q = sd * dp
    if scour is not None:
        q = np.where(np.asarray(scour, float) >= WIND_MIN, q * 0.7, q)
    return q


def classify_pquality(hs, powder, rho, slw, scour=None):
    """Vectorised powder-quality class (uint8): 0 no dry powder, 1 heavy … 5 champagne."""
    hs = np.asarray(hs, float); pw = np.asarray(powder, float); lw = np.asarray(slw, float)
    rho = np.asarray(rho, float)
    ok = (hs >= min(THIN_COVER_HS, SK_THIN_POWDER_HS)) & (pw >= SK_POWDER_MIN) & ~(lw > SK_WET_LWC) & (rho > 0)
    lab = np.zeros(hs.shape, np.uint8)
    q = pquality_score(pw, rho, scour)
    lab[ok] = (np.searchsorted(PQ_STEPS, q[ok], side="right") + 1).astype(np.uint8)
    return lab


# ── Triebschnee: wind effect on the surface, a view of its own ─────────────
WIND_LABELS = ["none", "scoured", "drift_light", "drift"]
WIND_DE = ["–", "abgeblasen / windgepresst", "leichte Triebschnee-Ablagerung", "Triebschnee"]
WIND_RGBA = {0: (0, 0, 0, 0), 1: (156, 168, 184, 190), 2: (186, 170, 236, 205),
             3: (112, 72, 200, 230)}
WD_STRONG = 0.7          # drift index above which it is a real drift deposit


def classify_wind(hs, drift, scour):
    """Vectorised Triebschnee class (uint8): 0 nothing, 1 scoured,
    2 light deposit, 3 drift deposit. Thin cover -> 0."""
    hs = np.asarray(hs, float); dr = np.asarray(drift, float); sc = np.asarray(scour, float)
    lab = np.zeros(hs.shape, np.uint8)
    lab[sc >= WIND_MIN] = 1
    lab[dr >= WIND_MIN] = 2
    lab[dr >= WD_STRONG] = 3
    lab[~(hs >= THIN_COVER_HS)] = 0
    return lab

if __name__ == "__main__":
    main()


# ── calibratable thresholds: config/model_params.yaml, section snow_type ────
# The values above are the defaults; the config overrides them (and
# tools/calibrate_snow_type.py writes there). Applied once at import, so every
# function here reads the configured value; export.py hands the same numbers
# to the app (pack.thresholds).
SNOW_TYPE_KEYS = (
    "TOP_MELT_CM", "SUN_MELT_LW", "SUN_BURY_CM", "SUN_DAYS",
    "SK_POWDER_MIN", "SK_DENSE_MAX", "SK_HARD_DENS", "SK_THIN_CRUST_HS", "SK_SCOUR_PW", "SK_CRUST_PW", "SK_THIN_POWDER_HS",
    "SK_P1", "SK_P2", "SK_P3", "SK_P4", "SK_FACET_SHARE", "THIN_COVER_HS", "WIND_MIN",
    "CRUST_FINE", "CRUST_BREAKING", "MF_CRUST_DENSITY_MIN", "CRUST_DENSITY_MIN", "ICE_DENSITY_MIN",
    "SK_WET_LWC", "SOFT_LWC", "SULZ_SOFT_MIN", "SULZ_SOFT_MAX", "SULZ_LWC_MAX", "SULZ_BASE_MIN",
    "RF_MAP", "RF_W_POWDER", "RF_W_CRUST", "RF_W_WET", "RF_W_HARD", "RF_W_FACETED", "RF_W_THIN", "RF_W_NONE",
)
SNOW_TYPE_DEFAULTS = {k: globals()[k] for k in SNOW_TYPE_KEYS}


def snow_type_config(path=None):
    """{KEY: value} of the snow_type section (groups flattened); {} if none."""
    import yaml
    path = Path(path) if path else Path(__file__).resolve().parent.parent / "config" / "model_params.yaml"
    try:
        sec = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("snow_type") or {}
    except (OSError, yaml.YAMLError):
        return {}
    flat = {}
    for k, v in sec.items():
        if isinstance(v, dict):
            flat.update(v)
        else:
            flat[k] = v
    return {k: float(v) for k, v in flat.items() if k in SNOW_TYPE_KEYS and v is not None}


def apply_snow_type(values=None, path=None):
    """Set the module thresholds: the defaults, then the config (or `values`).
    Returns the values now in force."""
    g = globals()
    g.update(SNOW_TYPE_DEFAULTS)
    g.update(snow_type_config(path) if values is None else {k: float(v) for k, v in values.items()
                                                            if k in SNOW_TYPE_KEYS})
    return {k: g[k] for k in SNOW_TYPE_KEYS}


apply_snow_type()
