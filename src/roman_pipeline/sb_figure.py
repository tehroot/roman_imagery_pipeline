"""The SB-map figure for export (docs/analysis-design.md section 3 item 4): sb_figure.png.

The same data and colour scale as sb_map.png (render_analysis.sb_map_png): the background-subtracted
image (render_analysis.subtract_backgrounds), Gaussian-smoothed with sigma = smooth_px, in AB
mag/arcsec2, white at white_mu, black at black_mu. North up, east left (the render grid). Added: a
colour bar, labelled contours, a scale bar in arcsec, N and E arrows, a title, a method footer, and
the phase-2 region outlines (controls dashed). Only facts, no verdict words.

The figure is made from the stored result and the render FITS, so results made before this file
existed get it on demand, with no new analysis.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

NO_DATA = "#b9c7dc"           # pixels with no data (transparent in sb_map.png)


def _nice_arcsec(width_arcsec: float) -> float:
    target = width_arcsec / 5
    for v in (0.5, 1, 2, 5, 10, 15, 20, 30, 60, 120, 300, 600):
        if v >= target:
            return float(v)
    return 600.0


def _title(result: dict, info: dict) -> str:
    sb = result.get("sb_map") or {}
    tel = str(info.get("telescope") or "").upper() or "telescope ?"
    progs = info.get("programs")
    if isinstance(progs, list) and progs:
        prog = ("program " if len(progs) == 1 else "programs ") + ", ".join(str(p) for p in progs[:6]) + \
               (" ..." if len(progs) > 6 else "")
    else:
        prog = "program ?"
    date = str(result.get("created") or result.get("_file_date") or "")[:10] or "date ?"
    ver = (result.get("versions") or {}).get("analysis", "?")
    return f"Render {result.get('render')}  |  {tel}  |  {prog}  |  {sb.get('band', '?')}  |  " \
           f"analysis {date} (UTC), version {ver}"


def make_sb_figure(fits_path: Path, info: dict, result: dict, out_path: Path) -> None:
    """Write sb_figure.png for a stored result (phase 1, or phase 1 + regions)."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from astropy.io import fits

    from .cloud.regions import sky_to_pixel
    from .render_analysis import (CONTOUR_COLOURS, _smooth_nan, bkg_box, mu_ab, sb_background_text, sb_source,
                                  subtract_backgrounds)

    with fits.open(fits_path) as hl:
        bands = [(h.header["EXTNAME"], np.asarray(h.data, np.float64), h.header) for h in hl[1:] if h.data is not None]
    H, W = bands[0][1].shape
    filters = [b[0] for b in bands]
    params = result["params"]
    sb = result.get("sb_map") or {}
    subs, _bk, box = subtract_backgrounds(bands, H, W)
    sm = _smooth_nan(sb_source(subs, filters), params["smooth_px"])
    black, white = float(sb.get("black_mu", params["black_mu"])), float(sb.get("white_mu", params["white_mu"]))
    with np.errstate(invalid="ignore", divide="ignore"):
        mu = mu_ab(sm)
    shown = np.where(np.isfinite(sm), np.where(np.isfinite(mu), mu, black), np.nan)   # as sb_map.png
    scale = float(result["grid"]["scale_arcsec"])

    aspect = H / W
    fig_w = 11.0
    fig = plt.figure(figsize=(fig_w, fig_w * aspect * 0.86 + 1.5), dpi=160)
    ax = fig.add_axes([0.04, 0.13, 0.80, 0.77])
    cax = fig.add_axes([0.87, 0.13, 0.022, 0.77])
    cmap = plt.get_cmap("gray_r").copy()                     # low mu (bright) = white
    cmap.set_bad(NO_DATA)
    im = ax.imshow(shown, origin="lower", cmap=cmap, vmin=white, vmax=black, interpolation="nearest")
    levels = sorted(float(c["mu"]) for c in sb.get("contours", [])) or list(params["sb_levels"])
    cols = {float(c["mu"]): c["colour"] for c in sb.get("contours", [])}
    colours = [cols.get(lv, CONTOUR_COLOURS[i % len(CONTOUR_COLOURS)]) for i, lv in enumerate(levels)]
    mu_c = np.where(np.isfinite(shown), shown, 99.0)
    cs = ax.contour(mu_c, levels=levels, colors=colours, linewidths=0.8)
    ax.clabel(cs, fmt=lambda v: f"{v:g}", fontsize=7, inline=True)
    cb = fig.colorbar(im, cax=cax)
    cb.set_label("surface brightness, AB mag/arcsec²")
    cb.ax.invert_yaxis()                                     # bright (low mu) at the top
    for lv, col in zip(levels, colours):
        if white <= lv <= black:
            cb.ax.axhline(lv, color=col, lw=1.5)

    # Regions of phase 2: outline and name; controls dashed.
    regions = result.get("regions") or []
    controls = {r["control"] for r in regions if r.get("control")}
    wcs = info.get("wcs") or {}
    for r in regions:
        px = [sky_to_pixel(a, d, wcs) for a, d in r["poly"]]
        xs, ys = [p[0] for p in px] + [px[0][0]], [p[1] for p in px] + [px[0][1]]
        dashed = r["name"] in controls
        ax.plot(xs, ys, color="#00b4d8", lw=1.1, ls=(0, (4, 3)) if dashed else "-")
        ax.text(max(xs) + 3, max(ys) + 3, r["name"], color="#00b4d8", fontsize=7,
                bbox={"facecolor": "black", "alpha": 0.45, "pad": 1, "lw": 0})

    # Scale bar and N/E arrows (directions from the WCS, so a rotated grid is drawn right).
    L = _nice_arcsec(W * scale)
    Lpx = L / scale
    x0, y0 = W * 0.04, H * 0.05
    ax.plot([x0, x0 + Lpx], [y0, y0], color="#ffd166", lw=2.5, solid_capstyle="butt")
    ax.text(x0 + Lpx / 2, y0 + H * 0.02, f'{L:g}"', color="#ffd166", ha="center", va="bottom", fontsize=9)
    ra0, dec0 = wcs.get("crval", [0, 0])
    cx, cy = sky_to_pixel(ra0, dec0, wcs)
    step = 10 * scale / 3600
    nx, ny = sky_to_pixel(ra0, dec0 + step, wcs)
    ex, ey = sky_to_pixel(ra0 + step / max(np.cos(np.radians(dec0)), 1e-6), dec0, wcs)
    ax0, ay0, alen = W * 0.92, H * 0.07, min(W, H) * 0.09
    for (tx, ty), lab in (((nx - cx, ny - cy), "N"), ((ex - cx, ey - cy), "E")):
        n = float(np.hypot(tx, ty)) or 1.0
        dx, dy = tx / n * alen, ty / n * alen
        ax.annotate("", xy=(ax0 + dx, ay0 + dy), xytext=(ax0, ay0),
                    arrowprops={"arrowstyle": "->", "color": "#ffd166", "lw": 1.5})
        ax.text(ax0 + dx * 1.22, ay0 + dy * 1.22, lab, color="#ffd166", ha="center", va="center", fontsize=10)
    ax.set_xticks([])
    ax.set_yticks([])
    ax.set_xlim(-0.5, W - 0.5)
    ax.set_ylim(-0.5, H - 0.5)

    fig.text(0.04, 0.955, _title(result, info), fontsize=10, ha="left", va="center")
    bg = sb.get("background") or sb_background_text(box if box else bkg_box(H, W))
    lv_text = ", ".join(f"{lv:g}" for lv in levels)
    foot = [f"Background: {bg}.",
            f"Smoothing: Gaussian sigma {float(params['smooth_px']):g} px ({float(params['smooth_px']) * scale:.2f}\").  "
            f"mu = 20.472 - 2.5 log10(I [MJy/sr]).  Pixel {scale:.3f}\".  North up, east left.",
            f"Grey scale: white at {white:g}, black at {black:g} mag/arcsec²; pixels at or below the background "
            f"are black; no data in light blue.  Contours at {lv_text} mag/arcsec² (colours as on the bar)."]
    if regions:
        foot.append("Regions: outlines in cyan, control regions dashed; values in result.json (regions).")
    fig.text(0.04, 0.085, "\n".join(foot), fontsize=7, ha="left", va="top")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp.png")
    fig.savefig(tmp, dpi=160)
    plt.close(fig)
    tmp.replace(out_path)


def ensure_sb_figure(out_dir: Path, fits_path: Path, info: dict, result: dict) -> dict:
    """Make out_dir/sb_figure.png if it is missing; return the result with the file listed."""
    fig = out_dir / "sb_figure.png"
    if not fig.exists():
        res = dict(result)
        if not res.get("created"):
            import datetime as dt

            res["_file_date"] = dt.datetime.fromtimestamp((out_dir / "result.json").stat().st_mtime,
                                                          dt.timezone.utc).strftime("%Y-%m-%d")
        make_sb_figure(fits_path, info, res, fig)
    files = list(result.get("files") or [])
    if "sb_figure.png" not in files:
        result = {**result, "files": files + ["sb_figure.png"]}
        (out_dir / "result.json").write_text(json.dumps(result, default=float))
    return result
