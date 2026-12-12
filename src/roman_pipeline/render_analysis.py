"""Phase 1 analysis of a render FITS (docs/analysis-design.md; owner go 2026-12-11).

Input: <key>.fits from skybox.render_fits (float32 science planes, MJy/sr, one image HDU per filter,
row 0 = south, NaN where there is no data, header RENDKEY). CPU only (owner decision).

Per band: background (masked median, 64 px block map), noise from random empty square apertures
(summed-area tables; correlated noise included), depth from the same apertures, a source catalog
(photutils, detection on the sum of the bands), a surface-brightness map PNG on the render's pixel
grid, and colours for renders with more than one filter. Numbers, not verdicts: every value with an
error names its method; a failed step says "failed: ...".

Outputs in out_dir: result.json, sb_map.png, sources.ecsv, segm.fits.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np

from .cloud.analysis_params import (ANALYSIS_VERSION, DEFAULTS, FILES, LIMITS, AnalysisError,  # noqa: F401
                                    normalise_params, params_hash)

AB_SB_ZP = 20.472             # mu = 20.472 - 2.5 log10(I [MJy/sr])  (AB mag/arcsec2)
CONTOUR_COLOURS = ["#d62728", "#ff7f0e", "#2ca02c", "#1f77b4", "#9467bd", "#8c564b"]

def mu_ab(i_mjy_sr):
    """AB mag/arcsec2 of an intensity in MJy/sr (NaN where not positive)."""
    i = np.asarray(i_mjy_sr, float)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(i > 0, AB_SB_ZP - 2.5 * np.log10(i), np.nan)


def ab_mag_sum(sum_mjy_sr, pix_sr: float):
    """AB magnitude of a sum of MJy/sr pixel values over pixels of pix_sr each."""
    f_jy = np.asarray(sum_mjy_sr, float) * pix_sr * 1e6
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(f_jy > 0, -2.5 * np.log10(f_jy / 3631.0), np.nan)


def _robust_sigma(x: np.ndarray) -> float:
    x = x[np.isfinite(x)]
    if x.size < 10:
        return float("nan")
    return float(1.4826 * np.median(np.abs(x - np.median(x))))


def empty_aperture_noise(data: np.ndarray, valid: np.ndarray, sides: list[int], n: int,
                         rng: np.random.Generator, min_valid: float = 1.0) -> list[dict]:
    """Scatter of the means (over their valid pixels) of random square apertures with at least
    min_valid of their pixels valid. Summed-area tables of the values and of the valid count make
    each aperture O(1). min_valid = 1 biases large apertures toward the cleanest sky (measured on
    render 2716747e3c5ccceb: sigma at 88 px 4.3e-4 with 1.0, 1.06e-3 with 0.75), so the default
    in the analysis is 0.8."""
    H, W = data.shape
    v = np.where(valid, data, 0.0).astype(np.float64)
    S = np.zeros((H + 1, W + 1)); S[1:, 1:] = v.cumsum(0).cumsum(1)
    C = np.zeros((H + 1, W + 1)); C[1:, 1:] = valid.astype(np.int64).cumsum(0).cumsum(1)
    out = []
    for s in sides:
        if s >= min(H, W):
            continue
        means, tries = [], 0
        while len(means) < n and tries < 60 * n:
            k = min(4 * n, 200000)
            y = rng.integers(0, H - s + 1, k); x = rng.integers(0, W - s + 1, k)
            cnt = C[y + s, x + s] - C[y, x + s] - C[y + s, x] + C[y, x]
            ok = cnt >= max(1, math.ceil(min_valid * s * s))
            tot = S[y + s, x + s] - S[y, x + s] - S[y + s, x] + S[y, x]
            means.extend((tot[ok] / cnt[ok]).tolist())
            tries += k
        m = np.asarray(means[:n])
        if m.size >= 50:
            out.append({"side_px": s, "area_px": s * s, "sigma_mean": _robust_sigma(m), "std_mean": float(m.std()),
                        "n": int(m.size), "min_valid": min_valid})
    return out


def sigma_at(curve: list[dict], area_px: float) -> float:
    """The empty-aperture sigma of the mean at an area (log-log interpolation; ends extrapolated
    with the white-noise slope)."""
    if not curve:
        return float("nan")
    a = np.array([c["area_px"] for c in curve], float)
    s = np.array([c["sigma_mean"] for c in curve], float)
    good = np.isfinite(s) & (s > 0)
    a, s = a[good], s[good]
    if a.size == 0:
        return float("nan")
    if area_px <= a[0]:
        return float(s[0] * math.sqrt(a[0] / area_px))
    if area_px >= a[-1]:
        return float(s[-1] * math.sqrt(a[-1] / area_px))
    return float(np.exp(np.interp(math.log(area_px), np.log(a), np.log(s))))


def _block_map(data: np.ndarray, valid: np.ndarray, ref: float, b: int) -> tuple[list, list]:
    H, W = data.shape
    rows = []
    vals = []
    for y0 in range(0, H, b):
        row = []
        for x0 in range(0, W, b):
            blk = data[y0:y0 + b, x0:x0 + b][valid[y0:y0 + b, x0:x0 + b]]
            if blk.size >= 0.25 * b * b:
                m = float(np.median(blk) - ref)
                row.append(m)
                vals.append(m)
            else:
                row.append(None)
        rows.append(row)
    rng = [float(min(vals)), float(max(vals))] if vals else [None, None]
    return rows, rng


def _smooth_nan(a: np.ndarray, sigma: float) -> np.ndarray:
    from scipy.ndimage import gaussian_filter

    if sigma <= 0:
        return a
    m = np.isfinite(a)
    num = gaussian_filter(np.where(m, a, 0.0), sigma)
    den = gaussian_filter(m.astype(float), sigma)
    with np.errstate(invalid="ignore", divide="ignore"):
        out = num / den
    out[~m] = np.nan
    return out


def sb_map_png(sub: np.ndarray, params: dict, path: Path) -> dict:
    """The background-subtracted, smoothed image in AB mag/arcsec2 as an RGBA PNG on the render's
    grid and row order (north up, east left: FITS row 0 = south is flipped), no margins; NaN is
    transparent. Contours at params["sb_levels"]."""
    from PIL import Image, ImageDraw
    from skimage.measure import find_contours

    sm = _smooth_nan(sub, params["smooth_px"])
    mu = mu_ab(sm)
    b, w = params["black_mu"], params["white_mu"]
    t = np.clip((b - np.where(np.isfinite(mu), mu, b)) / (b - w), 0.0, 1.0)
    g = (255 * t).astype(np.uint8)
    alpha = np.where(np.isfinite(sm), 255, 0).astype(np.uint8)
    rgba = np.dstack([g, g, g, alpha])[::-1]                     # row 0 = north for the PNG
    img = Image.fromarray(rgba, "RGBA")
    draw = ImageDraw.Draw(img)
    mu_png = np.where(np.isfinite(mu), mu, 99.0)[::-1]
    contours = []
    for i, lev in enumerate(params["sb_levels"]):
        col = CONTOUR_COLOURS[i % len(CONTOUR_COLOURS)]
        for c in find_contours(mu_png, lev):
            if len(c) >= 4:
                draw.line([(float(p[1]), float(p[0])) for p in c], fill=col, width=1)
        contours.append({"mu": lev, "colour": col})
    img.save(path, optimize=True)
    return {"file": path.name, "black_mu": b, "white_mu": w, "cmap": "gray",
            "mapping": "white at white_mu and brighter, black at black_mu and fainter, linear in mu",
            "smooth_px": params["smooth_px"], "contours": contours,
            "orientation": "the render PNG grid: row 0 = north, east left"}


def analyze_render_fits(fits_path: Path, render_info: dict, params: dict, out_dir: Path) -> dict:
    """Run phase 1 on a render FITS; write the files to out_dir; return result.json's content."""
    from astropy.convolution import convolve_fft
    from astropy.io import fits
    from astropy.table import Table
    from astropy.wcs import WCS
    from photutils.background import Background2D, MedianBackground
    from photutils.segmentation import SourceCatalog, deblend_sources, detect_sources, make_2dgaussian_kernel
    from scipy.ndimage import binary_dilation

    import photutils

    out_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(params["seed"])
    with fits.open(fits_path) as hl:
        bands = [(h.header["EXTNAME"], np.asarray(h.data, np.float64), h.header) for h in hl[1:] if h.data is not None]
    if not bands:
        raise AnalysisError("the FITS has no image extension")
    hdr0 = bands[0][2]
    scale = abs(float(hdr0["CD2_2"])) * 3600.0                # arcsec/px
    pix_sr = (scale / 206264.806) ** 2
    wcs = WCS(hdr0)
    H, W = bands[0][1].shape
    fwhm_px = max(1.5, 0.15 / scale)
    filters = [b[0] for b in bands]
    result = {"render": render_info.get("key"), "params": params,
              "versions": {"analysis": ANALYSIS_VERSION, "photutils": photutils.__version__},
              "units": {"intensity": "MJy/sr", "sb": "AB mag/arcsec2", "mag": "AB", "flux": "uJy"},
              "status": {"fits": "ok", "phase1": "ok", "phase2": "not run", "phase3": "not run"},
              "grid": {"width": W, "height": H, "scale_arcsec": scale, "filters": filters},
              "psf_matched": bool((render_info.get("profile") or {}).get("psf_match")),
              "bands": {}, "regions": [], "catalogs": {"status": "not run"},
              "files": list(FILES)}

    # Detection on the sum of the background-subtracted bands (one segmentation for all bands).
    subs, bkgs = {}, {}
    box = int(max(32, min(128, min(H, W) // 4)))
    for f, d, _h in bands:
        m = ~np.isfinite(d)
        bk = Background2D(d, box, mask=m, filter_size=3, bkg_estimator=MedianBackground(), exclude_percentile=50)
        subs[f] = np.where(m, np.nan, d - bk.background)
        bkgs[f] = bk
    nanmask = np.zeros((H, W), bool)
    for f in filters:
        nanmask |= ~np.isfinite(subs[f])
    det = np.where(nanmask, 0.0, sum(np.nan_to_num(subs[f]) for f in filters))
    det_rms = np.sqrt(sum(np.asarray(bkgs[f].background_rms, float) ** 2 for f in filters))
    ksize = int(2 * round(1.5 * fwhm_px) + 1)
    kernel = make_2dgaussian_kernel(fwhm_px, size=ksize)
    conv = convolve_fft(det, kernel, mask=nanmask, normalize_kernel=True, allow_huge=True)
    segm = detect_sources(conv, params["nsigma"] * det_rms, npixels=params["npixels"], mask=nanmask)
    if segm is not None and params["deblend"]:
        segm = deblend_sources(conv, segm, npixels=params["npixels"], nlevels=32, contrast=0.001, progress_bar=False)
    seg = np.zeros((H, W), np.int32) if segm is None else np.asarray(segm.data, np.int32)
    src_mask = binary_dilation(seg > 0, iterations=5)

    sides = sorted({max(1, int(round(a / scale))) for a in params["aperture_arcsec"]})
    curves = {}
    for f, d, _h in bands:
        valid = np.isfinite(d) & ~src_mask
        if valid.mean() < 0.05:
            result["bands"][f] = {"status": "failed: fewer than 5 % sky pixels"}
            continue
        sky = d[valid]
        median = float(np.median(sky))
        pixel_rms = _robust_sigma(sky)
        block, brange = _block_map(d, valid, median, params["block_px"])
        curve = empty_aperture_noise(d - median, valid, sides, params["n_apertures"], rng, params["aperture_min_valid"])
        curves[f] = curve
        side_pt = max(1, int(round(2 * fwhm_px)))
        n_pt = side_pt * side_pt
        s_pt = sigma_at(curve, n_pt)
        depth = {"point_5sigma": float(ab_mag_sum(5 * s_pt * n_pt, pix_sr)),
                 "point_5sigma_white_noise": float(ab_mag_sum(5 * pixel_rms * math.sqrt(n_pt), pix_sr)),
                 "point_aperture_px": side_pt,
                 "sb_1sigma": {}, "method": "empty square apertures (correlated noise included); "
                 "the white-noise value uses the pixel RMS, for comparison"}
        for lab, arcsec in (("1arcsec", 1.0), ("10arcsec", 10.0)):
            s_side = max(1, int(round(arcsec / scale)))
            sig = sigma_at(curve, s_side * s_side) if s_side < min(H, W) else float("nan")
            depth["sb_1sigma"][lab] = float(mu_ab(sig)) if math.isfinite(sig) else None
        result["bands"][f] = {
            "background": {"median": median, "median_mu": float(mu_ab(median)), "range": brange,
                           "block_px": params["block_px"], "block_map": block,
                           "method": "masked median (sources dilated 5 px), blocks relative to the median"},
            "noise": {"pixel_rms": pixel_rms, "pixel_std": float(sky.std()), "empty_apertures": curve,
                      "method": "robust scatter (1.4826 MAD) of the means of random square apertures with at least "
                                f"{params['aperture_min_valid']:.0%} sky pixels (mean over those); pixel_rms robust, "
                                "pixel_std plain, both on the masked sky"},
            "depth": depth,
            "finite_fraction": float(np.isfinite(d).mean()),
        }

    # Source catalog: one segmentation, per-band fluxes, errors from the empty-aperture curve.
    tbl = Table()
    n_src = int(seg.max()) if segm is not None else 0
    if segm is not None and n_src > 0:
        ref = filters[0]
        cat = SourceCatalog(np.nan_to_num(subs[ref]), segm, convolved_data=conv, mask=nanmask, wcs=wcs)
        t0 = cat.to_table(columns=["label", "xcentroid", "ycentroid", "sky_centroid", "area"])
        tbl["id"] = np.asarray(t0["label"], int)
        tbl["ra"] = t0["sky_centroid"].ra.deg
        tbl["dec"] = t0["sky_centroid"].dec.deg
        tbl["x"] = np.asarray(t0["xcentroid"], float)
        tbl["y"] = np.asarray(t0["ycentroid"], float)
        area = np.asarray(t0["area"].value if hasattr(t0["area"], "value") else t0["area"], float)
        tbl["area_px"] = area
        for f in filters:
            c = SourceCatalog(np.nan_to_num(subs[f]), segm, mask=nanmask)
            flux_sum = np.asarray(c.segment_flux, float)                    # sum of MJy/sr
            err_sum = np.array([sigma_at(curves.get(f, []), a) * a for a in area])
            tbl[f"flux_{f}"] = flux_sum * pix_sr * 1e12                     # uJy
            tbl[f"flux_err_{f}"] = err_sum * pix_sr * 1e12
            tbl[f"mag_{f}"] = ab_mag_sum(flux_sum, pix_sr)
            with np.errstate(invalid="ignore", divide="ignore"):
                tbl[f"mag_err_{f}"] = np.where(flux_sum > 0, 1.0857 * err_sum / flux_sum, np.nan)
            if f in result["bands"] and "noise" in result["bands"][f]:
                result["bands"][f]["sources"] = {"n": n_src, "file": "sources.ecsv"}
        cols = []
        for a, b in zip(filters, filters[1:]):
            name = f"{a}-{b}"
            tbl[name] = tbl[f"mag_{a}"] - tbl[f"mag_{b}"]
            tbl[f"{name}_err"] = np.hypot(tbl[f"mag_err_{a}"], tbl[f"mag_err_{b}"])
            good = np.isfinite(tbl[name]) & (np.asarray(tbl[f"{name}_err"]) < 0.1)
            vals = np.asarray(tbl[name])[good]
            cols.append({"colour": name, "n_good": int(good.sum()),
                         "median": float(np.median(vals)) if vals.size else None,
                         "scatter": _robust_sigma(vals) if vals.size >= 10 else None})
        if cols:
            result["colours"] = {"pairs": cols, "psf_matched": result["psf_matched"],
                                 "method": "segment magnitudes in a common segmentation (detection on the band sum); "
                                           "pairs with error < 0.1 mag in the summary"}
    for f in filters:
        result["bands"].setdefault(f, {}).setdefault("sources", {"n": n_src, "file": "sources.ecsv"})
    tbl.meta.update({"render": result["render"], "units": "flux uJy, mag AB, x/y FITS pixels (0-based, row 0 = south)"})
    tbl.write(out_dir / "sources.ecsv", format="ascii.ecsv", overwrite=True)

    hdr = wcs.to_header()
    hdr["RENDKEY"] = result["render"] or ""
    fits.PrimaryHDU(seg, hdr).writeto(out_dir / "segm.fits", overwrite=True)

    det_sub = subs[filters[0]] if len(filters) == 1 else np.where(
        nanmask, np.nan, sum(np.nan_to_num(subs[f]) for f in filters) / len(filters))
    sb = sb_map_png(det_sub, params, out_dir / "sb_map.png")
    sb["band"] = filters[0] if len(filters) == 1 else "mean of " + "+".join(filters)
    result["sb_map"] = sb
    for f in filters:
        if "noise" in result["bands"].get(f, {}):
            result["bands"][f]["sb_map"] = sb
    (out_dir / "result.json").write_text(json.dumps(result, default=float))
    return result


def summary(result: dict, max_bytes: int = 250_000) -> dict:
    """The inline result (job item limit 400 KB): without block maps when too large."""
    s = json.loads(json.dumps(result, default=float))
    if len(json.dumps(s)) > max_bytes:
        for b in s.get("bands", {}).values():
            if isinstance(b.get("background"), dict) and "block_map" in b["background"]:
                b["background"]["block_map"] = None
                b["background"]["block_map_note"] = "omitted here (size); see result.json"
    return s
