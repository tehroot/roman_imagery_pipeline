import math
import xml.etree.ElementTree as ET

import numpy as np

from roman_pipeline.analysis import ab_mag
from roman_pipeline.imaging import bin_image, lupton_rgb, stretch, write_dzi
from roman_pipeline.manifest import Manifest
from roman_pipeline.mast import _suffix, dataset_row, product_url


def test_bin_image_ignores_nan():
    a = np.arange(16, dtype=np.float32).reshape(4, 4)
    a[0, 0] = np.nan
    b = bin_image(a, 2)
    assert b.shape == (2, 2)
    assert np.isclose(b[0, 0], np.mean([1, 4, 5]))


def test_stretch_range_and_nan():
    rng = np.random.default_rng(0)
    a = rng.normal(1.0, 0.1, (256, 256)).astype(np.float32)
    a[100, 100] = 50
    a[0, :10] = np.nan
    for m in ("asinh", "linear", "log"):
        x = stretch(a, m)
        assert x.dtype == np.float32
        assert np.all((x >= 0) & (x <= 1))
        assert np.all(x[0, :10] == 0)


def test_lupton_rgb_shape_and_range():
    rng = np.random.default_rng(1)
    chans = [rng.normal(0, 1, (64, 64)).astype(np.float32) for _ in range(3)]
    chans[0][32, 32] = 1000
    rgb = lupton_rgb(*chans)
    assert rgb.shape == (64, 64, 3)
    assert rgb.min() >= 0 and rgb.max() <= 1
    assert rgb[32, 32, 0] == rgb[32, 32].max()  # the bright pixel is red


def test_ab_mag_zero_point():
    # 3631 Jy = 0 AB. One pixel of 1 sr with 3631e-6 MJy/sr gives 3631 Jy.
    assert math.isclose(float(ab_mag(np.array([3631e-6]), 1.0)[0]), 0.0, abs_tol=1e-3)
    assert np.isnan(ab_mag(np.array([-1.0]), 1.0)[0])


def test_write_dzi_levels(tmp_path):
    img = (np.random.default_rng(2).random((300, 700)) * 255).astype(np.uint8)
    dzi = write_dzi(img, tmp_path, "t", tile=256)
    root = ET.parse(dzi).getroot()
    size = root[0].attrib
    assert size == {"Width": "700", "Height": "300"}
    files = tmp_path / "t_files"
    top = math.ceil(math.log2(700))
    assert sorted(int(p.name) for p in files.iterdir()) == list(range(top + 1))
    assert len(list((files / str(top)).iterdir())) == 3 * 2  # 700/256 -> 3, 300/256 -> 2
    assert len(list((files / "0").iterdir())) == 1


def test_manifest_roundtrip(tmp_path):
    man = Manifest(tmp_path / "m.sqlite")
    man.upsert_dataset({"name": "ds1", "category": "skycell", "program": 1060, "optical_element": "F158"})
    man.upsert_file({"filename": "a_coadd.asdf", "dataset": "ds1", "uri": "ds1/a_coadd.asdf",
                     "suffix": "coadd", "category": "3", "size": 10})
    man.mark_file("a_coadd.asdf", "done", "/x/a_coadd.asdf")
    # A new listing must not reset the status.
    man.upsert_file({"filename": "a_coadd.asdf", "dataset": "ds1", "uri": "ds1/a_coadd.asdf",
                     "suffix": "coadd", "category": "3", "size": 10})
    rows = man.files("f.suffix='coadd'")
    assert rows[0]["status"] == "done" and rows[0]["program"] == 1060
    man.record_stage("analyze", "a_coadd.asdf", None, "done", "h", 1.0, {})
    assert man.stage_done("analyze", "a_coadd.asdf")


def test_mast_helpers():
    assert _suffix("r01060_p_v01001001003001_048m38x31y55_f158_coadd.asdf") == "coadd"
    assert _suffix("r0106001001001003001_0001_wfi01_f158_cat.parquet") == "cat"
    assert product_url("a/b c.asdf").endswith("a%2Fb%20c.asdf")
    from astropy.table import Table

    t = Table(rows=[("r01060_p_v01001001003001_048m38x31y55_f158", "skycell", "1060", "F158")],
              names=("fileSetName", "dataset_category", "program", "optical_element"))
    row = dataset_row(t[0])
    assert row["skycell"] == "048m38x31y55" and row["program"] == 1060
    t2 = Table(rows=[("r0106001001001003001_0001_wfi01_f158", "detector", "1060", "F158", "WFI01")],
               names=("fileSetName", "dataset_category", "program", "optical_element", "detector"))
    row2 = dataset_row(t2[0])
    assert row2["visit_id"] == "0106001001001003001" and row2["exposure"] == "0001"
    assert row2["detector"] == "WFI01" and row2["skycell"] is None


def _square(x):
    if x == 3:
        raise ValueError("three")
    return x * x


def test_run_pool_recycles_workers_and_reports_errors():
    from roman_pipeline.pool import run_pool

    # 2 workers x 1 task each, 10 tasks: the pool must replace workers 4 times.
    out = {k: (r, e) for k, r, e in run_pool(_square, [(i, (i,)) for i in range(10)], 2, maxtasksperchild=1)}
    assert len(out) == 10
    assert out[4] == (16, None)
    assert out[3][0] is None and "ValueError: three" in out[3][1]


def test_lupton_rgb_u8_matches_full():
    from roman_pipeline.imaging import lupton_rgb_u8, sky_level, to_uint8

    rng = np.random.default_rng(3)
    chans = [rng.normal(1, 0.1, (300, 200)).astype(np.float32) for _ in range(3)]
    chans[1][150, 100] = 80
    stats = [sky_level(c) for c in chans]
    full = to_uint8(lupton_rgb(*chans, sky_stats=stats))
    strips = lupton_rgb_u8(*chans, rows=64)
    assert strips.dtype == np.uint8 and strips.shape == (300, 200, 3)
    assert np.array_equal(full, strips)


def test_bin_of_bin_equals_direct_bin_without_nan():
    rng = np.random.default_rng(5)
    a = rng.random((40, 40)).astype(np.float32)
    direct = bin_image(a, 8)
    via = bin_image(bin_image(a, 2), 4)
    assert np.allclose(direct, via, atol=1e-6)
