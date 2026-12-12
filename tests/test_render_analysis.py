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
    for f in ra.FILES:                                   # run_analysis makes the figure
        assert (tmp_path / "out" / f).exists() or f == "sb_figure.png"
    png = Image.open(tmp_path / "out" / "sb_map.png")
    assert png.size == (320, 256) and png.mode == "RGBA"
    assert png.getpixel((5, 255 - 5))[3] == 0                     # the NaN corner (FITS row 0..9) is transparent
    s = ra.summary(res, max_bytes=100)                              # too large: block maps dropped
    assert s["bands"]["F158"]["background"]["block_map"] is None
    assert json.loads((tmp_path / "out" / "result.json").read_text())["render"] == "abcdefabcdef0123"


# --- phase 2: regions ---------------------------------------------------------------------------------

WCS_2716 = {"crval": [69.22535535213211, -61.813155555555554], "crpix": [640.5, 384.5],
            "cdelt": [1.5277777777777777e-05, 1.5277777777777777e-05], "pc": [[-1.0, 0.0], [0.0, 1.0]],
            "naxis": [1280, 768]}
RIDGE = [[69.242820, -61.811291], [69.234411, -61.811291], [69.234411, -61.811750], [69.242820, -61.811749]]
WEST = [[69.223415, -61.811292], [69.215006, -61.811291], [69.215006, -61.811750], [69.223415, -61.811750]]


def test_sky_to_pixel_equals_astropy():
    from astropy.wcs import WCS

    from roman_pipeline.cloud.regions import sky_to_pixel

    w = WCS(naxis=2)
    w.wcs.ctype = ["RA---TAN", "DEC--TAN"]; w.wcs.crval = WCS_2716["crval"]; w.wcs.crpix = WCS_2716["crpix"]
    w.wcs.cdelt = WCS_2716["cdelt"]; w.wcs.pc = WCS_2716["pc"]
    for lon, lat in RIDGE + WEST:
        x, y = sky_to_pixel(lon, lat, WCS_2716)
        ax, ay = w.all_world2pix([[lon, lat]], 0)[0]
        assert x == pytest.approx(ax, abs=1e-6) and y == pytest.approx(ay, abs=1e-6)


def test_region_checks():
    from roman_pipeline.cloud.regions import RegionError, normalise_regions

    good = [{"name": "stream_ridge", "poly": RIDGE, "control": "west"}, {"name": "west", "poly": WEST}]
    out = normalise_regions(good, WCS_2716, WCS_2716["naxis"])
    assert out[0]["mask_sources"] is True and out[1]["control"] is None
    from roman_pipeline.cloud.analysis_params import full_hash
    p = ra.normalise_params({})
    reordered = [{"poly": RIDGE, "control": "west", "name": "stream_ridge", "mask_sources": True},
                 {"control": None, "name": "west", "poly": WEST}]
    assert full_hash(p, normalise_regions(reordered)) == full_hash(p, normalise_regions(good))   # key order free
    bad = [
        ([{"name": "a!", "poly": RIDGE}], "a!"),
        ([{"name": "a", "poly": RIDGE}, {"name": "a", "poly": WEST}], "a"),
        ([{"name": "a", "poly": RIDGE, "control": "a"}], "a"),
        ([{"name": "a", "poly": RIDGE, "control": "nope"}], "a"),
        ([{"name": "far", "poly": [[10, 10], [10.01, 10], [10.01, 10.01], [10, 10.01]]}], "far"),
        ([{"name": "bow", "poly": [RIDGE[0], RIDGE[2], RIDGE[1], RIDGE[3]]}], "bow"),
        ([{"name": "tiny", "poly": [[69.2300, -61.8130], [69.23005, -61.8130], [69.23005, -61.81302]]}], "tiny"),
        ([{"name": f"r{i}", "poly": RIDGE} for i in range(51)], "r50"),
    ]
    for regions, name in bad:
        with pytest.raises(RegionError) as e:
            normalise_regions(regions, WCS_2716, WCS_2716["naxis"])
        assert e.value.region == name, (name, str(e.value))


def test_regions_recover_a_faint_stripe(tmp_path):
    """Correlated noise plus a flat stripe of known intensity: the stripe region's excess is recovered
    within its error, the control is consistent with zero, ridge minus control is significant, and a
    small image uses the plane as its large-scale model."""
    from astropy.io import fits
    from scipy.ndimage import gaussian_filter

    H, W, sky, amp = 300, 360, 0.2, 0.004
    rng = np.random.default_rng(5)
    d = sky + gaussian_filter(rng.normal(0, 0.01, (H, W)), 1.5)
    d[140:160, 60:300] += amp                                       # a faint stripe, 20 x 240 px
    h = fits.Header()
    for k, v in (("CTYPE1", "RA---TAN"), ("CTYPE2", "DEC--TAN"), ("CRVAL1", 69.2), ("CRVAL2", -61.8),
                 ("CRPIX1", (W + 1) / 2), ("CRPIX2", (H + 1) / 2), ("CD1_1", -0.055 / 3600), ("CD1_2", 0.0),
                 ("CD2_1", 0.0), ("CD2_2", 0.055 / 3600), ("BUNIT", "MJy/sr"), ("EXTNAME", "F146")):
        h[k] = v
    fits.HDUList([fits.PrimaryHDU(), fits.ImageHDU(d.astype(np.float32), h)]).writeto(tmp_path / "k.fits")
    wcs = {"crval": [69.2, -61.8], "crpix": [(W + 1) / 2, (H + 1) / 2], "cdelt": [0.055 / 3600, 0.055 / 3600],
           "pc": [[-1.0, 0.0], [0.0, 1.0]], "naxis": [W, H]}
    from astropy.wcs import WCS as AW
    aw = AW(h)

    def box(x0, x1, y0, y1):
        return [list(map(float, aw.all_pix2world([[x, y]], 0)[0])) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]

    from roman_pipeline.cloud.regions import normalise_regions
    regions = normalise_regions([{"name": "stripe", "poly": box(80, 280, 143, 157), "control": "ctl"},
                                 {"name": "ctl", "poly": box(80, 280, 60, 74)}], wcs, wcs["naxis"])
    params = ra.normalise_params({"n_apertures": 400, "nsigma": 3.0})
    (tmp_path / "skybox").mkdir()
    (tmp_path / "k.fits").rename(tmp_path / "skybox" / "k.fits")
    res, out, cached = ra.run_analysis(tmp_path, "k", {"key": "k", "wcs": wcs}, params, regions)
    assert res["status"]["phase2"] == "ok" and not cached
    from roman_pipeline.cloud.analysis_params import full_hash
    assert res["analysis_id"] == f"k/{full_hash(params, regions)}" == f"k/{out.name}"
    assert json.loads((out / "result.json").read_text())["analysis_id"] == res["analysis_id"]
    s, c = (next(r for r in res["regions"] if r["name"] == n)["bands"]["F146"] for n in ("stripe", "ctl"))
    assert s["excess"] == pytest.approx(amp, abs=2 * s["error"]) and s["snr"] > 3
    assert abs(c["snr"]) < 3
    assert s["minus_control"]["value"] / s["minus_control"]["error"] > 3
    assert s["large_model"] == "plane" and s["background_systematic"] >= 0 and s["mu"] is not None
    res2, out2, cached2 = ra.run_analysis(tmp_path, "k", {"key": "k", "wcs": wcs}, params, regions)
    assert cached2 and out2 == out and (out / "segm.fits").exists()
    # The export figure: made with the result, listed in its files; a stored result without it gets it
    # on demand (no new analysis).
    from PIL import Image

    fig = out / "sb_figure.png"
    assert fig.exists() and "sb_figure.png" in res["files"]
    w, h = Image.open(fig).size
    assert w > 1000 and h > 600
    fig.unlink()
    res3, _, cached3 = ra.run_analysis(tmp_path, "k", {"key": "k", "wcs": wcs}, params, regions)
    assert cached3 and fig.exists() and "sb_figure.png" in res3["files"]
    assert (tmp_path / "analysis" / "k" / ra.params_hash(params) / "sb_figure.png").exists() is False  # phase-1 dir: not asked
    r1, d1, _ = ra.run_analysis(tmp_path, "k", {"key": "k", "wcs": wcs}, params, [])
    assert (d1 / "sb_figure.png").exists() and d1 != out
    assert r1["analysis_id"] == f"k/{ra.params_hash(params)}"          # phase 1: its own id
    old = json.loads((d1 / "result.json").read_text())
    old.pop("analysis_id")
    (d1 / "result.json").write_text(json.dumps(old))                     # a result from before the field
    r1b, _, c1b = ra.run_analysis(tmp_path, "k", {"key": "k", "wcs": wcs}, params, [])
    assert c1b and r1b["analysis_id"] == r1["analysis_id"]
    assert json.loads((d1 / "result.json").read_text())["analysis_id"] == r1["analysis_id"]
