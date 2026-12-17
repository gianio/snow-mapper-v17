# Regelwerk Schneeklassen – wie ein Bergführer den Schnee liest

> Dieses Dokument wird aus dem Code erzeugt: `python -m snowclass.make_doc`.
> Die Regeln unten stammen direkt aus `snowclass/rulebook.py`, die Schwellen aus
> `snowclass/params.yaml`. `tools/test_snowclass.py` prüft, dass beides übereinstimmt.

## Wie es funktioniert

Zwei Schichten, wie bei einem erfahrenen Tourengeher:

1. **Was ist passiert?** (`engine.py`) Für jede 50-m-Zelle wird Stunde für Stunde
   mitgeführt, was mit der Oberfläche geschieht. So, wie ein Führer die letzten
   Tage im Kopf hat: Wann hat es wie viel geschneit, bei welcher Temperatur und
   welchem Wind? Wohin wurde der Schnee verfrachtet? Hat die Sonne den Hang
   angeschmolzen, und hat es in der Nacht durchgefroren?
2. **Was heisst das für die Oberfläche?** (`rulebook.py`) 37 benannte Regeln
   lesen diesen Zustand und entscheiden, was oben liegt. Jede Regel trägt
   eine Begründung, die in der Karte beim Klick erscheint.

### Was die Engine mitführt (die «Checkliste» im Kopf)

| Frage des Führers | Grösse in der Engine | Physik dahinter |
|---|---|---|
| Wie viel Schnee liegt, reicht er über Steine und Buckel? | `hs`, Rauigkeit aus dem 10-m-DEM | Schneehöhe aus Niederschlag, Setzung, Schmelze; Wiese ~25 cm, Blockgelände 80 cm+ |
| Wie viel Neuschnee, wie alt, wie leicht? | `new24`, `new72`, `age_h`, `loose_cm`, `loose_rho` | Neuschneedichte aus Temperatur und Wind (Hedstrom & Pomeroy 1998), Setzung warm schnell, kalt langsam, Verbinden mit der Unterlage |
| Hat es geluftet? Von wo? Wie stark? | `storm_h`, `expo_tr`, `drift_cm`, `erode_cm`, `storm_new` | Transportschwelle frisch ~4.5 m/s (16 km/h), gealtert nach Li & Pomeroy (1997): 6.975 + 0.0033·(T+27.27)² m/s; Transport ∝ (u − u_t)³ |
| Liegt der Hang im Luv oder im Lee? Kamm, Rinne, Mulde? | Exposition je Windrichtung (Winstral-Sx 300 m + 100 m), TPI 100 m / 500 m | Luv und Kämme: Erosion, Pressen, Windharsch. Lee: Ablagerung, Dichte steigt mit dem Wind. Rinnen und Mulden: Wind am Boden halbiert, fangen Schnee, bleiben weich |
| Hat die Sonne den Hang angeschmolzen? | `now_Q`, `now_sw`, `melt12`, `lwc`, `wet_depth` | Energiebilanz bei 0 °C: Strahlung auf dem Hang mit Schatten und Albedo, langwellig (Brutsaert, Wolken), fühlbar und latent. Kalte, trockene, windige Luft kühlt die Oberfläche trotz Sonne |
| Hat es in der Nacht durchgefroren? | `frz12`, Kältegehalt `cc` | Klare Nacht = starke Ausstrahlung → Deckel. Bewölkt, windig oder warm → bleibt weich. Nach kalter Nacht taut der Hang später auf |
| Gibt es einen Deckel? Welchen? Bricht er? | `crust_cm`, `crust_kind` (Sonne/Regen/Wind), `crust_depth`, `soft_below` | Wiedergefrorenes Schmelz- oder Regenwasser; Sonnenkruste auch bei Frost, wenn > 120 W/m² absorbiert werden und die Oberfläche nicht stark auskühlt (nach Ozeki & Akitaya 1998) |
| Wie viele Firnzyklen? Ist das Fenster offen? | `mf_cycles`, `wet_depth` | Ein Zyklus zählt erst ab 1.5 cm Nässe. Firn = tragende Basis plus oben 1–4 cm aufgeweicht. Tiefer = Sulz |
| Hat es geregnet? | `rain24`, Krustenart Regen | Regen auf Schnee → nass → bei Frost Regenharsch |
| Ist alter Pulver noch locker? | `facet` | Kälteumwandlung in klaren, kalten Nächten und Strahlungsumwandlung am Tag: bleibt locker («Altpulver») |
| Oberflächenreif? | `hoar` | Klare, ruhige (0.5–3.5 m/s), feuchte (> 75 %), kalte Nacht; zerstört durch Wind > 6 m/s, Sonne, Neuschnee |

### Wie die Regeln entscheiden

Jede Bedingung ist eine weiche Rampe von 0 bis 1 (z. B. «leicht» = Dichte
unter 140 kg/m³ voll, über 200 kg/m³ gar nicht). Eine Regel feuert so stark
wie ihre schwächste Bedingung (unscharfes UND), mal ihr Gewicht. Eine Klasse
ist so stark wie ihre stärkste Regel. Es gewinnt die stärkste Klasse, ihre
Regel ist die Begründung, und der Abstand zur zweitbesten Klasse ist die
Konfidenz. Bei dünner Schneedecke wird die Konfidenz halbiert.

Die Tageszeit braucht keine eigene Regel: Der Zustand läuft stündlich weiter.
Derselbe steile Südhang ist darum am Morgen «Zu früh: gefroren», am Mittag
«Firnfenster offen» und am Abend «Sulz».

## Die Regeln

### A – Liegt ueberhaupt genug?

**A1 · Aper** → 🟫 Schneefrei (Gewicht 1.00)  
Weniger Schnee, als es braucht, um Gras, Steine und Buckel zuzudecken. Wie viel das ist, haengt vom Gelaende ab: eine Wiese ist mit 25 cm zugedeckt, Blockgelaende braucht 80 cm und mehr.  
`wenn: 1 - has`


### B – Ist die Oberflaeche jetzt nass?

**B10 · Regen auf Schnee** → 💧 Nassschnee (Gewicht 1.10)  
Es hat in den letzten Stunden auf die Schneedecke geregnet und die Oberflaeche ist nass. Schwer, klebrig, kein Halt.  
`wenn: has, rain, wet`

**B11 · Pappschnee: feuchter Neuschnee** → 💧 Nassschnee (Gewicht 1.05)  
Frischer Schnee ist bei Plusgraden oder unter Sonne feucht geworden, bevor er sich setzen konnte. Bremst und klebt, oft Stollen unter den Fellen.  
`wenn: has, wet, fresh, 1 - cycles`

**B12 · Sulz: Firnfenster vorbei** → 💧 Nassschnee (Gewicht 1.08)  
Die Oberflaeche ist tief durchnaesst, man sinkt knoecheltief ein. Zu spaet fuer diesen Hang; Nassschnee-Lawinen moeglich.  
`wenn: has, wet, soaked`

**B13 · Nicht durchgefroren** → 💧 Nassschnee (Gewicht 1.04)  
Die Nacht war bewoelkt, windig oder zu warm. Die Oberflaeche hat nicht richtig gefroren und ist schon frueh weich und nass, ohne tragenden Deckel.  
`wenn: has, wet, no_freeze, cycles`

**B14 · Feuchte Altschneeoberflaeche** → 💧 Nassschnee (Gewicht 0.95)  
Die Sonne oder warme Luft hat die Oberflaeche angefeuchtet, aber es gibt keine Firnbasis (zu wenige Schmelz-Gefrier-Zyklen). Faehrt sich zaeh.  
`wenn: has, wet, 1 - np.minimum(cycles, thick)`


### C – Firn: ist das Fenster offen?

**C20 · Firnfenster offen** → 🌅 Firn (Gewicht 1.10)  
Nach mehreren Schmelz-Gefrier-Zyklen und einer klaren, kalten Nacht ist die Basis tragend gefroren und oben nur wenige Zentimeter aufgefirnt. Genau der Moment, den man abpasst.  
`wenn: has, wet, cycles, thick, froze, top_soft, 1 - soaked`

**C21 · Firn, Basis nur maessig gefroren** → 🌅 Firn (Gewicht 0.90)  
Firn mit Zyklen, aber die Nacht war nur maessig kalt. Faehrt sich gut, das Fenster ist kurz und kippt schnell in Sulz.  
`wenn: has, wet, cycles, thick, top_soft, 1 - soaked`


### D – Gefroren und hart?

**D30 · Zu frueh: Firn/Harsch noch gefroren** → 🧊 Hart/Eis (Gewicht 1.05)  
Ein Hang mit Firnzyklen ist ueber Nacht durchgefroren und noch nicht aufgeweicht. Hart wie Beton, Harscheisen. Warten, bis die Sonne genug Zeit hatte (Ost zuerst, dann Sued, dann West).  
`wenn: has, dry, crust_top, thick, cycles`

**D31 · Regenharsch / Eiskruste** → 🧊 Hart/Eis (Gewicht 1.10)  
Regen oder nasser Schneefall ist durch und durch gefroren. Glasig und eisig, ein Sturz rutscht weit.  
`wenn: has, dry, crust_top, k_rain, 1 - glaze, np.maximum(thick, firm_under)`

**D32 · Abgeblasen: Windharsch / Sastrugi** → 🧊 Hart/Eis (Gewicht 1.05)  
An exponierten Stellen (Luv, Kaemme) hat starker Wind den lockeren Schnee weggeblasen und eine harte, wellige Oberflaeche hinterlassen.  
`wenn: has, dry, crust_top, k_wind, firm_under`

**D33 · Dicke Schmelzkruste** → 🧊 Hart/Eis (Gewicht 0.95)  
Eine dicke wiedergefrorene Kruste. Sie traegt auch ueber weichem Schnee, ist aber hart und ruppig.  
`wenn: has, dry, crust_top, thick, 1 - cycles`

**D35 · Tragender Harschdeckel** → 🧊 Hart/Eis (Gewicht 0.90)  
Eine Kruste, dicker als ein Glanzharsch, auf fester Unterlage. Traegt, ist aber hart und kratzig. Morgens Harscheisen, abfahren erst, wenn sie aufgeht.  
`wenn: has, dry, crust_top, 1 - glaze, firm_under`

**D34 · Dicke Regen-/Schmelzkruste im Schatten** → 🧊 Hart/Eis (Gewicht 0.92)  
Eine Kruste, die nicht mehr aufweicht, weil der Hang keine Sonne bekommt oder es zu kalt ist. Bleibt tagelang hart.  
`wenn: has, dry, crust_top, thick, firm_under, cold`


### E – Bricht es? Kruste ueber Weichem

**E40 · Sonnendeckel ueber Pulver** → 💥 Bruchharsch (Gewicht 1.05)  
Ein oder zwei Sonnentage haben den Pulver angeschmolzen, und in der kalten Nacht ist ein duenner Deckel gefroren. Er traegt nicht, darunter ist es weich. Der klassische Bruchharsch an Sued-, Ost- und Westhaengen.  
`wenn: has, dry, crust_top, k_sun, thin_crust, soft_under`

**E41 · Windharschdeckel ueber Weichem** → 💥 Bruchharsch (Gewicht 1.03)  
Wind hat eine duenne gepresste Haut auf weichen Schnee gelegt. Mal haelt sie, mal bricht sie: unberechenbar.  
`wenn: has, dry, crust_top, k_wind, soft_under`

**E42 · Duenne Regenkruste ueber Neuschnee** → 💥 Bruchharsch (Gewicht 1.04)  
Kurzer Regen oder Nieselregen auf Neuschnee ist angefroren. Die Kruste ist zu duenn zum Tragen.  
`wenn: has, dry, crust_top, k_rain, thin_crust, soft_under`

**E44 · Bruchharsch** → 💥 Bruchharsch (Gewicht 0.92)  
Eine duenne Kruste auf weichem Schnee, egal wie sie entstanden ist. Traegt nicht zuverlaessig.  
`wenn: has, dry, crust_top, thin_crust, soft_under`

**E43 · Deckel mit duenner Auflage** → 💥 Bruchharsch (Gewicht 0.97)  
Ein paar Zentimeter Neuschnee liegen auf einem nicht tragenden Deckel. Sieht nach Pulver aus, bricht aber durch.  
`wenn: has, dry, crust_cov, thin_crust, soft_under, 1 - deep`


### F – Hat der Wind gearbeitet?

**F50 · Triebschnee gepresst (Lee nach Sturm)** → 💨 Windgepresst (Gewicht 1.04)  
Im Lee der Sturmwinde hat sich Schnee abgelagert, der bei starkem Wind dicht gepresst wurde (Pressschnee). Traegt halb, faehrt sich stumpf. Lawinenproblem Triebschnee beachten.  
`wenn: has, dry, 1 - crust_top, lee, drifted, pressed`

**F51 · Windgepresste Oberflaeche (Luv)** → 💨 Windgepresst (Gewicht 1.02)  
Exponierte Haenge in Windrichtung: Pulver ist weggeblasen oder zu einer festen, gepressten Schicht verdichtet. Noch kein Harsch.  
`wenn: has, dry, 1 - crust_top, windward, storm, 1 - light`

**F52 · Kaemme und Kuppen nach Wind** → 💨 Windgepresst (Gewicht 1.00)  
Gelaenderuecken und Kuppen bekommen jeden Wind ab: gepresst, teils abgeblasen, auch wenn der Hang darunter noch Pulver hat.  
`wenn: has, dry, 1 - crust_top, ridge, storm, 1 - light`

**F53 · Neuschnee mit Sturm gefallen** → 💨 Windgepresst (Gewicht 1.03)  
Der Schnee ist bei starkem Wind gefallen und schon beim Ablagern gepresst worden (Windpulver). Dicht, kaum Pulvergefuehl.  
`wenn: has, dry, 1 - crust_top, storm_fall, 1 - light`

**F54 · Pulver vom Wind gepresst** → 💨 Windgepresst (Gewicht 0.96)  
Lockerer Schnee ist vom Wind verdichtet worden. Die Dichte ist so hoch, dass er nicht mehr staubt.  
`wenn: has, dry, 1 - crust_top, loose, pressed`


### G – Pulver?

**G60 · Frischer Pulver, leicht, ungestoert** → ❄️ Frischer Powder (Gewicht 1.06)  
Genug lockerer, leichter Neuschnee der letzten Tage, kalt gefallen, seither weder Wind noch Sonne. Das, wofuer man frueh aufsteht.  
`wenn: has, dry, 1 - crust_top, loose, light, fresh, young, 1 - storm`

**G61 · Pulver in geschuetzter Rinne/Mulde** → ❄️ Frischer Powder (Gewicht 1.07)  
Es hat geluftet, aber in Rinnen, Mulden und hinter Kanten ist der Pulver liegen geblieben oder eingeweht worden, ohne gepresst zu werden. Wer die Gelaendeform liest, findet hier noch Pulver.  
`wenn: has, dry, 1 - crust_top, loose, gully, storm, 1 - pressed`

**G62 · Weicher Triebschnee** → ❄️ Frischer Powder (Gewicht 1.00)  
Bei maessigem Wind abgelagerter Schnee im Lee: tief und weich, faehrt sich wie Pulver, nur etwas schwerer. (Triebschnee = Lawinenproblem.)  
`wenn: has, dry, 1 - crust_top, loose, drifted, lee, 1 - pressed, 1 - heavy`

**G63 · Altpulver, kaltumgewandelt** → ❄️ Frischer Powder (Gewicht 1.02)  
Der Schnee ist mehrere Tage alt, aber kalte, klare Naechte im Schatten haben ihn kantig umgewandelt statt verfestigt. Bleibt locker und faehrt sich wie Pulver (Nordhaenge in kalten Phasen).  
`wenn: has, dry, 1 - crust_top, loose, old, facet, 1 - pressed`

**G64 · Pulver mit Oberflaechenreif** → ❄️ Frischer Powder (Gewicht 1.01)  
Klare, ruhige Nacht: Auf lockerem Schnee sind Reifkristalle gewachsen. Glitzert und faehrt sich wunderbar (als Schicht spaeter gefaehrlich).  
`wenn: has, dry, 1 - crust_top, loose, hoar, 1 - pressed`

**G65 · Pulver auf Unterlage** → ❄️ Frischer Powder (Gewicht 0.98)  
Mindestens 15 bis 20 cm lockerer Schnee ueber einem alten Deckel. Der Deckel ist eingebettet und stoert kaum.  
`wenn: has, dry, crust_cov, deep, 1 - pressed, 1 - heavy`

**G66 · Lockerer, leichter Schnee** → ❄️ Frischer Powder (Gewicht 0.97)  
Genug lockerer, leichter Schnee, ohne Wind- oder Sonneneinfluss. Faehrt sich wie Pulver, auch wenn er nicht ganz frisch ist.  
`wenn: has, dry, 1 - crust_top, loose, light, 1 - pressed`


### H – Sonst: kompakt

**H70 · Gesetzter Altschnee** → 🎿 Kompakt/Race (Gewicht 0.90)  
Kein loser Neuschnee, keine Kruste, kein Wasser. Der Schnee ist gesetzt und tragfaehig. Gleichmaessig, gut fahrbar, nichts Besonderes.  
`wenn: has, dry, 1 - crust_top, 1 - loose, 1 - dusting`

**H71 · Schwerer, gesetzter Neuschnee** → 🎿 Kompakt/Race (Gewicht 0.94)  
Neuschnee, der warm gefallen oder schnell gesetzt ist. Dicht und tragend, kein Pulvergefuehl.  
`wenn: has, dry, 1 - crust_top, loose, heavy, 1 - pressed`

**H72 · Duenne Pulverauflage auf hartem Untergrund** → 🎿 Kompakt/Race (Gewicht 0.93)  
Ein paar Zentimeter Neuschnee auf einer tragenden Kruste oder hartem Altschnee. Griffig, aber man spuert den harten Grund.  
`wenn: has, dry, dusting, np.maximum(firm_under, thick)`

**H73 · Griffiger Harschdeckel** → 🎿 Kompakt/Race (Gewicht 0.92)  
Hauchduenne Sonnen- oder Strahlungskruste (Glanzharsch) auf tragfaehigem Schnee. Kratzt etwas, faehrt sich aber gut.  
`wenn: has, dry, crust_top, glaze, firm_under`

**H74 · Oberflaechenreif auf Altschnee** → 🎿 Kompakt/Race (Gewicht 0.93)  
Reifkristalle auf gesetztem Altschnee: griffig und angenehm.  
`wenn: has, dry, 1 - crust_top, 1 - loose, hoar`

**H75 · Gealterter Pulver, gesetzt** → 🎿 Kompakt/Race (Gewicht 0.91)  
Der Pulver der letzten Woche hat sich gesetzt und verbunden. Er ist noch weich, aber nicht mehr locker.  
`wenn: has, dry, 1 - crust_top, loose, old, 1 - facet, 1 - pressed`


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
