"""cloud/skygeom.py against astropy (docs/targets-design.md 15.2: 10 000 random cases, RA = 0/360, poles)."""

import math

import numpy as np
import pytest

from roman_pipeline.cloud import skygeom as sg


def _rand_centres(rng, n):
    ra = rng.uniform(0, 360, n)
    dec = np.degrees(np.arcsin(rng.uniform(-1, 1, n)))
    # force the hard places into the sample: RA near 0/360 and both poles
    k = n // 5
    ra[:k] = rng.choice([0.0, 359.9999, 0.0001], k)
    dec[k:2 * k] = rng.choice([89.99, -89.99, 89.5, -89.5], k)
    return ra, dec


def test_separation_matches_astropy():
    from astropy import units as u
    from astropy.coordinates import SkyCoord

    rng = np.random.default_rng(1)
    ra1, dec1 = _rand_centres(rng, 10_000)
    ra2 = (ra1 + rng.normal(0, 0.5, 10_000)) % 360
    dec2 = np.clip(dec1 + rng.normal(0, 0.5, 10_000), -90, 90)
    ref = SkyCoord(ra1 * u.deg, dec1 * u.deg).separation(SkyCoord(ra2 * u.deg, dec2 * u.deg)).deg
    got = np.array([sg.separation(*a) for a in zip(ra1, dec1, ra2, dec2)])
    assert np.max(np.abs(got - ref)) < 1e-9


def test_projection_matches_astropy_tan():
    from astropy.wcs import WCS

    rng = np.random.default_rng(2)
    ra0, dec0 = _rand_centres(rng, 200)
    for a0, d0 in zip(ra0, dec0):
        w = WCS(naxis=2)
        w.wcs.ctype = ["RA---TAN", "DEC--TAN"]
        w.wcs.crval = [a0, d0]
        w.wcs.crpix = [1, 1]                      # FITS 1-based: pixel 0 (origin 0) = the centre
        w.wcs.cdelt = [1, 1]
        pts = [((a0 + dx) % 360, float(np.clip(d0 + dy, -90, 90))) for dx, dy in rng.normal(0, 0.3, (5, 2))]
        for ra, dec in pts:
            if sg.separation(a0, d0, ra, dec) > 5:
                continue
            x, y = w.wcs_world2pix([[ra, dec]], 0)[0]
            xi, eta = sg.project(ra, dec, a0, d0)
            # astropy's TAN with cdelt +1: x grows with RA (east) like xi, y with dec (north) like eta
            assert xi == pytest.approx(x, abs=1e-8) and eta == pytest.approx(y, abs=1e-8)


def test_point_in_polygon_matches_matplotlib_on_the_same_plane():
    from matplotlib.path import Path

    rng = np.random.default_rng(3)
    ra0, dec0 = _rand_centres(rng, 10_000)
    agree = 0
    for a0, d0 in zip(ra0, dec0):
        n = int(rng.integers(3, 9))
        ang = np.sort(rng.uniform(0, 2 * np.pi, n))
        r = rng.uniform(0.05, 0.4, n)
        plane = [(float(ri * np.cos(t)), float(ri * np.sin(t))) for ri, t in zip(r, ang)]   # star-shaped: simple
        p = (float(rng.uniform(-0.45, 0.45)), float(rng.uniform(-0.45, 0.45)))
        ref = Path(plane).contains_point(p)
        got = sg.point_in(p, plane)
        agree += ref == got
    # matplotlib and ray casting differ only for points exactly on an edge (probability ~0 here)
    assert agree == 10_000


def test_check_polygon_rules_and_order():
    sq = [[69.24, -61.81], [69.23, -61.81], [69.23, -61.812], [69.24, -61.812]]
    out = sg.check_polygon(sq)
    # stored turning from north to east: negative signed area on the (xi east, eta north) plane
    plane = [sg.project(*v, *out["centre"]) for v in out["polygon"]]
    assert sg.signed_area(plane) < 0
    assert sg.check_polygon(list(reversed(sq)))["polygon"] == out["polygon"]
    for bad, text in ((sq[:2], "3 to 64"), ([[0, 0]] * 65, "3 to 64"),
                      ([[69.24, -61.81], [69.23, -61.812], [69.23, -61.81], [69.24, -61.812]], "crosses"),
                      ([[10, 0], [11.5, 0], [11.5, 1], [10, 1]], "fit in"),
                      ([[10, 0], [10.0000001, 0], [10.0000001, 0.0000001]], "area"),
                      ([[400, 0], [1, 0], [1, 1]], "0 <= ra")):
        with pytest.raises(sg.GeomError, match=text):
            sg.check_polygon(bad)


def test_polygons_across_ra_zero_and_at_the_poles():
    across = sg.check_polygon([[359.95, 10.0], [0.05, 10.0], [0.05, 10.1], [359.95, 10.1]])
    assert across["area_arcsec2"] == pytest.approx(0.1 * math.cos(math.radians(10.05)) * 0.1 * 3600 ** 2, rel=2e-3)
    t = sg.shape(across)
    assert sg.intersects(t, sg.circle_shape(0.0, 10.05, 0.01))
    assert sg.intersects(t, sg.footprint_shape([[359.99, 10.04], [0.01, 10.04], [0.01, 10.06], [359.99, 10.06]]))
    assert not sg.intersects(t, sg.circle_shape(180.0, 10.05, 1.0))
    pole = sg.check_polygon([[0, 89.9], [90, 89.9], [180, 89.9], [270, 89.9]])     # around the north pole
    assert abs(pole["centre"][1] - 90) < 1e-6
    ps = sg.shape(pole)
    assert sg.intersects(ps, sg.circle_shape(45.0, 89.99, 0.001))           # inside, near the pole
    assert not sg.intersects(ps, sg.circle_shape(45.0, 89.5, 0.05))          # outside the ring of vertices


def test_point_target_is_a_5_arcsec_circle():
    t = sg.shape({"position": [69.229706, -61.813353]})
    assert sg.intersects(t, sg.circle_shape(69.2297, -61.8134, 0.01))
    off = 4.9 / 3600 / math.cos(math.radians(61.813353))
    assert sg.intersects(t, sg.circle_shape(69.229706 + off * 2, -61.813353, 4.95 / 3600))
    assert not sg.intersects(t, sg.circle_shape(71.229706, -61.813353, 0.5))       # 2 deg of RA = 0.94 deg here
