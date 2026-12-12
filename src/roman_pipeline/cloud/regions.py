"""Regions of the render analysis, phase 2 (docs/analysis-design.md section 4). Pure Python: the API
Lambda, the local API and the worker all check regions with this module.

A region: {"name": "...", "poly": [[ra, dec], ...], "control": "<name>" | null, "mask_sources": true}.
With the render's WCS (its <key>.json "wcs") the geometry is checked too: inside the render, simple
polygon, area of at least MIN_AREA_PX pixels. A bad region raises RegionError with its name.
"""

from __future__ import annotations

import math
import re

MAX_REGIONS = 50          # owner decision 2026-12-11 (the sky map allows 20)
MAX_VERTICES = 64
MIN_AREA_PX = 100
NAME_RE = re.compile(r"[A-Za-z0-9_ -]{1,40}")


class RegionError(ValueError):
    def __init__(self, text: str, region: str | None = None):
        super().__init__(text)
        self.region = region

    def job_text(self) -> str:
        """The text for a job error: 'region "<name>": <text>' (error_region() reads the name back)."""
        return f'region "{self.region}": {self}' if self.region else str(self)


JOB_ERROR_RE = re.compile(r'region "([A-Za-z0-9_ -]{1,40})": ')


def error_region(error: str | None) -> str | None:
    """The region name of a job error made by RegionError.job_text, else None."""
    m = JOB_ERROR_RE.match(error or "")
    return m.group(1) if m else None


def sky_to_pixel(ra: float, dec: float, wcs: dict) -> tuple[float, float]:
    """ICRS degrees -> 0-based FITS pixel (x, y; row 0 = south) of a render's TAN WCS
    (crval, crpix 1-based, cdelt deg/px, pc)."""
    ra0, dec0 = (math.radians(v) for v in wcs["crval"])
    a, d = math.radians(ra), math.radians(dec)
    cosc = math.sin(dec0) * math.sin(d) + math.cos(dec0) * math.cos(d) * math.cos(a - ra0)
    if cosc <= 0:
        raise RegionError("a vertex is on the far side of the sky")
    xi = math.degrees(math.cos(d) * math.sin(a - ra0) / cosc)
    eta = math.degrees((math.cos(dec0) * math.sin(d) - math.sin(dec0) * math.cos(d) * math.cos(a - ra0)) / cosc)
    (p11, p12), (p21, p22) = wcs["pc"]
    c1, c2 = wcs["cdelt"]
    # [xi, eta] = PC . diag(cdelt) . [x - crpix1, y - crpix2]  ->  solve for the pixel offsets
    m11, m12, m21, m22 = p11 * c1, p12 * c2, p21 * c1, p22 * c2
    det = m11 * m22 - m12 * m21
    dx = (m22 * xi - m12 * eta) / det
    dy = (-m21 * xi + m11 * eta) / det
    return dx + wcs["crpix"][0] - 1, dy + wcs["crpix"][1] - 1


def _segments_cross(p1, p2, p3, p4) -> bool:
    def orient(a, b, c):
        v = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
        return 0 if abs(v) < 1e-12 else (1 if v > 0 else -1)
    o1, o2, o3, o4 = orient(p1, p2, p3), orient(p1, p2, p4), orient(p3, p4, p1), orient(p3, p4, p2)
    return o1 != o2 and o3 != o4 and 0 not in (o1, o2, o3, o4)


def _simple(pts: list[tuple[float, float]]) -> bool:
    n = len(pts)
    for i in range(n):
        for j in range(i + 1, n):
            if j == i + 1 or (i == 0 and j == n - 1):
                continue                       # neighbouring edges share a vertex
            if _segments_cross(pts[i], pts[(i + 1) % n], pts[j], pts[(j + 1) % n]):
                return False
    return True


def _area(pts: list[tuple[float, float]]) -> float:
    return abs(sum(pts[i][0] * pts[(i + 1) % len(pts)][1] - pts[(i + 1) % len(pts)][0] * pts[i][1]
                   for i in range(len(pts)))) / 2


def normalise_regions(regions, wcs: dict | None = None, naxis: list[int] | None = None) -> list[dict]:
    """Checked regions with rounded vertices (1e-7 degree) and explicit defaults, so that the same
    regions always give the same parameter hash. With wcs and naxis also the geometry."""
    if regions is None:
        return []
    if not isinstance(regions, list):
        raise RegionError("regions must be a list")
    if len(regions) > MAX_REGIONS:
        raise RegionError(f"at most {MAX_REGIONS} regions", str((regions[MAX_REGIONS] or {}).get("name", ""))
                          if isinstance(regions[MAX_REGIONS], dict) else None)
    out, names = [], set()
    for r in regions:
        if not isinstance(r, dict):
            raise RegionError("each region must be an object")
        name = r.get("name")
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            raise RegionError("name: 1 to 40 characters from letters, digits, space, _ and -",
                              name if isinstance(name, str) else None)
        if name in names:
            raise RegionError("names must be unique", name)
        names.add(name)
        unknown = sorted(set(r) - {"name", "poly", "control", "mask_sources"})
        if unknown:
            raise RegionError(f"unknown region keys: {', '.join(unknown)}", name)
        poly = r.get("poly")
        if not isinstance(poly, list) or not 3 <= len(poly) <= MAX_VERTICES:
            raise RegionError(f"poly must have 3 to {MAX_VERTICES} vertices", name)
        pts = []
        for v in poly:
            if not (isinstance(v, (list, tuple)) and len(v) == 2):
                raise RegionError("each vertex is [ra, dec]", name)
            try:
                ra, dec = float(v[0]), float(v[1])
            except (TypeError, ValueError):
                raise RegionError("vertices must be numbers", name) from None
            if not (math.isfinite(ra) and math.isfinite(dec) and 0 <= ra < 360 and -90 <= dec <= 90):
                raise RegionError("vertices: ra 0..360, dec -90..90 degrees", name)
            pts.append([round(ra, 7), round(dec, 7)])
        ms = r.get("mask_sources", True)
        if not isinstance(ms, bool):
            raise RegionError("mask_sources must be true or false", name)
        ctl = r.get("control")
        if ctl is not None and not isinstance(ctl, str):
            raise RegionError("control must be a region name or null", name)
        out.append({"name": name, "poly": pts, "control": ctl, "mask_sources": ms})
    for r in out:
        if r["control"] is not None and (r["control"] == r["name"] or r["control"] not in names):
            raise RegionError("control must name another region in the list", r["name"])
    if wcs is not None and naxis is not None:
        W, H = naxis
        for r in out:
            px = [sky_to_pixel(ra, dec, wcs) for ra, dec in r["poly"]]
            if not all(-0.5 <= x <= W - 0.5 and -0.5 <= y <= H - 0.5 for x, y in px):
                raise RegionError("the region is not inside the render", r["name"])
            if not _simple(px):
                raise RegionError("the polygon crosses itself", r["name"])
            if _area(px) < MIN_AREA_PX:
                raise RegionError(f"the region is smaller than {MIN_AREA_PX} pixels", r["name"])
    return out
