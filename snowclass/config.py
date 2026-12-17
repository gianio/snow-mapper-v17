"""Parameter und Ausschnitte laden."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent


def load_params(path: str | Path | None = None) -> dict:
    with open(path or HERE / "params.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


@dataclass
class Region:
    key: str
    name: str
    bounds: tuple[float, float, float, float]   # LV95 E_min, N_min, E_max, N_max
    res: float
    horizon_buffer_m: float = 6000.0
    weather_grid: int = 3
    stations: dict | None = None

    @property
    def shape(self) -> tuple[int, int]:
        e0, n0, e1, n1 = self.bounds
        return int(round((n1 - n0) / self.res)), int(round((e1 - e0) / self.res))


def load_region(key: str, path: str | Path | None = None) -> Region:
    with open(path or HERE / "regions.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)[key]
    return Region(key=key, name=cfg.get("name", key), bounds=tuple(cfg["bounds"]),
                  res=float(cfg["res"]),
                  horizon_buffer_m=float(cfg.get("horizon_buffer_m", 6000)),
                  weather_grid=int(cfg.get("weather_grid", 3)),
                  stations=cfg.get("stations"))
