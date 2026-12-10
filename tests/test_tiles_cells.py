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
