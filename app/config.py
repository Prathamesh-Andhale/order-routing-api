"""Configuration and domain constants for the Order Routing API."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = BASE_DIR / "data"
DEFAULT_DB_PATH = DEFAULT_DATA_DIR / "routing.db"

EARTH_RADIUS_KM = 6371.0
AVERAGE_SPEED_KMH = 40.0
HANDLING_HOURS = 0.5
MAX_DAILY_HOURS = 9.0
MAX_PICKUP_DISTANCE_KM = 100.0
HMV_GVW_THRESHOLD_KG = 7500.0

VALID_LICENCE_CLASSES = frozenset({"LMV", "HMV"})
VALID_TRUCK_STATUSES = frozenset({"available", "maintenance"})
VALID_PRIORITIES = frozenset({"express", "standard"})

DEPOTS: dict[str, tuple[float, float]] = {
    "DEL": (28.6139, 77.2090),
    "BOM": (19.0760, 72.8777),
    "BLR": (12.9716, 77.5946),
    "HYD": (17.3850, 78.4867),
}


@dataclass(frozen=True)
class Settings:
    """Runtime settings resolved from environment variables."""

    data_dir: Path
    db_path: Path

    @classmethod
    def from_env(cls) -> "Settings":
        data_dir = Path(os.environ.get("ROUTING_DATA_DIR", str(DEFAULT_DATA_DIR)))
        db_path = Path(os.environ.get("ROUTING_DB_PATH", str(data_dir / "routing.db")))
        return cls(data_dir=data_dir, db_path=db_path)
