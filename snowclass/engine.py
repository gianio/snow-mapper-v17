"""Zustand der Schneeoberflaeche pro Zelle, Stunde fuer Stunde (Engine v2).

Kein Schneedeckenmodell, sondern das, worauf ein Bergfuehrer schaut: Was liegt
OBEN, wie ist es entstanden, und was ist in den letzten Stunden und Naechten
damit passiert. Alle Groessen sind 1D-Arrays ueber die Zellen.

Physik in vier Teilen:

1. Niederschlag   Phase ueber die Feuchtkugeltemperatur, Neuschneedichte aus
                  Temperatur und Wind (Hedstrom & Pomeroy 1998; Wind presst)
2. Wind           Transportschwelle wie bei Li & Pomeroy (1997): frischer,
                  kalter Pulver ab ~4.5 m/s, gealterter trockener Schnee
                  6.975 + 0.0033 (T + 27.27)^2 m/s, nass/verkrustet gar nicht.
                  Ueber der Schwelle: Erosion an exponierten Stellen (Luv,
                  Kaemme, Kuppen), Ablagerung in geschuetzten (Lee, Rinnen,
                  Mulden), Pressen der Oberflaeche; Dichte der Ablagerung
                  steigt mit der Windstaerke (weicher Triebschnee -> Pressschnee)
3. Energie        Oberflaechen-Energiebilanz bei 0 degC: kurzwellig (Hang,
                  Schatten, Albedo), langwellig (Brutsaert, Wolken nach Unsworth
                  & Monteith, Gelaende), fuehlbar und latent (Wind, trockene Luft
                  kuehlt durch Verdunstung). Kaeltegehalt: nach kalter Nacht muss
                  die Sonne erst "vorheizen". Sonnenkruste auch bei Frost, wenn
                  > 200 W/m2 absorbiert werden und die Oberflaeche kuehlt
                  (Ozeki & Akitaya 1998)
4. Metamorphose   Setzung/Sinterung der lockeren Schicht (warm schnell, kalt
                  langsam), Kaelteumwandlung (facettiert, bleibt locker),
                  Oberflaechenreif in klaren, ruhigen, feuchten Naechten,
                  Krusten aus Wiedergefrieren (Sonne/Schmelze, Regen, Wind)
"""
from __future__ import annotations

from dataclasses import dataclass, fields

import numpy as np

SIGMA = 5.67e-8
LF = 334000.0                 # J/kg Schmelzwaerme
W_TO_MM = 3600.0 / LF         # W/m2 ueber 1 h -> mm Schmelze

NO_CRUST, SUN_CRUST, RAIN_CRUST, WIND_CRUST = 0, 1, 2, 3


def ramp(x, a, b):
    return np.clip((x - a) / (b - a), 0.0, 1.0)


def wet_bulb(T, RH):
    """Feuchtkugeltemperatur nach Stull (2011)."""
    RH = np.clip(RH, 5, 100)
    return (T * np.arctan(0.151977 * np.sqrt(RH + 8.313659)) + np.arctan(T + RH)
            - np.arctan(RH - 1.676331) + 0.00391838 * RH ** 1.5 * np.arctan(0.023101 * RH)
            - 4.686035)


def e_sat(T):
    """Saettigungsdampfdruck ueber Wasser [Pa] (Magnus)."""
    return 611.2 * np.exp(17.62 * T / (243.12 + T))


@dataclass
class SurfaceState:
    # Decke
    hs: np.ndarray            # Schneehoehe cm
    swe: np.ndarray           # Wasserwert mm
    albedo: np.ndarray
    # lockere, trockene Oberflaechenschicht
    loose_cm: np.ndarray      # Dicke cm
    loose_rho: np.ndarray     # Dichte kg/m3 (leicht < 120, schwer > 200, gepresst > 250)
    facet: np.ndarray         # 0..1 kaeltumgewandelt (bleibt locker, "Altpulver")
    hoar: np.ndarray          # 0..1 Oberflaechenreif
    # Neuschnee-Gedaechtnis
    new24: np.ndarray         # cm, gleitend ~24 h
    new72: np.ndarray         # cm, gleitend ~72 h
    age_h: np.ndarray         # Stunden seit dem letzten Schneefall
    storm_new: np.ndarray     # cm Neuschnee, der bei Sturm gefallen ist, gleitend ~72 h
    # Kruste
    crust_cm: np.ndarray      # Dicke der obersten Kruste
    crust_kind: np.ndarray    # 0 keine, 1 Sonne/Schmelze, 2 Regen, 3 Wind
    crust_depth: np.ndarray   # cm Schnee auf der Kruste
    soft_below: np.ndarray    # cm weicher Schnee unter der Kruste
    # Wasser, Waerme
    lwc: np.ndarray           # mm Wasser in der Oberflaeche
    wet_depth: np.ndarray     # cm, wie tief die aktuelle Nassphase reicht
    wet_phase: np.ndarray     # bool
    rained: np.ndarray        # bool, Regen in der aktuellen Nassphase
    mf_cycles: np.ndarray     # Schmelz-Gefrier-Zyklen der Oberflaeche
    cc: np.ndarray            # Kaeltegehalt in mm Schmelz-Aequivalent
    frz12: np.ndarray         # mm Gefrierpotenzial, gleitend ~12 h ("hat es durchgefroren?")
    melt12: np.ndarray        # mm Schmelze, gleitend ~12 h
    # Wind-Gedaechtnis
    drift_cm: np.ndarray      # abgelagert, gleitend ~5 Tage
    erode_cm: np.ndarray      # abgetragen, gleitend ~5 Tage
    expo_tr: np.ndarray       # Exposition, gewichtet mit dem Transport (+ Luv, - Lee)
    w_tr: np.ndarray          # Gewicht dazu
    storm_h: np.ndarray       # Stunden mit starkem Wind (> ~32 km/h am Wetterpunkt), ~3 Tage
    scour_h: np.ndarray       # Stunden mit Transport an DIESER Zelle, ~3 Tage
    # Sonne
    sun_h48: np.ndarray       # Stunden mit starker Einstrahlung, gleitend ~48 h
    rain24: np.ndarray        # mm Regen, gleitend ~24 h
    # Diagnose der letzten Stunde
    now_T: np.ndarray
    now_Q: np.ndarray         # W/m2 Energiebilanz bei 0 degC
    now_sw: np.ndarray        # W/m2 absorbiert
    now_u: np.ndarray         # m/s an der Zelle
    now_melt: np.ndarray      # mm/h

    @classmethod
    def empty(cls, n: int) -> "SurfaceState":
        s = cls(**{f.name: np.zeros(n, np.float32) for f in fields(cls)})
        s.age_h[:] = 9999
        s.albedo[:] = 0.6
        s.loose_rho[:] = 100
        s.crust_kind = np.zeros(n, np.int8)
        s.wet_phase = np.zeros(n, bool)
        s.rained = np.zeros(n, bool)
        return s

    def copy(self) -> "SurfaceState":
        return SurfaceState(**{f.name: getattr(self, f.name).copy() for f in fields(self)})


@dataclass
class CellForcing:
    """Wetter + Gelaende einer Stunde, schon auf die Zellen gebracht."""
    T: np.ndarray        # Lufttemperatur degC
    RH: np.ndarray       # %
    P: np.ndarray        # Niederschlag mm/h
    wind: np.ndarray     # m/s am Wetterpunkt (10 m)
    expo: np.ndarray     # -1 (geschuetzt: Lee, Rinne, Mulde) .. +1 (exponiert: Luv, Kamm)
    dz_wind: np.ndarray  # Hoehe ueber dem Wetterpunkt (m)
    G: np.ndarray        # Globalstrahlung auf dem Hang W/m2 (mit Schatten)
    cloud: np.ndarray    # 0..1
    svf: np.ndarray      # Himmelssicht
    z: np.ndarray        # Hoehe m
    shelter: np.ndarray | None = None   # 0..1 Rinne/Mulde: bremst den Wind am Boden


def _decay(x, tau_h):
    return x * np.float32(np.exp(-1.0 / tau_h))


def step(s: SurfaceState, f: CellForcing, p: dict) -> None:
    """Eine Stunde vorwaerts."""
    n = s.hs.size
    T = f.T
    has = s.hs > 0.5

    # ------------------------------------------------------------ Niederschlag
    Tw = wet_bulb(T, f.RH)
    snow_frac = 1.0 - ramp(Tw, p["snow_t_all"], p["rain_t_all"])
    snow_mm = f.P * snow_frac
    rain_mm = f.P - snow_mm

    # Wind an der Zelle
    hgt = np.clip(1 + p["wind_ref_height_gain"] * f.dz_wind, 0.6, 1.8)
    u_up = f.wind * hgt                                   # ungestoert (Zustrom)
    u = np.clip(u_up * (1 + p["wind_exposure_gain"] * f.expo), 0.3, None)
    shelter = np.zeros(n, np.float32) if f.shelter is None else f.shelter
    u_floor = u * (1 - p["gully_wind_cut"] * shelter)     # Wind am Boden der Rinne/Mulde

    rho_new = p["new_density_min"] + 51.3 * np.exp(np.minimum(T, 1.0) / 2.6)
    rho_new = np.minimum(rho_new + p["new_density_wind"] * np.clip(u - 3.0, 0, None), 330.0)
    new = 100.0 * snow_mm / rho_new                        # cm
    got = new > 0.01
    tot = s.loose_cm + new
    # Dichte = Charakter der OBERFLAECHE: die oberste Lage zaehlt mehr als die darunter
    wn = p["surface_weight"] * new
    s.loose_rho = np.where(got, (s.loose_cm * s.loose_rho + wn * rho_new) / np.maximum(s.loose_cm + wn, 1e-3),
                           s.loose_rho)
    s.facet = np.where(got, s.facet * s.loose_cm / np.maximum(tot, 1e-3), s.facet)
    s.loose_cm = tot
    s.crust_depth = np.where(s.crust_cm > 0, s.crust_depth + new, 0.0)
    s.hoar = np.where(new > 0.5, 0.0, s.hoar)
    s.new24 = _decay(s.new24, 24) + new
    s.new72 = _decay(s.new72, 72) + new
    s.storm_new = _decay(s.storm_new, 72) + new * (u_up > p["storm_ms"])
    snowing = new >= p["snowfall_event_cm_h"]
    s.age_h = np.where(snowing, 0.0, s.age_h + 1.0)
    s.albedo = s.albedo + (p["albedo_fresh"] - s.albedo) * np.clip(new / 3.0, 0, 1)
    s.swe += snow_mm
    s.hs += new
    # neuer Schnee ueber der Kruste: neue Oberflaeche, Firn-Zyklen vorbei
    s.mf_cycles = np.where(s.loose_cm > p["surface_reset_cm"], 0.0, s.mf_cycles)
    buried = s.crust_depth > p["crust_buried_cm"]
    s.crust_cm[buried] = 0.0
    s.crust_kind[buried] = NO_CRUST
    s.soft_below[buried] = 0.0
    s.crust_depth[buried] = 0.0
    # nasser Schneefall (Pappschnee)
    wet_fall = np.where(T > 0.3, snow_mm * 0.15, 0.0)

    # ------------------------------------------------------------ Wind
    sinter = 1.0 - np.exp(-s.age_h / 48.0)
    ut_old = 6.975 + 0.0033 * (T + 27.27) ** 2            # Li & Pomeroy 1997, trocken gealtert
    ut = p["wind_threshold_fresh"] + (ut_old - p["wind_threshold_fresh"]) * sinter
    ut = ut + 3.0 * ramp(s.loose_rho, 150, 300) - 1.5 * s.facet
    ut = np.clip(ut, 3.5, None)
    movable = (s.loose_cm > 0.5) & (s.lwc < 0.5) & has
    ut = np.where(movable, ut, 99.0)
    exc = np.clip(u_floor - ut, 0, None)                  # Ueberschuss an der Zelle
    exc_up = np.clip(u_up - ut, 0, None)                  # Ueberschuss im Zustrom
    k = p["wind_transport_k"]
    supply = float(np.mean(movable))                      # gibt es im Gebiet ueberhaupt Lockeres?
    ero = np.minimum(s.loose_cm, k * exc ** 3 * (0.3 + np.clip(f.expo, 0, 1)))
    catch = np.clip(np.maximum(-f.expo, 0.5 * shelter), 0, 1)   # Lee faengt, Rinnen/Mulden auch
    dep = k * exc_up ** 3 * catch * p["wind_deposit_gain"] * supply
    dep = np.where(has & (s.lwc < 0.5), dep, 0.0)
    # Dichte der Ablagerung: wie stark der Wind dort noch blaest, wo der Schnee liegen bleibt
    rho_dep = np.clip(100.0 + 22.0 * u_up * (1 - p["gully_wind_cut"] * shelter), 150.0, 420.0)
    s.loose_cm = s.loose_cm - ero
    s.swe = np.clip(s.swe - ero * s.loose_rho / 100.0 + dep * rho_dep / 100.0, 0, None)
    s.hs = np.clip(s.hs - ero + dep, 0, None)
    tot = s.loose_cm + dep
    wd = p["surface_weight"] * dep
    s.loose_rho = np.where(dep > 0.01, (s.loose_cm * s.loose_rho + wd * rho_dep) / np.maximum(s.loose_cm + wd, 1e-3),
                           s.loose_rho)
    s.loose_cm = tot
    # Pressen: duenne Schichten ganz, dicke nur oben
    press = p["wind_press_k"] * exc ** 2 * np.clip(5.0 / np.maximum(s.loose_cm, 1.0), 0.2, 1.0)
    s.loose_rho = np.minimum(s.loose_rho + press, 450.0)
    s.drift_cm = _decay(s.drift_cm, 120) + dep
    s.erode_cm = _decay(s.erode_cm, 120) + ero
    trans = k * exc_up ** 3
    s.expo_tr = (s.expo_tr * s.w_tr + f.expo * trans) / np.maximum(s.w_tr + trans, 1e-6)
    s.w_tr = _decay(s.w_tr, 72) + trans
    s.storm_h = _decay(s.storm_h, 72) + (u_up > p["storm_ms"])
    s.scour_h = _decay(s.scour_h, 72) + (exc > 2.0)
    # Windharsch: langer Transport an exponierter Stelle
    wc = (s.scour_h > p["windcrust_hours"]) & (f.expo > 0.15) & (s.lwc < 0.5) & has
    over_soft = wc & (s.loose_cm > 8)
    s.soft_below = np.where(over_soft, s.loose_cm, np.where(wc, 0.0, s.soft_below))
    s.crust_cm = np.where(over_soft, np.maximum(s.crust_cm, 1.5),
                          np.where(wc, np.maximum(s.crust_cm, 5.0), s.crust_cm))
    s.crust_kind = np.where(wc, WIND_CRUST, s.crust_kind).astype(np.int8)
    s.crust_depth = np.where(wc, 0.0, s.crust_depth)
    s.loose_cm = np.where(wc, 0.0, s.loose_cm)
    s.scour_h = np.where(wc, 0.0, s.scour_h)

    # ------------------------------------------------------------ Energie
    TaK = T + 273.15
    ea = np.clip(f.RH, 5, 100) / 100.0 * e_sat(T)
    eps_c = 1.24 * (ea / 100.0 / TaK) ** (1.0 / 7.0)
    eps = eps_c * (1 - 0.84 * f.cloud) + 0.84 * f.cloud
    lw_in = (f.svf * eps + (1 - f.svf)) * SIGMA * TaK ** 4
    lw_out = 315.6                                          # Oberflaeche bei 0 degC
    pa = 101325.0 * np.exp(-f.z / 8434.0)
    rho_a = pa / (287.0 * TaK)
    ch = p["exchange_coef"] * np.where(T > 0, 0.7, 1.0)    # stabil ueber schmelzendem Schnee
    uh = np.maximum(u, 1.0)
    H = rho_a * 1005.0 * ch * uh * T
    qa = 0.622 * ea / pa
    qs = 0.622 * 611.2 / pa
    L = np.where(s.lwc > 0.3, 2.5e6, 2.83e6)
    LE = rho_a * L * ch * uh * (qa - qs)                    # trockene Luft: kuehlt
    sw = (1 - s.albedo) * f.G
    Q = sw + lw_in - lw_out + H + LE + rain_mm / 3600.0 * 4186.0 * np.maximum(T, 0)
    mm = Q * W_TO_MM

    # Kaeltegehalt zuerst
    pos = np.clip(mm, 0, None)
    pay = np.minimum(s.cc, pos)
    s.cc -= pay
    melt = np.where(has, np.minimum(pos - pay, s.swe), 0.0)
    neg = np.clip(-mm, 0, None)
    refreeze = np.where(has, np.minimum(p["refreeze_gain"] * neg, s.lwc), 0.0)
    rest = neg - refreeze / max(p["refreeze_gain"], 1e-6)
    s.cc = np.where(has, np.minimum(s.cc + p["cold_gain"] * np.clip(rest, 0, None), p["cc_max"]), 0.0)
    # Sonnenkruste bei Frost (Strahlung schmilzt unter der kuehlen Oberflaeche)
    sub = np.where(has & (Q < 0) & (Q > p["suncrust_min_q"]) & (sw > p["suncrust_sw"]),
                   p["suncrust_k"] * (sw - p["suncrust_sw"]), 0.0)
    s.frz12 = _decay(s.frz12, 12) + neg
    s.melt12 = _decay(s.melt12, 12) + melt
    s.sun_h48 = _decay(s.sun_h48, 48) + (sw > 150)

    # ------------------------------------------------------------ Wasser, Kruste
    rain_on = np.where(has, rain_mm, 0.0)
    s.rain24 = _decay(s.rain24, 24) + rain_on
    water = melt + rain_on + wet_fall
    s.lwc += water - refreeze
    # Eindringtiefe: in leichtem Pulver versickert Wasser tiefer als in dichtem Altschnee
    rho_top = np.where(s.loose_cm > 1.0, s.loose_rho, p["bulk_density_target"])
    pen = (water + sub) * p["wet_cm_per_mm"] * np.clip(300.0 / rho_top, 0.7, 2.5)
    s.wet_depth = np.minimum(s.wet_depth + pen, p["wet_depth_max"])
    s.loose_cm = np.clip(s.loose_cm - pen, 0, None)        # nass ist nicht mehr locker
    wetted = pen > 0.02
    s.facet[wetted] = 0.0
    s.hoar[wetted] = 0.0
    s.wet_phase |= s.lwc > p["wet_phase_mm"]
    s.rained |= rain_on > 0.2
    # Wasser schmilzt eine Oberflaechenkruste nur, wenn es tiefer reicht
    through = s.wet_depth > s.crust_cm + 8.0
    s.crust_cm[through & (s.lwc > p["lwc_hold"])] = 0.0
    # Versickern
    over = np.clip(s.lwc - p["lwc_hold"], 0, None)
    runoff = p["lwc_drain"] * over
    s.lwc -= runoff
    s.swe = np.clip(s.swe - runoff, 0, None)
    rho_bulk = np.clip(100 * s.swe / np.maximum(s.hs, 0.1), 80, 550)
    s.hs = np.clip(s.hs - 100 * melt / rho_bulk, 0, None)

    # ganz wieder gefroren -> Kruste an der Oberflaeche
    refrozen = (s.wet_phase | (s.wet_depth > 0.05)) & (s.lwc < 0.05)
    new_crust = s.wet_depth + 2.0 * s.rained
    # hauchduenn angefeuchtet: keine Kruste, nur etwas dichter
    tiny = refrozen & (new_crust < p["crust_min_cm"])
    s.loose_rho = np.where(tiny, s.loose_rho + 15.0, s.loose_rho)
    s.wet_depth = np.where(tiny, 0.0, s.wet_depth)
    s.wet_phase &= ~tiny
    frozen = refrozen & ~tiny
    surface_crust = s.crust_depth < 1.0
    s.crust_cm = np.where(frozen, np.where(surface_crust, np.maximum(s.crust_cm, new_crust), new_crust),
                          s.crust_cm)
    s.soft_below = np.where(frozen & (s.loose_cm > 0.5), s.loose_cm,
                            np.where(frozen & ~surface_crust, 0.0, s.soft_below))
    s.crust_kind = np.where(frozen, np.where(s.rained, RAIN_CRUST, SUN_CRUST), s.crust_kind).astype(np.int8)
    s.crust_depth = np.where(frozen, 0.0, s.crust_depth)
    s.loose_cm = np.where(frozen, 0.0, s.loose_cm)
    real = frozen & (s.wet_depth >= p["mf_min_depth_cm"])
    s.mf_cycles = np.where(real, s.mf_cycles + 1, s.mf_cycles)
    s.wet_depth = np.where(frozen, 0.0, s.wet_depth)
    s.wet_phase &= ~frozen
    s.rained &= ~frozen
    s.lwc = np.where(frozen, 0.0, s.lwc)

    # ------------------------------------------------------------ Metamorphose
    warm = np.exp(0.08 * np.minimum(T, 0.0))
    rate = p["settle_k"] * warm * (1 - 0.7 * s.facet)
    rho_old = s.loose_rho
    s.loose_rho = s.loose_rho + rate * np.clip(p["settle_rho_max"] - s.loose_rho, 0, None)
    s.loose_cm = s.loose_cm * rho_old / s.loose_rho
    # Verbinden: der untere Teil der lockeren Schicht wird zur tragenden Unterlage
    # (warm in Tagen, kalt und kaltumgewandelt in ein bis zwei Wochen)
    s.loose_cm *= np.exp(-warm * (1 - 0.6 * s.facet) / p["consolidate_h"])
    # Kaelteumwandlung: klare kalte Naechte, starke Abkuehlung; Strahlungs-
    # Rekristallisation am Tag (Sonne, kalte Luft, Oberflaeche verliert trotzdem)
    night = f.G < 5
    clear = f.cloud < 0.35
    grow = (night & clear & (T < -3)) * ramp(-Q, 30, 90) * p["facet_rate"]
    grow += ((sw > 150) & (Q < 0) & (T < -5)) * 0.5 * p["facet_rate"]
    s.facet = np.clip(s.facet + grow * (s.loose_cm > 1) - 0.01 * (T > -1), 0, 1)
    # Oberflaechenreif
    hoar_grow = night & clear & (f.RH > 75) & (u > 0.5) & (u < 3.5) & (Q < -30) & (T < -2)
    s.hoar = np.clip(s.hoar + 0.06 * hoar_grow, 0, 1)
    s.hoar = np.where(u > 6, s.hoar * 0.5, s.hoar)
    s.hoar = np.where(sw > 200, s.hoar * 0.97, s.hoar)
    # weicher Schnee unter einer Kruste wird mit der Zeit tragfaehig
    s.soft_below *= np.exp(-(0.5 + warm) / p["soft_efold_h"])
    # Albedo altert (warm/nass schnell)
    tau = np.where((T > 0) | (s.lwc > 0.5), 24.0, p["albedo_decay_h"])
    s.albedo = s.albedo - (s.albedo - p["albedo_old"]) / tau - 0.002 * (s.lwc > 0.5)
    # Gesamtschnee setzt sich
    target = 100 * s.swe / p["bulk_density_target"]
    s.hs = np.where(s.hs > target, s.hs - (s.hs - target) / p["bulk_settle_h"] * (0.5 + warm), s.hs)

    # ------------------------------------------------------------ ausgeapert
    gone = (s.swe < 0.5) | (s.hs < 0.2)
    for name in ("hs", "swe", "loose_cm", "facet", "hoar", "crust_cm", "crust_depth", "soft_below",
                 "lwc", "wet_depth", "mf_cycles", "cc", "drift_cm", "erode_cm"):
        getattr(s, name)[gone] = 0.0
    s.crust_kind[gone] = NO_CRUST
    s.wet_phase[gone] = False
    s.rained[gone] = False
    s.loose_cm = np.minimum(s.loose_cm, s.hs)

    s.now_T, s.now_Q, s.now_sw, s.now_u, s.now_melt = (
        T.astype(np.float32), Q.astype(np.float32), sw.astype(np.float32),
        u.astype(np.float32), melt.astype(np.float32))
