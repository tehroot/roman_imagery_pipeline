"""Colour and stretch profiles: the one definition.

This module is the reference for every display product: skybox PNGs, GPU
mosaics, HiPS tiles, and the WebGL2 shader in the sky-map app (which must
use the same formulas; see docs/profiles.md). It has no dependency on the rest
of the package. Each function takes `xp` (numpy or cupy), so the same code
runs on the C240 CPU, in tests, and on the big-dumb A100s.

A profile is a dict (JSON):
  name          preset name or "custom"
  mode          "rgb" (Lupton colour), "gray" (inverse-variance band sum),
                or "chi" (chi detection image)
  weights       {filter: w} colour weights for "rgb"; missing filters get 1.
                The weights are normalised to mean 1 over the bands in use.
  black_sigma   black point per band at sky + black_sigma x sigma_band
  q, stretch_sigma        Lupton asinh parameters ("rgb")
  max_percentile  "rgb": optional; the Lupton brightness asinh(q I / s) / q at this
                percentile of the intensity I becomes 1. "gray"/"chi": the white level.
  softening_sigma, max_percentile   asinh stretch ("gray", "chi")
  smooth_px     Gaussian sigma in output pixels before the stretch ("gray")
  saturation    1 = unchanged; >1 more colour contrast ("rgb")
  gamma         1 = unchanged; output = y ** (1 / gamma)
  psf_match     true: convolve each band to the PSF of the reddest band in use
                (Gaussian kernels; done before the profile, on the server)

Band statistics (sky, sigma) come from the full box or mosaic. The colour
weights are fixed per profile, so one object has one colour in every box.
"""

from __future__ import annotations

import math

# Mean wavelength (um), Roman data handbook, WFI optical elements.
FILTER_WL = {"F062": 0.6340, "F087": 0.8719, "F106": 1.0595, "F129": 1.2936,
             "F146": 1.4724, "F158": 1.5791, "F184": 1.8418, "F213": 2.1255}
# JWST imaging filters: pivot wavelength (um), JDox filter tables (NIRCam, NIRISS, MIRI).
# The names do not collide with the Roman names (JWST names end in W, W2, M or N).
JWST_FILTER_WL = {
    "F070W": 0.704, "F090W": 0.902, "F115W": 1.154, "F140M": 1.405, "F150W": 1.501, "F150W2": 1.659,
    "F158M": 1.587, "F162M": 1.627, "F164N": 1.645, "F182M": 1.845, "F187N": 1.874, "F200W": 1.989,
    "F210M": 2.095, "F212N": 2.121, "F250M": 2.503, "F277W": 2.762, "F300M": 2.989, "F322W2": 3.232,
    "F323N": 3.237, "F335M": 3.362, "F356W": 3.568, "F360M": 3.624, "F380M": 3.828, "F405N": 4.052,
    "F410M": 4.082, "F430M": 4.281, "F444W": 4.408, "F460M": 4.630, "F466N": 4.654, "F470N": 4.708,
    "F480M": 4.874,
    "F560W": 5.635, "F770W": 7.639, "F1000W": 9.953, "F1130W": 11.309, "F1280W": 12.810,
    "F1500W": 15.064, "F1800W": 17.984, "F2100W": 20.795, "F2550W": 25.365}
FILTER_WL.update(JWST_FILTER_WL)

# JWST PSF core FWHM (arcsec), JDox PSF tables (model PSFs, not measured here). The
# i2d resample (0.031"/0.063"/0.11" px) widens the core a little; psf_match uses the
# values only for the kernel widths.
_PSF_JWST = {
    "F070W": 0.030, "F090W": 0.034, "F115W": 0.040, "F140M": 0.048, "F150W": 0.050, "F150W2": 0.046,
    "F158M": 0.053, "F162M": 0.055, "F164N": 0.056, "F182M": 0.062, "F187N": 0.064, "F200W": 0.066,
    "F210M": 0.071, "F212N": 0.072, "F250M": 0.084, "F277W": 0.091, "F300M": 0.100, "F322W2": 0.097,
    "F323N": 0.108, "F335M": 0.111, "F356W": 0.115, "F360M": 0.120, "F380M": 0.126, "F405N": 0.136,
    "F410M": 0.137, "F430M": 0.145, "F444W": 0.145, "F460M": 0.155, "F466N": 0.158, "F470N": 0.160,
    "F480M": 0.162,
    "F560W": 0.207, "F770W": 0.269, "F1000W": 0.328, "F1130W": 0.375, "F1280W": 0.420,
    "F1500W": 0.488, "F1800W": 0.591, "F2100W": 0.674, "F2550W": 0.803}

# Gaussian-core FWHM (arcsec) of point sources on L3 coadds (0.055"/px, pixfrac 1).
# Measured 2026-12-08 on program 1060 (48/62/78 stars): F062 0.158, F158 0.183,
# F213 0.212. Other filters: linear interpolation in wavelength (NOT measured).
_PSF_MEASURED = {"F062": 0.1582, "F158": 0.1833, "F213": 0.2118}


def psf_fwhm_arcsec(filt: str) -> float:
    if filt in _PSF_MEASURED:
        return _PSF_MEASURED[filt]
    if filt in _PSF_JWST:
        return _PSF_JWST[filt]
    if filt not in FILTER_WL:
        raise ValueError(f"unknown filter {filt!r}")
    pts = sorted((FILTER_WL[f], v) for f, v in _PSF_MEASURED.items())
    wl = FILTER_WL[filt]
    if wl <= pts[0][0]:
        return pts[0][1]
    if wl >= pts[-1][0]:
        return pts[-1][1]
    for (w0, v0), (w1, v1) in zip(pts, pts[1:]):
        if w0 <= wl <= w1:
            return v0 + (v1 - v0) * (wl - w0) / (w1 - w0)
    return pts[-1][1]


# White point: f_nu (MJy/sr) of the NGC 1316 light in program 1060 (median of the
# bright pixels, 2026-12-08). Weight = 1 / white point, so this light is neutral.
_WHITE_NGC1316 = {"F062": 0.3019, "F158": 0.8645, "F213": 0.7316}


def white_point_weights(filters: list[str], ref: dict | None = None) -> dict:
    ref = ref or _WHITE_NGC1316
    pts = sorted((math.log(FILTER_WL[f]), math.log(v)) for f, v in ref.items())
    out = {}
    for f in filters:
        if f in ref:
            out[f] = 1.0 / ref[f]
            continue
        x = math.log(FILTER_WL[f])  # interpolate log f_nu in log wavelength
        if x <= pts[0][0]:
            y = pts[0][1]
        elif x >= pts[-1][0]:
            y = pts[-1][1]
        else:
            for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                if x0 <= x <= x1:
                    y = y0 + (y1 - y0) * (x - x0) / (x1 - x0)
                    break
        out[f] = 1.0 / math.exp(y)
    return out


def presets(filters: list[str]) -> dict[str, dict]:
    # The NGC 1316 white point is defined for the Roman bands (0.6-2.1 um). JWST bands
    # (0.7-25 um) use a flat f_nu white point (AB colour 0 = neutral), as JWST
    # composites usually do: the NGC 1316 light extended to 4.4 um makes every
    # galaxy at z > 0.5 red.
    if any(f in JWST_FILTER_WL for f in filters):
        wp = {f: 1.0 for f in filters}
    else:
        wp = white_point_weights(filters)
    return {
        "ratio": {"name": "ratio", "mode": "rgb", "weights": {f: 1.0 for f in filters},
                  "black_sigma": 1.0, "q": 8.0, "stretch_sigma": 40.0, "saturation": 1.0, "gamma": 1.0,
                  "psf_match": False,
                  "doc": "Physical colour: f_nu ratios in MJy/sr, one common scale."},
        "lens": {"name": "lens", "mode": "rgb", "weights": wp, "black_sigma": 1.0, "q": 10.0,
                 "stretch_sigma": 30.0, "max_percentile": 99.95, "saturation": 1.6, "gamma": 1.0,
                 "psf_match": True,
                 "doc": "Fixed white point (old stars neutral), more colour contrast, PSF-matched: "
                        "blue arcs against red early-type lenses."},
        "core": {"name": "core", "mode": "rgb", "weights": wp, "black_sigma": 0.5, "q": 30.0,
                 "stretch_sigma": 20.0, "max_percentile": 99.995, "saturation": 1.0, "gamma": 1.0,
                 "psf_match": True,
                 "doc": "High dynamic range for bright cores, dust lanes, bars, nuclei."},
        "lsb": {"name": "lsb", "mode": "gray", "black_sigma": -0.5, "softening_sigma": 1.0,
                "max_percentile": 99.0, "smooth_px": 2.0, "gamma": 1.0, "psf_match": False,
                "doc": "Low surface brightness: inverse-variance sum of the bands, smoothed, deep stretch "
                       "(shells, streams, faint dwarfs, intracluster light)."},
        "detection": {"name": "detection", "mode": "chi", "black_sigma": 1.5, "softening_sigma": 1.0,
                      "max_percentile": 99.9, "gamma": 1.0, "psf_match": False,
                      "doc": "Chi detection image: sqrt(sum((b - sky)^2 / sigma^2)) over positive bands."},
    }


def resolve(profile: dict | str | None, filters: list[str]) -> dict:
    """A preset name, a full dict, or a dict with "base": <preset> and overrides."""
    ps = presets(filters)
    if profile is None:
        return ps["ratio"]
    if isinstance(profile, str):
        if profile not in ps:
            raise ValueError(f"unknown profile {profile!r}; presets: {', '.join(ps)}")
        return ps[profile]
    base = ps.get(profile.get("base", profile.get("name", "")), None)
    p = dict(base) if base else {"name": "custom", "mode": "rgb", "black_sigma": 1.0, "q": 8.0,
                                 "stretch_sigma": 40.0, "saturation": 1.0, "gamma": 1.0}
    p.update({k: v for k, v in profile.items() if k != "base"})
    p["name"] = profile.get("name", "custom")
    # Mode rgb with 1 filter gives a gray image (_rgb_channels). A resolved profile that
    # comes back (an export re-normalises its request) must resolve as the preset name did.
    if p["mode"] == "rgb" and len(filters) not in (1, 3):
        raise ValueError("mode rgb needs 1 or 3 filters")
    return p


# --- array functions (xp = numpy or cupy) -------------------------------------

def sky_stats(xp, a, n: int = 4_000_000, iters: int = 5) -> tuple[float, float]:
    v = a[xp.isfinite(a)]
    if v.size == 0:
        return 0.0, 1.0
    if v.size > n:
        v = v[xp.random.default_rng(0).integers(0, v.size, n)]
    v = v.astype(xp.float32)
    for _ in range(iters):
        med, sd = xp.median(v), xp.std(v)
        v = v[xp.abs(v - med) <= 3 * sd]
    return float(xp.median(v)), float(max(float(xp.std(v)), 1e-12))


def _gauss(xp, a, sigma_px: float):
    if xp.__name__ == "cupy":
        import cupyx.scipy.ndimage as ndi
    else:
        import scipy.ndimage as ndi
    fin = xp.isfinite(a)
    num = ndi.gaussian_filter(xp.where(fin, a, 0).astype(xp.float32), sigma_px, mode="constant", truncate=4.0)
    den = ndi.gaussian_filter(fin.astype(xp.float32), sigma_px, mode="constant", truncate=4.0)
    return xp.where(fin, num / xp.maximum(den, 1e-6), xp.nan).astype(xp.float32)


def psf_match(xp, bands: list, filters: list[str], scale_arcsec: float) -> tuple[list, dict]:
    """Convolve each band to the PSF of the reddest band (Gaussian approximation).

    Matches the core width only: wings and diffraction spikes differ by band
    and are not matched. Kernels below 0.2 output px are skipped.
    """
    target = max(psf_fwhm_arcsec(f) for f in filters)
    out, info = [], {"target_fwhm_arcsec": target, "kernels_px": {}}
    for b, f in zip(bands, filters):
        k = math.sqrt(max(target ** 2 - psf_fwhm_arcsec(f) ** 2, 0.0)) / 2.3548 / scale_arcsec
        info["kernels_px"][f] = round(k, 3)
        out.append(_gauss(xp, b, k) if k >= 0.2 else b)
    return out, info


def _norm_weights(p: dict, filters: list[str]) -> list[float]:
    w = [float(p.get("weights", {}).get(f, 1.0)) for f in filters]
    m = sum(w) / len(w)
    return [x / m for x in w]


def _fill_partial(xp, ch):
    fin = [xp.isfinite(c) for c in ch]
    anyf = fin[0] | fin[1] | fin[2]
    allf = fin[0] & fin[1] & fin[2]
    partial = anyf & ~allf
    ninf = -xp.inf
    m = xp.maximum(xp.maximum(xp.where(fin[0], ch[0], ninf), xp.where(fin[1], ch[1], ninf)),
                   xp.where(fin[2], ch[2], ninf))
    return [xp.nan_to_num(xp.where(partial & ~f, m, c), nan=0.0) for c, f in zip(ch, fin)]


def _rgb_channels(xp, bands, filters, p, stats):
    """Steps 1-4 of mode rgb: weighted, black-pointed, partial-filled channels.
    One band gives three equal channels: a gray image with the same black point and stretch."""
    if len(bands) == 1:
        bands, filters, stats = [bands[0]] * 3, [filters[0]] * 3, [stats[0]] * 3
    sig = [st[1] for st in stats]
    w = _norm_weights(p, filters)
    ref = sorted(sig)[len(sig) // 2]
    bs = float(p.get("black_sigma", 1.0))
    ch = [w[k] * (bands[k] - stats[k][0] - bs * sig[k]) / ref for k in range(3)]
    return _fill_partial(xp, ch), w


def rgb_ip(xp, samples: list, filters: list[str], p: dict, stats: list) -> float | None:
    """The normalisation intensity Ip (mode rgb, step 7) from band samples taken at the
    same pixels (1-D arrays). Used by the whole-image path and by the block path."""
    mp = p.get("max_percentile")
    if not mp:
        return None
    ch, _ = _rgb_channels(xp, samples, filters, p, stats)
    i = (ch[0] + ch[1] + ch[2]) / 3.0
    pos = i[i > 0]
    return float(xp.percentile(pos, float(mp))) if pos.size else 1.0


def rgb_block(xp, bands, filters, p, stats, ip: float | None):
    """Mode rgb, steps 1-11, with global stats and a global Ip: safe for blocks of rows."""
    ch, w = _rgb_channels(xp, bands, filters, p, stats)
    i = (ch[0] + ch[1] + ch[2]) / 3.0
    q, s = float(p.get("q", 8.0)), float(p.get("stretch_sigma", 40.0))
    i_safe = xp.where(i <= 0, 1e-12, i)
    f = xp.arcsinh(q * i_safe / s) / (q * i_safe)
    y = xp.stack([c * f for c in ch], axis=-1)
    y[i <= 0] = 0
    if ip is not None:
        y = y / max(math.asinh(q * ip / s) / q, 1e-12)
    mx = y.max(axis=-1, keepdims=True)
    y = xp.where(mx > 1, y / xp.maximum(mx, 1e-12), y)
    sat = float(p.get("saturation", 1.0))
    if sat != 1.0:
        lum = y.mean(axis=-1, keepdims=True)
        y = lum + sat * (y - lum)
    y = xp.clip(y, 0, 1)
    g = float(p.get("gamma", 1.0))
    if g != 1.0:
        y = y ** (1.0 / g)
    return y.astype(xp.float32)


def scalar_image(xp, bands, stats, p):
    """Mode gray (inverse-variance sum, optional smoothing) or chi; NaN = no data."""
    if p["mode"] == "gray":
        iv = [1.0 / (st[1] * st[1]) for st in stats]
        num = sum(xp.where(xp.isfinite(b), (b - st[0]) * k, 0.0) for b, st, k in zip(bands, stats, iv))
        den = sum(xp.where(xp.isfinite(b), k, 0.0) for b, k in zip(bands, iv))
        img = xp.where(den > 0, num / xp.maximum(den, 1e-30), xp.nan).astype(xp.float32)
        if float(p.get("smooth_px", 0)) > 0:
            img = _gauss(xp, img, float(p["smooth_px"]))
        return img
    if p["mode"] == "chi":
        terms = [xp.where(xp.isfinite(b), xp.maximum(b - st[0], 0) / st[1], xp.nan) for b, st in zip(bands, stats)]
        fin = sum(xp.isfinite(t).astype(xp.float32) for t in terms)
        img = xp.sqrt(sum(xp.nan_to_num(t * t, nan=0.0) for t in terms))
        return xp.where(fin > 0, img, xp.nan).astype(xp.float32)
    raise ValueError(p["mode"])


def scalar_params(xp, sample, p) -> dict:
    """lo, soft, hi for gray/chi from a 1-D sample of the scalar image (finite values)."""
    if p["mode"] == "gray":
        base, sg = sky_stats(xp, sample)
    else:
        base, sg = 0.0, 1.0
    hi = float(xp.percentile(sample, float(p.get("max_percentile", 99.5)))) if sample.size else 1.0
    lo = base + float(p.get("black_sigma", 0.0)) * sg
    return {"lo": lo, "soft": max(float(p.get("softening_sigma", 1.0)) * sg, 1e-12), "hi": hi, "sigma": sg}


def scalar_stretch(xp, img, prm: dict, p: dict):
    x = xp.arcsinh((img - prm["lo"]) / prm["soft"]) / math.asinh(max((prm["hi"] - prm["lo"]) / prm["soft"], 1e-6))
    x = xp.nan_to_num(xp.clip(x, 0, 1), nan=0.0)
    g = float(p.get("gamma", 1.0))
    if g != 1.0:
        x = x ** (1.0 / g)
    return x.astype(xp.float32)


def sample_indices(xp, n_pixels: int, n: int = 4_000_000):
    if n_pixels <= n:
        return xp.arange(n_pixels)
    return xp.random.default_rng(0).integers(0, n_pixels, n)


def apply(xp, bands: list, filters: list[str], p: dict, stats: list | None = None):
    """Whole image. bands: float arrays (H, W) in MJy/sr, NaN = no data, row 0 = south.
    Returns (rgb float32 (H, W, 3) in [0, 1], info). Gray and chi give 3 equal channels.
    The block functions above give the same result when they get the same global values.
    """
    stats = stats or [sky_stats(xp, b) for b in bands]
    info = {"profile": p.get("name"), "mode": p["mode"], "sky_stats": stats}
    if p["mode"] == "rgb":
        idx = sample_indices(xp, bands[0].size)
        ip = rgb_ip(xp, [b.ravel()[idx] for b in bands], filters, p, stats)
        y = rgb_block(xp, bands, filters, p, stats, ip)
        info["weights"] = dict(zip(filters, _norm_weights(p, filters)))
        if ip is not None:
            info["i_percentile"] = ip
        return y, info
    img = scalar_image(xp, bands, stats, p)
    v = img.ravel()
    v = v[xp.isfinite(v)]
    v = v[sample_indices(xp, v.size)]
    prm = scalar_params(xp, v, p)
    x = scalar_stretch(xp, img, prm, p)
    info.update(prm)
    return xp.stack([x, x, x], axis=-1), info


def to_u8(xp, y):
    return (xp.clip(y, 0, 1) * 255 + 0.5).astype(xp.uint8)


def profiles_view(filters: list[str]) -> dict:
    """The body of GET /profiles: the preset profiles for these filters (weights resolved), and the
    PSF FWHM per filter. Also published to the public site's static catalog (cloud/publish.py)."""
    ps = presets(filters)
    if len(filters) != 3:
        ps = {k: v for k, v in ps.items() if v["mode"] != "rgb"}
    return {"filters": filters, "presets": ps, "psf_fwhm_arcsec": {f: psf_fwhm_arcsec(f) for f in filters}}
