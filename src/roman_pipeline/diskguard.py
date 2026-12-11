"""Stop MAST downloads before the data file system fills (security review 2026-12-10, F4).

Whole-file downloads (fetch.py) and page-cache reads (mastpages.py) both grow /tank/roman
without a limit of their own. Below MIN_FREE_GB free, they stop with a clear error; the job
or request ends, nothing else changes. On ZFS, statvfs reports the free space within the
dataset quota (tank/roman has a 1 TB quota).
"""

from __future__ import annotations

import os
from pathlib import Path

MIN_FREE_GB = 100.0


class DiskFull(RuntimeError):
    """MAST downloads are paused: too little free space."""


def free_gb(path: str | os.PathLike) -> float:
    p = Path(path)
    while not p.exists() and p != p.parent:     # a directory that a download will create
        p = p.parent
    st = os.statvfs(p)
    return st.f_bavail * st.f_frsize / 1e9


def check(path: str | os.PathLike, need_bytes: int = 0, min_free_gb: float | None = None,
          what: str = "MAST downloads") -> None:
    """Raise DiskFull when the file system of `path` would have less than min_free_gb free
    after need_bytes more (default: MIN_FREE_GB, read at call time; tests set it to 0)."""
    if min_free_gb is None:
        min_free_gb = MIN_FREE_GB
    free = free_gb(path)
    if free - need_bytes / 1e9 < min_free_gb:
        raise DiskFull(f"{what} are paused: the data file system has {free:.0f} GB free "
                       f"(minimum {min_free_gb:.0f} GB)")
