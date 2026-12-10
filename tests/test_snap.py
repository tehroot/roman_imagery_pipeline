"""Grid snapping of interactive skybox requests (skybox.snap_request)."""

import math

import numpy as np
import pytest

from roman_pipeline.skybox import (SNAP_GRID_PX, SNAP_SCALE_BASE, BoxRequest, snap_request, tan_inverse_deg,
                                   tan_project)


def req(ra, dec, w=2.0, h=1.6, scale=0.11, **kw):
    return BoxRequest(ra=ra, dec=dec, width_arcmin=w, height_arcmin=h, scale_arcsec=scale, **kw).normalised()


def corners(r):
    hw, hh = r.width_arcmin / 120, r.height_arcmin / 120
    return [tan_inverse_deg(sx * hw, sy * hh, r.ra, r.dec) for sx in (-1, 1) for sy in (-1, 1)]


def contains(outer, inner, tol_px=0.5):
    """Every corner of inner lies inside outer (in outer's tangent plane), within tol_px pixels."""
    ra, dec = np.array(corners(inner)).T
    xi, eta = tan_project(ra, dec, outer.ra, outer.dec)           # arcmin
    tol = tol_px * outer.scale_arcsec / 60
    return bool(np.all(np.abs(xi) <= outer.width_arcmin / 2 + tol) and np.all(np.abs(eta) <= outer.height_arcmin / 2 + tol))


@pytest.mark.parametrize("ra,dec,w,h,scale", [
    (206.568, 49.27, 2.0, 1.6, 0.11), (50.2, -37.6, 4.7, 4.7, 0.055), (150.1, 2.2, 0.3, 0.2, 0.02),
    (83.8, -5.4, 7.5, 3.0, 0.44), (0.0005, 10.0, 1.0, 1.0, 0.11), (359.9995, -60.0, 1.0, 1.0, 0.08),
])
def test_snapped_box_is_on_the_grid_and_contains_the_request(ra, dec, w, h, scale):
    r = req(ra, dec, w, h, scale)
    s = snap_request(r)
    W, H = s.size_px
    assert W % SNAP_GRID_PX == 0 and H % SNAP_GRID_PX == 0
    k = 2 * math.log2(s.scale_arcsec / SNAP_SCALE_BASE)
    assert abs(k - round(k)) < 1e-9 and 2 ** -0.25 <= s.scale_arcsec / r.scale_arcsec <= 2 ** 0.25 + 1e-9
    # same grid: a request with the scale already on the ladder is contained exactly
    on_ladder = req(ra, dec, w, h, s.scale_arcsec)
    assert contains(snap_request(on_ladder), on_ladder)
    assert snap_request(s) == s                                     # idempotent
    assert s.filters == r.filters and s.profile == r.profile and s.telescope == r.telescope


def test_nearby_requests_share_one_box_and_neighbours_get_another():
    base = req(206.568, 49.27, 2.0, 1.6, 0.11)
    s = snap_request(base)
    step = SNAP_GRID_PX * s.scale_arcsec / 3600
    # small pans and a slightly different zoom inside the same grid cell -> the same box (same cache key)
    same = 0
    for d_ra, d_dec, sc in ((0.0002, 0.0, 0.11), (0.0, -0.0003, 0.11), (0.0001, 0.0001, 0.105), (0, 0, 0.12)):
        same += snap_request(req(base.ra + d_ra, base.dec + d_dec, 2.0, 1.6, sc)) == s
    assert same >= 3
    # a pan by several grid steps -> a different box
    far = snap_request(req(base.ra, base.dec + 3 * step, 2.0, 1.6, 0.11))
    assert far != s and abs(far.dec - s.dec - 3 * step) < 1e-9


def test_no_snapping_near_poles_or_beyond_the_size_limit():
    polar = req(10.0, 88.0, 2.0, 2.0, 0.11)
    assert snap_request(polar) == polar
    big = req(10.0, 20.0, 15.0, 15.0, 0.11)                         # 8182 px: snapping would exceed 8192
    assert snap_request(big) == big


def test_cloud_skybox_jobs_take_a_snap_flag():
    from roman_pipeline.cloud import jobs

    lim = {"max_budget_gb": 20.0}
    spec = {"ra": 1, "dec": 2, "w": 1, "h": 1, "scale": 0.11}
    assert "snap" not in jobs.check_spec("skybox", spec, lim)
    assert jobs.check_spec("skybox", {**spec, "snap": False}, lim)["snap"] is False
    with pytest.raises(jobs.JobError, match="snap"):
        jobs.check_spec("skybox", {**spec, "snap": "no"}, lim)
