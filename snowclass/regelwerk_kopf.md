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
