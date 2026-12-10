"""MAST page cache (mastpages.py) and partial render cells (partial.py), without network:
a local fetcher stands in for MAST and counts every byte it serves."""

import os
import random
import threading

import numpy as np
import pytest

from roman_pipeline import mastpages
from roman_pipeline.mastpages import PAGE, PageCache


class LocalFetcher:
    def __init__(self, path):
        self.path, self.bytes, self.calls = path, 0, 0
        self.lock = threading.Lock()

    def __call__(self, start, end):
        with open(self.path, "rb") as fh:
            blob = os.pread(fh.fileno(), end - start, start)
        with self.lock:
            self.bytes += len(blob)
            self.calls += 1
        return blob


@pytest.fixture
def blob(tmp_path):
    p = tmp_path / "src.bin"
    p.write_bytes(np.random.default_rng(0).integers(0, 256, int(5.5 * PAGE), dtype=np.uint8).tobytes())
    return p


def test_each_page_is_fetched_once(tmp_path, blob):
    src = blob.read_bytes()
    f = LocalFetcher(blob)
    c = PageCache(tmp_path / "cache", "x.asdf", len(src), f)
    assert c.read(10, 100) == src[10:110] and f.bytes == PAGE
    assert c.read(3 * PAGE - 10, 20) == src[3 * PAGE - 10:3 * PAGE + 10] and f.bytes == 3 * PAGE
    assert c.read(0, 50) == src[:50] and f.bytes == 3 * PAGE                   # already local
    assert c.read_many([(5 * PAGE, 100), (int(5.4 * PAGE), 10)]) == [src[5 * PAGE:5 * PAGE + 100],
                                                                       src[int(5.4 * PAGE):int(5.4 * PAGE) + 10]]
    assert f.bytes == 3 * PAGE + len(src) - 5 * PAGE                          # the short last page
    f2 = LocalFetcher(blob)                                                    # another process: same pages
    c2 = PageCache(tmp_path / "cache", "x.asdf", len(src), f2)
    assert c2.read(2 * PAGE, 10) == src[2 * PAGE:2 * PAGE + 10] and f2.bytes == 0
    with pytest.raises(ValueError, match="outside"):
        c.ensure([(len(src) - 5, 10)])


def test_parallel_readers_fetch_each_page_once(tmp_path, blob):
    src = blob.read_bytes()
    f = LocalFetcher(blob)
    caches = [PageCache(tmp_path / "cache", "y.asdf", len(src), f) for _ in range(8)]
    rng = random.Random(1)
    reads = [[(rng.randrange(0, len(src) - 3 * PAGE), rng.randrange(1, 3 * PAGE)) for _ in range(20)]
             for _ in caches]
    bad = []

    def run(c, rr):
        for o, n in rr:
            if c.read(o, n) != src[o:o + n]:
                bad.append((o, n))

    th = [threading.Thread(target=run, args=a) for a in zip(caches, reads)]
    [t.start() for t in th]
    [t.join() for t in th]
    pages = {p for rr in reads for o, n in rr for p in range(o // PAGE, (o + n - 1) // PAGE + 1)}
    expect = sum(min(len(src), (p + 1) * PAGE) - p * PAGE for p in pages)
    assert not bad and f.bytes == expect


def test_complete_fetches_only_the_rest(tmp_path, blob):
    src = blob.read_bytes()
    f = LocalFetcher(blob)
    c = PageCache(tmp_path / "cache", "z.asdf", len(src), f)
    c.read(PAGE, 10)
    dest = tmp_path / "archive" / "z.asdf"
    got = c.complete(dest)
    assert dest.read_bytes() == src and got == len(src) - PAGE and f.bytes == len(src)
    assert not (tmp_path / "cache" / "z.asdf").exists()
    assert not mastpages.has_pages(type("C", (), {"root": tmp_path})(), "z.asdf")


def synthetic_coadd(path, H=2000, W=5000):   # real width: 4 MiB lz4 chunks of about 210 rows
    import asdf

    rng = np.random.default_rng(2)
    data = rng.normal(0.2, 0.01, (H, W)).astype(np.float32)
    data[560:600, 300:360] = np.nan
    weight = np.full((H, W), 5.0, np.float32)
    weight[700:720, :] = 0.0                                                  # masked rows
    wcsinfo = {"ra_ref": 150.0, "dec_ref": 2.0, "x_ref": 500.0, "y_ref": 600.0,
               "pixel_scale_ref": 0.055 / 3600, "rotation_matrix": [[-1.0, 0.0], [0.0, 1.0]]}
    asdf.AsdfFile({"roman": {"meta": {"wcsinfo": wcsinfo}, "data": data, "weight": weight}}).write_to(
        path, all_array_compression="lz4")
    return data, weight, wcsinfo


def test_partial_cell_is_identical_to_the_local_cell(tmp_path, monkeypatch):
    from roman_pipeline import partial
    from roman_pipeline.config import Config
    from roman_pipeline.imaging import bin_image
    from roman_pipeline.skybox import TRIM_PX, BoxRequest, box_in_cell

    path = tmp_path / "r_coadd.asdf"
    data, weight, w = synthetic_coadd(path)
    fetchers = []

    def fake_cache(cfg, filename, uri, size):
        fetchers.append(LocalFetcher(path))
        return PageCache(tmp_path / "pages", filename, size, fetchers[-1])

    monkeypatch.setattr(mastpages, "page_cache", fake_cache)
    cfg = Config(root=tmp_path)
    size = path.stat().st_size
    row = {"filename": "r_coadd.asdf", "uri": "mast:ROMAN/x", "size": size}
    for scale, b in ((0.11, 2), (0.22, 4), (0.055, 1)):
        req = BoxRequest(ra=150.0, dec=2.0, width_arcmin=0.3, height_arcmin=0.25, scale_arcsec=scale).normalised()
        arr, spec, info = partial.load_remote_cell(cfg, row, b, req)
        # the local path: mask, bin the whole cell, crop with the same bounds (skybox.prepare_cells)
        full = data.copy()
        full[~np.isfinite(full) | (weight <= 0)] = np.nan
        binned = bin_image(full, b).astype(np.float16)
        crpix0 = [(w["x_ref"] - (b - 1) / 2) / b, (w["y_ref"] - (b - 1) / 2) / b]
        x0, x1, y0, y1 = box_in_cell(req, [150.0, 2.0], crpix0, w["pixel_scale_ref"] * b, w["rotation_matrix"],
                                     binned.shape)
        assert np.array_equal(arr, binned[y0:y1, x0:x1], equal_nan=True)
        h, wd = binned.shape
        tr = TRIM_PX / b
        assert spec["crpix0"] == [crpix0[0] - x0, crpix0[1] - y0]
        assert spec["core"] == [tr - x0, wd - 1 - tr - x0, tr - y0, h - 1 - tr - y0]
    assert fetchers[0].bytes < 0.6 * size            # first box: only part of the file travelled
    assert sum(f.bytes for f in fetchers[1:]) < 0.5 * size   # later boxes: mostly from the page cache


def test_prepare_cells_takes_remote_cells(tmp_path, monkeypatch):
    """The skybox path (prepare_cells) with a remote coadd: one spec cell, the same pixels as
    partial.load_remote_cell, and the partial-read statistics on the progress object."""
    from roman_pipeline import partial
    from roman_pipeline.config import Config
    from roman_pipeline.skybox import BoxRequest, Progress, prepare_cells

    path = tmp_path / "r_coadd.asdf"
    synthetic_coadd(path)
    monkeypatch.setattr(mastpages, "page_cache",
                        lambda cfg, fn, uri, size: PageCache(tmp_path / "pages", fn, size, LocalFetcher(path)))
    cfg = Config(root=tmp_path)
    (tmp_path / "tmp").mkdir()
    row = {"filename": "r_coadd.asdf", "uri": "mast:ROMAN/x", "size": path.stat().st_size, "skycell": "000p00x00y00",
           "local_path": None, "remote": True}
    req = BoxRequest(ra=150.0, dec=2.0, width_arcmin=0.3, height_arcmin=0.25, scale_arcsec=0.11).normalised()
    prog = Progress()
    arrays, cells = prepare_cells(cfg, {"F158": [row]}, 2, prog, req)
    arr, spec, _ = partial.load_remote_cell(cfg, row, 2, req)
    assert len(cells) == 1 and cells[0]["filter"] == "F158" and cells[0]["name"] == "000p00x00y00"
    assert np.array_equal(arrays["cell_0"], arr, equal_nan=True) and cells[0]["crpix0"] == spec["crpix0"]
    assert prog.partial["files"] == 1 and 0 < prog.partial["mast_bytes"] < prog.partial["file_bytes"]
