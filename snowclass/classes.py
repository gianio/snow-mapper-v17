"""Die 8 Schneeklassen -- identisch mit dem Meldeformular der App.

Quelle der Schluessel: web/src/components/reports/ReportSheet.jsx (SNOW_TYPES).
Die Pixelwerte der Karte sind die Indizes dieser Liste; 255 = keine Aussage
(Fels/zu steil, ausserhalb).
"""
from __future__ import annotations

NODATA = 255

# (key, label, emoji, RGB)
CLASSES: list[tuple[str, str, str, tuple[int, int, int]]] = [
    ("fresh_powder",    "Frischer Powder", "❄️", (37, 99, 235)),
    ("compact",         "Kompakt/Race",    "🎿", (148, 163, 184)),
    ("firn",            "Firn",            "🌅", (245, 158, 11)),
    ("breakable_crust", "Bruchharsch",     "💥", (220, 38, 38)),
    ("wind_pressed",    "Windgepresst",    "💨", (124, 58, 237)),
    ("wet_snow",        "Nassschnee",      "💧", (13, 148, 136)),
    ("hard_ice",        "Hart/Eis",        "🧊", (14, 165, 233)),
    ("snow_free",       "Schneefrei",      "🟫", (146, 102, 66)),
]

KEYS = [c[0] for c in CLASSES]
INDEX = {k: i for i, k in enumerate(KEYS)}

FRESH_POWDER = INDEX["fresh_powder"]
COMPACT = INDEX["compact"]
FIRN = INDEX["firn"]
BREAKABLE_CRUST = INDEX["breakable_crust"]
WIND_PRESSED = INDEX["wind_pressed"]
WET_SNOW = INDEX["wet_snow"]
HARD_ICE = INDEX["hard_ice"]
SNOW_FREE = INDEX["snow_free"]


def legend() -> list[dict]:
    return [{"id": i, "key": k, "label": l, "emoji": e, "rgb": list(rgb)}
            for i, (k, l, e, rgb) in enumerate(CLASSES)]
