"""Active MAST transfers of this process (GET /downloads): whole-file downloads (fetch.py) and
page-cache reads for partial cells (mastpages.py). In memory only; an entry ends with its transfer.
"""

from __future__ import annotations

import threading
import time

_ACTIVE: dict[str, dict] = {}
_LOCK = threading.Lock()
RATE_WINDOW_S = 5.0


def begin(filename: str, kind: str, total: int | None, job: str | None) -> None:
    with _LOCK:
        t = _ACTIVE.get(filename)
        if t is None:
            now = time.time()
            _ACTIVE[filename] = {"filename": filename, "kind": kind, "bytes_done": 0, "bytes_total": total,
                                 "jobs": set(), "users": 0, "samples": [(now, 0)]}
            t = _ACTIVE[filename]
        t["users"] += 1
        if job:
            t["jobs"].add(job)


def join(filename: str, job: str | None) -> None:
    """A job waits for a transfer that another job runs."""
    with _LOCK:
        if filename in _ACTIVE and job:
            _ACTIVE[filename]["jobs"].add(job)


def add(filename: str, n: int) -> None:
    with _LOCK:
        t = _ACTIVE.get(filename)
        if t is None:
            return
        t["bytes_done"] += n
        now = time.time()
        t["samples"].append((now, t["bytes_done"]))
        while len(t["samples"]) > 2 and now - t["samples"][1][0] > RATE_WINDOW_S:
            t["samples"].pop(0)


def end(filename: str) -> None:
    with _LOCK:
        t = _ACTIVE.get(filename)
        if t is None:
            return
        t["users"] -= 1
        if t["users"] <= 0:
            del _ACTIVE[filename]


def snapshot() -> list[dict]:
    now = time.time()
    out = []
    with _LOCK:
        for t in _ACTIVE.values():
            (t0, b0), (_, b1) = t["samples"][0], t["samples"][-1]
            rate = (b1 - b0) / (now - t0) if now - t0 > 0.2 else None
            out.append({"filename": t["filename"], "kind": t["kind"], "bytes_done": t["bytes_done"],
                        "bytes_total": t["bytes_total"], "rate_bps": None if rate is None else round(rate),
                        "jobs": sorted(t["jobs"])})
    return sorted(out, key=lambda x: x["filename"])
