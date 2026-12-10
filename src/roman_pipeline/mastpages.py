"""MAST page cache: every byte of a remote MAST product is fetched at most once.

A partial read (asdf tree, block index, the lz4 chunks of a row band; see
vendor/asdf_partial_read.py) asks for byte ranges. They are served from a sparse local
copy of the file in 1 MiB pages: <root>/mastpages/<filename>/data.bin plus a page map.
Only the missing pages travel, as few ranged GETs as possible, straight to the presigned
S3 URL that MAST redirects to (resolved once, reused for 4 minutes). If the whole file is
needed later (mosaics, HiPS), complete() fetches only the pages that are still missing
and moves the copy into the archive. So NASA serves each byte of a product to us once.

Several processes (the API, the cloud worker, the CLI) share the cache: page fetches and
map updates of one file happen under an exclusive lock on <dir>/.lock.
"""

from __future__ import annotations

import fcntl
import io
import logging
import os
import threading
import time
from pathlib import Path

import requests

log = logging.getLogger(__name__)

PAGE = 1 << 20
URL_TTL_S = 240          # MAST presigned URLs last 300 s
FETCH_ATTEMPTS = 4

_URLS: dict[str, tuple[str, float]] = {}
_URLS_LOCK = threading.Lock()
_TLS = threading.local()


def _session() -> requests.Session:
    if not hasattr(_TLS, "session"):
        _TLS.session = requests.Session()
    return _TLS.session


class MastFetcher:
    """Byte ranges of one MAST product, from the presigned URL behind its download URL."""

    def __init__(self, uri: str):
        self.uri = uri

    def _url(self, fresh: bool = False) -> str:
        from .mast import product_url

        now = time.time()
        with _URLS_LOCK:
            hit = _URLS.get(self.uri)
            if hit and not fresh and now - hit[1] < URL_TTL_S:
                return hit[0]
        r = _session().get(product_url(self.uri), allow_redirects=False, timeout=(10, 30), stream=True)
        r.close()
        url = r.headers.get("Location") if r.status_code in (301, 302, 303, 307, 308) else None
        if url is None:
            raise OSError(f"MAST download URL for {self.uri.rsplit('/', 1)[-1]}: HTTP {r.status_code}, no redirect")
        with _URLS_LOCK:
            _URLS[self.uri] = (url, now)
        return url

    def __call__(self, start: int, end: int) -> bytes:
        """Bytes [start, end)."""
        fresh, last = False, None
        for attempt in range(FETCH_ATTEMPTS):
            try:
                r = _session().get(self._url(fresh), headers={"Range": f"bytes={start}-{end - 1}"}, timeout=(10, 120))
                if r.status_code in (400, 403):          # an expired or refused presigned URL: ask MAST again
                    fresh, last = True, OSError(f"HTTP {r.status_code}")
                    continue
                if r.status_code in (429, 500, 502, 503, 504):
                    last = OSError(f"HTTP {r.status_code}")
                    time.sleep(0.5 * 2 ** attempt)
                    continue
                r.raise_for_status()
                if r.status_code != 206 or len(r.content) != end - start:
                    raise OSError(f"range {start}-{end}: HTTP {r.status_code}, {len(r.content)} bytes")
                return r.content
            except requests.RequestException as e:
                last = e
                time.sleep(0.5 * 2 ** attempt)
        raise OSError(f"{self.uri.rsplit('/', 1)[-1]} bytes {start}-{end}: {last}")


class PageCache:
    def __init__(self, root: Path, filename: str, size: int, fetcher):
        if "/" in filename or filename.startswith("."):
            raise ValueError(f"bad file name {filename!r}")
        self.filename, self.size, self.fetcher = filename, int(size), fetcher
        self.dir = Path(root) / filename
        self.data = self.dir / "data.bin"
        self.map = self.dir / "pages.map"
        self.n_pages = -(-self.size // PAGE)
        self.fetched = 0            # bytes this object fetched from MAST
        self.job = None             # job id for GET /downloads (set by the caller)
        self.on_bytes = None        # callback(n) for each fetched run (a job's Progress.add_bytes)
        self.dir.mkdir(parents=True, exist_ok=True)
        with self._locked():
            if not self.data.exists():
                with open(self.data, "wb") as fh:
                    fh.truncate(self.size)           # sparse: no space until pages arrive
            if not self.map.exists():
                self._write_map(bytearray(self.n_pages))

    # --- internals ----------------------------------------------------------------------
    def _locked(self):
        class _Lock:
            def __enter__(s):
                s.fh = open(self.dir / ".lock", "a+")
                fcntl.flock(s.fh, fcntl.LOCK_EX)
                return s

            def __exit__(s, *exc):
                fcntl.flock(s.fh, fcntl.LOCK_UN)
                s.fh.close()
        return _Lock()

    def _read_map(self) -> bytearray:
        m = bytearray(self.map.read_bytes())
        if len(m) != self.n_pages:
            raise OSError(f"page map of {self.filename}: {len(m)} pages, expected {self.n_pages}")
        return m

    def _write_map(self, m: bytearray) -> None:
        tmp = self.map.with_name(f"pages.map.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_bytes(bytes(m))
        os.replace(tmp, self.map)

    def present(self) -> int:
        return sum(self._read_map())

    def ensure(self, ranges) -> None:
        """Make the pages of all (offset, length) ranges local; fetch each missing run once."""
        want = set()
        for off, n in ranges:
            if n <= 0:
                continue
            if off < 0 or off + n > self.size:
                raise ValueError(f"range {off}+{n} outside {self.filename} ({self.size} bytes)")
            want.update(range(off // PAGE, (off + n - 1) // PAGE + 1))
        if not want or all(self._read_map()[p] for p in want):
            return
        with self._locked():
            m = self._read_map()                       # again: another process may have fetched them
            missing = sorted(p for p in want if not m[p])
            runs, run = [], []
            for p in missing:
                if run and p != run[-1] + 1:
                    runs.append(run)
                    run = []
                run.append(p)
            if run:
                runs.append(run)
            from .diskguard import check as _disk_check

            _disk_check(self.dir,
                        sum(len(r) for r in runs) * PAGE)   # stop before the file system fills
            from . import transfers

            fd = os.open(self.data, os.O_WRONLY)
            transfers.begin(self.filename, "partial", sum(len(r) for r in runs) * PAGE, self.job)
            try:
                for run in runs:
                    start, end = run[0] * PAGE, min(self.size, (run[-1] + 1) * PAGE)
                    blob = self.fetcher(start, end)
                    if len(blob) != end - start:
                        raise OSError(f"{self.filename}: got {len(blob)} bytes for {start}-{end}")
                    os.pwrite(fd, blob, start)
                    self.fetched += len(blob)
                    transfers.add(self.filename, len(blob))
                    if self.on_bytes:
                        self.on_bytes(len(blob))
                    for p in run:
                        m[p] = 1
                    self._write_map(m)               # after each run: a crash keeps what arrived
            finally:
                os.close(fd)
                transfers.end(self.filename)

    def read(self, offset: int, length: int) -> bytes:
        length = max(0, min(length, self.size - offset))
        self.ensure([(offset, length)])
        with open(self.data, "rb") as fh:
            return os.pread(fh.fileno(), length, offset)

    def read_many(self, ranges) -> list[bytes]:
        ranges = [(o, max(0, min(n, self.size - o))) for o, n in ranges]
        self.ensure(ranges)
        with open(self.data, "rb") as fh:
            return [os.pread(fh.fileno(), n, o) for o, n in ranges]

    def complete(self, dest: Path) -> int:
        """Fetch the pages still missing, then move the whole file to dest. Returns the bytes fetched."""
        before = self.fetched
        self.ensure([(0, self.size)])
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._locked():
            if os.path.getsize(self.data) != self.size:
                raise OSError(f"{self.filename}: cached copy has the wrong size")
            os.replace(self.data, dest)
            for p in (self.map, self.dir / ".lock"):
                p.unlink(missing_ok=True)
        try:
            self.dir.rmdir()
        except OSError:
            pass
        return self.fetched - before


def cache_root(cfg) -> Path:
    return cfg.root / "mastpages"


def page_cache(cfg, filename: str, uri: str, size: int) -> PageCache:
    return PageCache(cache_root(cfg), filename, size, MastFetcher(uri))


def has_pages(cfg, filename: str) -> bool:
    return (cache_root(cfg) / filename / "pages.map").exists()


class _Fs:
    """The two calls of an fsspec filesystem that the partial-read engine uses."""

    def __init__(self, cache: PageCache):
        self._c = cache

    def cat_file(self, path, start=None, end=None, **kw):
        start = start or 0
        end = self._c.size if end is None else end
        return self._c.read(start, end - start)

    def cat_ranges(self, paths, starts, ends, **kw):
        return self._c.read_many([(s, e - s) for s, e in zip(starts, ends)])


class PagedFile(io.RawIOBase):
    """A seekable read-only file over a PageCache, for asdf.open. It carries .fs and .path,
    so the partial-read engine reads chunks as ranges (one fetch for many chunks)."""

    def __init__(self, cache: PageCache):
        super().__init__()
        self.cache, self._pos = cache, 0
        self.fs, self.path = _Fs(cache), cache.filename

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self._pos

    def seek(self, offset, whence=io.SEEK_SET):
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._pos, io.SEEK_END: self.cache.size}[whence]
        self._pos = max(0, base + offset)
        return self._pos

    def readinto(self, b) -> int:
        n = min(len(b), self.cache.size - self._pos)
        if n <= 0:
            return 0
        data = self.cache.read(self._pos, n)
        b[:n] = data
        self._pos += n
        return n
