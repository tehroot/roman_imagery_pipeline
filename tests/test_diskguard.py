"""diskguard: MAST downloads stop below the free-space minimum."""

import pytest

from roman_pipeline import diskguard, mastpages
from roman_pipeline.mastpages import PAGE, PageCache


def test_check_uses_free_space_and_need(tmp_path, monkeypatch):
    monkeypatch.setattr(diskguard, "free_gb", lambda p: 150.0)
    monkeypatch.setattr(diskguard, "MIN_FREE_GB", 100.0)
    diskguard.check(tmp_path)                                  # 150 GB free: fine
    diskguard.check(tmp_path, need_bytes=int(40e9))            # 110 after the download: fine
    with pytest.raises(diskguard.DiskFull, match="150 GB free"):
        diskguard.check(tmp_path, need_bytes=int(60e9))        # 90 after: refused


def test_page_cache_fetches_nothing_when_full(tmp_path, monkeypatch):
    calls = []
    c = PageCache(tmp_path / "pages", "x.asdf", 3 * PAGE, lambda a, b: calls.append((a, b)) or b"\0" * (b - a))
    monkeypatch.setattr(diskguard, "free_gb", lambda p: 50.0)
    monkeypatch.setattr(diskguard, "MIN_FREE_GB", 100.0)
    with pytest.raises(diskguard.DiskFull):
        c.read(0, 10)
    assert calls == []


def test_whole_download_refused_when_full(tmp_path, monkeypatch):
    from roman_pipeline import fetch

    monkeypatch.setattr(diskguard, "free_gb", lambda p: 50.0)
    monkeypatch.setattr(diskguard, "MIN_FREE_GB", 100.0)
    monkeypatch.setattr(fetch.requests, "get", lambda *a, **k: pytest.fail("no download expected"))
    with pytest.raises(diskguard.DiskFull):
        fetch._download("https://example.invalid/x", tmp_path / "a" / "x.asdf", 1000)
    assert mastpages.PAGE > 0
