"""Process pool with worker recycling.

concurrent.futures.ProcessPoolExecutor(max_tasks_per_child=k) stopped on
Python 3.12 after each worker finished k tasks: the pool did not start the
replacement workers (seen 2026-12-08, 64 of 128 tasks with 16 workers x 4).
multiprocessing.Pool(maxtasksperchild=k) replaces the workers correctly.
"""

from __future__ import annotations

import multiprocessing as mp
import traceback
from typing import Any, Callable, Iterable, Iterator


def _call(item: tuple[Any, Callable, tuple]) -> tuple[Any, Any, str | None]:
    key, fn, args = item
    try:
        return key, fn(*args), None
    except BaseException as e:  # noqa: BLE001 - the parent records the failure
        return key, None, f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=5)}"


def run_pool(fn: Callable, jobs: Iterable[tuple[Any, tuple]], workers: int,
             maxtasksperchild: int | None = 4) -> Iterator[tuple[Any, Any, str | None]]:
    """Yield (key, result, error) in completion order. error is None on success."""
    items = [(key, fn, args) for key, args in jobs]
    if not items:
        return
    ctx = mp.get_context("forkserver")
    with ctx.Pool(processes=max(1, min(workers, len(items))), maxtasksperchild=maxtasksperchild) as pool:
        yield from pool.imap_unordered(_call, items)
