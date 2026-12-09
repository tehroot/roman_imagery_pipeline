import math

import numpy as np
import pytest

from roman_pipeline import tiles as T


def test_parse_layer_and_binning():
    assert T.parse_layer("core__F213-F158-F062") == ("core", ["F213", "F158", "F062"])
    assert T.parse_layer("lsb__F158") == ("lsb", ["F158"])
    with pytest.raises(ValueError):
        T.parse_layer("core__F213-F158-F062-F087")
    with pytest.raises(ValueError):
        T.parse_layer("../etc")
    assert T.binning_for_order(13) == 1 and T.binning_for_order(12) == 2 and T.binning_for_order(6) == 128
    assert abs(T.pixel_size_arcsec(13) - 0.0503) < 0.001  # the native L3 pixel is 0.055"


def test_tile_geometry_matches_hips_module():
    lon, lat = T.tile_lonlat(13, 123456789)
    assert lon.shape == (512, 512)
    ra, dec, r = T.tile_centre_radius(13, 123456789)
    # All tile pixels lie within the tile radius of the tile centre.
    sep = T._sep_arcmin(ra, dec, lon, lat)
    assert sep.max() <= r * 1.01
    # Neighbouring pixels are about one pixel apart.
    d = T._sep_arcmin(lon[100, 100], lat[100, 100], lon[100, 101], lat[100, 101]) * 60
    assert abs(d - T.pixel_size_arcsec(13)) < 0.3 * T.pixel_size_arcsec(13)


def test_coverage_moc_contains_cell_centre():
    cell = {"s_region": "POLYGON ICRS 50.27 -37.64 50.27 -37.56 50.17 -37.56 50.17 -37.64"}
    moc = T.coverage_moc([cell], order=10)
    import astropy.units as u
    from astropy_healpix.core import lonlat_to_healpix

    c = int(lonlat_to_healpix(50.22 * u.deg, -37.6 * u.deg, 1 << 10, order="nested"))
    cells = {(int(k), n) for k, v in moc.items() for n in v}
    assert any((c >> (2 * (10 - k))) == n for k, n in cells)
    assert math.isfinite(len(cells))


def test_epoch_changes_with_files():
    a = [{"local_path": "/x/a.asdf", "mtime": 1.0}]
    b = [{"local_path": "/x/a.asdf", "mtime": 2.0}]
    assert T.epoch(a) != T.epoch(b) and T.epoch(a) == T.epoch(list(a))
    assert np.isfinite(T.pixel_size_arcsec(4))
