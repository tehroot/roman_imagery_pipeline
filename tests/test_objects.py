import json

from roman_pipeline import objects as ob
from roman_pipeline.manifest import Manifest

POLY = "POLYGON ICRS 50.77 -37.25 50.77 -37.17 50.67 -37.17 50.67 -37.25"  # 4.8' x 4.8' near NGC 1316


def test_norm_name():
    assert ob.norm_name("NGC 0224") == "NGC224" == ob.norm_name("ngc224")
    assert ob.norm_name("M 042") == "M42" and ob.norm_name("47 Tuc") == "47TUC"


def _write_catalogs(d):
    hdr = ("Name;Type;RA;Dec;Const;MajAx;MinAx;PosAng;B-Mag;V-Mag;J-Mag;H-Mag;K-Mag;SurfBr;Hubble;Pax;Pm-RA;Pm-Dec;"
           "RadVel;Redshift;Cstar U-Mag;Cstar B-Mag;Cstar V-Mag;M;NGC;IC;Cstar Names;Identifiers;Common names;"
           "NED notes;OpenNGC notes;Sources\n")
    def row(name, typ, ra, dec, maj, m="", common=""):
        v = [name, typ, ra, dec, "For", maj, maj, "", "9.4", "8.5"] + [""] * 13 + [m, "", "", "", "", common, "", "", ""]
        return ";".join(v) + "\n"
    (d / "openngc_NGC.csv").write_text(hdr + row("NGC1316", "G", "03:22:41.79", "-37:12:29.5", "12.0", common="Fornax A")
                                       + row("NGC0104", "GCl", "00:24:05.36", "-72:04:53.2", "30.9")
                                       + row("NGC9999", "Dup", "03:22:41.79", "-37:12:29.5", "1.0"))
    (d / "openngc_addendum.csv").write_text(hdr)
    tsv = "#\n{h}\n{u}\n{dash}\n{rows}"
    bsc_h = "HR\tName\tHD\tRAJ2000\tDEJ2000\tVmag"
    (d / "V_50_catalog.tsv").write_text(tsv.format(h=bsc_h, u="\t" * 5, dash="-\t" * 5,
                                                   rows="1713\t19Bet Ori\t34085\t05 14 32.3\t-08 12 06\t0.12\n"))
    har_h = "ID\tName\tRAJ2000\tDEJ2000\tRh\tVt"
    (d / "VII_202_catalog.tsv").write_text(tsv.format(h=har_h, u="\t" * 5, dash="-\t" * 5,
                                                      rows="NGC 104\t47 Tuc\t00 24 05.67\t-72 04 52.6\t3.17\t4.0\n"))


def test_build_associate_resolve(tmp_path):
    _write_catalogs(tmp_path)
    man = Manifest(tmp_path / "m.sqlite")
    man.upsert_dataset({"name": "d1", "category": "skycell", "program": 1060, "optical_element": "F158",
                        "skycell": "051m37x1y1", "ra": 50.72, "dec": -37.21, "s_region": POLY})
    res = ob.build(man, tmp_path)
    assert res["objects"] == 3 and res["by_catalog"]["harris"] == 0  # 47 Tuc merged into NGC 104
    objs = ob.skycell_objects(man, "051m37x1y1")
    assert [o["name"] for o in objs] == ["NGC 1316"] and objs[0]["inside"]
    m = ob.resolve(man, "Fornax A")
    assert m and m[0]["name"] == "NGC 1316" and m[0]["skycells"][0]["skycell"] == "051m37x1y1"
    tuc = ob.resolve(man, "47 Tuc")
    assert tuc and tuc[0]["name"] == "47 Tuc (NGC 104)" and "Rh" in json.dumps(tuc[0]["info"])
    assert ob.resolve(man, "HR 1713")[0]["type"] == "star"
    cone = ob.objects_in_cone(man, 50.70, -37.21, 0.5)
    assert cone[0]["name"] == "NGC 1316" and cone[0]["skycells"] == ["051m37x1y1"]
    from roman_pipeline.renderable import renderable
    r = renderable(man)
    assert r["skycells"][0]["objects"][0]["name"] == "NGC 1316"


def test_extended_object_overlaps_neighbour_cell(tmp_path):
    _write_catalogs(tmp_path)
    man = Manifest(tmp_path / "m.sqlite")
    # A cell whose west edge is 3.2 arcmin east of NGC 1316: the 12 arcmin galaxy (semi-major 6) overlaps it.
    far = "POLYGON ICRS 50.84 -37.25 50.84 -37.17 50.74 -37.17 50.74 -37.25"
    man.upsert_dataset({"name": "d2", "category": "skycell", "program": 1060, "optical_element": "F158",
                        "skycell": "051m37x2y1", "ra": 50.79, "dec": -37.21, "s_region": far})
    ob.build(man, tmp_path)
    o = ob.skycell_objects(man, "051m37x2y1")
    assert o and o[0]["name"] == "NGC 1316" and not o[0]["inside"]


def test_all_objects_has_every_search_name(tmp_path):
    """objects.json (public client-side search): "names" holds every normalised form that /resolve
    indexes, so the file finds the same objects as the API, also beyond the 8 display aliases."""
    from roman_pipeline import objects as ob
    from roman_pipeline.manifest import Manifest

    _write_catalogs(tmp_path)
    man = Manifest(tmp_path / "m.sqlite")
    ob.build(man, tmp_path)
    allobj = ob.all_objects(man)["objects"]
    by_id = {o["id"]: o for o in allobj}
    for norm, oid in man.db.execute("SELECT norm, object_id FROM object_names"):
        assert norm in by_id[oid]["names"]
    for q in ("Fornax A", "47 Tuc", "HR 1713"):
        hits = {o["id"] for o in allobj if ob.norm_name(q) in o["names"]}
        assert hits == {o["id"] for o in ob.resolve(man, q)}
