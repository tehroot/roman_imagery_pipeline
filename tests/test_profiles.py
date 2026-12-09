import math

import numpy as np
import pytest

from roman_pipeline import profile_core as pc

F3 = ["F213", "F158", "F062"]


def _field(seed=0, shape=(200, 200), sig=(0.035, 0.015, 0.006), sky=(1.14, 0.21, 0.12)):
    rng = np.random.default_rng(seed)
    return [(rng.normal(s, n, shape)).astype(np.float32) for s, n in zip(sky, sig)]


def test_presets_resolve_and_override():
    for name in ("ratio", "lens", "core", "lsb", "detection"):
        p = pc.resolve(name, F3)
        assert p["name"] == name
    p = pc.resolve({"base": "lens", "saturation": 2.0}, F3)
    assert p["mode"] == "rgb" and p["saturation"] == 2.0 and p["psf_match"] is True
    with pytest.raises(ValueError):
        pc.resolve("nope", F3)
    with pytest.raises(ValueError):
        pc.resolve({"base": "ratio"}, ["F158", "F062"])  # rgb needs 1 or 3 filters


def test_white_point_makes_reference_light_neutral():
    bands = _field()
    ref = {"F213": 0.7316, "F158": 0.8645, "F062": 0.3019}
    for k, f in enumerate(F3):  # add a large patch with the NGC 1316 colour
        bands[k][50:150, 50:150] += 40 * ref[f]
    y, info = pc.apply(np, bands, F3, pc.resolve("core", F3))
    patch = y[80:120, 80:120].reshape(-1, 3).mean(0)
    assert np.ptp(patch) / patch.mean() < 0.05  # neutral within 5 %
    y2, _ = pc.apply(np, bands, F3, pc.resolve("ratio", F3))
    patch2 = y2[80:120, 80:120].reshape(-1, 3).mean(0)
    assert patch2[1] > patch2[2] * 1.5  # ratio profile: F158 (green) >> F062 (blue)


def test_rgb_range_and_partial_pixels():
    bands = _field()
    bands[0][10, 10] = 100.0
    bands[1][10, 10] = np.nan  # saturated in one band only
    y, _ = pc.apply(np, bands, F3, pc.resolve("ratio", F3))
    assert y.shape == (200, 200, 3) and y.min() >= 0 and y.max() <= 1
    assert y[10, 10, 1] == y[10, 10].max()  # missing band filled with the brightest band


def test_gray_and_chi_modes():
    bands = _field()
    for b in bands:
        b[90:110, 90:110] += 0.5
    for name in ("lsb", "detection"):
        y, info = pc.apply(np, bands, F3, pc.resolve(name, F3))
        assert y.shape == (200, 200, 3) and np.allclose(y[..., 0], y[..., 2])
        assert y[100, 100, 0] > y[20, 20, 0]


def test_psf_match_widths():
    scale = 0.055
    yy, xx = np.mgrid[:81, :81]

    def star(fwhm):
        s = fwhm / 2.3548 / scale
        return np.exp(-((xx - 40) ** 2 + (yy - 40) ** 2) / (2 * s * s)).astype(np.float32)

    bands = [star(pc.psf_fwhm_arcsec(f)) for f in F3]
    out, info = pc.psf_match(np, bands, F3, scale)

    def width(a):
        prof = a[40] / a[40].max()
        return np.sum(prof > 0.5) * scale  # crude FWHM

    target = pc.psf_fwhm_arcsec("F213")
    for a in out:
        assert abs(width(a) - target) <= 2 * scale
    assert info["kernels_px"]["F213"] == 0.0


def test_psf_interpolation():
    assert pc.psf_fwhm_arcsec("F062") == pytest.approx(0.1582)
    v = pc.psf_fwhm_arcsec("F106")
    assert 0.1582 < v < 0.1833
    assert pc.psf_fwhm_arcsec("F087") > 0.1582
    w = pc.white_point_weights(["F213", "F106", "F062"])
    assert w["F062"] > w["F106"] > w["F213"] * 0.5 and math.isfinite(w["F106"])


def test_rgb_normalisation_brightens_core_preset():
    bands = _field()
    ref = {"F213": 0.7316, "F158": 0.8645, "F062": 0.3019}
    yy, xx = np.mgrid[:200, :200]
    blob = 200 * np.exp(-((xx - 100) ** 2 + (yy - 100) ** 2) / (2 * 15 ** 2))
    for k, f in enumerate(F3):
        bands[k] += (blob * ref[f]).astype(np.float32)
    y, info = pc.apply(np, bands, F3, pc.resolve("core", F3))
    assert y[100, 100].max() > 0.9  # the bright core reaches full brightness
    assert y[100, 100].max() <= 1.0 and "i_percentile" in info


def test_block_path_equals_whole_image():
    bands = _field(seed=3, shape=(256, 128))
    ref = {"F213": 0.7316, "F158": 0.8645, "F062": 0.3019}
    yy, xx = np.mgrid[:256, :128]
    blob = 80 * np.exp(-((xx - 64) ** 2 + (yy - 128) ** 2) / (2 * 20 ** 2))
    for k, f in enumerate(F3):
        bands[k] += (blob * ref[f]).astype(np.float32)
    for name in ("core", "ratio"):
        p = pc.resolve(name, F3)
        stats = [pc.sky_stats(np, b) for b in bands]
        whole, info = pc.apply(np, bands, F3, p, stats)
        ip = info.get("i_percentile")
        top = pc.rgb_block(np, [b[:128] for b in bands], F3, p, stats, ip)
        bot = pc.rgb_block(np, [b[128:] for b in bands], F3, p, stats, ip)
        assert np.allclose(np.concatenate([top, bot]), whole)
    p = pc.resolve("detection", F3)
    stats = [pc.sky_stats(np, b) for b in bands]
    whole, info = pc.apply(np, bands, F3, p, stats)
    prm = {k: info[k] for k in ("lo", "soft", "hi", "sigma")}
    part = pc.scalar_stretch(np, pc.scalar_image(np, [b[:100] for b in bands], stats, p), prm, p)
    assert np.allclose(part, whole[:100, :, 0])
