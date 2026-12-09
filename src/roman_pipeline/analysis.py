"""Basic image analysis on the CPU (photutils).

For each L2 or L3 image:
1. Background and background RMS maps (Background2D, sigma clipping).
2. Source detection on the background-subtracted image, convolved with a
   Gaussian kernel of the PSF size, threshold n x RMS, minimum area.
   Deblending is optional (it is the slowest step).
3. Source photometry (SourceCatalog): centroid, segment flux, Kron flux,
   FWHM, ellipticity; AB magnitudes from MJy/sr and the pixel solid angle.
4. Image statistics: sky, noise, good-pixel fraction, number of sources,
   median FWHM of point-like sources, 5-sigma point-source depth.
5. If the STScI catalog of the same product is local: positional cross-match
   (astrometric offset) and a flux comparison.

Caveat for L3: resampling correlates the noise of neighbour pixels. The
5-sigma depth from the per-pixel RMS is then too deep (optimistic).
"""

from __future__ import annotations

import json
import logging
import math
import socket
import time
from .pool import run_pool
from pathlib import Path

import numpy as np

from .config import Config
from .imaging import Frame, load_frame
from .manifest import Manifest

log = logging.getLogger(__name__)
STAGE = "analyze"

NATIVE_SCALE = 0.11  # arcsec / pixel, L2
L3_SCALE = 0.055     # arcsec / pixel, L3 skycells


def pixel_area_sr(f: Frame) -> float:
    if f.meta.get("pixel_area_sr"):
        return float(f.meta["pixel_area_sr"])
    scale = NATIVE_SCALE if f.meta["model"] == "ImageModel" else L3_SCALE
    return (scale / 206264.806) ** 2


def ab_mag(flux_mjy_sr_sum: np.ndarray, area_sr: float) -> np.ndarray:
    """Sum of MJy/sr pixel values -> AB magnitude. 1 MJy = 1e15 nJy."""
    f_njy = np.asarray(flux_mjy_sr_sum, float) * area_sr * 1e15
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(f_njy > 0, -2.5 * np.log10(f_njy) + 31.4, np.nan)


def fwhm_pixels(f: Frame) -> float:
    """Expected PSF FWHM in image pixels (about 0.15 arcsec in the NIR bands)."""
    scale = NATIVE_SCALE if f.meta["model"] == "ImageModel" else L3_SCALE
    return max(1.5, 0.15 / scale)


def analyze_frame(f: Frame, nsigma: float = 1.5, npixels: int = 5, deblend: bool = False,
                  box: int = 128) -> tuple[dict, "object"]:
    from astropy.convolution import convolve_fft
    from photutils.background import Background2D, MedianBackground
    from photutils.segmentation import SourceCatalog, deblend_sources, detect_sources, make_2dgaussian_kernel

    data = f.data
    mask = ~np.isfinite(data)
    good_frac = float(1 - mask.mean())
    stats = {**f.meta, "good_fraction": good_frac}
    if good_frac < 0.01:
        stats["skipped"] = "less than 1 % good pixels"
        return stats, None
    bkg = Background2D(data, box, mask=mask, filter_size=3, bkg_estimator=MedianBackground(),
                       exclude_percentile=50)
    sub = np.where(mask, 0.0, data - bkg.background).astype(np.float32)
    fw = fwhm_pixels(f)
    ksize = int(2 * round(1.5 * fw) + 1)
    kernel = make_2dgaussian_kernel(fw, size=ksize)
    conv = convolve_fft(sub, kernel, mask=mask, normalize_kernel=True, allow_huge=True)
    thresh = nsigma * bkg.background_rms
    segm = detect_sources(conv, thresh, npixels=npixels, mask=mask)
    area = pixel_area_sr(f)
    rms_med = float(np.median(bkg.background_rms[~mask]))
    stats.update({
        "sky_median_mjy_sr": float(np.median(bkg.background[~mask])),
        "rms_median_mjy_sr": rms_med,
        "nsigma": nsigma, "npixels": npixels, "kernel_fwhm_px": fw,
    })
    # 5-sigma point source in a circular aperture of radius 1 FWHM (white noise).
    r = fw
    stats["depth_5sigma_ab_white_noise"] = float(ab_mag(5 * rms_med * math.sqrt(math.pi * r * r), area))
    if segm is None:
        stats["n_sources"] = 0
        return stats, None
    if deblend:
        segm = deblend_sources(conv, segm, npixels=npixels, nlevels=32, contrast=0.001, progress_bar=False)
    cat = SourceCatalog(sub, segm, convolved_data=conv, error=None, mask=mask,
                        background=bkg.background, wcs=f.wcs)
    cols = ["label", "xcentroid", "ycentroid", "sky_centroid", "segment_flux", "kron_flux",
            "area", "fwhm", "ellipticity", "max_value"]
    tbl = cat.to_table(columns=cols)
    tbl["ra"] = tbl["sky_centroid"].ra.deg
    tbl["dec"] = tbl["sky_centroid"].dec.deg
    del tbl["sky_centroid"]
    tbl["mag_segment_ab"] = ab_mag(tbl["segment_flux"], area)
    tbl["mag_kron_ab"] = ab_mag(tbl["kron_flux"], area)
    stats["n_sources"] = len(tbl)
    fwhm = np.asarray(tbl["fwhm"].value if hasattr(tbl["fwhm"], "value") else tbl["fwhm"], float)
    ell = np.asarray(tbl["ellipticity"].value if hasattr(tbl["ellipticity"], "value") else tbl["ellipticity"], float)
    peak_snr = np.asarray(tbl["max_value"], float) / max(rms_med, 1e-30)
    pointlike = (peak_snr > 50) & (ell < 0.15) & np.isfinite(fwhm) & (peak_snr < 2000)
    stats["n_pointlike"] = int(pointlike.sum())
    stats["fwhm_pointlike_px"] = float(np.median(fwhm[pointlike])) if pointlike.any() else None
    if stats["fwhm_pointlike_px"]:
        scale = NATIVE_SCALE if f.meta["model"] == "ImageModel" else L3_SCALE
        stats["fwhm_pointlike_arcsec"] = stats["fwhm_pointlike_px"] * scale
    return stats, tbl


def crossmatch(tbl, archive_cat: Path, radius_arcsec: float = 0.2) -> dict:
    """Match our sources with the STScI catalog (Parquet, fluxes in nJy)."""
    import astropy.units as u
    import pyarrow.parquet as pq
    from astropy.coordinates import SkyCoord

    ref = pq.read_table(archive_cat).to_pandas()
    ok = np.isfinite(ref["ra"]) & np.isfinite(ref["dec"])
    ref = ref[ok]
    if len(ref) == 0 or tbl is None or len(tbl) == 0:
        return {"n_archive": int(len(ref)), "n_ours": 0 if tbl is None else len(tbl)}
    a = SkyCoord(np.asarray(tbl["ra"]) * u.deg, np.asarray(tbl["dec"]) * u.deg)
    b = SkyCoord(ref["ra"].to_numpy() * u.deg, ref["dec"].to_numpy() * u.deg)
    idx, sep, _ = a.match_to_catalog_sky(b)
    m = sep.arcsec < radius_arcsec
    out = {"n_archive": int(len(ref)), "n_ours": int(len(tbl)), "n_matched": int(m.sum()),
           "frac_ours_matched": float(m.mean()),
           "frac_archive_recovered": float(len(np.unique(idx[m])) / len(ref))}
    if m.sum() > 5:
        dra = ((a.ra.deg[m] - b.ra.deg[idx[m]] + 180) % 360 - 180) * np.cos(np.radians(b.dec.deg[idx[m]])) * 3600
        ddec = (a.dec.deg[m] - b.dec.deg[idx[m]]) * 3600
        out["offset_ra_mas_median"] = float(np.median(dra) * 1000)
        out["offset_dec_mas_median"] = float(np.median(ddec) * 1000)
        out["sep_mas_median"] = float(np.median(sep.arcsec[m]) * 1000)
        kron_cols = [c for c in ref.columns if c.startswith("kron_") and c.endswith("_flux")
                     and "err" not in c and "forced" not in c]
        if kron_cols:
            ref_mag = -2.5 * np.log10(np.clip(ref[kron_cols[0]].to_numpy()[idx[m]], 1e-30, None)) + 31.4
            ours = np.asarray(tbl["mag_kron_ab"])[m]
            good = np.isfinite(ref_mag) & np.isfinite(ours) & (ref_mag < 24)
            if good.sum() > 5:
                d = ours[good] - ref_mag[good]
                out["kron_column"] = kron_cols[0]
                out["dmag_kron_median"] = float(np.median(d))
                out["dmag_kron_sigma_mad"] = float(1.4826 * np.median(np.abs(d - np.median(d))))
    return out


def _analyze_path(path: str, out_dir: str, archive_cat: str | None, deblend: bool) -> dict:
    t0 = time.time()
    f = load_frame(path)
    stats, tbl = analyze_frame(f, deblend=deblend)
    out_dir_p = Path(out_dir)
    out_dir_p.mkdir(parents=True, exist_ok=True)
    stem = Path(path).name.rsplit(".", 1)[0]
    if tbl is not None:
        cat_path = out_dir_p / f"{stem}_rpcat.parquet"
        tbl.write(cat_path, overwrite=True)
        stats["catalog"] = str(cat_path)
        if archive_cat and Path(archive_cat).exists():
            stats["vs_archive_catalog"] = crossmatch(tbl, Path(archive_cat))
    stats["seconds"] = round(time.time() - t0, 2)
    (out_dir_p / f"{stem}_stats.json").write_text(json.dumps(stats, indent=2, default=str))
    return stats


def analyze(cfg: Config, man: Manifest, where: str = "1=1", params=(), suffixes=("cal", "coadd"),
            workers: int | None = None, deblend: bool = False, force: bool = False) -> dict:
    sfx = ",".join(f"'{s}'" for s in suffixes)
    rows = man.files(f"f.suffix IN ({sfx}) AND f.status='done' AND ({where})", params)
    todo = [r for r in rows if force or not man.stage_done(STAGE, r["filename"])]
    log.info("analyze: %d images (%d to run)", len(rows), len(todo))
    host = socket.gethostname()
    res = {"done": 0, "failed": 0}
    jobs = []
    for r in todo:
        cat = man.files("f.dataset=? AND f.suffix='cat' AND f.status='done'", [r["dataset"]])
        out_dir = cfg.products_dir / "analysis" / f"{int(r['program']):05d}" / r["dataset"]
        jobs.append((r["filename"], (r["local_path"], str(out_dir), cat[0]["local_path"] if cat else None, deblend)))
    for name, st, err in run_pool(_analyze_path, jobs, workers or cfg.analysis_workers, maxtasksperchild=4):
        if err:
            man.record_stage(STAGE, name, None, "failed", host, 0, {"error": err[:2000]})
            res["failed"] += 1
            log.error("analysis failed for %s: %s", name, err.splitlines()[0])
            continue
        man.record_stage(STAGE, name, st.get("catalog"), "done", host, st["seconds"], st)
        res["done"] += 1
        if res["done"] % 16 == 0:
            log.info("analyze progress: %d done, %d failed of %d", res["done"], res["failed"], len(todo))
    return res
