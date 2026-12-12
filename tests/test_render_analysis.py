"""Phase 1 analysis of a render FITS (render_analysis.py, docs/analysis-design.md section 8)."""

import json
import math

import numpy as np
import pytest

from roman_pipeline import render_analysis as ra


def test_empty_apertures_measure_correlated_noise():
    """White noise smoothed with a known Gaussian: the empty-aperture sigma of the mean of a box equals
    the analytic value within 10 % (design section 8), while the pixel-RMS estimate is several times
    too small. Analytic: Var(box sum) = sigma0^2 * (s - 2 sigma_k / sqrt(pi))^2 for a normalised
    Gaussian of width sigma_k (the edge term of a box of side s), so sigma_mean = that root / s^2."""
    from scipy.ndimage import gaussian_filter

    rng = np.random.default_rng(1)
    img = gaussian_filter(rng.normal(0, 1.0, (1024, 1024)), 2.0, mode="wrap")
    valid = np.ones_like(img, bool)
    curve = ra.empty_aperture_noise(img, valid, [32], 2000, np.random.default_rng(2))
    got = curve[0]["sigma_mean"]
    s, sk = 32, 2.0
    assert got == pytest.approx((s - 2 * sk / math.sqrt(math.pi)) / s**2, rel=0.10)
    naive = img.std() / 32
    assert got / naive > 4
    assert ra.sigma_at(curve, 32 * 32) == pytest.approx(got)


def test_apertures_never_touch_invalid_pixels():
    img = np.zeros((200, 200))
    valid = np.ones_like(img, bool)
    img[:, 100:] = 1000.0
    valid[:, 95:] = False                    # the bright half (and a margin) is masked
    curve = ra.empty_aperture_noise(img, valid, [10], 500, np.random.default_rng(0))
    assert curve[0]["sigma_mean"] == 0.0 and curve[0]["n"] == 500
    part = ra.empty_aperture_noise(img, valid, [10], 500, np.random.default_rng(0), min_valid=0.5)
    assert part[0]["sigma_mean"] == 0.0               # partly valid apertures average their valid pixels only


def test_params_are_checked():
    p = ra.normalise_params({"nsigma": 2, "deblend": True, "aperture_arcsec": [10, 1]})
    assert p["nsigma"] == 2.0 and p["deblend"] is True and p["aperture_arcsec"] == [1.0, 10.0]
    for bad in ({"x": 1}, {"nsigma": 100}, {"deblend": "yes"}, {"aperture_arcsec": [0.1] * 9},
                {"white_mu": 29, "black_mu": 28}, {"nsigma": float("nan")}):
        with pytest.raises(ra.AnalysisError):
            ra.normalise_params(bad)
    assert ra.params_hash(ra.normalise_params({})) == ra.params_hash(ra.normalise_params({}))
    assert ra.params_hash(ra.normalise_params({"nsigma": 2})) != ra.params_hash(ra.normalise_params({}))


def test_mu_formula():
    assert float(ra.mu_ab(0.1956)) == pytest.approx(22.245, abs=0.002)        # design section 8
    assert math.isnan(float(ra.mu_ab(-1.0)))


def _render_fits(path, filters=("F146",), size=(256, 320), scale=0.055):
    from astropy.io import fits

    H, W = size
    rng = np.random.default_rng(3)
    hdus = [fits.PrimaryHDU()]
    yy, xx = np.mgrid[0:H, 0:W]
    for i, f in enumerate(filters):
        d = 0.2 + rng.normal(0, 0.005, (H, W))
        d += 0.5 * (i + 1) * np.exp(-((xx - 160) ** 2 + (yy - 120) ** 2) / (2 * 3.0 ** 2))   # a source
        d[:10, :20] = np.nan                                                                # no data
        h = fits.Header()
        h["CTYPE1"], h["CTYPE2"] = "RA---TAN", "DEC--TAN"
        h["CRVAL1"], h["CRVAL2"] = 69.2, -61.8
        h["CRPIX1"], h["CRPIX2"] = (W + 1) / 2, (H + 1) / 2
        h["CD1_1"], h["CD1_2"], h["CD2_1"], h["CD2_2"] = -scale / 3600, 0.0, 0.0, scale / 3600
        h["BUNIT"], h["EXTNAME"], h["RENDKEY"] = "MJy/sr", f, "abcdefabcdef0123"
        hdus.append(fits.ImageHDU(d.astype(np.float32), h))
    fits.HDUList(hdus).writeto(path)


def test_end_to_end_two_bands(tmp_path):
    from PIL import Image

    _render_fits(tmp_path / "r.fits", filters=("F158", "F213"))
    params = ra.normalise_params({"n_apertures": 300})
    res = ra.analyze_render_fits(tmp_path / "r.fits", {"key": "abcdefabcdef0123", "profile": {"psf_match": False}},
                                 params, tmp_path / "out")
    assert res["status"]["phase1"] == "ok" and set(res["bands"]) == {"F158", "F213"}
    b = res["bands"]["F158"]
    assert b["background"]["median"] == pytest.approx(0.2, abs=0.002)
    assert b["noise"]["pixel_rms"] == pytest.approx(0.005, rel=0.15)
    assert b["sources"]["n"] >= 1 and b["depth"]["point_5sigma"] > 20
    assert res["colours"]["pairs"][0]["colour"] == "F158-F213" and res["colours"]["psf_matched"] is False
    for f in ra.FILES:
        assert (tmp_path / "out" / f).exists()
    png = Image.open(tmp_path / "out" / "sb_map.png")
    assert png.size == (320, 256) and png.mode == "RGBA"
    assert png.getpixel((5, 255 - 5))[3] == 0                     # the NaN corner (FITS row 0..9) is transparent
    s = ra.summary(res, max_bytes=100)                              # too large: block maps dropped
    assert s["bands"]["F158"]["background"]["block_map"] is None
    assert json.loads((tmp_path / "out" / "result.json").read_text())["render"] == "abcdefabcdef0123"
