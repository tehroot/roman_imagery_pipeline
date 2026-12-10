"""Download registered MAST products into the archive directory.

Layout: <root>/archive/<program>/<category>/<dataset>/<filename>

Each file goes to <name>.part first. The file gets its final name only when
its size agrees with the size that MAST reports. Each attempt asks MAST for a
new presigned URL, because a presigned URL expires after 300 s.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests

from .config import Config
from .manifest import Manifest
from .mast import product_url
from .mastpages import has_pages

log = logging.getLogger(__name__)

CHUNK = 8 << 20


def local_path(cfg: Config, row) -> Path:
    return cfg.archive_dir / f"{int(row['program']):05d}" / row["dcat"] / row["dataset"] / row["filename"]


_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _download(url: str, dest: Path, size: int, retries: int = 5) -> None:
    """One download per destination at a time (batch jobs in parallel can need the same file)."""
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(str(dest), threading.Lock())
    with lock:
        if dest.exists() and (not size or dest.stat().st_size == size):
            return
        _download_unlocked(url, dest, size, retries)


def _download_unlocked(url: str, dest: Path, size: int, retries: int = 5) -> None:
    from .diskguard import check as _disk_check

    _disk_check(dest.parent, size or 0)   # stop before the file system fills (diskguard.py)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    last = None
    for attempt in range(1, retries + 1):
        try:
            have = part.stat().st_size if part.exists() else 0
            headers = {"Range": f"bytes={have}-"} if 0 < have < size else {}
            if have >= size:
                part.unlink()
                have, headers = 0, {}
            with requests.get(url, stream=True, timeout=(20, 120), headers=headers) as r:
                if r.status_code == 200 and have:
                    have = 0  # server ignored the range: start again
                r.raise_for_status()
                with open(part, "ab" if have else "wb") as fh:
                    for chunk in r.iter_content(CHUNK):
                        fh.write(chunk)
            got = part.stat().st_size
            if size and got != size:
                raise OSError(f"size {got} != expected {size}")
            os.replace(part, dest)
            return
        except Exception as e:  # noqa: BLE001 - retry on any network fault
            last = e
            log.warning("%s attempt %d failed: %s", dest.name, attempt, e)
            time.sleep(min(60, 2 ** attempt))
    raise RuntimeError(f"{dest.name}: {last}")


def _complete_from_pages(cfg: Config, row, dest: Path) -> None:
    """Finish a file from its MAST page cache (mastpages.py): only the missing pages travel."""
    from .mastpages import page_cache

    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(str(dest), threading.Lock())
    with lock:
        if dest.exists() and (not row["size"] or dest.stat().st_size == row["size"]):
            return
        got = page_cache(cfg, row["filename"], row["uri"], row["size"]).complete(dest)
        log.info("%s: completed from the page cache, %.1f MB fetched", dest.name, got / 1e6)


def fetch(cfg: Config, man: Manifest, where: str = "status!='done'", params=(),
          workers: int | None = None, dry_run: bool = False) -> dict:
    rows = man.files(where, params)
    total = sum(r["size"] or 0 for r in rows)
    log.info("fetch: %d files, %.2f GB", len(rows), total / 1e9)
    if dry_run:
        return {"files": len(rows), "gb": round(total / 1e9, 2)}
    done = failed = 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers or cfg.download_workers) as ex:
        futs = {}
        for r in rows:
            dest = local_path(cfg, r)
            if dest.exists() and (not r["size"] or dest.stat().st_size == r["size"]):
                man.mark_file(r["filename"], "done", str(dest))
                done += 1
                continue
            if has_pages(cfg, r["filename"]):     # pages already read for a small box: fetch only the rest
                futs[ex.submit(_complete_from_pages, cfg, r, dest)] = (r, dest)
            else:
                futs[ex.submit(_download, product_url(r["uri"]), dest, r["size"] or 0)] = (r, dest)
        for fut in as_completed(futs):
            r, dest = futs[fut]
            try:
                fut.result()
                man.mark_file(r["filename"], "done", str(dest))
                done += 1
            except Exception as e:  # noqa: BLE001
                man.mark_file(r["filename"], "failed", error=str(e)[:500])
                failed += 1
            if (done + failed) % 25 == 0:
                log.info("fetch progress: %d done, %d failed of %d", done, failed, len(rows))
    dt = time.time() - t0
    return {"files": len(rows), "done": done, "failed": failed, "seconds": round(dt, 1),
            "MB_per_s": round(total / 1e6 / max(dt, 1e-6), 1)}
