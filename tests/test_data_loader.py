"""Tests for defensive CSV loading and untrusted-data auditing."""
from __future__ import annotations

from pathlib import Path

from app.config import DEFAULT_DATA_DIR
from app.data_loader import load_dataset


def test_sample_csv_audit_catches_known_awkward_cases():
    loaded = load_dataset(DEFAULT_DATA_DIR)
    assert len(loaded.drivers) == 30
    assert loaded.drivers_rejected == 0
    assert len(loaded.trucks) == 32
    assert loaded.trucks_rejected == 0

    # orders.csv has 30 rows: O0028 (0 weight/volume) and duplicate O0001 should be rejected
    assert len(loaded.orders) == 28
    assert loaded.orders_rejected == 2

    rejected_ids = {i.record_id for i in loaded.issues if i.severity == "rejected"}
    assert "O0028" in rejected_ids
    assert "O0001" in rejected_ids

    warning_ids = {i.record_id for i in loaded.issues if i.severity == "warning"}
    assert {"T004", "T011", "D001", "D002"}.issubset(warning_ids)


def test_dirty_csv_rows_are_quarantined_without_crashing(tmp_path: Path):
    (tmp_path / "drivers.csv").write_text(
        "\n".join(
            [
                "driver_id,name,licence_class,hazmat_certified,depot,hours_driven_today,on_duty,rating",
                "D1, Alice , hmv , TRUE , del , 2.0 , yes , 4.5",
                "D1, Duplicate, LMV, false, DEL, 1.0, true, 4.0",
                "D2, BadBool, LMV, maybe, DEL, 1.0, true, 4.0",
                "D3, BadRating, LMV, false, DEL, 1.0, true, 6.5",
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "trucks.csv").write_text(
        "\n".join(
            [
                "truck_id,type,capacity_kg,capacity_m3,gvw_kg,refrigerated,hazmat_approved,depot,status",
                "T1,mini,750,4.0,1800,false,false,DEL,available",
                "T2,lcv,-100,4.0,1800,false,false,DEL,available",
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "orders.csv").write_text(
        "\n".join(
            [
                "order_id,customer,pickup_lat,pickup_lon,drop_lat,drop_lon,weight_kg,volume_m3,temp_controlled,hazmat,priority",
                "O1,C1,28.6,77.2,28.7,77.3,100,1.0,false,false,express",
                "O2,C2,95.0,77.2,28.7,77.3,100,1.0,false,false,standard",
                "O3,C3,28.6,77.2,28.7,77.3,100,1.0,false,false,urgent",
            ]
        ),
        encoding="utf-8",
    )

    loaded = load_dataset(tmp_path)
    assert len(loaded.drivers) == 1
    assert loaded.drivers[0].driver_id == "D1"
    assert loaded.drivers[0].licence_class == "HMV"
    assert loaded.drivers_rejected == 3

    assert len(loaded.trucks) == 1
    assert loaded.trucks_rejected == 1

    assert len(loaded.orders) == 1
    assert loaded.orders_rejected == 2
