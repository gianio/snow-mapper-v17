"""DAS REGELWERK: Heuristiken eines Bergfuehrers -> eine der 8 Meldeklassen.

Die Engine (engine.py) haelt fest, was mit der Oberflaeche passiert ist.
Hier steht, wie ein erfahrener Tourengeher das liest. Jede Regel hat
    id        stabile Nummer (geht als Pixelwert in die Karte)
    klasse    welche der 8 Klassen sie stuetzt
    name      kurz, wie man es am Gipfel sagen wuerde
    text      die Begruendung
    wenn      die Bedingung: unscharfe UND-Verknuepfung (Minimum) von
              Zugehoerigkeiten 0..1 (siehe Kontext unten)
    gewicht   Vorrang, wenn zwei Regeln gleich stark greifen

Pro Zelle: Score einer Klasse = staerkste Regel dieser Klasse (unscharfes
ODER). Gewinnt die Klasse mit dem hoechsten Score; die Regel, die sie
traegt, ist die Begruendung; Konfidenz = Abstand zur zweitbesten Klasse,
gemindert bei duenner Schneedecke.

Die Regeln sind in Gruppen gegliedert, wie ein Fuehrer vorgeht:
    A  Liegt ueberhaupt genug?           (Schneehoehe vs. Gelaenderauigkeit)
    B  Ist die Oberflaeche jetzt NASS?   (Regen, Pappschnee, Sulz, Nacht)
    C  Firn: ist das Fenster offen?
    D  GEFROREN/hart?                    (zu frueh, Regen-, Wind-, Schmelzharsch)
    E  Bricht es? (Kruste ueber Weichem) (Sonnendeckel, Windharschdeckel, ...)
    F  Hat der Wind gearbeitet?          (Luv, Lee, Kamm, Rinne/Mulde)
    G  Pulver?                           (frisch, geschuetzt, Altpulver, Reif)
    H  Sonst: kompakt                    (gesetzt, schwer, Auflage auf Harsch)
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import numpy as np

from . import classes as C
from .engine import RAIN_CRUST, SUN_CRUST, WIND_CRUST, SurfaceState, ramp


@dataclass
class Rule:
    id: int
    group: str
    klasse: int
    name: str
    text: str
    wenn: Callable[["Ctx"], list]
    gewicht: float = 1.0


class Ctx:
    """Zugehoerigkeiten 0..1, aus Zustand + Gelaende + Parametern."""

    def __init__(self, s: SurfaceState, terr: dict, r: dict):
        R = lambda x, key: ramp(x, *r[key])                            # noqa: E731
        self.s = s
        # A Schneehoehe vs. Rauigkeit: Wiese braucht ~25 cm, Blockgelaende 80+
        hs_min = np.clip(r["hs_min_base"] + r["hs_min_per_m_rough"] * terr["rough"],
                         r["hs_min_base"], r["hs_min_max"])
        self.has = ramp(s.hs, 0.5 * hs_min, 0.8 * hs_min)
        self.thin = 1 - ramp(s.hs, hs_min, 2 * hs_min)
        # B/C Wasser
        self.wet = R(s.lwc, "wet")
        self.dry = 1 - self.wet
        self.soaked = np.maximum(R(s.lwc, "very_wet"), R(s.wet_depth, "wet_deep"))
        self.top_soft = 1 - R(s.wet_depth, "firn_soft_max")         # nur oben aufgeweicht
        self.cycles = R(s.mf_cycles, "mf_cycles")
        self.froze = R(s.frz12, "night_freeze")                     # letzte Nacht durchgefroren
        self.no_freeze = 1 - self.froze
        self.rain = R(s.rain24, "rain")
        self.melting = R(s.now_melt, "melting")
        # D/E Kruste
        crust = R(s.crust_cm, "crust")
        self.crust_top = crust * (1 - R(s.crust_depth, "crust_cover"))   # Kruste an/nahe Oberflaeche
        self.crust_cov = crust * R(s.crust_depth, "crust_cover") * (1 - R(s.crust_depth, "crust_cover_deep"))
        self.thick = R(s.crust_cm, "crust_thick")
        self.thin_crust = 1 - self.thick
        self.glaze = 1 - R(s.crust_cm, "crust_glaze")               # hauchduenn
        self.soft_under = R(s.soft_below, "soft_below")
        self.firm_under = 1 - self.soft_under
        self.k_sun = (s.crust_kind == SUN_CRUST).astype(np.float32)
        self.k_rain = (s.crust_kind == RAIN_CRUST).astype(np.float32)
        self.k_wind = (s.crust_kind == WIND_CRUST).astype(np.float32)
        # F/G lockere Schicht
        self.loose = R(s.loose_cm, "loose")
        self.deep = R(s.loose_cm, "loose_deep")
        self.dusting = R(s.loose_cm, "dusting") * (1 - self.loose)  # ein paar cm Auflage
        self.light = 1 - R(s.loose_rho, "light")
        self.heavy = 1 - self.light
        self.pressed = R(s.loose_rho, "pressed")
        self.fresh = R(s.new72, "fresh")
        self.fresh24 = R(s.new24, "fresh24")
        self.storm_fall = R(s.storm_new, "fresh")                 # Neuschnee fiel bei Sturm
        self.young = 1 - R(s.age_h, "powder_age_h")
        self.old = R(s.age_h, "powder_age_h")
        self.facet = R(s.facet, "facet")
        self.hoar = R(s.hoar, "hoar")
        # Wind
        self.storm = R(s.storm_h, "storm_hours")                    # es hat (stark) geluftet
        self.windward = R(s.expo_tr, "windward")                    # lag im Luv der Transportwinde
        self.lee = R(-s.expo_tr, "lee")
        self.gully = terr["gully"]                                  # Rinne/Mulde
        self.ridge = terr["ridge"]
        self.eroded = R(s.erode_cm, "eroded")
        self.drifted = R(s.drift_cm, "drifted")
        self.calm_since = 1 - self.storm
        # Temperatur jetzt
        self.cold = 1 - R(s.now_T, "cold_air")
        self.warm = R(s.now_T, "warm_air")


def _rules() -> list[Rule]:
    F, W, P_, B, K, N, H, X = (C.FRESH_POWDER, C.WIND_PRESSED, C.FRESH_POWDER, C.BREAKABLE_CRUST,
                               C.COMPACT, C.WET_SNOW, C.HARD_ICE, C.SNOW_FREE)
    return [
        # ---------------------------------------------------------------- A
        Rule(1, "A", X, "Aper",
             "Weniger Schnee, als es braucht, um Gras, Steine und Buckel zuzudecken. "
             "Wie viel das ist, haengt vom Gelaende ab: eine Wiese ist mit 25 cm "
             "zugedeckt, Blockgelaende braucht 80 cm und mehr.",
             lambda c: [1 - c.has], 1.0),

        # ---------------------------------------------------------------- B nass
        Rule(10, "B", N, "Regen auf Schnee",
             "Es hat in den letzten Stunden auf die Schneedecke geregnet und die "
             "Oberflaeche ist nass. Schwer, klebrig, kein Halt.",
             lambda c: [c.has, c.rain, c.wet], 1.10),
        Rule(11, "B", N, "Pappschnee: feuchter Neuschnee",
             "Frischer Schnee ist bei Plusgraden oder unter Sonne feucht geworden, "
             "bevor er sich setzen konnte. Bremst und klebt, oft Stollen unter den Fellen.",
             lambda c: [c.has, c.wet, c.fresh, 1 - c.cycles], 1.05),
        Rule(12, "B", N, "Sulz: Firnfenster vorbei",
             "Die Oberflaeche ist tief durchnaesst, man sinkt knoecheltief ein. Zu "
             "spaet fuer diesen Hang; Nassschnee-Lawinen moeglich.",
             lambda c: [c.has, c.wet, c.soaked], 1.08),
        Rule(13, "B", N, "Nicht durchgefroren",
             "Die Nacht war bewoelkt, windig oder zu warm. Die Oberflaeche hat nicht "
             "richtig gefroren und ist schon frueh weich und nass, ohne tragenden Deckel.",
             lambda c: [c.has, c.wet, c.no_freeze, c.cycles], 1.04),
        Rule(14, "B", N, "Feuchte Altschneeoberflaeche",
             "Die Sonne oder warme Luft hat die Oberflaeche angefeuchtet, aber es gibt "
             "keine Firnbasis (zu wenige Schmelz-Gefrier-Zyklen). Faehrt sich zaeh.",
             lambda c: [c.has, c.wet, 1 - np.minimum(c.cycles, c.thick)], 0.95),

        # ---------------------------------------------------------------- C Firn
        Rule(20, "C", C.FIRN, "Firnfenster offen",
             "Nach mehreren Schmelz-Gefrier-Zyklen und einer klaren, kalten Nacht ist "
             "die Basis tragend gefroren und oben nur wenige Zentimeter aufgefirnt. "
             "Genau der Moment, den man abpasst.",
             lambda c: [c.has, c.wet, c.cycles, c.thick, c.froze, c.top_soft, 1 - c.soaked], 1.10),
        Rule(21, "C", C.FIRN, "Firn, Basis nur maessig gefroren",
             "Firn mit Zyklen, aber die Nacht war nur maessig kalt. Faehrt sich gut, "
             "das Fenster ist kurz und kippt schnell in Sulz.",
             lambda c: [c.has, c.wet, c.cycles, c.thick, c.top_soft, 1 - c.soaked], 0.90),

        # ---------------------------------------------------------------- D hart
        Rule(30, "D", H, "Zu frueh: Firn/Harsch noch gefroren",
             "Ein Hang mit Firnzyklen ist ueber Nacht durchgefroren und noch nicht "
             "aufgeweicht. Hart wie Beton, Harscheisen. Warten, bis die Sonne genug "
             "Zeit hatte (Ost zuerst, dann Sued, dann West).",
             lambda c: [c.has, c.dry, c.crust_top, c.thick, c.cycles], 1.05),
        Rule(31, "D", H, "Regenharsch / Eiskruste",
             "Regen oder nasser Schneefall ist durch und durch gefroren. Glasig und "
             "eisig, ein Sturz rutscht weit.",
             lambda c: [c.has, c.dry, c.crust_top, c.k_rain, 1 - c.glaze,
                        np.maximum(c.thick, c.firm_under)], 1.10),
        Rule(32, "D", H, "Abgeblasen: Windharsch / Sastrugi",
             "An exponierten Stellen (Luv, Kaemme) hat starker Wind den lockeren Schnee "
             "weggeblasen und eine harte, wellige Oberflaeche hinterlassen.",
             lambda c: [c.has, c.dry, c.crust_top, c.k_wind, c.firm_under], 1.05),
        Rule(33, "D", H, "Dicke Schmelzkruste",
             "Eine dicke wiedergefrorene Kruste. Sie traegt auch ueber weichem Schnee, "
             "ist aber hart und ruppig.",
             lambda c: [c.has, c.dry, c.crust_top, c.thick, 1 - c.cycles], 0.95),
        Rule(35, "D", H, "Tragender Harschdeckel",
             "Eine Kruste, dicker als ein Glanzharsch, auf fester Unterlage. Traegt, "
             "ist aber hart und kratzig. Morgens Harscheisen, abfahren erst, wenn sie aufgeht.",
             lambda c: [c.has, c.dry, c.crust_top, 1 - c.glaze, c.firm_under], 0.90),
        Rule(34, "D", H, "Dicke Regen-/Schmelzkruste im Schatten",
             "Eine Kruste, die nicht mehr aufweicht, weil der Hang keine Sonne bekommt "
             "oder es zu kalt ist. Bleibt tagelang hart.",
             lambda c: [c.has, c.dry, c.crust_top, c.thick, c.firm_under, c.cold], 0.92),

        # ---------------------------------------------------------------- E bricht
        Rule(40, "E", B, "Sonnendeckel ueber Pulver",
             "Ein oder zwei Sonnentage haben den Pulver angeschmolzen, und in der kalten "
             "Nacht ist ein duenner Deckel gefroren. Er traegt nicht, darunter ist es "
             "weich. Der klassische Bruchharsch an Sued-, Ost- und Westhaengen.",
             lambda c: [c.has, c.dry, c.crust_top, c.k_sun, c.thin_crust, c.soft_under], 1.05),
        Rule(41, "E", B, "Windharschdeckel ueber Weichem",
             "Wind hat eine duenne gepresste Haut auf weichen Schnee gelegt. Mal haelt "
             "sie, mal bricht sie: unberechenbar.",
             lambda c: [c.has, c.dry, c.crust_top, c.k_wind, c.soft_under], 1.03),
        Rule(42, "E", B, "Duenne Regenkruste ueber Neuschnee",
             "Kurzer Regen oder Nieselregen auf Neuschnee ist angefroren. Die Kruste "
             "ist zu duenn zum Tragen.",
             lambda c: [c.has, c.dry, c.crust_top, c.k_rain, c.thin_crust, c.soft_under], 1.04),
        Rule(44, "E", B, "Bruchharsch",
             "Eine duenne Kruste auf weichem Schnee, egal wie sie entstanden ist. "
             "Traegt nicht zuverlaessig.",
             lambda c: [c.has, c.dry, c.crust_top, c.thin_crust, c.soft_under], 0.92),
        Rule(43, "E", B, "Deckel mit duenner Auflage",
             "Ein paar Zentimeter Neuschnee liegen auf einem nicht tragenden Deckel. "
             "Sieht nach Pulver aus, bricht aber durch.",
             lambda c: [c.has, c.dry, c.crust_cov, c.thin_crust, c.soft_under, 1 - c.deep], 0.97),

        # ---------------------------------------------------------------- F Wind
        Rule(50, "F", W, "Triebschnee gepresst (Lee nach Sturm)",
             "Im Lee der Sturmwinde hat sich Schnee abgelagert, der bei starkem Wind "
             "dicht gepresst wurde (Pressschnee). Traegt halb, faehrt sich stumpf. "
             "Lawinenproblem Triebschnee beachten.",
             lambda c: [c.has, c.dry, 1 - c.crust_top, c.lee, c.drifted, c.pressed], 1.04),
        Rule(51, "F", W, "Windgepresste Oberflaeche (Luv)",
             "Exponierte Haenge in Windrichtung: Pulver ist weggeblasen oder zu einer "
             "festen, gepressten Schicht verdichtet. Noch kein Harsch.",
             lambda c: [c.has, c.dry, 1 - c.crust_top, c.windward, c.storm, 1 - c.light], 1.02),
        Rule(52, "F", W, "Kaemme und Kuppen nach Wind",
             "Gelaenderuecken und Kuppen bekommen jeden Wind ab: gepresst, teils "
             "abgeblasen, auch wenn der Hang darunter noch Pulver hat.",
             lambda c: [c.has, c.dry, 1 - c.crust_top, c.ridge, c.storm, 1 - c.light], 1.00),
        Rule(53, "F", W, "Neuschnee mit Sturm gefallen",
             "Der Schnee ist bei starkem Wind gefallen und schon beim Ablagern gepresst "
             "worden (Windpulver). Dicht, kaum Pulvergefuehl.",
             lambda c: [c.has, c.dry, 1 - c.crust_top, c.storm_fall, 1 - c.light], 1.03),
        Rule(54, "F", W, "Pulver vom Wind gepresst",
             "Lockerer Schnee ist vom Wind verdichtet worden. Die Dichte ist so hoch, "
             "dass er nicht mehr staubt.",
             lambda c: [c.has, c.dry, 1 - c.crust_top, c.loose, c.pressed], 0.96),

        # ---------------------------------------------------------------- G Pulver
        Rule(60, "G", P_, "Frischer Pulver, leicht, ungestoert",
             "Genug lockerer, leichter Neuschnee der letzten Tage, kalt gefallen, seither "
             "weder Wind noch Sonne. Das, wofuer man frueh aufsteht.",
             lambda c: [c.has, c.dry, 1 - c.crust_top, c.loose, c.light, c.fresh, c.young,
                        1 - c.storm], 1.06),
        Rule(61, "G", P_, "Pulver in geschuetzter Rinne/Mulde",
             "Es hat geluftet, aber in Rinnen, Mulden und hinter Kanten ist der Pulver "
             "liegen geblieben oder eingeweht worden, ohne gepresst zu werden. Wer die "
             "Gelaendeform liest, findet hier noch Pulver.",
             lambda c: [c.has, c.dry, 1 - c.crust_top, c.loose, c.gully, c.storm,
                        1 - c.pressed], 1.07),
        Rule(62, "G", P_, "Weicher Triebschnee",
             "Bei maessigem Wind abgelagerter Schnee im Lee: tief und weich, faehrt sich "
             "wie Pulver, nur etwas schwerer. (Triebschnee = Lawinenproblem.)",
             lambda c: [c.has, c.dry, 1 - c.crust_top, c.loose, c.drifted, c.lee,
                        1 - c.pressed, 1 - c.heavy], 1.00),
        Rule(63, "G", P_, "Altpulver, kaltumgewandelt",
             "Der Schnee ist mehrere Tage alt, aber kalte, klare Naechte im Schatten "
             "haben ihn kantig umgewandelt statt verfestigt. Bleibt locker und faehrt "
             "sich wie Pulver (Nordhaenge in kalten Phasen).",
             lambda c: [c.has, c.dry, 1 - c.crust_top, c.loose, c.old, c.facet,
                        1 - c.pressed], 1.02),
        Rule(64, "G", P_, "Pulver mit Oberflaechenreif",
             "Klare, ruhige Nacht: Auf lockerem Schnee sind Reifkristalle gewachsen. "
             "Glitzert und faehrt sich wunderbar (als Schicht spaeter gefaehrlich).",
             lambda c: [c.has, c.dry, 1 - c.crust_top, c.loose, c.hoar, 1 - c.pressed], 1.01),
        Rule(65, "G", P_, "Pulver auf Unterlage",
             "Mindestens 15 bis 20 cm lockerer Schnee ueber einem alten Deckel. Der "
             "Deckel ist eingebettet und stoert kaum.",
             lambda c: [c.has, c.dry, c.crust_cov, c.deep, 1 - c.pressed, 1 - c.heavy], 0.98),

        Rule(66, "G", P_, "Lockerer, leichter Schnee",
             "Genug lockerer, leichter Schnee, ohne Wind- oder Sonneneinfluss. Faehrt sich "
             "wie Pulver, auch wenn er nicht ganz frisch ist.",
             lambda c: [c.has, c.dry, 1 - c.crust_top, c.loose, c.light, 1 - c.pressed], 0.97),

        # ---------------------------------------------------------------- H kompakt
        Rule(70, "H", K, "Gesetzter Altschnee",
             "Kein loser Neuschnee, keine Kruste, kein Wasser. Der Schnee ist gesetzt "
             "und tragfaehig. Gleichmaessig, gut fahrbar, nichts Besonderes.",
             lambda c: [c.has, c.dry, 1 - c.crust_top, 1 - c.loose, 1 - c.dusting], 0.90),
        Rule(71, "H", K, "Schwerer, gesetzter Neuschnee",
             "Neuschnee, der warm gefallen oder schnell gesetzt ist. Dicht und tragend, "
             "kein Pulvergefuehl.",
             lambda c: [c.has, c.dry, 1 - c.crust_top, c.loose, c.heavy, 1 - c.pressed], 0.94),
        Rule(72, "H", K, "Duenne Pulverauflage auf hartem Untergrund",
             "Ein paar Zentimeter Neuschnee auf einer tragenden Kruste oder hartem "
             "Altschnee. Griffig, aber man spuert den harten Grund.",
             lambda c: [c.has, c.dry, c.dusting, np.maximum(c.firm_under, c.thick)], 0.93),
        Rule(73, "H", K, "Griffiger Harschdeckel",
             "Hauchduenne Sonnen- oder Strahlungskruste (Glanzharsch) auf tragfaehigem "
             "Schnee. Kratzt etwas, faehrt sich aber gut.",
             lambda c: [c.has, c.dry, c.crust_top, c.glaze, c.firm_under], 0.92),
        Rule(74, "H", K, "Oberflaechenreif auf Altschnee",
             "Reifkristalle auf gesetztem Altschnee: griffig und angenehm.",
             lambda c: [c.has, c.dry, 1 - c.crust_top, 1 - c.loose, c.hoar], 0.93),
        Rule(75, "H", K, "Gealterter Pulver, gesetzt",
             "Der Pulver der letzten Woche hat sich gesetzt und verbunden. Er ist noch "
             "weich, aber nicht mehr locker.",
             lambda c: [c.has, c.dry, 1 - c.crust_top, c.loose, c.old, 1 - c.facet,
                        1 - c.pressed], 0.91),
    ]


RULES = _rules()
BY_ID = {r.id: r for r in RULES}


def evaluate(s: SurfaceState, terr: dict, r: dict, valid=None):
    """-> (Klasse uint8, Konfidenz, zweite Klasse uint8, Regel-ID uint8, Regel-Aktivierungen)."""
    c = Ctx(s, terr, r)
    n = s.hs.size
    act = np.zeros((len(RULES), n), np.float32)
    for i, rule in enumerate(RULES):
        act[i] = np.minimum.reduce([np.broadcast_to(np.asarray(t, np.float32), (n,))
                                    for t in rule.wenn(c)]) * rule.gewicht
    kl = np.array([rule.klasse for rule in RULES])
    score = np.zeros((len(C.CLASSES), n), np.float32)
    best_rule = np.zeros((len(C.CLASSES), n), np.int16)
    for k in range(len(C.CLASSES)):
        idx = np.flatnonzero(kl == k)
        a = act[idx]
        score[k] = a.max(axis=0)
        best_rule[k] = idx[a.argmax(axis=0)]
    order = np.argsort(-score, axis=0)
    first, second = order[0], order[1]
    cols = np.arange(n)
    conf = np.clip(score[first, cols] - score[second, cols], 0, 1) * (1 - 0.5 * c.thin * c.has)
    conf = np.where(score[first, cols] < 0.05, 0.0, conf)
    rid = np.array([rule.id for rule in RULES], np.uint8)[best_rule[first, cols]]
    cls = first.astype(np.uint8)
    sec = second.astype(np.uint8)
    if valid is not None:
        cls[~valid] = C.NODATA
        sec[~valid] = C.NODATA
        rid[~valid] = 0
        conf[~valid] = 0
    return cls, conf.astype(np.float32), sec, rid, act


def explain(s: SurfaceState, act: np.ndarray, i: int, top: int = 3) -> dict:
    """Zustand + die staerksten Regeln einer Zelle (Popup, Tests, Kalibrierung)."""
    order = np.argsort(-act[:, i])[:top]
    return {
        "hs_cm": round(float(s.hs[i]), 1), "loose_cm": round(float(s.loose_cm[i]), 1),
        "loose_rho": int(s.loose_rho[i]), "new72_cm": round(float(s.new72[i]), 1),
        "age_h": int(min(s.age_h[i], 9999)), "crust_cm": round(float(s.crust_cm[i]), 1),
        "crust_kind": int(s.crust_kind[i]), "crust_depth": round(float(s.crust_depth[i]), 1),
        "soft_below": round(float(s.soft_below[i]), 1), "lwc_mm": round(float(s.lwc[i]), 2),
        "wet_cm": round(float(s.wet_depth[i]), 1), "mf_cycles": int(s.mf_cycles[i]),
        "frz12": round(float(s.frz12[i]), 1), "facet": round(float(s.facet[i]), 2),
        "hoar": round(float(s.hoar[i]), 2), "storm_h": round(float(s.storm_h[i]), 1),
        "expo_tr": round(float(s.expo_tr[i]), 2), "drift_cm": round(float(s.drift_cm[i]), 1),
        "erode_cm": round(float(s.erode_cm[i]), 1), "T": round(float(s.now_T[i]), 1),
        "Q": int(s.now_Q[i]), "sw": int(s.now_sw[i]), "u": round(float(s.now_u[i]), 1),
        "rules": [[RULES[k].id, round(float(act[k, i]), 2)] for k in order],
    }


def rules_table() -> list[dict]:
    return [{"id": r.id, "group": r.group, "class": C.KEYS[r.klasse], "name": r.name,
             "text": r.text, "weight": r.gewicht} for r in RULES]


GROUPS = {
    "A": "Liegt ueberhaupt genug?",
    "B": "Ist die Oberflaeche jetzt nass?",
    "C": "Firn: ist das Fenster offen?",
    "D": "Gefroren und hart?",
    "E": "Bricht es? Kruste ueber Weichem",
    "F": "Hat der Wind gearbeitet?",
    "G": "Pulver?",
    "H": "Sonst: kompakt",
}


def markdown() -> str:
    """Das Regelwerk als Dokument, direkt aus den Regeln erzeugt (nie von Hand pflegen)."""
    import inspect
    out = []
    for g, title in GROUPS.items():
        out.append(f"\n### {g} – {title}\n")
        for r in [r for r in RULES if r.group == g]:
            src = inspect.getsource(r.wenn).strip()
            cond = src[src.index("[") + 1:src.rindex("]")].replace("\n", " ")
            cond = " ".join(cond.split()).replace("c.", "")
            out.append(f"**{g}{r.id} · {r.name}** → {C.CLASSES[r.klasse][2]} {C.CLASSES[r.klasse][1]} "
                       f"(Gewicht {r.gewicht:.2f})  \n{r.text}  \n`wenn: {cond}`\n")
    return "\n".join(out)


if __name__ == "__main__":
    print(markdown())
