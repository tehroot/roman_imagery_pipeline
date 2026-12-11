"""tiles._all_local_cells: one thread computes the cell list; the others wait (cold cache) or
take the previous list (expired cache). 40 parallel computations took 16 s on the C240."""

import threading
import time

import pytest

from roman_pipeline import tiles


class SlowDb:
    def __init__(self):
        self.queries = 0
        self.lock = threading.Lock()

    def execute(self, *a):
        with self.lock:
            self.queries += 1
        time.sleep(0.1)
        return self

    def fetchall(self):
        return []


@pytest.fixture
def man(monkeypatch):
    from roman_pipeline import footprints

    monkeypatch.setattr(tiles, "_CELLS_CACHE", {"t": 0.0, "cells": None})
    monkeypatch.setattr(footprints, "aliases", lambda man: {})      # no alias table in this fake db
    return type("M", (), {"db": SlowDb()})()


def test_cold_cache_is_computed_once(man):
    out = []
    th = [threading.Thread(target=lambda: out.append(tiles._all_local_cells(man))) for _ in range(12)]
    [t.start() for t in th]
    [t.join() for t in th]
    assert man.db.queries == 1 and out == [[]] * 12


def test_expired_cache_answers_at_once_during_a_refresh(man):
    old = [{"skycell": "old"}]
    tiles._CELLS_CACHE.update(t=time.time() - 60, cells=old)
    tiles._CELLS_REFRESH.acquire()                 # another thread refreshes now
    try:
        t0 = time.perf_counter()
        assert tiles._all_local_cells(man) is old
        assert time.perf_counter() - t0 < 0.05 and man.db.queries == 0
    finally:
        tiles._CELLS_REFRESH.release()
    assert tiles._all_local_cells(man) == [] and man.db.queries == 1    # now this thread refreshes


def test_cache_one_builds_missing_binnings_finest_first(tmp_path, monkeypatch):
    """rp tiles-cache: each missing binning is built once, finest first; a second run builds none."""
    import json
    import os

    import numpy as np

    from roman_pipeline import gpu_imaging, tiles

    src = tmp_path / "r0000101001001001001_0001_wfi01_f158_coadd.asdf"
    src.write_bytes(b"x" * 100)
    (tmp_path / "tmp").mkdir()
    calls = []

    def fake_load_bin(path, b, out_npy, cache_dir):
        calls.append(b)
        st = os.stat(path)
        c = os.path.join(cache_dir, os.path.basename(path).rsplit(".", 1)[0])
        os.makedirs(cache_dir, exist_ok=True)
        np.save(c + ".npy", np.zeros((4, 4), np.float16))
        with open(c + ".json", "w") as fh:
            json.dump({"src_size": st.st_size, "src_mtime": st.st_mtime}, fh)
        return {}

    monkeypatch.setattr(gpu_imaging, "_load_bin", fake_load_bin)
    assert tiles._cache_one(str(tmp_path), str(src), (8, 1, 4, 2)) == [1, 2, 4, 8]
    assert calls == [1, 2, 4, 8]
    assert tiles._cache_one(str(tmp_path), str(src), (1, 2, 4, 8)) == []
    os.utime(src, (1, 1))                                   # the source changed: rebuild
    assert tiles._cache_one(str(tmp_path), str(src), (1, 2)) == [1, 2]
