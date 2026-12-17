"""Schreibt snowclass/REGELWERK.md aus Kopf + Regeln + Quellen."""
from pathlib import Path

from .rulebook import markdown

HERE = Path(__file__).resolve().parent

SOURCES = """
## Geprüfte Szenarien (`tools/test_snowclass.py`)

| Lage | erwartet | Regel |
|---|---|---|
| 40 cm auf Wiese / im Blockgelände | fahrbar / aper | H72 / A1 |
| Neuschnee, dann 14 h Nordost 43 km/h: offener NO-Hang | windgepresst | F51 |
| … Rinne im NO-Hang | Pulver | G61 |
| … SW-Hang (Lee) | Triebschnee gepresst | F50 |
| … Kamm | windgepresst | F51/F52 |
| Steiler Südhang, 2 wolkenlose Tage, mild und windstill → Morgen | Bruchharsch (Sonnendeckel) | E40 |
| … eiskalt, trocken, windig | Pulver, kein Deckel | G60 |
| Frühling nach Firnzyklen: 8 / 12 / 17 Uhr | gefroren / Firn / Sulz | D30 / C20 / B12 |
| Bewölkte, milde Nacht nach Firntagen | Nassschnee | B13 |
| Regen auf Schnee → Frost → 5 cm → 30 cm | nass → Regenharsch → Auflage → Pulver | B10 → D31 → H72 → G60 |
| Schneefall bei +0.8 °C | Pappschnee | B11 |
| Eine Woche nach Schneefall: kalt im Schatten / mild | Altpulver / gesetzt | G63 / H70 |
| Klare, ruhige, feuchte Nacht | Oberflächenreif, Pulver | G60/G64 |

## Quellen

- Li, L. & Pomeroy, J. W. (1997): Estimates of threshold wind speeds for snow transport using
  meteorological data. *J. Appl. Meteorol.* 36. Schwelle trocken ~7.7 m/s, nass ~9.9 m/s.
- Li, L. & Pomeroy, J. W. (1997): Probability of occurrence of blowing snow. *J. Geophys. Res.* 102.
- Ozeki, T. & Akitaya, E. (1998): Energy balance and formation of sun crust in snow.
  *Annals of Glaciology* 26. Sonnenkruste bei > 200 W/m² Absorption und −50 bis −100 W/m² Auskühlung.
- Hedstrom, N. R. & Pomeroy, J. W. (1998): Measurements and modelling of snow interception.
  *Hydrological Processes* 12 (Neuschneedichte).
- Pellicciotti, F. et al. (2005): An enhanced temperature-index glacier melt model. *J. Glaciol.* 51.
- Brutsaert, W. (1975); Unsworth, M. H. & Monteith, J. L. (1975): langwellige Einstrahlung, Wolken.
- Winstral, A., Elder, K. & Davis, R. E. (2002): Spatial snow modeling of wind-redistributed snow
  using terrain-based parameters. *J. Hydrometeorol.* 3 (Sx).
- Erbs, D. G. et al. (1982): Direkt-/Diffus-Aufteilung der Globalstrahlung.
- Stull, R. (2011): Wet-bulb temperature from relative humidity and air temperature.
- SLF: Schneetransport, Triebschnee; DAV/SAC: Schneearten und Lawinenprobleme (Lee, Rinnen,
  Mulden, hinter Geländekanten). avalanche.org / Avalanche Canada: Firn- und Sulzfenster,
  Durchfrieren in klaren Nächten, Oberflächenreif.

## Grenzen

- **Nicht gegen die Wirklichkeit kalibriert.** Die Szenario-Tests prüfen, ob
  die Logik schlüssig ist, nicht ob die Karte stimmt. Nächster Schritt:
  Meldungen aus der App gegen die Karte zur selben Stunde, dann die Schwellen
  in `params.yaml` anpassen.
- Die **Windrichtung** kommt von Arosa und Weissfluhjoch, also nicht aus dem Tal
  selbst. Lokale Kanalisierung (Prättigau) fehlt.
- **Wald** ist nicht maskiert. Im Wald bleibt Pulver geschützt, und die Sonne
  kommt kaum hin. **Pisten** sind nicht ausgenommen.
- **50-m-Raster:** Rinnen schmaler als ~50 m und Wechten sind nicht aufgelöst.
"""


def main():
    text = (HERE / "regelwerk_kopf.md").read_text(encoding="utf-8") + markdown() + "\n" + SOURCES
    (HERE / "REGELWERK.md").write_text(text, encoding="utf-8")
    print(f"geschrieben: {HERE / 'REGELWERK.md'}")


if __name__ == "__main__":
    main()
