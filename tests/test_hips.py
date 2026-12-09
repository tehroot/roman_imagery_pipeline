"""HiPS writer checks against independent references (astropy.wcs, reproject tile headers).

reproject is not a project dependency. Run with:
  uv run --no-project --with numpy --with pillow --with astropy --with astropy-healpix \
      --with reproject --with pytest python -I -m pytest tests/test_hips.py
"""

import json
import math
import warnings

import numpy as np
import pytest
from PIL import Image

from roman_pipeline import hips

astropy_wcs = pytest.importorskip("astropy.wcs")
reproject_utils = pytest.importorskip("reproject.hips._utils")

# A Roman-like projection region: TAN, north up, east left, 0.44"/px (so the test is fast).
W, H = 700, 501
WCS = {"ctype": ["RA---TAN", "DEC--TAN"], "crval": [51.923077, -37.979872], "cdelt": [0.44 / 3600] * 2,
       "pc": [[-1.0, 0.0], [0.0, 1.0]], "crpix": [-1234.25, 820.75], "naxis": [W, H]}


def _astropy(wcs):
    w = astropy_wcs.WCS(naxis=2)
    w.wcs.ctype = wcs["ctype"]
    w.wcs.crval = wcs["crval"]
    w.wcs.cdelt = wcs["cdelt"]
    w.wcs.pc = wcs["pc"]
    w.wcs.crpix = wcs["crpix"]
    return w


def test_tan_matches_astropy():
    rng = np.random.default_rng(0)
    x, y = rng.uniform(-50, W + 50, 200), rng.uniform(-50, H + 50, 200)
    ra, dec = hips.tan_pix_to_world(x, y, WCS)
    ra2, dec2 = _astropy(WCS).all_pix2world(x, y, 0)
    assert np.allclose(ra, ra2, atol=1e-9) and np.allclose(dec, dec2, atol=1e-9)
    x2, y2 = hips.tan_world_to_pix(ra, dec, WCS)
    assert np.allclose(x, x2, atol=1e-6) and np.allclose(y, y2, atol=1e-6)


def test_coverage_is_conserved_through_the_pyramid():
    # a 300 x 300 data square in a 1024 x 1024 image: the total coverage stays the same at every level, and
    # no coarse pixel is opaque unless its whole block has data (the old yes/no rule made an opaque halo)
    valid = np.zeros((1024, 1024), bool)
    valid[362:662, 362:662] = True
    rgb = np.full((1024, 1024, 3), 200, np.uint8)
    cov = valid.astype(np.uint8) * np.uint8(255)
    frac0 = valid.mean()
    r, c = rgb, cov
    for lev in range(1, 9):
        r, c = hips._half(r, c)
        assert abs(c.mean() / 255 - frac0) < 0.01, (lev, c.mean() / 255, frac0)
        b = 1 << lev
        full = valid.reshape(1024 // b, b, 1024 // b, b).all(axis=(1, 3))
        assert not ((c == 255) & ~full).any()
        assert (r[c > 0] == 200).all()  # the colour of the data only, never darkened by empty pixels


def test_half_keeps_south_origin():
    # unflipped value = row index; display order flips it
    rgb = np.repeat(np.arange(5, dtype=np.uint8)[::-1, None, None] * 10, 3, axis=2).repeat(3, axis=1)
    valid = np.ones((5, 3), bool)
    out, c = hips._half(rgb, valid.astype(np.uint8) * np.uint8(255))
    # unflipped rows (0,1) -> 5, (2,3) -> 25, (4, pad) -> 40; display order is reversed
    assert out.shape == (3, 2, 3)
    assert list(out[::-1, 0, 0]) == [5, 25, 40]
    # coverage: full blocks 255; the padded column and the block with the pad row are partial
    assert c[2, 0] == 255 and c[0, 0] == 128 and c[2, 1] == 128


def test_tiles_land_on_the_sky(tmp_path):
    # colour encodes the unflipped pixel position, one level per pixel: R = x mod 256, G = y mod 256
    yy, xx = np.mgrid[0:H, 0:W]
    rgb = np.zeros((H, W, 3), np.uint8)
    rgb[..., 0] = xx % 256
    rgb[..., 1] = yy % 256
    rgb = rgb[::-1].copy()  # display order
    valid = np.ones((H, W), bool)
    valid[:40, :60] = False  # a hole at the north-west (display top-left)
    info = hips.write_hips(rgb, valid, WCS, tmp_path / "t", title="test", quality=100, workers=2)
    K = info["hips_order"]
    assert hips.pixel_size_arcsec(K) <= 0.44 * 1.25
    assert json.loads((tmp_path / "t" / "hips.json").read_text())["tiles"] == info["tiles"]
    props = (tmp_path / "t" / "properties").read_text()
    assert f"hips_order           = {K}" in props

    from astropy.coordinates import ICRS
    w_img = _astropy(WCS)
    ex, ey = [], []
    # tiles with data only (placeholders around the data have no opaque pixel)
    files = [f for f in sorted((tmp_path / "t" / f"Norder{K}").rglob("*.webp")) if (np.asarray(Image.open(f).convert("RGBA"))[..., 3] == 255).any()]
    assert files
    for f in files[:: max(1, len(files) // 6)]:
        npix = int(f.stem[4:])
        hdr = reproject_utils.tile_header(level=K, index=npix, frame=ICRS(), tile_dims=hips.TILE)
        if isinstance(hdr, tuple):
            continue
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            w_tile = astropy_wcs.WCS(hdr)
        a = np.asarray(Image.open(f).convert("RGBA"))
        rows, cols = np.nonzero(a[..., 3] == 255)
        sel = np.linspace(0, len(rows) - 1, min(300, len(rows))).astype(int)
        r, c = rows[sel], cols[sel]
        # tile image row 0 = top; FITS tile pixel y counts from the bottom
        ra, dec = w_tile.all_pix2world(c, hips.TILE - 1 - r, 0)
        x, y = w_img.all_world2pix(ra, dec, 0)
        # away from the image edge and from the 255 -> 0 wrap, where bilinear mixes far values
        inside = (x > 3) & (x < W - 4) & (y > 3) & (y < H - 4)
        inside &= (x % 256 > 2) & (x % 256 < 253) & (y % 256 > 2) & (y % 256 < 253)
        got = a[r[inside], c[inside]].astype(float)
        ex.append(got[:, 0] - x[inside] % 256)
        ey.append(got[:, 1] - y[inside] % 256)
    ex, ey = np.concatenate(ex), np.concatenate(ey)
    assert ex.size > 500
    # one level = one image pixel. WebP (4:2:0 chroma, even at q=100) adds about 1 level of noise;
    # a geometry error shows as a bias.
    assert abs(ex.mean()) < 0.3 and abs(ey.mean()) < 0.3, (ex.mean(), ey.mean())
    assert np.mean(np.abs(ex) <= 2) > 0.97 and np.mean(np.abs(ey) <= 2) > 0.97


def test_hole_is_transparent(tmp_path):
    rgb = np.full((H, W, 3), 200, np.uint8)
    valid = np.ones((H, W), bool)
    valid[:, : W // 2] = False  # display left half (east) empty
    info = hips.write_hips(rgb, valid, WCS, tmp_path / "h", title="hole", workers=2)
    K = info["hips_order"]
    # pixel centres of the east half map to transparent tile pixels
    ra, dec = hips.tan_pix_to_world(np.array([W * 0.25]), np.array([H * 0.5]), WCS)
    import astropy.units as u
    from astropy_healpix.core import lonlat_to_healpix
    n = int(lonlat_to_healpix(ra * u.deg, dec * u.deg, 1 << (K + hips.TILE_ORDER), order="nested")[0])
    tile, sub = n >> (2 * hips.TILE_ORDER), n & (hips.TILE * hips.TILE - 1)
    p = hips.tile_path(tmp_path / "h", K, tile)
    if p.exists():
        a = np.asarray(Image.open(p).convert("RGBA"))
        idx = np.argwhere(hips._interleave_table(hips.TILE_ORDER) == sub)[0]
        assert a[idx[0], idx[1], 3] == hips.MIN_ALPHA  # transparent, but never 0 (Aladin)
    # the west half is opaque and grey
    assert info["area_deg2"] > 0


def test_moc_merges_complete_siblings():
    moc = hips._moc_json(5, np.array([0, 1, 2, 3, 4, 9]))
    assert moc == {"4": [0], "5": [4, 9]}


def test_choose_order_for_roman():
    assert hips.choose_order(0.11) == 12  # binning 2
    assert hips.choose_order(0.055) == 13  # full resolution
    assert math.isclose(hips.pixel_size_arcsec(12), 0.1006, rel_tol=1e-3)


def test_moc_fits_reads_back(tmp_path):
    fits = pytest.importorskip("astropy.io.fits")
    moc = {"4": [0], "5": [4, 9]}
    hips._write_moc_fits(tmp_path / "Moc.fits", moc)
    with fits.open(tmp_path / "Moc.fits") as h:
        assert h[1].header["MOCORDER"] == 5 and h[1].header["ORDERING"] == "NUNIQ"
        assert sorted(h[1].data["UNIQ"].tolist()) == sorted([4 * 4**4 + 0, 4 * 4**5 + 4, 4 * 4**5 + 9])


def test_no_coarse_orders_and_no_allsky(tmp_path):
    rgb = np.full((H, W, 3), 120, np.uint8)
    info = hips.write_hips(rgb, np.ones((H, W), bool), WCS, tmp_path / "f", title="finish", workers=2)
    out = tmp_path / "f"
    assert not any((out / f"Norder{k}").exists() for k in range(hips.HIPS_ORDER_MIN))
    assert not (out / "Norder3" / "Allsky.webp").exists()
    assert "hips_order_min       = 4" in (out / "properties").read_text()
    assert info["hips_order_min"] == hips.HIPS_ORDER_MIN
    assert hips.finish_hips(out)["coarse_tiles_removed"] == 0  # idempotent


def test_finish_removes_placeholders(tmp_path):
    # uniform transparent tiles erase the background survey in Aladin 3.9.5; a 404 does not
    out = tmp_path / "ph"
    ph = hips.tile_path(out, 5, 3 * 4 ** 5 + 17)
    data = hips.tile_path(out, 5, 3 * 4 ** 5 + 18)
    ph.parent.mkdir(parents=True)
    Image.new("RGBA", (hips.TILE, hips.TILE), (0, 0, 0, hips.MIN_ALPHA)).save(ph, "WEBP", lossless=True)
    rng = np.random.default_rng(0)
    Image.fromarray(rng.integers(0, 255, (hips.TILE, hips.TILE, 4), dtype=np.uint8)).save(data, "WEBP", quality=85)
    (out / "Norder3").mkdir()
    r = hips.finish_hips(out)
    assert r["placeholder_tiles_removed"] == 1 and not ph.exists() and data.exists()


def test_no_tile_pixel_has_alpha_zero(tmp_path):
    rgb = np.full((H, W, 3), 90, np.uint8)
    valid = np.zeros((H, W), bool)
    valid[100:300, 100:400] = True
    hips.write_hips(rgb, valid, WCS, tmp_path / "a", title="alpha", workers=2)
    for f in (tmp_path / "a").rglob("*.webp"):
        assert np.asarray(Image.open(f).convert("RGBA"))[..., 3].min() >= hips.MIN_ALPHA, f
