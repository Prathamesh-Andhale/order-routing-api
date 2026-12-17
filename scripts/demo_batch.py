"""Run the sample orders.csv dataset through the Order Routing API in an isolated DB."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import DEFAULT_DATA_DIR, Settings  # noqa: E402
from app.data_loader import load_dataset  # noqa: E402
from app.main import create_app  # noqa: E402


def main() -> None:
    loaded = load_dataset(DEFAULT_DATA_DIR)
    print(
        f"Audited CSVs -> drivers={len(loaded.drivers)}, trucks={len(loaded.trucks)}, "
        f"valid_orders={len(loaded.orders)}, rejected_orders={loaded.orders_rejected}"
    )

    with tempfile.TemporaryDirectory() as tmp:
        settings = Settings(
            data_dir=DEFAULT_DATA_DIR,
            db_path=Path(tmp) / "demo_routing.db",
        )
        with TestClient(create_app(settings)) as client:
            payload = {"orders": [o.model_dump() for o in loaded.orders]}
            resp = client.post("/orders/route-batch", json=payload)
            resp.raise_for_status()
            summary = resp.json()
            print(
                f"Batch routed: {summary['assigned_count']} assigned, "
                f"{summary['unroutable_count']} unroutable, "
                f"{summary['conflict_count']} conflicts"
            )
            print(json.dumps(summary, indent=2)[:1800] + "\n... (truncated)")


if __name__ == "__main__":
    main()
