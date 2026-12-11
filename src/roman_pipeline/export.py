"""Stitched export: one large image of a region, without seams.

Stitching separate skybox PNGs gives seams: each box scales its brightness
from its own sky statistics, and matches the sky offsets of its own cells.
An export therefore renders the whole region with one set of values:

1. Data: one MAST search and download for the whole region (Roman skycells,
   JWST products; the JWST cutouts of the whole region go into the cutout
   cache, so the blocks read no row twice).
2. Coarse pass: the whole region at <= COARSE_SIDE px. Gives the sky offset
   of each cell (Roman skycell, JWST product) and the JWST sky pedestals.
3. Sample pass: up to N_SAMPLES boxes of SAMPLE_BOX px at the export scale,
   on covered sky. Gives the band statistics (sky, sigma) and the stretch
   limits (rgb normalisation, gray/chi limits) at the export scale.
4. Blocks: BLOCK x BLOCK px with a MARGIN, in ONE projection (the region
   centre; the daemon gets the centre pixel in the block frame), with the
   fixed offsets and values. An overlay layer (for example JWST over Roman)
   renders the same block and is blended on the C240.
5. Output: tiled pyramidal BigTIFF (RGBA, deflate, 512 px tiles, levels down
   to <= 1024 px); optional PNG and float32 FITS (science values, with WCS)
   up to MAX_RASTER_SIDE px.

The work files are under <root>/products/exports/<id>/.
"""

from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

import numpy as np

from .config import Config
from .manifest import Manifest
from .skybox import BoxRequest, Progress, daemon_render, load_box, output_wcs, plan_box, tan_inverse_deg

log = logging.getLogger(__name__)

BLOCK = 4096
MARGIN = 32                   # px on each side of a block: hole filling and PSF kernels see real neighbours
MAX_EXPORT_SIDE = 65536
MAX_EXPORT_PX = 2.2e9         # RGBA work file: 8.8 GB at the limit
MAX_RASTER_SIDE = 16384       # PNG and FITS
COARSE_SIDE = 4096
SAMPLE_BOX = 1024
N_SAMPLES = 6
DEFAULT_BUDGET_GB = 100.0
FORMATS = ("tiff", "png", "fits")


@dataclass
class ExportRequest:
    ra: float
    dec: float
    width_arcmin: float
    height_arcmin: float
    scale_arcsec: float = 0.055
    telescope: str = "roman"
    filters: tuple[str, ...] | None = None
    profile: str | dict = "core"
    fetch: bool = True
    interp: str = "bilinear"
    formats: tuple[str, ...] = ("tiff",)
    overlay: dict | None = None    # {"telescope", "filters", "profile", "opacity"}: a second layer on top
    label: str = ""
    budget_gb: float = DEFAULT_BUDGET_GB
    program: int | None = None
    render_key: str = ""           # an export of a stored skybox render (same box and grid): FITS header RENDKEY

    def layers(self) -> list[tuple[BoxRequest, float]]:
        """The normalised layer requests [(request, opacity)]: the base layer, then the overlay."""
        fmts = tuple(f.lower() for f in self.formats)
        bad = [f for f in fmts if f not in FORMATS]
        if bad or not fmts:
            raise ValueError(f"formats must be from {', '.join(FORMATS)}")
        base = BoxRequest(ra=self.ra, dec=self.dec, width_arcmin=self.width_arcmin, height_arcmin=self.height_arcmin,
                          scale_arcsec=self.scale_arcsec, filters=self.filters, program=self.program,
                          fetch=self.fetch, profile=self.profile or "core", interp=self.interp,
                          telescope=self.telescope).normalised(max_side=MAX_EXPORT_SIDE)
        W, H = base.size_px
        if W * H > MAX_EXPORT_PX:
            raise ValueError(f"export {W} x {H} px ({W * H / 1e9:.2f} Gpx); the limit is {MAX_EXPORT_PX / 1e9:.1f} Gpx. "
                             "Use a coarser scale or a smaller region.")
        if ("png" in fmts or "fits" in fmts) and max(W, H) > MAX_RASTER_SIDE:
            raise ValueError(f"png and fits need sides <= {MAX_RASTER_SIDE} px (this export: {W} x {H}); "
                             "use tiff for larger exports")
        out = [(base, 1.0)]
        if self.overlay:
            o = self.overlay
            op = float(o.get("opacity", 0.7))
            if not 0 < op <= 1:
                raise ValueError("overlay opacity must be in (0, 1]")
            fl = o.get("filters")
            ov = replace(base, telescope=o.get("telescope", "jwst"),
                         filters=tuple(fl) if fl else None, profile=o.get("profile", self.profile or "core"))
            ov = BoxRequest(**{**asdict(ov), "profile": o.get("profile", self.profile or "core")}).normalised(
                max_side=MAX_EXPORT_SIDE)
            out.append((ov, op))
        return out


@dataclass
class _Layer:
    req: BoxRequest
    opacity: float
    offsets: dict = field(default_factory=dict)     # {filter: {cell name: offset}}
    pedestals: dict = field(default_factory=dict)   # {JWST filename: pedestal}
    fixed: dict | None = None                        # {"stats", "ip" | "prm"}
    info: dict = field(default_factory=dict)


def _region_pixel_to_sky(req: BoxRequest, x: float, y: float) -> tuple[float, float]:
    W, H = req.size_px
    s = req.scale_arcsec / 3600
    return tan_inverse_deg(-(x - (W - 1) / 2) * s, (y - (H - 1) / 2) * s, req.ra, req.dec)


def _out(req: BoxRequest, x0: int, y0: int, w: int, h: int) -> dict:
    """Daemon output grid for region pixels [x0, x0+w) x [y0, y0+h) (FITS orientation, y up)."""
    W, H = req.size_px
    return {"ra": req.ra, "dec": req.dec, "width": w, "height": h, "scale": req.scale_arcsec / 3600,
            "cx": (W - 1) / 2 - x0, "cy": (H - 1) / 2 - y0}


def _block_request(req: BoxRequest, x0: int, y0: int, w: int, h: int, pad: float = 1.04) -> BoxRequest:
    """A data-selection box around region pixels [x0, x0+w) x [y0, y0+h), in its own tangent plane."""
    ra, dec = _region_pixel_to_sky(req, x0 + (w - 1) / 2, y0 + (h - 1) / 2)
    s = req.scale_arcsec / 60
    return replace(req, ra=ra, dec=dec, width_arcmin=w * s * pad, height_arcmin=h * s * pad, fetch=False)


def _with_offsets(cells: list, offsets: dict) -> list:
    return [{**c, "offset": float(offsets.get(c["filter"], {}).get(c.get("name"), 0.0))} for c in cells]


def _render_block(cfg: Config, man: Manifest, L: _Layer, x0: int, y0: int, w: int, h: int, prog: Progress, *,
                  fixed: dict | None, want: str) -> tuple[np.lib.npyio.NpzFile, dict] | None:
    """One block of one layer; None where the layer has no data."""
    sel_req = _block_request(L.req, x0, y0, w, h).normalised(max_side=2 * BLOCK)
    plan = plan_box(cfg, man, sel_req, prog)
    if plan["empty"]:
        return None
    arrays, cells, extra = load_box(cfg, man, plan, prog, pedestals=L.pedestals or None)
    if not cells:
        return None
    spec = {"out": _out(L.req, x0, y0, w, h), "filters": list(L.req.filters), "cells": _with_offsets(cells, L.offsets),
            "profile": L.req.profile, "interp": L.req.interp, "fill_holes": L.req.interp != "nearest",
            "fixed_offsets": True, "raw_rgba": True, "match": False}
    if fixed:
        spec["fixed"] = fixed
    if want == "bands":
        spec["return_display_bands"] = True
    elif want == "data":
        spec["return_data"] = True
    return daemon_render(spec, arrays)


# --- passes ---------------------------------------------------------------------------

def _prefetch(cfg: Config, man: Manifest, L: _Layer, prog: Progress, budget_gb: float) -> dict:
    """Downloads for the whole region (padded), and the JWST region cutouts into the cache."""
    if not L.req.fetch:
        return {}
    W, H = L.req.size_px
    pad = 2 * MARGIN
    big = replace(L.req, width_arcmin=(W + 2 * pad) * L.req.scale_arcsec / 60 * 1.02,
                  height_arcmin=(H + 2 * pad) * L.req.scale_arcsec / 60 * 1.02)
    plan = plan_box(cfg, man, big, prog, max_fetch_files=5000, max_fetch_gb=budget_gb)
    if plan["empty"]:  # the reason with fetch on (the coarse pass runs with fetch off)
        raise ValueError(f"no data in the region: {plan['empty']}")
    info = {"roman_fetch": (plan["roman"] or {}).get("fetch") or plan.get("roman_fetch")}
    if plan["jwst"]:
        from . import jwst

        items = [it for v in plan["jwst"]["plans"].values() for it in v]
        prog.set("prefetch", f"{len(items)} JWST region cutouts")
        for k, it in enumerate(items):
            jwst.load_planned(cfg, man, it)
            prog.set("prefetch", f"{k + 1}/{len(items)} JWST region cutouts")
        info["jwst_products"] = len(items)
        info["jwst_transfer_gb_max"] = plan["jwst"]["info"].get("transfer_gb_max")
    if plan["req"].filters and not L.req.filters:  # JWST automatic filters: fixed for every block
        L.req = replace(L.req, filters=plan["req"].filters, profile=plan["req"].profile)
    return info


def _coarse(cfg: Config, man: Manifest, L: _Layer, prog: Progress) -> np.ndarray:
    """Coarse pass: cell offsets, JWST pedestals, and the coverage mask (coarse px, y up)."""
    from io import BytesIO

    from PIL import Image

    W, H = L.req.size_px
    k = max(1, math.ceil(max(W, H) / COARSE_SIDE))
    creq = replace(L.req, scale_arcsec=L.req.scale_arcsec * k, fetch=False).normalised(max_side=COARSE_SIDE + 64)
    prog.set("coarse", f"{creq.size_px[0]} x {creq.size_px[1]} px at {creq.scale_arcsec:.3f}\"/px")
    plan = plan_box(cfg, man, creq, prog)
    if plan["empty"]:
        raise ValueError(f"no data in the region: {plan['empty']}")
    if not L.req.filters:
        L.req = replace(L.req, filters=plan["req"].filters, profile=plan["req"].profile)
    arrays, cells, extra = load_box(cfg, man, plan, prog)
    spec = {"out": {"ra": creq.ra, "dec": creq.dec, "width": creq.size_px[0], "height": creq.size_px[1],
                    "scale": creq.scale_arcsec / 3600},
            "filters": list(plan["req"].filters), "cells": cells, "profile": plan["req"].profile, "match": True,
            "fill_holes": True}
    res, info = daemon_render(spec, arrays)
    L.offsets = {f: b.get("offsets", {}) for f, b in info["bands"].items()}
    L.pedestals = {fn: r.get("pedestal") for fn, r in (extra.get("jwst") or {}).get("reads", {}).items()}
    L.info["coarse"] = {"scale_arcsec": creq.scale_arcsec, "size": list(creq.size_px),
                        "valid_fraction": info.get("valid_fraction"), "bands": info["bands"],
                        "cells": extra["cells"], "programs": extra["programs"]}
    img = np.asarray(Image.open(BytesIO(bytes(res["png"]))))
    alpha = img[..., -1] > 0
    return alpha[::-1], k  # y up (FITS orientation), like the region pixels


def _field_values(cfg: Config, man: Manifest, L: _Layer, cover: np.ndarray, k: int, prog: Progress) -> dict:
    """Band statistics and stretch limits at the export scale, from sample boxes on covered sky."""
    from . import profile_core as pc

    W, H = L.req.size_px
    n = min(SAMPLE_BOX, W, H)
    ys, xs = np.nonzero(cover)
    if xs.size == 0:
        raise ValueError("no covered pixels in the coarse pass")
    centres = []
    gy, gx = (2, 3) if W >= H else (3, 2)
    for i in range(gy):
        for j in range(gx):
            cy, cx = (i + 0.5) / gy * cover.shape[0], (j + 0.5) / gx * cover.shape[1]
            m = (ys >= i / gy * cover.shape[0]) & (ys < (i + 1) / gy * cover.shape[0]) & \
                (xs >= j / gx * cover.shape[1]) & (xs < (j + 1) / gx * cover.shape[1])
            if m.any():
                d = (ys[m] - cy) ** 2 + (xs[m] - cx) ** 2
                q = int(np.argmin(d))
                centres.append((xs[m][q] * k + (k - 1) / 2, ys[m][q] * k + (k - 1) / 2))
    centres = centres[:N_SAMPLES]
    filters = list(L.req.filters)
    prof = L.req.profile
    samples: list[list] = [[] for _ in filters]
    boxes = []
    rng = np.random.default_rng(0)
    for t, (cx, cy) in enumerate(centres):
        x0 = int(min(max(0, round(cx - n / 2)), W - n))
        y0 = int(min(max(0, round(cy - n / 2)), H - n))
        prog.set("field", f"sample box {t + 1}/{len(centres)}")
        r = _render_block(cfg, man, L, x0, y0, n, n, prog, fixed=None, want="bands")
        if r is None or "display_bands" not in r[0].files:
            continue
        bands = r[0]["display_bands"].astype(np.float32)
        boxes.append(bands)
        idx = rng.integers(0, n * n, 50_000)
        for b in range(len(filters)):
            samples[b].append(bands[b].ravel()[idx])
    if not boxes:
        raise ValueError("the sample boxes found no data")
    samp = [np.concatenate(v) for v in samples]
    stats = [pc.sky_stats(np, v[np.isfinite(v)]) if np.isfinite(v).any() else (0.0, 1.0) for v in samp]
    fixed: dict = {"stats": stats, "sample_boxes": len(boxes)}
    if prof["mode"] == "rgb":
        fixed["ip"] = pc.rgb_ip(np, samp, filters, prof, stats)
    else:
        vals = []
        for bands in boxes:
            img = pc.scalar_image(np, list(bands), stats, prof).ravel()
            img = img[np.isfinite(img)]
            if img.size:
                vals.append(img[rng.integers(0, img.size, min(50_000, img.size))])
        fixed["prm"] = pc.scalar_params(np, np.concatenate(vals), prof) if vals else \
            {"lo": 0.0, "soft": 1.0, "hi": 1.0, "sigma": 1.0}
    return fixed


# --- output ------------------------------------------------------------------------------

def display_wcs(req: BoxRequest) -> dict:
    """FITS-style WCS for the image as stored (row 0 = north, column 0 = east)."""
    w = output_wcs(req)
    W, H = req.size_px
    return {"CTYPE1": "RA---TAN", "CTYPE2": "DEC--TAN", "CRVAL1": req.ra, "CRVAL2": req.dec,
            "CRPIX1": w["crpix"][0], "CRPIX2": H + 1 - w["crpix"][1],
            "CD1_1": -req.scale_arcsec / 3600, "CD1_2": 0.0, "CD2_1": 0.0, "CD2_2": -req.scale_arcsec / 3600,
            "NAXIS1": W, "NAXIS2": H}


def _downsample2(a: np.ndarray, strip: int = 2048) -> np.ndarray:
    H, W = a.shape[0] // 2 * 2, a.shape[1] // 2 * 2
    out = np.empty((H // 2, W // 2, a.shape[2]), np.uint8)
    for y in range(0, H, strip):
        blk = np.asarray(a[y:min(H, y + strip), :W], np.uint16)
        h = blk.shape[0] // 2 * 2
        s = blk[:h:2, 0::2] + blk[1:h:2, 0::2] + blk[:h:2, 1::2] + blk[1:h:2, 1::2]
        out[y // 2:y // 2 + h // 2] = ((s + 2) // 4).astype(np.uint8)
    return out


def write_tiff(rgba: np.ndarray, path: Path, description: str, workers: int = 16) -> dict:
    import tifffile

    levels = [rgba]
    while max(levels[-1].shape[:2]) > 1024 and min(levels[-1].shape[:2]) >= 2:
        levels.append(_downsample2(levels[-1]))
    opts = {"photometric": "rgb", "extrasamples": ["unassalpha"], "tile": (512, 512), "compression": "zlib",
            "maxworkers": workers}
    tmp = path.with_suffix(".tif.part")
    with tifffile.TiffWriter(tmp, bigtiff=True) as tw:
        tw.write(levels[0], subifds=len(levels) - 1, description=description, software="roman_pipeline", **opts)
        for lv in levels[1:]:
            tw.write(lv, subfiletype=1, **opts)
    tmp.replace(path)
    return {"levels": [list(lv.shape[:2]) for lv in levels], "bytes": path.stat().st_size}


def write_fits(data: np.ndarray, filters: list[str], req: BoxRequest, path: Path, units: str,
               render_key: str = "") -> dict:
    from astropy.io import fits

    w = output_wcs(req)
    h = fits.Header()
    h["CTYPE1"], h["CTYPE2"] = "RA---TAN", "DEC--TAN"
    h["CRVAL1"], h["CRVAL2"] = req.ra, req.dec
    h["CRPIX1"], h["CRPIX2"] = w["crpix"]
    h["CD1_1"], h["CD1_2"], h["CD2_1"], h["CD2_2"] = -req.scale_arcsec / 3600, 0.0, 0.0, req.scale_arcsec / 3600
    h["BUNIT"] = "MJy/sr"
    h["COMMENT"] = units
    if render_key:      # the FITS of a skybox render: the render's grid; values unstretched (no display profile)
        h["RENDKEY"] = (render_key, "skybox render with the same box and pixel grid")
        h["COMMENT"] = "Science values (MJy/sr); the render's display profile applies to its PNG only."
    hdus = [fits.PrimaryHDU()]
    for f, plane in zip(filters, data):
        hd = h.copy()
        hd["EXTNAME"] = f
        hd["FILTER"] = f
        hdus.append(fits.ImageHDU(np.asarray(plane), hd))
    tmp = path.with_suffix(".fits.part")
    fits.HDUList(hdus).writeto(tmp, overwrite=True)
    tmp.replace(path)
    return {"bytes": path.stat().st_size, "extensions": filters}


# --- the export ------------------------------------------------------------------------------

def run_export(cfg: Config, man: Manifest, ereq: ExportRequest, out_dir: Path, prog: Progress,
               cancelled=lambda: False) -> dict:
    t0 = time.time()
    out_dir.mkdir(parents=True, exist_ok=True)
    layers = [_Layer(r, op) for r, op in ereq.layers()]
    base = layers[0].req
    W, H = base.size_px
    fmts = tuple(f.lower() for f in ereq.formats)
    timing: dict = {}
    budget = ereq.budget_gb
    for i, L in enumerate(layers):
        L.info["prefetch"] = _prefetch(cfg, man, L, prog, budget)
        if cancelled():
            return {"status": "cancelled"}
    timing["prefetch_s"] = round(time.time() - t0, 1)
    for L in layers:
        cover, k = _coarse(cfg, man, L, prog)
        L.fixed = _field_values(cfg, man, L, cover, k, prog)
        if cancelled():
            return {"status": "cancelled"}
    base = layers[0].req  # a new object when the JWST automatic filters were set (prefetch, coarse)
    timing["field_s"] = round(time.time() - t0 - timing["prefetch_s"], 1)

    raw = np.lib.format.open_memmap(out_dir / "work_rgba.npy", "w+", np.uint8, (H, W, 4))
    want_fits = "fits" in fmts
    cube = np.lib.format.open_memmap(out_dir / "work_data.npy", "w+", np.float32,
                                     (len(base.filters), H, W)) if want_fits else None
    if cube is not None:
        cube[:] = np.nan
    nbx, nby = math.ceil(W / BLOCK), math.ceil(H / BLOCK)
    done = empty = 0
    t1 = time.time()
    for by in range(nby):
        for bx in range(nbx):
            if cancelled():
                del raw
                return {"status": "cancelled"}
            x0, y0 = bx * BLOCK, by * BLOCK
            w, h = min(BLOCK, W - x0), min(BLOCK, H - y0)
            m = MARGIN
            ex0, ey0 = x0 - m, y0 - m
            rgb = None
            alpha = None
            for li, L in enumerate(layers):
                r = _render_block(cfg, man, L, ex0, ey0, w + 2 * m, h + 2 * m, prog, fixed=L.fixed,
                                  want="data" if (li == 0 and want_fits) else "")
                if r is None:
                    continue
                res = r[0]
                blk = res["rgba"][m:m + h, m:m + w]   # display order: row 0 = north
                if li == 0 and want_fits:
                    for b, f in enumerate(base.filters):
                        key = f"data_{f}"
                        if key in res.files:
                            cube[b, y0:y0 + h, x0:x0 + w] = res[key][m:m + h, m:m + w]
                c = blk[..., :3].astype(np.float32)
                a = blk[..., 3:4].astype(np.float32) / 255
                if rgb is None:
                    rgb, alpha = c, a
                else:
                    t = a * L.opacity
                    rgb = rgb * (1 - t) + c * t
                    alpha = np.maximum(alpha, a)
            if rgb is None:
                empty += 1
            else:
                raw[H - y0 - h:H - y0, x0:x0 + w, :3] = np.clip(rgb + 0.5, 0, 255).astype(np.uint8)
                raw[H - y0 - h:H - y0, x0:x0 + w, 3] = (alpha[..., 0] * 255 + 0.5).astype(np.uint8)
            done += 1
            el = time.time() - t1
            prog.set("blocks", f"{done}/{nbx * nby} blocks, {el:.0f} s, about {el / done * (nbx * nby - done):.0f} s left")
            prog.set_files("blocks", done, nbx * nby)
    timing["blocks_s"] = round(time.time() - t1, 1)
    raw.flush()

    wcs = output_wcs(base)
    meta = {"request": asdict(ereq), "layers": [{"request": asdict(L.req), "opacity": L.opacity, "fixed": L.fixed,
                                                 "info": L.info} for L in layers],
            "size": [W, H], "blocks": {"n": nbx * nby, "empty": empty, "size": BLOCK, "margin": MARGIN},
            "wcs": wcs, "wcs_display": display_wcs(base),
            "orientation": "TIFF/PNG: row 0 = north, column 0 = east (wcs_display). FITS: row 0 = south (wcs)."}
    files = {}
    t2 = time.time()
    if "tiff" in fmts:
        prog.set("write", "tiled BigTIFF")
        desc = json.dumps({"wcs_display": meta["wcs_display"], "filters": list(base.filters),
                           "profile": (base.profile or {}).get("name"), "telescope": base.telescope})
        files["image.tif"] = write_tiff(raw, out_dir / "image.tif", desc)
    if "png" in fmts:
        prog.set("write", "PNG")
        from PIL import Image

        Image.fromarray(np.asarray(raw), "RGBA").save(out_dir / "image.png", compress_level=6)
        files["image.png"] = {"bytes": (out_dir / "image.png").stat().st_size}
    if cube is not None:
        prog.set("write", "FITS")
        cube.flush()
        files["image.fits"] = write_fits(cube, list(base.filters), base, out_dir / "image.fits",
                                         "combined, sky-offset matched, no hole filling, no PSF matching",
                                         render_key=ereq.render_key)
        del cube
        (out_dir / "work_data.npy").unlink()
    del raw
    (out_dir / "work_rgba.npy").unlink()
    timing["write_s"] = round(time.time() - t2, 1)
    timing["total_s"] = round(time.time() - t0, 1)
    meta["files"] = files
    meta["timing"] = timing
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=2, default=str))
    prog.set("done", f"{timing['total_s']} s")
    return {"status": "done", **meta}



def composite_skybox(cfg: Config, base_key: str, top_key: str, opacity: float = 0.7, mode: str = "overlay") -> dict:
    """Blend two stored skybox renders of the same grid (for example Roman and JWST).

    overlay: top over base, with the top alpha x opacity. Both renders must have
    the same WCS (same ra, dec, w, h, scale); otherwise the pixels do not correspond.
    """
    import hashlib

    from PIL import Image

    d = cfg.products_dir / "skybox"
    if not 0 <= opacity <= 1:
        raise ValueError("opacity must be 0..1")
    if mode != "overlay":
        raise ValueError("mode must be overlay")
    metas = []
    for k in (base_key, top_key):
        if not k.isalnum() or not (d / f"{k}.json").exists():
            raise ValueError(f"unknown skybox key {k!r}")
        metas.append(json.loads((d / f"{k}.json").read_text()))
    wa, wb = metas[0]["wcs"], metas[1]["wcs"]
    for f in ("crval", "naxis", "cdelt"):
        if not np.allclose(np.array(wa[f], float), np.array(wb[f], float), rtol=0, atol=1e-9):
            raise ValueError(f"the two renders have different grids ({f}: {wa[f]} vs {wb[f]}); "
                             "render both with the same ra, dec, w, h and scale")
    key = "c" + hashlib.sha1(f"{base_key}|{top_key}|{opacity}|{mode}".encode()).hexdigest()[:15]
    out = d / f"{key}.png"
    if not out.exists():
        a = np.asarray(Image.open(d / metas[0]["png"]).convert("RGBA"), np.float32) / 255
        b = np.asarray(Image.open(d / metas[1]["png"]).convert("RGBA"), np.float32) / 255
        t = b[..., 3:4] * opacity
        rgb = a[..., :3] * (1 - t) + b[..., :3] * t
        alpha = np.maximum(a[..., 3:4], b[..., 3:4])
        img = (np.concatenate([rgb, alpha], axis=-1) * 255 + 0.5).astype(np.uint8)
        Image.fromarray(img, "RGBA").save(out, compress_level=3)
        info = {"status": "done", "key": key, "png": out.name, "mode": mode, "opacity": opacity,
                "base": {"key": base_key, "telescope": metas[0].get("telescope", "roman"),
                         "filters": metas[0]["request"]["filters"]},
                "top": {"key": top_key, "telescope": metas[1].get("telescope", "roman"),
                        "filters": metas[1]["request"]["filters"]},
                "wcs": wa}
        (d / f"{key}.json").write_text(json.dumps(info, indent=2, default=str))
    return json.loads((d / f"{key}.json").read_text())
