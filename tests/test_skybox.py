import math

import numpy as np
import pytest

from roman_pipeline.skybox import (BoxRequest, binning_for, output_wcs, overlaps_box, parse_s_region,
                                   tan_inverse_deg, tan_project)


def test_tan_roundtrip():
    for ra0, dec0 in [(50.67, -37.2), (10.0, 89.0), (359.9, 0.0)]:
        xi, eta = 3.0, -4.0  # arcmin
        ra, dec = tan_inverse_deg(xi / 60, eta / 60, ra0, dec0)
        x2, e2 = tan_project(np.array([ra]), np.array([dec]), ra0, dec0)
        assert math.isclose(float(x2[0]), xi, abs_tol=1e-9) and math.isclose(float(e2[0]), eta, abs_tol=1e-9)


def test_parse_and_overlap():
    poly = parse_s_region("POLYGON ICRS  50.268982694 -37.637614462 50.267112913 -37.561266912 "
                          "50.170822988 -37.562694612 50.172593177 -37.639046127")
    assert poly.shape == (4, 2)
    inside = BoxRequest(ra=50.22, dec=-37.60, width_arcmin=1, height_arcmin=1)
    far = BoxRequest(ra=50.22, dec=-36.60, width_arcmin=10, height_arcmin=10)
    edge = BoxRequest(ra=50.22, dec=-37.60 + (2.3 + 4.0) / 60, width_arcmin=10, height_arcmin=10)
    assert overlaps_box(poly, inside)
    assert not overlaps_box(poly, far)
    assert overlaps_box(poly, edge)  # box bottom edge reaches into the cell top


def test_request_validation_and_wcs():
    r = BoxRequest(ra=-10, dec=-37.2, width_arcmin=10, height_arcmin=5, scale_arcsec=0.11).normalised()
    assert r.ra == 350 and r.size_px == (5455, 2727)
    w = output_wcs(r)
    tl, tr, br, bl = w["corners_display_order"]
    assert tl[1] > bl[1]                     # top is north
    assert ((tl[0] - tr[0] + 180) % 360 - 180) > 0   # left is east (larger RA)
    with pytest.raises(ValueError):
        BoxRequest(ra=0, dec=0, width_arcmin=100, scale_arcsec=0.055).normalised()
    with pytest.raises(ValueError):
        BoxRequest(ra=0, dec=0, filters=("F158", "F213")).normalised()


def test_binning_for():
    assert binning_for(0.055) == 1 and binning_for(0.11) == 2 and binning_for(0.22) == 4


def test_box_in_cell_crops_to_box():
    from roman_pipeline.skybox import box_in_cell

    # A 5000 px cell at 0.11"/px (binned 2: 2500 px), TAN centre at the cell centre.
    req = BoxRequest(ra=50.0, dec=-37.0, width_arcmin=1.0, height_arcmin=1.0)
    crpix0 = [1249.5, 1249.5]
    b = box_in_cell(req, [50.0, -37.0], crpix0, 0.11 / 3600, [[-1, 0], [0, 1]], (2500, 2500), margin=0)
    x0, x1, y0, y1 = b
    side = 60 / 0.11  # 545 px
    assert abs((x1 - x0) - side) < 3 and abs((y1 - y0) - side) < 3
    assert abs((x0 + x1) / 2 - 1250) < 2 and abs((y0 + y1) / 2 - 1250) < 2
    far = BoxRequest(ra=51.0, dec=-37.0, width_arcmin=1.0, height_arcmin=1.0)
    assert box_in_cell(far, [50.0, -37.0], crpix0, 0.11 / 3600, [[-1, 0], [0, 1]], (2500, 2500)) is None
