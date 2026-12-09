from roman_pipeline.manifest import Manifest
from roman_pipeline.renderable import renderable

POLY = "POLYGON ICRS 50.27 -37.64 50.27 -37.56 50.17 -37.56 50.17 -37.64"


def _ds(man, name, prog, cell, f, et, ra=50.22, dec=-37.6):
    man.upsert_dataset({"name": name, "category": "skycell", "program": prog, "optical_element": f,
                        "skycell": cell, "ra": ra, "dec": dec, "exposure_time": et, "s_region": POLY})


def test_status_and_flags(tmp_path):
    man = Manifest(tmp_path / "m.sqlite")
    _ds(man, "a", 1060, "052m38x1y1", "F158", 100)
    _ds(man, "b", 1060, "052m38x1y1", "F213", 100)
    man.upsert_file({"filename": "a_coadd.asdf", "dataset": "a", "uri": "a/a", "suffix": "coadd", "category": "3", "size": 1})
    man.mark_file("a_coadd.asdf", "done", "/x")
    man.upsert_file({"filename": "b_coadd.asdf", "dataset": "b", "uri": "b/b", "suffix": "coadd", "category": "3", "size": 1})
    man.db.execute("INSERT INTO inventory VALUES ('c',1060,'052m38x1y1','F062',50.22,-37.6,?,300,0)", [POLY])
    man.db.execute("INSERT INTO inventory VALUES ('d',1061,'054m53x1y1','F062',53.3,-52.4,?,300,0)", [POLY])
    r = renderable(man, ["F213", "F158", "F062"])
    cells = {(e["program"], e["skycell"]): e for e in r["skycells"]}
    e = cells[(1060, "052m38x1y1")]
    assert e["filters"] == {"F158": "local", "F213": "registered", "F062": "mast"}
    assert e["renderable"] and not e["ready"] and len(e["s_region"]) == 4
    assert not cells[(1061, "054m53x1y1")]["renderable"]
    near = renderable(man, None, (50.22, -37.6, 0.5))
    assert {(e["program"], e["skycell"]) for e in near["skycells"]} == {(1060, "052m38x1y1")}
    assert renderable(man, None, None, include_mast=False)["count"] == 1


def test_recommended_programs_cover_the_nine_image_datasets():
    from roman_pipeline.inventory import RECOMMENDED, recommended_programs

    ids = {d["id"]: d["programs"] for d in RECOMMENDED}
    assert ids["A"] == [1062] and ids["B"] == [1054] and ids["C"] == [1083] and ids["D"] == [1086]
    assert ids["E"] == [1087] and ids["F"] == [1059, 1060, 1061] and ids["G"] == [1049]
    assert ids["H"] == [1089] and ids["I"] == [1089]
    rp = recommended_programs()
    assert rp[:5] == [1062, 1054, 1083, 1086, 1087] and len(rp) == len(set(rp))
