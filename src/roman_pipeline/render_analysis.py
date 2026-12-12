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


def bkg_box(H: int, W: int) -> int:
    """The Background2D box of the detection image and the SB map (px)."""
    return int(max(32, min(128, min(H, W) // 4)))


def subtract_backgrounds(bands: list, H: int, W: int) -> tuple[dict, dict, int]:
    """Per band: data minus a Background2D (box bkg_box, NaN masked only, exclude_percentile 50).
    Phase 1 and the SB figure both use this, so the figure shows exactly the data of sb_map.png."""
    from photutils.background import Background2D, MedianBackground

    subs, bkgs, box = {}, {}, bkg_box(H, W)
    for f, d, _h in bands:
        m = ~np.isfinite(d)
        bk = Background2D(d, box, mask=m, filter_size=3, bkg_estimator=MedianBackground(), exclude_percentile=50)
        subs[f] = np.where(m, np.nan, d - bk.background)
        bkgs[f] = bk
    return subs, bkgs, box


def sb_source(subs: dict, filters: list) -> np.ndarray:
    """The image of the SB map: the one band, or the mean of the bands (NaN where any band is NaN)."""
    if len(filters) == 1:
        return subs[filters[0]]
    nan = np.zeros(subs[filters[0]].shape, bool)
    for f in filters:
        nan |= ~np.isfinite(subs[f])
    return np.where(nan, np.nan, sum(np.nan_to_num(subs[f]) for f in filters) / len(filters))


def sb_background_text(box: int) -> str:
    return (f"Background2D median per band, box {box} px, 3x3 filter of the boxes, no-data pixels masked "
            "(sources not masked)")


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
    import datetime as _dt

    result = {"render": render_info.get("key"), "params": params,
              "created": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "versions": {"analysis": ANALYSIS_VERSION, "photutils": photutils.__version__},
              "units": {"intensity": "MJy/sr", "sb": "AB mag/arcsec2", "mag": "AB", "flux": "uJy"},
              "status": {"fits": "ok", "phase1": "ok", "phase2": "not run", "phase3": "not run"},
              "grid": {"width": W, "height": H, "scale_arcsec": scale, "filters": filters},
              "psf_matched": bool((render_info.get("profile") or {}).get("psf_match")),
              "bands": {}, "regions": [], "catalogs": {"status": "not run"},
              "files": list(FILES)}

    # Detection on the sum of the background-subtracted bands (one segmentation for all bands).
    subs, bkgs, box = subtract_backgrounds(bands, H, W)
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

    sb = sb_map_png(sb_source(subs, filters), params, out_dir / "sb_map.png")
    sb["band"] = filters[0] if len(filters) == 1 else "mean of " + "+".join(filters)
    sb["background"] = sb_background_text(box)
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


# --- phase 2: regions of the member (docs/analysis-design.md 4.1) ------------------------------------

def _large_model(d: np.ndarray, valid: np.ndarray) -> tuple[np.ndarray, str]:
    """Large-scale background: Background2D with box 256 px (at most min(W,H)/3) on the masked sky;
    below 128 px a first-order plane fitted to the masked sky."""
    from photutils.background import Background2D, MedianBackground

    H, W = d.shape
    box = min(256, min(H, W) // 3)
    if box >= 128:
        # exclude_percentile 50 as in phase 1: with the default 10, a box with more than 10 % masked
        # pixels is dropped, and with ~25 % of the sky masked nearly all 256 px boxes go (a flat model).
        try:
            bk = Background2D(d, box, mask=~valid, filter_size=3, bkg_estimator=MedianBackground(),
                              exclude_percentile=50)
            return np.asarray(bk.background, float), f"box {box} px"
        except ValueError:
            pass                                   # too few usable boxes: the plane below
    yy, xx = np.nonzero(valid)
    A = np.c_[np.ones(xx.size), xx, yy]
    coef, *_ = np.linalg.lstsq(A, d[valid], rcond=None)
    Y, X = np.mgrid[0:H, 0:W]
    return coef[0] + coef[1] * X + coef[2] * Y, "plane"


def analyze_regions(fits_path: Path, params: dict, regions: list, wcs: dict, phase1: dict,
                    phase1_dir: Path) -> list[dict]:
    """Per region and band: excess over the masked sky median (not the phase-1 background map),
    error from the empty-aperture curve at the region's good-pixel count, local background,
    excess against the large-scale model, the compact-source mask, and minus_control."""
    from astropy.io import fits
    from scipy.ndimage import binary_dilation, median_filter
    from skimage.draw import polygon as draw_polygon

    from .cloud.regions import sky_to_pixel

    with fits.open(fits_path) as hl:
        bands = {h.header["EXTNAME"]: np.asarray(h.data, np.float64) for h in hl[1:] if h.data is not None}
    seg = np.asarray(fits.getdata(phase1_dir / "segm.fits"))
    any_band = next(iter(bands.values()))
    H, W = any_band.shape
    src_mask = binary_dilation(seg > 0, iterations=5)
    rng = np.random.default_rng(params["seed"] + 1)
    per_band = {}
    for f, d in bands.items():
        b1 = phase1["bands"].get(f) or {}
        if "noise" not in b1:
            continue
        valid = np.isfinite(d) & ~src_mask
        bg = b1["background"]
        # The phase-1 map (block medians relative to the median) at full resolution; None -> NaN.
        bm = np.array([[np.nan if v is None else v for v in row] for row in (bg.get("block_map") or [[None]])], float)
        bp = int(bg.get("block_px") or params["block_px"])
        yi = np.minimum(np.arange(H) // bp, bm.shape[0] - 1)
        xi = np.minimum(np.arange(W) // bp, bm.shape[1] - 1)
        large, large_name = _large_model(d, valid)
        per_band[f] = {"d": d, "valid": valid, "bkg": bm[np.ix_(yi, xi)], "large": large,
                       "large_model": large_name, "median": b1["background"]["median"],
                       "rms": b1["noise"]["pixel_rms"], "curve": list(b1["noise"]["empty_apertures"])}
    out = []
    for r in regions:
        px = [sky_to_pixel(ra, dec, wcs) for ra, dec in r["poly"]]
        rr, cc = draw_polygon([p[1] for p in px], [p[0] for p in px], shape=(H, W))
        entry = {"name": r["name"], "control": r["control"], "mask_sources": r["mask_sources"], "poly": r["poly"],
                 "npix_region": int(rr.size), "bands": {}}
        if rr.size:
            y0, y1 = max(0, int(rr.min()) - 8), min(H, int(rr.max()) + 9)
            x0, x1 = max(0, int(cc.min()) - 8), min(W, int(cc.max()) + 9)
        else:
            y0 = y1 = x0 = x1 = 0
        for f, B in per_band.items():
            d = B["d"]
            vals = d[rr, cc]
            fin = np.isfinite(vals)
            masked = np.zeros(vals.shape, bool)
            if r["mask_sources"] and rr.size:
                sub = d[y0:y1, x0:x1]
                filt = median_filter(np.where(np.isfinite(sub), sub, B["median"]), size=15, mode="nearest")
                masked = fin & ((vals - filt[rr - y0, cc - x0]) > 4 * B["rms"])
            good = fin & ~masked
            npix = int(good.sum())
            e = {"npix": npix, "finite_fraction": float(fin.mean()) if fin.size else 0.0,
                 "n_masked": int(masked.sum()), "large_model": B["large_model"]}
            if npix < 100:
                e["status"] = f"failed: only {npix} good pixels (at least 100)"
                entry["bands"][f] = e
                continue
            mean = float(vals[good].mean())
            excess = mean - B["median"]
            side = int(math.ceil(math.sqrt(npix)))
            if side * side > max(c["area_px"] for c in B["curve"]) and side < min(H, W):
                extra = empty_aperture_noise(d - B["median"], B["valid"], [side], params["n_apertures"], rng,
                                             params["aperture_min_valid"])
                B["curve"] = sorted(B["curve"] + extra, key=lambda c: c["area_px"])
            err = sigma_at(B["curve"], npix)
            excess_large = float((vals[good] - B["large"][rr[good], cc[good]]).mean())
            e.update({"status": "ok", "excess": excess, "error": err,
                      "snr": excess / err if err and math.isfinite(err) else None,
                      "mu": float(mu_ab(excess)) if excess > 0 else None,
                      "local_background": _nanmean_or_none(B["bkg"][rr[good], cc[good]]),
                      "excess_large": excess_large, "background_systematic": abs(excess - excess_large)})
            entry["bands"][f] = e
        out.append(entry)
    by_name = {e["name"]: e for e in out}
    for e in out:
        for f, be in e["bands"].items():
            c = by_name.get(e["control"], {}).get("bands", {}).get(f) if e["control"] else None
            if c is None or be.get("status") != "ok" or c.get("status") != "ok":
                be["minus_control"] = None
                continue
            v, er = be["excess"] - c["excess"], math.hypot(be["error"], c["error"])
            be["minus_control"] = {"value": v, "error": er, "snr": v / er if er else None}
    return out


def _nanmean_or_none(a: np.ndarray) -> float | None:
    a = a[np.isfinite(a)]
    return float(a.mean()) if a.size else None


REGION_METHOD = ("excess = mean of the good region pixels minus the masked sky median (phase 1); error = "
                 "empty-aperture sigma of the mean at the same good-pixel count (log-log interpolation; a larger "
                 "side is measured when needed); local_background = mean of the phase-1 background map over the "
                 "region (blocks with too few sky pixels left out), relative to the median; excess_large = excess against the large-scale model "
                 "(large_model); background_systematic = |excess - excess_large|, a separate number, not added "
                 "to the error; compact sources = more than 4 x the pixel RMS above a 15 px median filter; "
                 "minus_control error = the two errors in quadrature")


def _link_or_copy(src: Path, dst: Path) -> None:
    import os
    import shutil

    dst.unlink(missing_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def run_analysis(products_dir: Path, key: str, info: dict, params: dict, regions: list,
                 prog=None) -> tuple[dict, Path, bool]:
    """Phase 1 (stored per params) and, with regions, phase 2 (stored per params + regions).
    Returns (result, directory of the files, cached). The result carries analysis_id =
    "<render key>/<hash of params (+ regions)>" (docs/targets-design.md 7.2), the same locally and in
    the cloud; a stored result without it gets it here (written back once)."""
    res, out, cached = _run_analysis(products_dir, key, info, params, regions, prog)
    aid = f"{key}/{out.name}"
    if res.get("analysis_id") != aid:            # also a regions result copied from its phase-1 result
        res = {**res, "analysis_id": aid}
        (out / "result.json").write_text(json.dumps(res, default=float))
    return res, out, cached


def _run_analysis(products_dir: Path, key: str, info: dict, params: dict, regions: list,
                  prog=None) -> tuple[dict, Path, bool]:
    from .cloud.analysis_params import full_hash

    fits_path = products_dir / "skybox" / f"{key}.fits"
    p1 = products_dir / "analysis" / key / params_hash(params)
    if not (p1 / "result.json").exists():
        if prog:
            prog.set("analyze", "phase 1 (CPU)")
        analyze_render_fits(fits_path, info, params, p1)
        p1_cached = False
    else:
        p1_cached = True
    from .sb_figure import ensure_sb_figure

    phase1 = json.loads((p1 / "result.json").read_text())
    if not regions:
        if prog and not (p1 / "sb_figure.png").exists():
            prog.set("figure", "SB figure")
        return ensure_sb_figure(p1, fits_path, info, phase1), p1, p1_cached
    out = products_dir / "analysis" / key / full_hash(params, regions)
    if (out / "result.json").exists():
        if prog and not (out / "sb_figure.png").exists():
            prog.set("figure", "SB figure")
        return ensure_sb_figure(out, fits_path, info, json.loads((out / "result.json").read_text())), out, True
    if prog:
        prog.set("regions", f"{len(regions)} regions")
    res = dict(phase1)
    res["regions"] = analyze_regions(fits_path, params, regions, info["wcs"], phase1, p1)
    res["regions_method"] = REGION_METHOD
    res["params"] = {**phase1["params"], "regions": regions}
    res["status"] = {**phase1["status"], "phase2": "ok"}
    out.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        if name not in ("result.json", "sb_figure.png"):        # the figure differs: it shows the regions
            _link_or_copy(p1 / name, out / name)
    (out / "sb_figure.png").unlink(missing_ok=True)
    (out / "result.json").write_text(json.dumps(res, default=float))
    if prog:
        prog.set("figure", "SB figure")
    return ensure_sb_figure(out, fits_path, info, res), out, False
