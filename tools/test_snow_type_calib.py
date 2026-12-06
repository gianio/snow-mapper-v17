"""Checks of the calibratable snow-type thresholds and their calibration.

    python tools/test_snow_type_calib.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import numpy as np
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
from variant_a import classify as C  # noqa: E402
import calibrate_snow_type as K  # noqa: E402

fails = 0


def check(name, ok, info=""):
    global fails
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {info}")
    fails += 0 if ok else 1


# ── the config is read ──────────────────────────────────────────────────
cfg = yaml.safe_load((ROOT / "config" / "model_params.yaml").read_text())["snow_type"]
flat = {k: v for g in cfg.values() for k, v in g.items()}
check("every key of the snow_type section is a known threshold", set(flat) <= set(C.SNOW_TYPE_KEYS),
      str(set(flat) - set(C.SNOW_TYPE_KEYS)))
check("classify uses the configured values", all(abs(getattr(C, k) - float(v)) < 1e-9 for k, v in flat.items()))
with tempfile.TemporaryDirectory() as d:
    p = Path(d) / "m.yaml"
    p.write_text("snow_type:\n  powder:\n    SK_DENSE_MAX: 150\n")
    got = C.apply_snow_type(path=p)
    check("a config value overrides the default, the rest stays default",
          got["SK_DENSE_MAX"] == 150 and got["SK_P1"] == C.SNOW_TYPE_DEFAULTS["SK_P1"])
    lab = C.classify_ski6(np.array([100.]), np.array([20.]), np.array([0.]), np.array([160.]), np.array([0.]))[0]
    check("... and the classification follows it (160 kg/m3 > 150: no powder, gesetzt)", lab == 12, str(lab))
C.apply_snow_type()
check("back to the repo config", C.SK_DENSE_MAX == float(flat["SK_DENSE_MAX"]))

# ── density map: thickness-weighted mean of the depth bands ───────────────
# a 60 cm pack: 0-20 cm at 100, 20-40 at 200, 40-60 at 300 kg/m3 (heights =
# top of each layer above the ground, as in the .pro)
bd = [C.depth_band_density([60., 40., 20.], [20., 20., 20.], [100., 200., 300.], 60.0, a, b) for _, a, b in C.DENS_BANDS]
check("depth bands 0-20 / 20-40 / 40-60 cm read their own layers", [round(v) for v in bd] == [100, 200, 300], str(bd))
check("a band below the pack is empty (0)",
      C.depth_band_density([15.], [15.], [150.], 15.0, 20, 40) == 0.0)
lab = C.classify_ski6(np.array([100.]), np.array([0.]), np.array([0.]), np.array([320.]), np.array([0.]))[0]
check("no powder, no crust, above SK_HARD_DENS: hard (1), not gesetzt", lab == 1, str(lab))
# thin cover with a crust in it under little powder (Brail, 6.12.): Kruste,
# not "duenne Schneedecke"; thinner than SK_THIN_CRUST_HS or wet: still 10
cl = lambda hs, pw, cr, lw=0.: C.classify_ski6(np.array([hs]), np.array([pw]), np.array([cr]), np.array([250.]), np.array([lw]))[0]
check("thin cover (15 cm) with a 6 cm crust under 2 cm powder: Kruste (2)", cl(15., 2., 6.) == 2, str(cl(15., 2., 6.)))
check("... below SK_THIN_CRUST_HS (8 cm): duenne Schneedecke (10)", cl(8., 0., 6.) == 10, str(cl(8., 0., 6.)))
check("... wet: nass wins over thin crust", cl(15., 2., 6., 3.) != 2, str(cl(15., 2., 6., 3.)))
check("... thin cover without crust stays 10", cl(15., 2., 0.) == 10, str(cl(15., 2., 0.)))

# ── the app gets the same numbers ───────────────────────────────────────
src = (ROOT / "variant_a" / "export.py").read_text()
check("the pack carries the calibratable thresholds",
      all(f'"{k}"' in src for k in ("SK_DENSE_MAX", "SK_SCOUR_PW", "SK_CRUST_PW", "SUN_MELT_LW")))
js = (ROOT / "pipeline" / "interactive_export.py").read_text()
check("the app engine reads them instead of fixed numbers",
      "dfl('SK_DENSE_MAX',180)" in js and "dfl('SK_SCOUR_PW',15)" in js and "dfl('SK_CRUST_PW',10)" in js)

import re as _re  # noqa: E402
from variant_a import export as X  # noqa: E402
jb = _re.search(r"E\.DENS_B=\[([^\]]*)\]", js)
check("density steps: pipeline frames and app engine use the same limits",
      jb is not None and [float(v) for v in jb.group(1).split(",")] == [float(v) for v in X.DENS_STEPS])
img = X._rgba_density(np.array([[150.0, 250.0, 320.0, 0.0]]), np.ones((1, 4), bool))
check("density frame in steps: pulvrig blue, gesetzt green-yellow, hart orange, no snow clear",
      img[0, 0, 2] > img[0, 0, 0] and img[0, 2, 0] > 200 and img[0, 3, 3] == 0, str(img[0].tolist()))

# ── calibration recovers a known threshold ──────────────────────────────
# truth: powder where the loose top is >= 5 cm AND the surface below 140 kg/m3
rng = np.random.default_rng(4)
S = []
for i in range(240):
    sd = float(rng.uniform(80, 260)); pw = float(rng.uniform(0, 40))
    obs = "powder" if (pw >= 5 and sd < 140) else "hard"
    m = {"total_hs_cm": 100.0, "powder_depth_cm": pw, "crust_thick_cm": 0.0, "surface_density": sd,
         "surface_lw": 0.0, "soft_top_cm": 0.0, "mf_base_cm": 0.0, "refrozen": 1.0, "powder_facet": 0.0,
         "wind_scour": 0.0, "sun_crust": 0.0}
    S.append({"id": f"p{i}", "src": "slf", "obs": obs, "m": m, "ser": None, "w": 1.0})
before = K.evaluate(S, C.apply_snow_type())[0]
rep = K.calibrate(S)
check("calibration finds SK_DENSE_MAX near the truth (140)",
      rep["values"].get("SK_DENSE_MAX") in (140.0, 160.0), str(rep["changed"]))
check("and it is accepted: better on held-out profiles in most folds",
      rep["accept"] and rep["cv"]["folds_better"] >= 3, str(rep["cv"]))
check("balanced hit rate rises", rep["after"]["balanced"] > before + 0.05,
      f"{before:.3f} -> {rep['after']['balanced']}")

# no signal -> nothing is changed
S2 = [dict(s, obs=("powder" if rng.random() < 0.5 else "hard")) for s in S]
rep2 = K.calibrate(S2)
check("random observations: nothing accepted", not rep2["accept"], str(rep2["cv"]))

# the sun-crust series is re-computed from the stored melt / depth
s = {"id": "x", "src": "slf", "obs": "crust", "w": 1.0,
     "m": dict(S[0]["m"], powder_depth_cm=20.0, surface_density=90.0),
     "ser": {"dt_h": 2.0, "top_lw": [0, 0, 0.4, 0, 0, 0], "hs": [100] * 6}}
C.apply_snow_type({"SUN_MELT_LW": 0.3})
a = K.model_cat(s)
C.apply_snow_type({"SUN_MELT_LW": 0.5})
b = K.model_cat(s)
C.apply_snow_type()
check("SUN_MELT_LW is calibratable: 0.4 % melt is a crust at 0.3, not at 0.5", a == "crust" and b == "powder", f"{a}/{b}")

# community samples
cs = K.samples_from_community([{"rid": 1, "kind": "powder", "rep_cm": 2, "m": S[0]["m"]},
                               {"rid": 2, "kind": "drift", "m": S[0]["m"]}])
check("community: a 2 cm powder report tests 'no powder', wind reports are left out",
      len(cs) == 1 and cs[0]["obs"] == "notpowder" and cs[0]["w"] == K.COMMUNITY_W)

print("\nSNOW TYPE CALIBRATION OK" if not fails else f"\n{fails} FAILED")
sys.exit(1 if fails else 0)
