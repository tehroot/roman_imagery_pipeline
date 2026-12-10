"""One footprint, one name (footprints.py): MAST lists some skycell footprints under two names
(index turned 90 degrees). Selections must keep one dataset per footprint and filter, the deepest,
under the canonical (alphabetically first) name."""

import pytest

from roman_pipeline import footprints

# One real footprint (082m68), corners in two orders, as MAST gives them for the two names.
CORNERS = [(81.345783990, -69.632696879), (81.349875447, -69.556363728),
           (81.131297124, -69.554790959), (81.126428643, -69.631117782)]


def poly(order):
    return "POLYGON ICRS  " + " ".join(f"{CORNERS[i][0]:.9f} {CORNERS[i][1]:.9f}" for i in order)


A_NAME, B_NAME = "082m68x63y31", "082m68x31y37"          # canonical: the alphabetically first
A_REG, B_REG = poly([0, 1, 2, 3]), poly([3, 0, 1, 2])


@pytest.fixture
def man(tmp_path, monkeypatch):
    from roman_pipeline.manifest import Manifest

    monkeypatch.setattr(footprints, "_CACHE", {"t": 0.0, "built": None, "map": {}})
    m = Manifest(tmp_path / "manifest.sqlite")
    rows = [  # (dataset, skycell, region, filter, exposure_time, local)
        ("d-a-f146", A_NAME, A_REG, "F146", 900.0, True),
        ("d-b-f146", B_NAME, B_REG, "F146", 1200.0, True),     # deeper, other name
        ("d-a-f213", A_NAME, A_REG, "F213", 500.0, True),
        ("d-b-f213", B_NAME, B_REG, "F213", 400.0, False),     # registered, not on disk
    ]
    for ds, sky, reg, f, et, local in rows:
        m.upsert_dataset({"name": ds, "category": "skycell", "program": 1047, "optical_element": f, "skycell": sky,
                          "ra": 81.2383, "dec": -69.5938, "exposure_time": et, "s_region": reg})
        fn = f"{ds}_coadd.asdf"
        m.upsert_file({"filename": fn, "dataset": ds, "uri": f"{ds}/{fn}", "suffix": "coadd", "category": "3",
                       "size": 1000})
        if local:
            p = tmp_path / fn
            p.write_bytes(b"x")
            m.mark_file(fn, "done", str(p))
    m.db.execute("INSERT INTO inventory (name, program, skycell, optical_element, ra, dec, s_region) VALUES "
                 "('inv-x', 1008, '082m68x31y37', 'F158', 81.2383, -69.5938, ?)", [B_REG])
    return m


def test_footprint_key_ignores_corner_order_and_rounding():
    assert footprints.footprint_key(A_REG) == footprints.footprint_key(B_REG)
    shifted = A_REG.replace("81.345783990", "81.345783992")          # below 1e-5 degree
    assert footprints.footprint_key(shifted) == footprints.footprint_key(A_REG)
    assert footprints.footprint_key("CIRCLE 1 2 3") is None and footprints.footprint_key(None) is None


def test_build_and_canonical(man):
    r = footprints.build_aliases(man)
    assert r["aliases"] == 1 and r["footprints_with_aliases"] == 1
    assert footprints.canonical(man, A_NAME) == B_NAME == footprints.canonical(man, B_NAME)
    assert footprints.canonical(man, "048m38x31y55") == "048m38x31y55"      # no alias: itself


def test_first_use_builds_the_table(man):
    assert footprints.aliases(man) == {A_NAME: B_NAME}


def test_local_cells_keep_one_dataset_per_footprint(man):
    from roman_pipeline.skybox import BoxRequest, local_cells

    req = BoxRequest(ra=81.2383, dec=-69.5938, width_arcmin=1.0, height_arcmin=1.0, scale_arcsec=0.11,
                     filters=("F146", "F213", "F158")).normalised()
    cells = local_cells(man, req)
    assert [c["dataset"] for c in cells["F146"]] == ["d-b-f146"]       # the deeper of the two names
    assert [c["dataset"] for c in cells["F213"]] == ["d-a-f213"]       # the only local one
    assert {c["skycell"] for f in cells for c in cells[f]} == {B_NAME}  # reported: the canonical name


def test_remote_cells_skip_a_footprint_that_is_local(man):
    from roman_pipeline import partial
    from roman_pipeline.skybox import BoxRequest, local_cells

    req = BoxRequest(ra=81.2383, dec=-69.5938, width_arcmin=1.0, height_arcmin=1.0, scale_arcsec=0.11,
                     filters=("F146", "F213", "F158")).normalised()
    have = local_cells(man, req)
    remote = partial.remote_cells(man, req, None, have)
    assert remote == {"F146": [], "F213": [], "F158": []}    # d-b-f213 has the same footprint as local d-a-f213


def test_tile_cells_one_per_footprint(man, monkeypatch):
    from roman_pipeline import tiles

    monkeypatch.setattr(tiles, "_CELLS_CACHE", {"t": 0.0, "cells": None})
    cells = tiles._all_local_cells(man)
    got = sorted((c["skycell"], c["f"], c["dataset"]) for c in cells)
    assert got == [(B_NAME, "F146", "d-b-f146"), (B_NAME, "F213", "d-a-f213")]
