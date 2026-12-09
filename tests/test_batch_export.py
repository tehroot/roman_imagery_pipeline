import json
import math

import numpy as np
import pytest

from roman_pipeline import batch, export
from roman_pipeline.config import Config
from roman_pipeline.manifest import Manifest
from roman_pipeline.skybox import BoxRequest, output_wcs, tan_inverse_deg, tan_project


def _man(tmp_path):
    m = Manifest(tmp_path / "m.sqlite")
    poly = "POLYGON ICRS 50.268982694 -37.637614462 50.267112913 -37.561266912 50.170822988 -37.562694612 " \
           "50.172593177 -37.639046127"
    m.upsert_dataset({"name": "r0001_x", "category": "skycell", "program": 1060, "optical_element": "F158",
                      "skycell": "052m38x10y10", "ra": 50.22, "dec": -37.6, "s_region": poly})
    return m


def test_skycell_box_and_tiles(tmp_path):
    man = _man(tmp_path)
    b = batch.skycell_box(man, "052m38x10y10")
    assert abs(b["ra"] - 50.2199) < 0.01 and abs(b["dec"] + 37.6) < 0.01
    assert 4.4 < b["w"] < 4.8 and 4.4 < b["h"] < 4.8            # a skycell is about 4.6' on a side
    t = batch.build_tiles(man, {"skycells": ["052m38x10y10"], "profile": "core", "fetch": False})
    assert t[0][0] == "052m38x10y10" and t[0][1].scale_arcsec == 0.055 and t[0][1].profile["name"] == "core"
    t2 = batch.build_tiles(man, {"tiles": [{"ra": 50.2, "dec": -37.6, "w": 1, "h": 1}], "filters": "F213, F158,F062"})
    assert t2[0][1].filters == ("F213", "F158", "F062")
    assert BoxRequest(ra=0, dec=0, filters="f444w,F277W,F150W", telescope="jwst").normalised().filters == \
        ("F444W", "F277W", "F150W")
    with pytest.raises(ValueError, match="either tiles"):
        batch.build_tiles(man, {"tiles": [{"ra": 1, "dec": 2, "w": 1, "h": 1}], "skycells": ["x"]})
    with pytest.raises(ValueError, match="tile 1"):
        batch.build_tiles(man, {"tiles": [{"ra": 1, "dec": 2, "w": 1, "h": 1}, {"ra": 1, "dec": 2, "w": 900, "h": 1}]})
    with pytest.raises(ValueError, match="limit per batch"):
        batch.build_tiles(man, {"tiles": [{"ra": 1, "dec": 2, "w": 1, "h": 1}] * 401})
    with pytest.raises(ValueError, match="unknown skycell"):
        batch.build_tiles(man, {"skycells": ["nope"]})


def test_export_request_limits():
    (base, op), = export.ExportRequest(ra=50.6, dec=-37.2, width_arcmin=40, height_arcmin=40).layers()
    assert base.size_px == (43636, 43636) and op == 1.0 and base.profile["name"] == "core"
    with pytest.raises(ValueError, match="each side"):    # above MAX_EXPORT_SIDE
        export.ExportRequest(ra=50.6, dec=-37.2, width_arcmin=61, height_arcmin=10).layers()
    with pytest.raises(ValueError, match="png and fits"):
        export.ExportRequest(ra=50.6, dec=-37.2, width_arcmin=20, height_arcmin=20, formats=("png",)).layers()
    ls = export.ExportRequest(ra=150.1, dec=2.2, width_arcmin=4, height_arcmin=4,
                              overlay={"telescope": "jwst", "opacity": 0.5}).layers()
    assert [r.telescope for r, _ in ls] == ["roman", "jwst"] and ls[1][1] == 0.5
    with pytest.raises(ValueError, match="mix needs filters"):
        export.ExportRequest(ra=150.1, dec=2.2, width_arcmin=4, height_arcmin=4, telescope="mix").layers()
    mix = export.ExportRequest(ra=150.1, dec=2.2, width_arcmin=4, height_arcmin=4, telescope="mix",
                               filters=("F444W", "F158", "F062")).layers()[0][0]
    assert mix.profile["weights"] == {"F444W": 1.0, "F158": 1.0, "F062": 1.0}


def test_export_request_limit_value():
    with pytest.raises(ValueError, match="Gpx"):
        export.ExportRequest(ra=0, dec=0, width_arcmin=50, height_arcmin=50, scale_arcsec=0.055).layers()  # 2.97 Gpx


def test_block_grid_is_one_projection():
    """A block's output grid (centre pixel given in the block frame) equals the region grid shifted."""
    req = BoxRequest(ra=150.1, dec=2.2, width_arcmin=30, height_arcmin=20, scale_arcsec=0.055).normalised(
        max_side=export.MAX_EXPORT_SIDE)
    W, H = req.size_px
    x0, y0 = 20000, 4096
    out = export._out(req, x0, y0, 4096, 4096)
    s = out["scale"]
    for bx, by in ((0, 0), (4095, 4095), (100, 3000)):
        # the daemon: xi = -(x - cx) * s, eta = (y - cy) * s about (ra, dec)
        ra_b, dec_b = tan_inverse_deg(-(bx - out["cx"]) * s, (by - out["cy"]) * s, out["ra"], out["dec"])
        ra_r, dec_r = export._region_pixel_to_sky(req, bx + x0, by + y0)
        assert math.isclose(ra_b, ra_r, abs_tol=1e-12) and math.isclose(dec_b, dec_r, abs_tol=1e-12)
    sel = export._block_request(req, x0, y0, 4096, 4096)
    xi, eta = tan_project(np.array([sel.ra]), np.array([sel.dec]), req.ra, req.dec)
    assert math.isclose(-xi[0] * 60 / 0.055 + (W - 1) / 2, x0 + 2047.5, abs_tol=0.01)
    assert math.isclose(eta[0] * 60 / 0.055 + (H - 1) / 2, y0 + 2047.5, abs_tol=0.01)


def test_display_wcs_flip():
    req = BoxRequest(ra=10, dec=-30, width_arcmin=2, height_arcmin=1, scale_arcsec=0.1).normalised()
    w, d = output_wcs(req), export.display_wcs(req)
    W, H = req.size_px
    # FITS row y (1-based) = display row H + 1 - y: both centres meet at the same sky position.
    assert math.isclose(d["CRPIX2"], H + 1 - w["crpix"][1]) and d["CD2_2"] < 0 and d["CD1_1"] < 0


def test_downsample2():
    a = np.zeros((5, 4, 4), np.uint8)
    a[0:2, 0:2] = [10, 20, 30, 255]
    a[0, 0] = [12, 22, 34, 255]
    d = export._downsample2(a, strip=2)
    assert d.shape == (2, 2, 4) and list(d[0, 0]) == [11, 21, 31, 255] and list(d[1, 1]) == [0, 0, 0, 0]


def test_composite_grid_check(tmp_path):
    from PIL import Image

    cfg = Config(root=tmp_path)
    d = cfg.products_dir / "skybox"
    d.mkdir(parents=True)
    req = BoxRequest(ra=10, dec=-30, width_arcmin=1, height_arcmin=1, scale_arcsec=0.5).normalised()
    for k, col, a, wcs in (("aaa", (255, 0, 0), 255, output_wcs(req)), ("bbb", (0, 0, 255), 128, output_wcs(req)),
                           ("ccc", (0, 255, 0), 255, {**output_wcs(req), "crval": [10.001, -30]})):
        Image.new("RGBA", (120, 120), (*col, a)).save(d / f"{k}.png")
        (d / f"{k}.json").write_text(json.dumps({"png": f"{k}.png", "wcs": wcs, "request": {"filters": ["F158"]}}))
    r = export.composite_skybox(cfg, "aaa", "bbb", opacity=1.0)
    px = Image.open(d / r["png"]).getpixel((5, 5))
    assert abs(px[0] - 127) <= 1 and abs(px[2] - 128) <= 1 and px[3] == 255   # alpha 128/255 of blue over red
    with pytest.raises(ValueError, match="different grids"):
        export.composite_skybox(cfg, "aaa", "ccc")
    with pytest.raises(ValueError, match="unknown"):
        export.composite_skybox(cfg, "aaa", "../x")


def test_bin_cache_check_and_atomic_write(tmp_path):
    from roman_pipeline.gpu_imaging import atomic_write, cached_bin_meta
    from roman_pipeline.profile_core import resolve

    npy = tmp_path / "c.npy"
    atomic_write(npy, lambda fh: np.save(fh, np.zeros((8, 8), np.float16)))
    atomic_write(npy.with_suffix(".json"), lambda fh: fh.write(b'{"src_size": 1}'))
    assert cached_bin_meta(npy) == {"src_size": 1} and not list(tmp_path.glob("*.tmp"))
    npy.write_bytes(b"\0" * 64)                          # damaged entry (seen in the API log)
    assert cached_bin_meta(npy) is None
    npy.with_suffix(".json").write_text("")             # half-written JSON
    assert cached_bin_meta(npy) is None
    p = resolve("core", ["F770W"])                       # JWST export, one automatic filter
    assert resolve(p, ["F770W"])["mode"] == p["mode"]
    from roman_pipeline import profile_core as pc

    b = np.random.default_rng(0).normal(1, 0.1, (32, 32)).astype(np.float32)
    y, _ = pc.apply(np, [b], ["F770W"], p)                # one band in mode rgb: three equal channels
    assert y.shape == (32, 32, 3) and np.array_equal(y[..., 0], y[..., 2])
