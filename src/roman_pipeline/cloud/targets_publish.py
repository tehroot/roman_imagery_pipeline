"""Public snapshot of the target registry, phase T1b (docs/targets-design.md 10.6). boto3 + standard
library only (Lambda, every 5 minutes).

Public reading never touches DynamoDB. This job writes, under s3://<bucket>/data/catalog/targets/
(served by the existing /data/catalog/* CloudFront route):
  t/<id>.json    the GET /targets/{id} answer for a signed-out caller: all flags false, all events,
                 no job links, the text of hidden notes removed
  index.json     the GET /targets?visible=1 answer for a signed-out caller (all targets, one file)
  targets.csv    one row per target
  targets.vot    the same as a VOTable
Every file carries the licence (CC BY 4.0) and the notice. People show as contributor ids only.

Changes are found through meta.updated. The writer's clock sets "updated", and a transaction can
commit after a run with an older value, so each run reads again 10 minutes before its watermark and
rewrites idempotently. The watermark is the item sys#publisher/state.
"""

from __future__ import annotations

import csv
import io
import json
import os
import time
from decimal import Decimal
from xml.sax.saxutils import escape

from . import targets as T

PREFIX = "data/catalog/targets/"
OVERLAP_S = 600
CACHE = "public, max-age=60"
LICENCE = {"licence": "CC-BY-4.0", "licence_url": "https://creativecommons.org/licenses/by/4.0/"}
NOTICE = ("Targets are the opinions of members, with their evidence. Not peer reviewed. Designations are internal "
          "(prefix RJS), not IAU-registered names. Records are kept permanently, except where the law requires "
          "removal.")


def _site() -> str:
    return os.environ.get("SITE_DOMAIN") or "Roman imagery pipeline"


def _attribution(ids) -> str:
    ids = sorted({i for i in ids if i})
    return f"{_site()} target registry, contributors {', '.join(ids) if ids else 'none'}"


def target_file(store: T.TargetStore, meta: dict) -> dict:
    """t/<id>.json: the anonymous view of one target, with all its events."""
    tid = meta["id"]
    links = [T.view_link(x, None, meta) for x in store.children(tid, "ln#") if x.get("kind") != "job"]
    checks = [T.view_check(x) for x in store.children(tid, "ck#")]
    events = [T.view_event(e, None) for e in sorted(store.children(tid, "ev#"), key=lambda e: e["sk"], reverse=True)]
    ids = {meta.get("owner_display")} | {e.get("actor_display") for e in events} | \
        {x.get("added_by_display") for x in links} | {c.get("by_display") for c in checks}
    return {"target": T.view_meta(meta, None), "links": links, "checks": checks, "events": events,
            "events_next": None, **LICENCE, "attribution": _attribution(ids), "notice": NOTICE}


CSV_FIELDS = ("id", "designation", "name", "ra", "dec", "primary", "features", "confidence", "lens_grade", "status",
              "close_reason", "duplicate_of", "tags", "polygon", "owner_display", "created", "updated")


def _cell(v) -> str:
    """CSV text; a text cell that starts with = + - @ or a tab gets a leading quote (spreadsheet formulas)."""
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def _row(m: dict) -> dict:
    ra, dec = (m.get("position") or [None, None])[:2]
    poly = ";".join(f"{a:.7f} {d:.7f}" for a, d in (m.get("polygon") or []))
    return {"id": m["id"], "designation": m.get("designation"), "name": _cell(m.get("name")),
            "ra": ra, "dec": dec, "primary": m.get("primary"), "features": ";".join(m.get("features") or []),
            "confidence": m.get("confidence"), "lens_grade": m.get("lens_grade"), "status": m.get("status"),
            "close_reason": m.get("close_reason"), "duplicate_of": m.get("duplicate_of"),
            "tags": _cell(";".join(m.get("tags") or [])), "polygon": poly, "owner_display": m.get("owner_display"),
            "created": m.get("created"), "updated": m.get("updated")}


def csv_text(metas: list[dict]) -> str:
    out = io.StringIO()
    out.write(f"# {LICENCE['licence']} {LICENCE['licence_url']} | {_attribution(m.get('owner_display') for m in metas)}"
              f" | {NOTICE}\n")
    w = csv.DictWriter(out, fieldnames=CSV_FIELDS, lineterminator="\n")
    w.writeheader()
    for m in metas:
        w.writerow(_row(m))
    return out.getvalue()


VOT_FIELDS = (("id", "char", None, "meta.id;meta.main"), ("designation", "char", None, "meta.id"),
              ("name", "char", None, "meta.note"), ("ra", "double", "deg", "pos.eq.ra;meta.main"),
              ("dec", "double", "deg", "pos.eq.dec;meta.main"), ("primary", "char", None, "src.class"),
              ("features", "char", None, "src.morph"), ("confidence", "char", None, "meta.code.qual"),
              ("lens_grade", "char", None, "meta.code.qual"), ("status", "char", None, "meta.code.status"),
              ("close_reason", "char", None, "meta.note"), ("duplicate_of", "char", None, "meta.id.cross"),
              ("tags", "char", None, "meta.note"), ("polygon", "char", "deg", "pos.outline"),
              ("owner_display", "char", None, "meta.id.PI"), ("created", "double", "s", "time.creation"),
              ("updated", "double", "s", "time.processing"))


def votable_text(metas: list[dict]) -> str:
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<VOTABLE version="1.4" xmlns="http://www.ivoa.net/xml/VOTable/v1.3">',
             '<RESOURCE type="results">',
             f'<INFO name="licence" value="{escape(LICENCE["licence"])} {escape(LICENCE["licence_url"])}"/>',
             f'<INFO name="attribution" value="{escape(_attribution(m.get("owner_display") for m in metas), {chr(34): "&quot;"})}"/>',
             f'<INFO name="notice" value="{escape(NOTICE, {chr(34): "&quot;"})}"/>',
             '<TABLE name="targets">',
             '<DESCRIPTION>Target registry. Times: Unix seconds (UTC). Polygon: "ra dec" pairs in degrees, '
             'separated by ";". Features and tags: separated by ";".</DESCRIPTION>']
    for name, dt, unit, ucd in VOT_FIELDS:
        u = f' unit="{unit}"' if unit else ""
        ar = ' arraysize="*"' if dt == "char" else ""
        lines.append(f'<FIELD name="{name}" datatype="{dt}"{ar}{u} ucd="{ucd}"/>')
    lines.append("<DATA><TABLEDATA>")
    for m in metas:
        r = _row(m)
        r["name"], r["tags"] = m.get("name") or "", ";".join(m.get("tags") or [])     # no CSV quote mark here
        cells = []
        for name, dt, _u, _c in VOT_FIELDS:
            v = r.get(name)
            cells.append("<TD></TD>" if v is None or v == "" else f"<TD>{escape(str(v))}</TD>")
        lines.append("<TR>" + "".join(cells) + "</TR>")
    lines += ["</TABLEDATA></DATA>", "</TABLE>", "</RESOURCE>", "</VOTABLE>", ""]
    return "\n".join(lines)


def _put(s3, bucket: str, key: str, body: str, ctype: str) -> None:
    s3.put_object(Bucket=bucket, Key=PREFIX + key, Body=body.encode(), ContentType=ctype, CacheControl=CACHE)


def publish(store: T.TargetStore, s3, bucket: str, now: float | None = None) -> dict:
    from boto3.dynamodb.conditions import Key

    now = time.time() if now is None else now
    state = store.table.get_item(Key={"pk": "sys#publisher", "sk": "state"}, ConsistentRead=True).get("Item") or {}
    since = float(state.get("watermark", 0)) - OVERLAP_S
    changed = store._query_all(IndexName="all-updated",
                               KeyConditionExpression=Key("all").eq("t") & Key("updated").gt(Decimal(repr(max(since, 0.0)))))
    for m in changed:
        m = T._plain(m)
        _put(s3, bucket, f"t/{m['id']}.json", json.dumps(target_file(store, m), separators=(",", ":")),
             "application/json")
    rebuilt = False
    if changed or not state.get("index_written"):
        metas = [T._plain(m) for m in store.all_targets()]
        index = {"targets": [T.view_compact(m, None) for m in metas], "next": None, "generated": now, **LICENCE,
                 "attribution": _attribution(m.get("owner_display") for m in metas), "notice": NOTICE}
        _put(s3, bucket, "index.json", json.dumps(index, separators=(",", ":")), "application/json")
        _put(s3, bucket, "targets.csv", csv_text(metas), "text/csv; charset=utf-8")
        _put(s3, bucket, "targets.vot", votable_text(metas), "application/x-votable+xml")
        rebuilt = True
    store.table.put_item(Item={"pk": "sys#publisher", "sk": "state", "watermark": Decimal(repr(now)),
                               "index_written": bool(state.get("index_written") or rebuilt), "last_run": Decimal(repr(now)),
                               "last_changed": len(changed)})
    return {"changed": len(changed), "index_rebuilt": rebuilt}


def handler(event=None, context=None) -> dict:
    import boto3

    store = T.TargetStore(os.environ["ROMAN_TARGETS_TABLE"], region=os.environ.get("AWS_REGION", "us-east-1"))
    out = publish(store, boto3.client("s3"), os.environ["ROMAN_BUCKET"])
    print(json.dumps({"targets_publish": out}))
    return out
