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


def _download(url: str, dest: Path, size: int, retries: int = 5, prog=None) -> None:
    """One download per destination at a time (batch jobs in parallel can need the same file).
    prog: the job's skybox.Progress (byte and file counts), or None."""
    from . import transfers

    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(str(dest), threading.Lock())
    waited = not lock.acquire(blocking=False)
    if waited:                              # another job downloads this file now: wait for it
        transfers.join(dest.name, getattr(prog, "job", None))
        if prog:
            prog.shared(+1)
        lock.acquire()
        if prog:
            prog.shared(-1)
    try:
        if dest.exists() and (not size or dest.stat().st_size == size):
            if prog:
                prog.add_bytes(size)
                prog.file_done()
            return
        _download_unlocked(url, dest, size, retries, prog)
    finally:
        lock.release()


def _download_unlocked(url: str, dest: Path, size: int, retries: int = 5, prog=None) -> None:
    from . import transfers
    from .diskguard import check as _disk_check

    _disk_check(dest.parent, size or 0)   # stop before the file system fills (diskguard.py)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    transfers.begin(dest.name, "file", size or None, getattr(prog, "job", None))
    try:
        _download_attempts(url, dest, size, retries, part, prog)
    finally:
        transfers.end(dest.name)


def _download_attempts(url, dest, size, retries, part, prog) -> None:
    from . import transfers

    last = None
    counted = 0                           # bytes of this file counted in prog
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
                if prog and have != counted:         # resumed (.part bytes) or restarted (from 0)
                    prog.add_bytes(have - counted)
                    counted = have
                with open(part, "ab" if have else "wb") as fh:
                    for chunk in r.iter_content(CHUNK):
                        fh.write(chunk)
                        transfers.add(dest.name, len(chunk))
                        if prog:
                            prog.add_bytes(len(chunk))
                            counted += len(chunk)
            got = part.stat().st_size
            if size and got != size:
                raise OSError(f"size {got} != expected {size}")
            os.replace(part, dest)
            if prog:
                prog.file_done()
            return
        except Exception as e:  # noqa: BLE001 - retry on any network fault
            last = e
            log.warning("%s attempt %d failed: %s", dest.name, attempt, e)
            time.sleep(min(60, 2 ** attempt))
    raise RuntimeError(f"{dest.name}: {last}")


def _complete_from_pages(cfg: Config, row, dest: Path, prog=None) -> None:
    """Finish a file from its MAST page cache (mastpages.py): only the missing pages travel."""
    from .mastpages import page_cache

    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(str(dest), threading.Lock())
    with lock:
        if not (dest.exists() and (not row["size"] or dest.stat().st_size == row["size"])):
            cache = page_cache(cfg, row["filename"], row["uri"], row["size"])
            cache.job = getattr(prog, "job", None)
            got = cache.complete(dest)
            log.info("%s: completed from the page cache, %.1f MB fetched", dest.name, got / 1e6)
        if prog:                              # the whole file is here now (the pages read before count too)
            prog.add_bytes(row["size"] or 0)
            prog.file_done()


def fetch(cfg: Config, man: Manifest, where: str = "status!='done'", params=(),
          workers: int | None = None, dry_run: bool = False, prog=None) -> dict:
    """Download the selected files. prog: a skybox.Progress that gets the "download" step
    (coadds and bytes done of the totals from the manifest), or None."""
    rows = man.files(where, params)
    total = sum(r["size"] or 0 for r in rows)
    log.info("fetch: %d files, %.2f GB", len(rows), total / 1e9)
    if dry_run:
        return {"files": len(rows), "gb": round(total / 1e9, 2)}
    if prog:
        prog.begin_step("download", files_total=len(rows), bytes_total=total)
    done = failed = 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers or cfg.download_workers) as ex:
        futs = {}
        for r in rows:
            dest = local_path(cfg, r)
            if dest.exists() and (not r["size"] or dest.stat().st_size == r["size"]):
                man.mark_file(r["filename"], "done", str(dest))
                done += 1
                if prog:
                    prog.add_bytes(r["size"] or 0)
                    prog.file_done()
                continue
            if has_pages(cfg, r["filename"]):     # pages already read for a small box: fetch only the rest
                futs[ex.submit(_complete_from_pages, cfg, r, dest, prog)] = (r, dest)
            else:
                futs[ex.submit(_download, product_url(r["uri"]), dest, r["size"] or 0, 5, prog)] = (r, dest)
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
