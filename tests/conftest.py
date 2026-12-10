"""Shared test settings."""

import pytest


@pytest.fixture(autouse=True)
def _no_disk_guard(monkeypatch):
    """CI runners and laptops often have less than 100 GB free; the guard has its own test."""
    from roman_pipeline import diskguard

    monkeypatch.setattr(diskguard, "MIN_FREE_GB", 0.0)
