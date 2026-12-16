import numpy as np

from roman_pipeline import classify_p1 as P


def test_join_lines_joins_collinear_pieces():
    out = P._join_lines([((0, 0), (10, 0)), ((30, 0.5), (50, 0.5)), ((0, 20), (10, 20))])
    assert len(out) == 2
    (x0, y0), (x1, y1) = out[0]
    m = P.ART["sky_trail_margin"]
    assert abs(x0 + m) < 1e-6 and abs(x1 - (50 + m)) < 1e-6


def test_join_lines_keeps_crossing_lines_apart():
    out = P._join_lines([((0, 0), (10, 0)), ((5, -5), (5, 5))])
    assert len(out) == 2


def test_thin_even_component_is_a_trail():
    rng = np.random.default_rng(0)
    img = rng.normal(0, 1, (2000, 2000)).astype(np.float32)
    yy = np.arange(400, 1000)
    img[yy, 1000] += 12                       # a 1 px trail, 600 px long (75 binned px)
    img[yy, 1001] += 12
    tr = P.skycell_trails(img, 0.0)
    assert any(abs(x0 - x1) < 40 and abs(y1 - y0) > 300 for x0, y0, x1, y1 in tr)


def test_round_galaxy_is_not_a_trail():
    rng = np.random.default_rng(1)
    img = rng.normal(0, 1, (2000, 2000)).astype(np.float32)
    y, x = np.mgrid[:2000, :2000]
    img += 30 * np.exp(-np.hypot(x - 1000, y - 1000) / 40)
    assert P.skycell_trails(img, 0.0) == []


def test_fading_trail_is_a_trail_and_edge_on_galaxy_is_not():
    rng = np.random.default_rng(2)
    img = rng.normal(0, 1, (2000, 2000)).astype(np.float32)
    yy = np.arange(400, 700)
    img[yy, 1000] += np.linspace(20, 6, len(yy))     # fades along its length (300 px = 37 binned px)
    img[yy, 1001] += np.linspace(20, 6, len(yy))
    assert any(abs(y1 - y0) > 200 for x0, y0, x1, y1 in P.skycell_trails(img, 0.0))
    img = rng.normal(0, 1, (2000, 2000)).astype(np.float32)
    y, x = np.mgrid[:2000, :2000]
    img += 40 * np.exp(-np.abs(y - 1000) / 40 - np.abs(x - 1000) / 3)    # thin (~25"), centrally peaked
    assert P.skycell_trails(img, 0.0) == []


def test_family_ids_keep_singles_apart():
    import pandas as pd

    pid = pd.Series({"a": np.nan, "b": None, "p": np.nan, "c1": "p", "c2": "p", "s": ""})
    assert P.family_ids(["a", "b", "p", "c1", "c2", "s"], pid) == ["a", "b", "p", "p", "p", "s"]


def test_stsci_inside_ours(tmp_path, monkeypatch):
    import pandas as pd

    (tmp_path / "objects").mkdir()
    pd.DataFrame({"source": ["ours", "ours"], "x": [100.0, 500.0], "y": [100.0, 500.0], "size_px": [80.0, 3.0],
                  "level": ["parent", "single"]}).to_parquet(tmp_path / "objects" / "c1.parquet")
    monkeypatch.setattr(P, "P0", tmp_path)
    obj = pd.DataFrame({"object_id": ["c1:s1", "c1:s2", "c1:s3"], "skycell": "c1", "stsci_only": True,
                        "x": [110.0, 300.0, 501.0], "y": [105.0, 300.0, 500.0], "size_px": [5.0, 5.0, 5.0]})
    assert P.stsci_inside_ours(obj) == {"c1:s1"}      # s3 sits on a smaller object: not "inside"


def _exp(name, filt, det, ra, dec, t):
    import pandas as pd  # noqa: F401

    h = 0.06
    poly = [(ra - h, dec - h), (ra + h, dec - h), (ra + h, dec + h), (ra - h, dec + h)]
    return {"name": name, "filter": filt, "detector": det, "ra": ra, "dec": dec, "t": t, "poly": poly}


def test_persistence_predicted_one_dither_step_away():
    import pandas as pd

    exp = pd.DataFrame([_exp("e1", P.FILTER, "D1", 50.0, -37.0, 0), _exp("e2", P.FILTER, "D1", 50.0, -37.0, 300),
                        _exp("e3", P.FILTER, "D1", 50.03, -37.04, 600),
                        _exp("x1", P.FILTER, "D2", 50.03, -37.04, 600),           # other detector: no after-image
                        _exp("e9", P.FILTER, "D1", 50.06, -37.08, 600 + 4000)])   # too late
    pred = P.persistence_predictions(exp, stars=[(50.01, -37.01, 11.1), (50.0, -37.0, 16.0)])
    assert set(pred["to"]) == {"e3"} and set(pred["from"]) == {"e1", "e2"}
    assert abs(pred["ra"].iat[0] - 50.04) < 1e-9 and abs(pred["dec"].iat[0] + 37.05) < 1e-9
    assert abs(pred["r_arcsec"].iat[0] - 2.8) < 1e-9
    obj = pd.DataFrame({"ra": [50.04, 50.04 + 10 / 3600], "dec": [-37.05, -37.05]})
    assert P.persistence_flags(obj, pred).tolist() == [True, False]
