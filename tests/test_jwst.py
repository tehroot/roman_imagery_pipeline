import math

import numpy as np
import pytest
from astropy.io import fits

from roman_pipeline import jwst
from roman_pipeline.profile_core import presets, psf_fwhm_arcsec, white_point_weights
from roman_pipeline.skybox import BoxRequest, tan_inverse_deg


def test_effective_filter():
    f = jwst.effective_filter
    assert f("jw01727-o099_t093_nircam_clear-f277w") == "F277W"
    assert f("jw01727-o099_t093_nircam_f444w-clear") == "F444W"
    assert f("jw02738-o001_t001_nircam_f405n-f444w") == "F405N"
    assert f("jw01180-o001_t001_nircam_f150w2-f162m") == "F162M"
    assert f("jw05893-o006_t006_miri_f1000w") == "F1000W"
    assert f("jw01189-o001_t001_nircam_f444w-grismr") is None
    assert f("jw01386-o001_t001_nircam_f444w-maskrnd") is None


def test_auto_filters():
    cover = {"F444W": 1.0, "F277W": 0.9, "F200W": 0.95, "F150W": 1.0, "F115W": 0.3, "F770W": 1.0, "F410M": 1.0}
    assert jwst.auto_filters(cover) == ("F444W", "F277W", "F150W")   # geometric-mean middle band
    assert jwst.auto_filters({"F770W": 1.0, "F1500W": 0.8}) == ("F770W",)
    assert jwst.auto_filters({}) == ()
    assert jwst.auto_filters({"F770W": 0.0}) == ()


def test_request_validation_jwst():
    r = BoxRequest(ra=150.1, dec=2.2, width_arcmin=2, height_arcmin=2, telescope="jwst").normalised()
    assert r.filters == ()                      # automatic
    r = BoxRequest(ra=150.1, dec=2.2, telescope="JWST", filters=("f444w", "F277W", "F150W"),
                   profile="core").normalised()
    assert r.profile["weights"]["F444W"] == r.profile["weights"]["F150W"] == 1.0
    with pytest.raises(ValueError):
        BoxRequest(ra=0, dec=0, telescope="jwst", filters=("F213", "F158", "F062")).normalised()
    with pytest.raises(ValueError):
        BoxRequest(ra=0, dec=0, filters=("F444W", "F158", "F062")).normalised()
    assert BoxRequest(ra=0, dec=0).normalised().filters == ("F213", "F158", "F062")


def test_profile_jwst_filters():
    assert psf_fwhm_arcsec("F444W") == 0.145
    # JWST bands: flat f_nu white point. Roman bands: NGC 1316 white point (unchanged).
    assert presets(["F444W", "F277W", "F150W"])["core"]["weights"] == {"F444W": 1.0, "F277W": 1.0, "F150W": 1.0}
    assert presets(["F213", "F158", "F062"])["core"]["weights"] == white_point_weights(["F213", "F158", "F062"])
    assert set(presets(["F444W", "F277W", "F150W"])) >= {"ratio", "core", "lens", "lsb", "detection"}
    with pytest.raises(ValueError):
        psf_fwhm_arcsec("F999X")


def _write_i2d(path, ra0=150.1, dec0=2.2, n=(300, 200), scale=0.031, rot_deg=30.0):
    """A JWST-like i2d: PRIMARY, SCI (rotated TAN), ERR, WHT. SCI value = 1000*y + x."""
    W, H = n
    a = math.radians(rot_deg)
    s = scale / 3600
    h = fits.Header()
    h["EXTNAME"] = "SCI"
    h["CTYPE1"], h["CTYPE2"] = "RA---TAN", "DEC--TAN"
    h["CRVAL1"], h["CRVAL2"] = ra0, dec0
    h["CRPIX1"], h["CRPIX2"] = W / 2 + 0.3, H / 2 - 0.7
    h["CD1_1"], h["CD1_2"] = -s * math.cos(a), s * math.sin(a)
    h["CD2_1"], h["CD2_2"] = s * math.sin(a), s * math.cos(a)
    h["BUNIT"] = "MJy/sr"
    yy, xx = np.mgrid[0:H, 0:W]
    sci = (1000.0 * yy + xx).astype(np.float32)
    fits.HDUList([fits.PrimaryHDU(), fits.ImageHDU(sci, h),
                  fits.ImageHDU(np.ones((H, W), np.float32), name="ERR"),
                  fits.ImageHDU(np.ones((H, W), np.float32), name="CON"),
                  fits.ImageHDU(np.where(xx < 20, 0.1, 1.0).astype(np.float32), name="WHT")]).writeto(path)
    return sci


def test_layout_and_cutout(tmp_path):
    p = tmp_path / "jw00001-o001_t001_nircam_clear-f200w_i2d.fits"
    sci = _write_i2d(p)
    rd = jwst.Reader(p.name, str(p))
    lay = jwst.read_layout(rd)
    assert (lay["W"], lay["H"]) == (300, 200) and lay["wht_off"]
    lay["wht_ref"] = jwst.wht_reference(rd, lay)
    assert lay["wht_ref"] == 1.0
    m, _ = jwst.read_cutout(rd, lay, 0, 40, 0, 10, 1)   # columns < 20 have 10 % weight: masked
    assert np.isnan(m[:, :20]).all() and np.array_equal(m[:, 20:], sci[0:10, 20:40])
    with fits.open(p) as hl:
        assert np.array_equal(np.frombuffer(rd.read(lay["sci_off"], 300 * 4), ">f4"), hl["SCI"].data[0])
    a, info = jwst.read_cutout(rd, lay, 40, 100, 20, 81, 1)
    assert np.array_equal(a, sci[20:81, 40:100])
    a, _ = jwst.read_cutout(rd, lay, 40, 100, 20, 81, 2)   # 61 rows: the last block is half NaN
    assert a.shape == (31, 30)
    assert math.isclose(float(a[0, 0]), float(sci[20:22, 40:42].mean()))
    assert math.isclose(float(a[-1, 0]), float(sci[80, 40:42].mean()))


def test_spec_cell_geometry(tmp_path):
    """The binned, cropped cell maps a sky position to the same SCI pixel as the FITS WCS."""
    from astropy.wcs import WCS

    p = tmp_path / "jw00001-o001_t001_nircam_clear-f200w_i2d.fits"
    _write_i2d(p)
    lay = jwst.read_layout(jwst.Reader(p.name, str(p)))
    cdelt, pc = jwst._tan_params(lay)
    b, x0, y0 = 4, 64, 32
    it = {"layout": lay, "b": b, "bounds": (x0, 300, y0, 200), "row": {"obs_id": "x"}, "cdelt": cdelt, "pc": pc}
    c = jwst.spec_cell(0, "F200W", it)
    with fits.open(p) as hl:
        w = WCS(hl["SCI"].header)
    ra, dec = w.pixel_to_world_values(150.0, 120.0)            # 0-based full-resolution pixel
    # Cell model (FITS TAN, as in the daemon): xi, eta = cdelt * PC @ (p - crpix0)
    from roman_pipeline.skybox import tan_project
    xi, eta = tan_project(np.array([ra]), np.array([dec]), *c["crval"])
    v = np.linalg.solve(np.array(c["pc"]) * c["cdelt"] * 60, np.array([xi[0], eta[0]]))
    px, py = v[0] + c["crpix0"][0], v[1] + c["crpix0"][1]
    # Binned pixel j covers full-res x0 + b*j .. x0 + b*j + b-1; centre x0 + b*j + (b-1)/2.
    assert math.isclose(x0 + b * px + (b - 1) / 2, 150.0, abs_tol=1e-6)
    assert math.isclose(y0 + b * py + (b - 1) / 2, 120.0, abs_tol=1e-6)


def test_choose_products_greedy():
    req = BoxRequest(ra=150.1, dec=2.2, width_arcmin=2, height_arcmin=2, telescope="jwst").normalised()

    def sq(ra, dec, half_arcmin):
        pts = [tan_inverse_deg(sx * half_arcmin / 60, sy * half_arcmin / 60, ra, dec)
               for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
        return np.array(pts)

    big = {"filename": "big", "t_exptime": 100.0, "_poly": sq(150.1, 2.2, 3)}
    deep_small = {"filename": "deep", "t_exptime": 5000.0, "_poly": sq(150.1, 2.2, 0.5)}
    inside_big = {"filename": "dup", "t_exptime": 50.0, "_poly": sq(150.1, 2.2, 2)}
    chosen, cov = jwst.choose_products(req, [big, deep_small, inside_big])
    assert [r["filename"] for r in chosen] == ["big", "deep"]   # shallowest first: the deepest wins on top
    assert cov == 1.0


def test_choose_products_small_field_in_large_box():
    """A MIRI-size field (about 1.2' x 1.9') off centre in a 30' box: found and chosen
    (the API log of 2026-12-09: coverage 0.0 on a 24 x 24 grid, export failed)."""
    req = BoxRequest(ra=206.76, dec=49.35, width_arcmin=29.7, height_arcmin=24.1, scale_arcsec=0.44,
                     telescope="jwst").normalised()
    pts = [tan_inverse_deg(x / 60, y / 60, 206.76, 49.35)
           for x, y in ((8.0, 3.0), (9.2, 3.0), (9.2, 4.9), (8.0, 4.9))]
    miri = {"filename": "miri", "t_exptime": 500.0, "_poly": np.array(pts)}
    chosen, cov = jwst.choose_products(req, [miri])
    assert [r["filename"] for r in chosen] == ["miri"] and 0.002 < cov < 0.005
    assert jwst.auto_filters({"F770W": cov}) == ("F770W",)
