#!/usr/bin/env python3
"""Schneeklassen-Regelwerk: Bergfuehrer-Szenarien.

Jedes Szenario fuehrt Zellen Stunde fuer Stunde durch einen typischen
Wetterverlauf und prueft Klasse UND Begruendung (Regel) -- so, wie ein
Fuehrer die Lage lesen wuerde. Mehrere Zellen pro Szenario = derselbe
Wetterverlauf an verschiedenem Gelaende (Luv, Lee, Rinne, Sued/Nord).
"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from snowclass import classes as C            # noqa: E402
from snowclass import rulebook                # noqa: E402
from snowclass.config import load_params      # noqa: E402
from snowclass.engine import CellForcing, SurfaceState, step  # noqa: E402

P = load_params()
fails = []


def check(name, cond, detail=""):
    print(("  [PASS] " if cond else "  [FAIL] ") + name + (f"  {detail}" if detail else ""))
    if not cond:
        fails.append(name)


class Site:
    """n Zellen mit Gelaende: Exposition zum Wind (-1 Lee .. +1 Luv), Rinne, Kamm, Rauigkeit."""

    def __init__(self, expo, gully=None, ridge=None, rough=None, svf=0.9, z=2000.0):
        self.n = len(expo)
        a = lambda v, d: np.full(self.n, d, np.float32) if v is None else np.asarray(v, np.float32)  # noqa: E731
        self.expo = a(expo, 0)
        self.forms = {"gully": a(gully, 0), "ridge": a(ridge, 0), "rough": a(rough, 0.3)}
        self.svf, self.z = np.full(self.n, svf, np.float32), np.full(self.n, z, np.float32)
        self.s = SurfaceState.empty(self.n)

    def hour(self, T, P_mm=0.0, wind=1.0, G=0.0, cloud=0.2, RH=70.0, expo=None):
        f = lambda v: np.broadcast_to(np.asarray(v, np.float32), (self.n,)).copy()  # noqa: E731
        step(self.s, CellForcing(T=f(T), RH=f(RH), P=f(P_mm), wind=f(wind),
                                 expo=self.expo if expo is None else f(expo), dz_wind=f(0.0),
                                 G=f(G), cloud=f(cloud), svf=self.svf, z=self.z,
                                 shelter=self.forms["gully"]), P["engine"])

    def run(self, n, **kw):
        for _ in range(n):
            self.hour(**kw)

    def day(self, t_day, t_night, g_noon, hours=24, start=0, cloud=0.05, wind=1.0, RH=55.0,
            cloud_night=None):
        """Tagesgang ab Stunde `start` (Lokalzeit), Sonne ~8-16 Uhr."""
        for k in range(hours):
            h = (start + k) % 24
            sun = max(0.0, np.cos((h - 12) / 4.5 * np.pi / 2)) if 8 <= h <= 16 else 0.0
            T = t_night + (t_day - t_night) * max(0.0, np.cos((h - 14) / 12 * np.pi))
            c = cloud if (8 <= h <= 16 or cloud_night is None) else cloud_night
            self.hour(T=T, G=g_noon * sun * (1 - 0.75 * c), cloud=c, wind=wind, RH=RH)

    def snow(self, hours=24, T=-7.0, mm=1.2, wind=1.5):
        self.run(hours, T=T, P_mm=mm, wind=wind, RH=95, cloud=1.0)

    def base(self):
        """Gesetzter Altschnee: 1 m, verfestigt, kalt."""
        self.snow(hours=72, T=-6, mm=3.0)
        self.run(24 * 14, T=-6, cloud=0.6)
        return self

    def judge(self):
        cls, conf, sec, rid, act = rulebook.evaluate(self.s, self.forms, P["rules"])
        return cls, rid, conf


def name(c, r):
    rule = rulebook.BY_ID.get(int(r))
    return f"{C.CLASSES[c][1] if c < 8 else '-'} / R{int(r)} {rule.name if rule else ''}"


# ===================================================================== A
print("A  Liegt genug?")
s = Site(expo=[0, 0], rough=[0.2, 3.5])
s.snow(hours=30, T=-4, mm=1.5)
s.run(24 * 5, T=-4, cloud=0.6)
cls, rid, _ = s.judge()
check("40 cm auf Wiese -> fahrbar", cls[0] != C.SNOW_FREE, f"{s.s.hs[0]:.0f} cm, {name(cls[0], rid[0])}")
check("40 cm im Blockgelaende -> aper", cls[1] == C.SNOW_FREE, f"{name(cls[1], rid[1])}")

# ===================================================================== F/G Wind
print("\nF/G  Starker Nordostwind nach Neuschnee (>40 km/h)")
# Zellen: NO-Hang offen (Luv) | Rinne im NO-Hang | SW-Hang (Lee) | Kamm
# Rinne im Luvhang: Exposition fast neutral (Luvhang + Rinne heben sich auf), aber geschuetzt
s = Site(expo=[0.7, -0.1, -0.7, 0.9], gully=[0, 1, 0, 0], ridge=[0, 0, 0, 1]).base()
s.snow(hours=20, T=-8, mm=1.3, wind=2)                  # ~30 cm kalter Pulver, windstill
s.run(14, T=-9, wind=12.0, cloud=0.3, RH=60)           # 12 m/s = 43 km/h aus NO
s.run(6, T=-10, wind=2.0, cloud=0.2, RH=60)
cls, rid, _ = s.judge()
check("NO-Hang offen (Luv) -> windgepresst/hart", cls[0] in (C.WIND_PRESSED, C.HARD_ICE, C.BREAKABLE_CRUST),
      name(cls[0], rid[0]) + f", locker {s.s.loose_cm[0]:.0f} cm")
check("Rinne im NO-Hang -> Pulver (geschuetzt)", cls[1] == C.FRESH_POWDER, name(cls[1], rid[1]))
check("SW-Hang (Lee) bei Sturm -> Triebschnee gepresst", cls[2] == C.WIND_PRESSED,
      name(cls[2], rid[2]) + f", Dichte {s.s.loose_rho[2]:.0f}")
check("Kamm -> windgepresst/abgeblasen", cls[3] in (C.WIND_PRESSED, C.HARD_ICE),
      name(cls[3], rid[3]))

print("\nF/G  Maessiger Wind (~22 km/h) nach Neuschnee")
s = Site(expo=[-0.7, 0.0]).base()
s.snow(hours=20, T=-8, mm=1.3, wind=2)
s.run(10, T=-8, wind=6.0, cloud=0.3, RH=60)
cls, rid, _ = s.judge()
check("Lee bei maessigem Wind -> Pulver (weicher Triebschnee)", cls[0] == C.FRESH_POWDER,
      name(cls[0], rid[0]) + f", abgelagert {s.s.drift_cm[0]:.0f} cm @ {s.s.loose_rho[0]:.0f}")

# ===================================================================== E Sonne
print("\nE  Steiler Suedhang (40 Grad), zwei wolkenlose Tage nach Neuschnee")
# drei Zellen, gleiche Sonne (bis 850 W/m2 auf dem Hang), verschiedene Luft
mild = Site(expo=[0]).base()
mild.snow(hours=20, T=-5, mm=1.4)
mild.day(t_day=1, t_night=-8, g_noon=850, hours=48, start=8, wind=1.0, RH=55)
mild.day(t_day=-3, t_night=-9, g_noon=0, hours=0)
cold = Site(expo=[0]).base()
cold.snow(hours=20, T=-8, mm=1.4)
cold.day(t_day=-11, t_night=-17, g_noon=850, hours=48, start=8, wind=4.0, RH=30)
# Morgen danach, 8 Uhr: mild -> Deckel, kalt/windig/trocken -> kein Deckel
mild.day(t_day=-2, t_night=-9, g_noon=850, hours=0)
cls_m, rid_m, _ = mild.judge()
cls_c, rid_c, _ = cold.judge()
check("mild + windstill: Sonne schmilzt an, kalte Nacht -> Sonnendeckel (Bruchharsch)",
      cls_m[0] == C.BREAKABLE_CRUST,
      name(cls_m[0], rid_m[0]) + f", Kruste {mild.s.crust_cm[0]:.1f} cm ueber {mild.s.soft_below[0]:.0f} cm")
check("eiskalt + trocken + Wind: Oberflaeche schmilzt nicht -> kein Deckel, Pulver",
      cls_c[0] == C.FRESH_POWDER, name(cls_c[0], rid_c[0]) + f", Kruste {cold.s.crust_cm[0]:.1f} cm")

# ===================================================================== C/D Firn
print("\nC/D  Fruehling: Firnzyklen am Suedhang, Tagesgang")
s = Site(expo=[0]).base()
s.day(t_day=8, t_night=-4, g_noon=900, hours=24 * 6, start=0, RH=45)
m = Site(expo=[0]); m.s = s.s.copy()
m.day(t_day=8, t_night=-4, g_noon=900, hours=8, start=0, RH=45)         # bis 8 Uhr
cls, rid, _ = m.judge()
check("8 Uhr nach klarer Nacht -> zu frueh, gefroren (Hart)", cls[0] == C.HARD_ICE, name(cls[0], rid[0]))
m.day(t_day=8, t_night=-4, g_noon=900, hours=4, start=8, RH=45)        # 12 Uhr
cls, rid, _ = m.judge()
check("12 Uhr -> Firnfenster offen", cls[0] == C.FIRN and rid[0] == 20,
      name(cls[0], rid[0]) + f", nass {m.s.wet_depth[0]:.1f} cm")
m.day(t_day=14, t_night=4, g_noon=900, hours=5, start=12, RH=60)       # 17 Uhr, sehr warm
cls, rid, _ = m.judge()
check("warmer Nachmittag -> Sulz (Nassschnee)", cls[0] == C.WET_SNOW, name(cls[0], rid[0]))

print("\nB  Bewoelkte, milde Nacht nach Firntagen")
n = Site(expo=[0]).base()
n.day(t_day=8, t_night=-4, g_noon=900, hours=24 * 5 + 16, start=0, RH=45)   # bis 16 Uhr, nass
n.day(t_day=6, t_night=3, g_noon=300, hours=19, start=16, cloud=0.95, RH=85)  # Nacht bis 11 Uhr
cls, rid, _ = n.judge()
check("11 Uhr, Nacht nicht gefroren -> Nassschnee", cls[0] == C.WET_SNOW, name(cls[0], rid[0]))

# ===================================================================== B/D Regen
print("\nB/D  Regen auf Schnee")
s = Site(expo=[0]).base()
s.snow(hours=12, T=-3, mm=1.5)
s.run(8, T=3.5, P_mm=2.5, RH=100, cloud=1.0)
cls, rid, _ = s.judge()
check("waehrend Regen -> Nassschnee (Regen auf Schnee)", cls[0] == C.WET_SNOW and rid[0] == 10, name(cls[0], rid[0]))
s.run(30, T=-8, cloud=0.1)
cls, rid, _ = s.judge()
check("danach Frost -> Regenharsch", cls[0] == C.HARD_ICE, name(cls[0], rid[0]) + f", {s.s.crust_cm[0]:.1f} cm")
s.snow(hours=4, T=-7, mm=1.0)
cls, rid, _ = s.judge()
check("~5 cm Neuschnee auf dem Regenharsch -> Auflage auf hartem Grund", cls[0] == C.COMPACT,
      name(cls[0], rid[0]))
s.snow(hours=18, T=-8, mm=1.3)
s.run(6, T=-9, cloud=0.2)
cls, rid, _ = s.judge()
check("30 cm drauf -> Pulver (Harsch eingebettet)", cls[0] == C.FRESH_POWDER, name(cls[0], rid[0]))

# ===================================================================== B Pappschnee
print("\nB  Schneefall bei Nullgrad")
s = Site(expo=[0]).base()
s.run(14, T=0.8, P_mm=2.0, RH=99, cloud=1.0)
cls, rid, _ = s.judge()
check("nasser Neuschnee -> Nassschnee (Pappschnee)", cls[0] == C.WET_SNOW, name(cls[0], rid[0]))

# ===================================================================== G Altpulver / Reif
print("\nG  Eine Woche nach dem Schneefall: kalt im Schatten vs. mild")
cold = Site(expo=[0]).base()
cold.snow(hours=24, T=-10, mm=1.2)
warm = Site(expo=[0]); warm.s = cold.s.copy()
cold.day(t_day=-10, t_night=-20, g_noon=60, hours=24 * 7, cloud=0.05, wind=1.0, RH=60)
warm.day(t_day=0, t_night=-3, g_noon=60, hours=24 * 7, cloud=0.6, wind=1.0, RH=80)
cls_c, rid_c, _ = cold.judge()
cls_w, rid_w, _ = warm.judge()
check("kalt, klar, Schatten -> Altpulver (kaltumgewandelt)", cls_c[0] == C.FRESH_POWDER,
      name(cls_c[0], rid_c[0]) + f", facet {cold.s.facet[0]:.2f}, {cold.s.loose_rho[0]:.0f} kg/m3")
check("mild -> gesetzt/kompakt", cls_w[0] == C.COMPACT, name(cls_w[0], rid_w[0]) + f", {warm.s.loose_rho[0]:.0f} kg/m3")

print("\nG  Klare, ruhige, feuchte Nacht")
s = Site(expo=[0]).base()
s.snow(hours=16, T=-8, mm=1.2)
s.day(t_day=-8, t_night=-14, g_noon=0, hours=12, start=18, cloud=0.05, wind=1.5, RH=85)
cls, rid, _ = s.judge()
check("Oberflaechenreif gewachsen", s.s.hoar[0] > 0.5, f"Reif {s.s.hoar[0]:.2f}")
check("-> Pulver", cls[0] == C.FRESH_POWDER, name(cls[0], rid[0]))

# ===================================================================== Regelwerk selbst
print("\nRegelwerk")
ids = [r.id for r in rulebook.RULES]
check("Regel-IDs eindeutig", len(ids) == len(set(ids)))
check("jede der 8 Klassen hat mindestens eine Regel",
      set(r.klasse for r in rulebook.RULES) == set(range(len(C.CLASSES))))
check(f"{len(ids)} Regeln, alle mit Begruendung", all(len(r.text) > 40 for r in rulebook.RULES))
st = Site(expo=[0, 0, 0]).base().s
st.crust_cm[:] = [1.5, 2.5, 0]
st.soft_below[:] = [0, 0, 0]
st.loose_cm[:] = [0, 0, 0]
cls, conf, sec, rid, act = rulebook.evaluate(st, Site(expo=[0, 0, 0]).forms, P["rules"])
check("keine Luecke: jede Zelle hat eine tragende Regel", (act.max(axis=0) > 0.3).all(),
      str([name(c, r) for c, r in zip(cls, rid)]))
doc = (Path(__file__).resolve().parent.parent / "snowclass" / "REGELWERK.md").read_text(encoding="utf-8")
check("REGELWERK.md ist aktuell (python -m snowclass.make_doc)", rulebook.markdown() in doc)
valid = np.array([True, False, True])
cls, _, _, rid, _ = rulebook.evaluate(st, Site(expo=[0, 0, 0]).forms, P["rules"], valid)
check("ungueltige Zelle -> NODATA", cls[1] == C.NODATA and rid[1] == 0)

print()
if fails:
    print(f"{len(fails)} FEHLER:")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("alle Tests bestanden")
