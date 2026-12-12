"""Sky geometry for the target registry (docs/targets-design.md 4.2, 10.3). Standard library only: the
API Lambda, the local API and the worker all use it.

All positions are ICRS degrees. A polygon is checked and compared on the tangent (gnomonic) plane at
its centre, the normalised mean of the vertex unit vectors. That handles RA = 0/360 and the poles.
Tangent-plane coordinates: xi to the east, eta to the north, in degrees.
"""

from __future__ import annotations

import math

POINT_RADIUS_DEG = 5 / 3600          # a point target counts as a circle of 5" (section 10.3)
MAX_TARGET_RADIUS_DEG = 0.5          # target polygon: largest vertex distance from the centre
MAX_SEARCH_RADIUS_DEG = 1.0          # ?near= radius and ?poly= size
MIN_AREA_ARCSEC2 = 1.0
MAX_VERTICES = 64


class GeomError(ValueError):
    pass


def unit(ra: float, dec: float) -> tuple[float, float, float]:
    a, d = math.radians(ra), math.radians(dec)
    return math.cos(d) * math.cos(a), math.cos(d) * math.sin(a), math.sin(d)


def radec(v) -> tuple[float, float]:
    x, y, z = v
    n = math.sqrt(x * x + y * y + z * z)
    if n == 0:
        raise GeomError("the vertices have no defined centre")
    return math.degrees(math.atan2(y, x)) % 360.0, math.degrees(math.asin(max(-1.0, min(1.0, z / n))))


def separation(ra1: float, dec1: float, ra2: float, dec2: float) -> float:
    """Angular distance in degrees (atan2 form: exact at small and large angles)."""
    a, b = unit(ra1, dec1), unit(ra2, dec2)
    cx, cy, cz = a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]
    return math.degrees(math.atan2(math.sqrt(cx * cx + cy * cy + cz * cz), a[0] * b[0] + a[1] * b[1] + a[2] * b[2]))


def centre(points) -> tuple[float, float]:
    """The normalised mean of the unit vectors."""
    sx = sy = sz = 0.0
    for ra, dec in points:
        x, y, z = unit(ra, dec)
        sx, sy, sz = sx + x, sy + y, sz + z
    return radec((sx, sy, sz))


def project(ra: float, dec: float, ra0: float, dec0: float) -> tuple[float, float]:
    """Gnomonic projection at (ra0, dec0): (xi east, eta north) in degrees."""
    a, d = math.radians(ra), math.radians(dec)
    a0, d0 = math.radians(ra0), math.radians(dec0)
    cosc = math.sin(d0) * math.sin(d) + math.cos(d0) * math.cos(d) * math.cos(a - a0)
    if cosc <= 1e-9:
        raise GeomError("a vertex is 90 degrees or more from the centre")
    xi = math.cos(d) * math.sin(a - a0) / cosc
    eta = (math.cos(d0) * math.sin(d) - math.sin(d0) * math.cos(d) * math.cos(a - a0)) / cosc
    return math.degrees(xi), math.degrees(eta)


def signed_area(pts) -> float:
    """Shoelace area on the (xi, eta) plane (positive = turning from east to north)."""
    n = len(pts)
    return sum(pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1] for i in range(n)) / 2


def _orient(a, b, c) -> int:
    v = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    return 0 if abs(v) < 1e-15 else (1 if v > 0 else -1)


def _on_segment(a, b, p) -> bool:
    return min(a[0], b[0]) - 1e-15 <= p[0] <= max(a[0], b[0]) + 1e-15 and \
        min(a[1], b[1]) - 1e-15 <= p[1] <= max(a[1], b[1]) + 1e-15


def segments_intersect(p1, p2, p3, p4) -> bool:
    """True when the closed segments touch or cross."""
    o1, o2, o3, o4 = _orient(p1, p2, p3), _orient(p1, p2, p4), _orient(p3, p4, p1), _orient(p3, p4, p2)
    if o1 != o2 and o3 != o4:
        return True
    return (o1 == 0 and _on_segment(p1, p2, p3)) or (o2 == 0 and _on_segment(p1, p2, p4)) or \
        (o3 == 0 and _on_segment(p3, p4, p1)) or (o4 == 0 and _on_segment(p3, p4, p2))


def is_simple(pts) -> bool:
    """No two non-neighbouring edges touch, and neighbouring edges do not fold back."""
    n = len(pts)
    for i in range(n):
        a, b = pts[i], pts[(i + 1) % n]
        if a == b:
            return False
        for j in range(i + 1, n):
            c, d = pts[j], pts[(j + 1) % n]
            if j == i + 1 or (i == 0 and j == n - 1):
                # neighbours share one vertex; they must not overlap along a line
                shared = b if j == i + 1 else a
                other_i = a if j == i + 1 else b
                other_j = d if j == i + 1 else c
                if _orient(other_i, shared, other_j) == 0 and \
                        (other_j[0] - shared[0]) * (other_i[0] - shared[0]) + \
                        (other_j[1] - shared[1]) * (other_i[1] - shared[1]) > 0:
                    return False
                continue
            if segments_intersect(a, b, c, d):
                return False
    return True


def point_in(pt, poly_pts) -> bool:
    """Ray casting on the plane; a point on an edge counts as inside."""
    x, y = pt
    n = len(poly_pts)
    inside = False
    for i in range(n):
        a, b = poly_pts[i], poly_pts[(i + 1) % n]
        if _orient(a, b, pt) == 0 and _on_segment(a, b, pt):
            return True
        if (a[1] > y) != (b[1] > y):
            xc = a[0] + (y - a[1]) * (b[0] - a[0]) / (b[1] - a[1])
            if x < xc:
                inside = not inside
    return inside


def _seg_dist(p, a, b) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    L = dx * dx + dy * dy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L))
    return math.hypot(p[0] + 0 - (a[0] + t * dx), p[1] - (a[1] + t * dy))


def check_polygon(poly, max_radius: float = MAX_TARGET_RADIUS_DEG, min_area_arcsec2: float = MIN_AREA_ARCSEC2) -> dict:
    """The checks of section 10.3. Returns {"polygon": vertices (rounded 1e-7 deg, turning from north
    to east: position angle increasing), "centre": [ra, dec], "radius": max vertex distance (deg),
    "area_arcsec2"}. Raises GeomError with the rule that failed."""
    if not isinstance(poly, (list, tuple)) or not 3 <= len(poly) <= MAX_VERTICES:
        raise GeomError(f"a polygon has 3 to {MAX_VERTICES} vertices")
    pts = []
    for v in poly:
        if not (isinstance(v, (list, tuple)) and len(v) == 2):
            raise GeomError("each vertex is [ra, dec]")
        try:
            ra, dec = float(v[0]), float(v[1])
        except (TypeError, ValueError):
            raise GeomError("vertices must be numbers") from None
        if not (math.isfinite(ra) and math.isfinite(dec) and 0 <= ra < 360 and -90 <= dec <= 90):
            raise GeomError("vertices: 0 <= ra < 360 and -90 <= dec <= 90 degrees")
        pts.append((round(ra, 7), round(dec, 7)))
    c = centre(pts)
    radius = max(separation(c[0], c[1], ra, dec) for ra, dec in pts)
    if radius > max_radius:
        raise GeomError(f"the polygon must fit in {max_radius:g} degree from its centre "
                        f"(largest vertex distance {radius:.3f})")
    plane = [project(ra, dec, *c) for ra, dec in pts]
    if not is_simple(plane):
        raise GeomError("the polygon crosses itself")
    area = signed_area(plane)
    a_arcsec2 = abs(area) * 3600.0 ** 2
    if a_arcsec2 < min_area_arcsec2:
        raise GeomError(f"the polygon area is below {min_area_arcsec2:g} square arcsec")
    if area > 0:                      # store turning from north to east (east of north): negative here
        pts.reverse()
    return {"polygon": [list(p) for p in pts], "centre": [round(c[0], 7), round(c[1], 7)],
            "radius": radius, "area_arcsec2": a_arcsec2}


def check_point(pos) -> list[float]:
    if not (isinstance(pos, (list, tuple)) and len(pos) == 2):
        raise GeomError("position is [ra, dec]")
    try:
        ra, dec = float(pos[0]), float(pos[1])
    except (TypeError, ValueError):
        raise GeomError("position must be numbers") from None
    if not (math.isfinite(ra) and math.isfinite(dec) and 0 <= ra < 360 and -90 <= dec <= 90):
        raise GeomError("position: 0 <= ra < 360 and -90 <= dec <= 90 degrees")
    return [round(ra, 7), round(dec, 7)]


# --- shapes and tests ----------------------------------------------------------------------------

def shape(target: dict) -> dict:
    """A target's shape for the tests: {"centre", "radius", "polygon"|None}."""
    if target.get("polygon"):
        poly = [tuple(map(float, v)) for v in target["polygon"]]
        c = centre(poly)
        return {"centre": c, "radius": max(separation(*c, *v) for v in poly), "polygon": poly}
    ra, dec = map(float, target["position"])
    return {"centre": (ra, dec), "radius": POINT_RADIUS_DEG, "polygon": None}


def footprint_shape(poly) -> dict:
    """A search footprint (render corners or ?poly=): the same form as shape()."""
    p = [tuple(map(float, v)) for v in poly]
    c = centre(p)
    return {"centre": c, "radius": max(separation(*c, *v) for v in p), "polygon": p}


def circle_shape(ra: float, dec: float, radius: float) -> dict:
    return {"centre": (float(ra), float(dec)), "radius": float(radius), "polygon": None}


def intersects(a: dict, b: dict) -> bool:
    """True when two shapes (circle or polygon) share any area, on the plane at the midpoint."""
    d = separation(*a["centre"], *b["centre"])
    if d > a["radius"] + b["radius"] + 1e-12:
        return False                               # bounding circles apart
    if a["polygon"] is None and b["polygon"] is None:
        return True
    mid = centre([a["centre"], b["centre"]])

    def plane(s):
        return [project(ra, dec, *mid) for ra, dec in s["polygon"]] if s["polygon"] else None

    pa, pb = plane(a), plane(b)
    if pa is None or pb is None:                   # circle against polygon
        circ, poly = (a, pb) if pa is None else (b, pa)
        cp = project(*circ["centre"], *mid)
        if point_in(cp, poly):
            return True
        r = circ["radius"]
        return any(_seg_dist(cp, poly[i], poly[(i + 1) % len(poly)]) <= r for i in range(len(poly)))
    if any(point_in(p, pb) for p in pa) or any(point_in(p, pa) for p in pb):
        return True
    for i in range(len(pa)):
        for j in range(len(pb)):
            if segments_intersect(pa[i], pa[(i + 1) % len(pa)], pb[j], pb[(j + 1) % len(pb)]):
                return True
    return False
