"""Shared pytest fixtures for Order Routing API tests."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import DEFAULT_DATA_DIR, Settings
from app.main import create_app


@pytest.fixture
def sample_data_dir(tmp_path: Path) -> Path:
    """Copy the repository CSV files into an isolated temporary directory."""
    data_dir = tmp_path / "data"
    shutil.copytree(DEFAULT_DATA_DIR, data_dir)
    return data_dir


@pytest.fixture
def client(sample_data_dir: Path, tmp_path: Path):
    """FastAPI TestClient backed by an isolated temporary SQLite database."""
    db_path = tmp_path / "routing.db"
    settings = Settings(data_dir=sample_data_dir, db_path=db_path)
    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client
