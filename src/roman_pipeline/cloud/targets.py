"""Target registry, phase T1 (docs/targets-design.md). boto3 + standard library only: the API Lambda and
the local API use the same TargetStore and the same handle() function, so both answer the same.

Table (pk, sk): t#<id>/meta, t#<id>/ev#<ms>#<rand4>, t#<id>/ln#<kind>#<key>, t#<id>/ck#<service>#<ms>,
u#<owner>/profile, u#<owner>/count, u#<owner>/rate#<YYYYMMDDHHMM> (TTL "expires").
GSIs: owner-updated (owner, updated), all-updated (all, updated); both on meta items only.

The owner is always a call argument (Cognito sub in the Lambda, ROMAN_LOCAL_OWNER locally). No answer
carries an owner sub, an email or a name: people show as their contributor id.
"""

from __future__ import annotations

import base64
import json
import math
import re
import secrets
import time
from decimal import Decimal
from pathlib import Path

from . import skygeom as sg

LIMITS = {"targets_per_member": 2000, "events_per_target": 5000, "writes_per_minute": 60,
          "near_radius_deg": sg.MAX_SEARCH_RADIUS_DEG, "poly_radius_deg": sg.MAX_SEARCH_RADIUS_DEG,
          "target_radius_deg": sg.MAX_TARGET_RADIUS_DEG, "tags": 10, "tag_chars": 32, "note_bytes": 8192,
          "polygon_vertices": sg.MAX_VERTICES, "components": 10, "name_chars": 120,
          "page_default": 200, "page_max": 1000, "check_rows": 20}
LICENCE = "CC-BY-4.0"
PREFIX = "RJS"
ID_RE = re.compile(r"^[a-z2-7]{12}$")
EVENT_RE = re.compile(r"^(\d{13})-([a-z0-9]{4})$")
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]{0,31}$")
LINK_KEY_RE = {"render": re.compile(r"^[0-9a-f]{16}$"), "fits": re.compile(r"^[0-9a-f]{16}$"),
               "composite": re.compile(r"^c[0-9a-f]{15}$"), "analysis": re.compile(r"^[0-9a-f]{16}/[0-9a-f]{12}$"),
               "export": re.compile(r"^[A-Za-z0-9]{1,64}$"), "job": re.compile(r"^j[0-9a-f]{15}$")}
SERVICE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
CHECK_STATUS = ("match", "no_match", "failed")
LENS_PRIMARY = ("gLS", "LeG", "LeQ")
EVENT_TYPES = ("created", "edited", "classification", "status", "note", "linked", "unlinked", "analysis", "check",
               "export", "note_hidden")
_B32 = "abcdefghijklmnopqrstuvwxyz234567"


class TargetError(Exception):
    def __init__(self, status: int, text: str, field: str | None = None, code: str | None = None,
                 extra: dict | None = None):
        super().__init__(text)
        self.status, self.field, self.code, self.extra = status, field, code, extra or {}

    def body(self) -> dict:
        b = {"error": str(self)}
        if self.field:
            b["field"] = self.field
        if self.code:
            b["code"] = self.code
        return {**b, **self.extra}


# --- small helpers ---------------------------------------------------------------------------------

def _dec(v):
    if isinstance(v, float):
        if not math.isfinite(v):
            raise TargetError(400, "numbers must be finite")
        return Decimal(repr(v))
    if isinstance(v, dict):
        return {k: _dec(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_dec(x) for x in v]
    return v


def _plain(v):
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() and abs(v) < 2 ** 53 and "." not in str(v) else float(v)
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, (set, frozenset)):
        return sorted(_plain(x) for x in v)
    return v


def _rand(n: int) -> str:
    return "".join(secrets.choice(_B32) for _ in range(n))


def _cursor_enc(key: dict | None) -> str | None:
    if not key:
        return None
    raw = {k: (["n", str(v)] if isinstance(v, Decimal) else ["s", v]) for k, v in key.items()}
    return base64.urlsafe_b64encode(json.dumps(raw, separators=(",", ":")).encode()).decode().rstrip("=")


def _cursor_dec(c: str | None) -> dict | None:
    if not c:
        return None
    try:
        raw = json.loads(base64.urlsafe_b64decode(c + "=" * (-len(c) % 4)))
        return {k: (Decimal(v) if t == "n" else str(v)) for k, (t, v) in raw.items()}
    except Exception:  # noqa: BLE001
        raise TargetError(400, "bad cursor", field="cursor") from None


def designation(ra: float, dec: float) -> str:
    """RJS JHHMMSS.ss+DDMMSS.s, truncated (not rounded), as the IAU convention."""
    cs = int(math.floor((ra % 360.0) / 15.0 * 3600.0 * 100.0 + 1e-6))      # centiseconds of time
    h, cs = divmod(cs, 3600 * 100)
    m, cs = divmod(cs, 60 * 100)
    sign = "-" if dec < 0 else "+"
    ds = int(math.floor(abs(dec) * 3600.0 * 10.0 + 1e-6))                 # tenths of arcsec
    d, ds = divmod(ds, 3600 * 10)
    dm, ds = divmod(ds, 60 * 10)
    return f"{PREFIX} J{h:02d}{m:02d}{cs // 100:02d}.{cs % 100:02d}{sign}{d:02d}{dm:02d}{ds // 10:02d}.{ds % 10}"


_VOCAB = None


def vocab() -> dict:
    global _VOCAB
    if _VOCAB is None:
        _VOCAB = json.loads((Path(__file__).with_name("targets_vocab.json")).read_text())
    return _VOCAB


def footprint_from_wcs(w: dict) -> dict | None:
    """Section 7.1 footprint fields from a render/composite/export wcs; None without corners."""
    d = (w or {}).get("corners_display_order")
    if not d or len(d) != 4 or not w.get("crval") or not w.get("naxis") or not w.get("cdelt"):
        return None
    pc = w.get("pc") or [[-1.0, 0.0], [0.0, 1.0]]
    c1, c2 = (abs(float(x)) for x in w["cdelt"])
    # +y pixel axis in (xi east, eta north): x_i = cdelt_i * sum_j PC_ij p_j with p = (0, 1)
    xi, eta = float(pc[0][1]) * c1, float(pc[1][1]) * c2
    pa = math.degrees(math.atan2(xi, eta)) % 360.0
    return {"ra": float(w["crval"][0]), "dec": float(w["crval"][1]),
            "width": float(w["naxis"][0]) * c1 * 60.0, "height": float(w["naxis"][1]) * c2 * 60.0,
            "pa": pa, "corners": [list(map(float, d[i])) for i in (3, 2, 1, 0)]}   # BL, BR, TR, TL


# --- validation ------------------------------------------------------------------------------------

def _text(v, field: str, max_bytes: int, allow_empty: bool = True) -> str:
    if v is None:
        v = ""
    if not isinstance(v, str):
        raise TargetError(400, f"{field} must be text", field=field)
    v = v.strip()
    if not v and not allow_empty:
        raise TargetError(400, f"{field} is empty", field=field)
    if len(v.encode()) > max_bytes:
        raise TargetError(400, f"{field} is longer than {max_bytes} bytes", field=field)
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in v):
        raise TargetError(400, f"{field} has control characters", field=field)
    return v


def _check_class(primary, features, lens_grade, allow_deprecated: tuple = ()) -> tuple[str, list, str | None]:
    v = vocab()
    prim = {p["code"]: p for p in v["primary"]}
    feat = {f["code"]: f for f in v["features"]}
    if primary not in prim or (prim[primary]["deprecated"] and primary not in allow_deprecated):
        raise TargetError(400, "primary must be a code of the vocabulary (GET /targets/vocab)", field="primary")
    features = features or []
    if not isinstance(features, list) or len(features) > v["max_features"] or len(set(features)) != len(features):
        raise TargetError(400, f"features: at most {v['max_features']} different codes", field="features")
    for f in features:
        if f not in feat or (feat[f]["deprecated"] and f not in allow_deprecated):
            raise TargetError(400, f"unknown feature code {f!r}", field="features")
        only = feat[f].get("only_with_primary")
        if only and primary not in only:
            raise TargetError(400, f"feature {f} goes only with primary {', '.join(only)}", field="features")
    if lens_grade is not None:
        if primary not in LENS_PRIMARY or lens_grade not in v["lens_grades"]["codes"]:
            raise TargetError(400, f"lens_grade A, B or C, only with primary {', '.join(LENS_PRIMARY)}",
                              field="lens_grade")
    return primary, list(features), lens_grade


def _check_tags(tags) -> list:
    tags = tags or []
    if not isinstance(tags, list) or len(tags) > LIMITS["tags"] or len(set(tags)) != len(tags):
        raise TargetError(400, f"tags: at most {LIMITS['tags']} different tags", field="tags")
    for t in tags:
        if not isinstance(t, str) or not TAG_RE.fullmatch(t):
            raise TargetError(400, "a tag has 1-32 characters from letters, digits and _ . + -", field="tags")
    return tags


def _check_geometry(body: dict, required: bool) -> dict:
    """position and/or polygon -> {"position", "polygon"} (position = polygon centre for polygons)."""
    out = {}
    try:
        if body.get("polygon") is not None:
            g = sg.check_polygon(body["polygon"])
            out["polygon"] = g["polygon"]
            out["position"] = g["centre"]
        elif body.get("position") is not None:
            out["position"] = sg.check_point(body["position"])
            out["polygon"] = None
        elif required:
            raise TargetError(400, "a target needs a position or a polygon", field="position")
    except sg.GeomError as e:
        raise TargetError(400, str(e), field="polygon" if body.get("polygon") is not None else "position") from None
    return out


def _check_components(comps) -> list:
    comps = comps or []
    if not isinstance(comps, list) or len(comps) > LIMITS["components"]:
        raise TargetError(400, f"components: at most {LIMITS['components']}", field="components")
    out = []
    for c in comps:
        if not isinstance(c, dict) or set(c) - {"name", "position"}:
            raise TargetError(400, "a component is {name, position}", field="components")
        try:
            pos = sg.check_point(c.get("position"))
        except sg.GeomError as e:
            raise TargetError(400, f"component: {e}", field="components") from None
        out.append({"name": _text(c.get("name"), "components", 120), "position": pos})
    return out


RELEASE_RE = re.compile(r"^cand-r[0-9]{1,4}$")
SKYCELL_RE = re.compile(r"^[0-9]{3}[mp][0-9]{2}x[0-9]{2}y[0-9]{2}$")
MAST_FILE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,120}\.asdf$")


def _check_source(src) -> dict:
    """{"kind": "person"} (default) or, from the public candidate list (classifier design 9.2, C6),
    {"kind": "candidate", "release", "ra", "dec", "skycell", "mast_file"}. The maker stays the owner."""
    if src is None or src == {"kind": "person"}:
        return {"kind": "person"}
    if not isinstance(src, dict) or src.get("kind") != "candidate":
        raise TargetError(400, 'source: {"kind": "person"} or {"kind": "candidate", ...}', field="source")
    if set(src) != {"kind", "release", "ra", "dec", "skycell", "mast_file"}:
        raise TargetError(400, "source candidate: kind, release, ra, dec, skycell, mast_file", field="source")
    if not isinstance(src["release"], str) or not RELEASE_RE.fullmatch(src["release"]):
        raise TargetError(400, "source.release: cand-r<n>", field="source")
    try:
        ra, dec = sg.check_point([src["ra"], src["dec"]])
    except sg.GeomError as e:
        raise TargetError(400, f"source: {e}", field="source") from None
    if not isinstance(src["skycell"], str) or not SKYCELL_RE.fullmatch(src["skycell"]):
        raise TargetError(400, "source.skycell: a Roman skycell name", field="source")
    if not isinstance(src["mast_file"], str) or not MAST_FILE_RE.fullmatch(src["mast_file"]):
        raise TargetError(400, "source.mast_file: a MAST .asdf file name", field="source")
    return {"kind": "candidate", "release": src["release"], "ra": ra, "dec": dec, "skycell": src["skycell"],
            "mast_file": src["mast_file"]}


def _check_status(status, reason, dup) -> tuple[str, str | None, str | None]:
    v = vocab()
    if status not in v["statuses"]:
        raise TargetError(400, f"status: one of {', '.join(v['statuses'])}", field="status")
    if status != "closed":
        return status, None, None
    if reason not in v["close_reasons"]:
        raise TargetError(400, f"a closed target needs close_reason: one of {', '.join(v['close_reasons'])}",
                          field="close_reason")
    if reason == "duplicate":
        if not isinstance(dup, str) or not ID_RE.fullmatch(dup):
            raise TargetError(400, "close_reason duplicate needs duplicate_of (a target id)", field="duplicate_of")
        return status, reason, dup
    return status, reason, None


# --- the store -------------------------------------------------------------------------------------

class TargetStore:
    def __init__(self, table: str, session=None, region: str | None = None, client_config=None, now=time.time):
        import boto3

        s = session or boto3.Session(region_name=region or "us-east-1")
        kw = {"config": client_config} if client_config is not None else {}
        self.table_name = table
        self.table = s.resource("dynamodb", **kw).Table(table)
        self.ddb = self.table.meta.client
        self.now = now

    # transactions ---------------------------------------------------------------------------------
    def _tx(self, items: list[tuple[str, dict]]) -> None:
        """items: (label, {"Put"|"Update": {...}}). A failed condition raises TargetError by label."""
        from botocore.exceptions import ClientError

        tx = []
        for _label, it in items:
            (op, body), = it.items()
            tx.append({op: {"TableName": self.table_name, **body}})
        try:
            self.ddb.transact_write_items(TransactItems=tx)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise
            reasons = e.response.get("CancellationReasons") or []
            for (label, _it), r in zip(items, reasons):
                if r.get("Code") == "ConditionalCheckFailed":
                    raise _Conflict(label) from None
            raise TargetError(409, "the change met another change at the same moment; try again") from None

    def _rate(self, owner: str, now: float) -> tuple[str, dict]:
        minute = time.strftime("%Y%m%d%H%M", time.gmtime(now))
        return ("rate", {"Update": {
            "Key": {"pk": f"u#{owner}", "sk": f"rate#{minute}"},
            "UpdateExpression": "ADD #n :one SET #e = :exp",
            "ConditionExpression": "attribute_not_exists(#n) OR #n < :lim",
            "ExpressionAttributeNames": {"#n": "n", "#e": "expires"},
            "ExpressionAttributeValues": {":one": 1, ":lim": LIMITS["writes_per_minute"], ":exp": int(now) + 180}}})

    def _event(self, tid: str, now: float, caller: dict, etype: str, data: dict, ref: str | None = None) -> tuple:
        ms = int(now * 1000)
        r4 = _rand(4)
        item = {"pk": f"t#{tid}", "sk": f"ev#{ms:013d}#{r4}", "time": _dec(now), "actor": caller["owner"],
                "actor_display": caller["display"], "type": etype, "data": _dec(data)}
        if ref:
            item["ref"] = ref
        return ("event", {"Put": {"Item": item, "ConditionExpression": "attribute_not_exists(sk)"}})

    def _touch(self, tid: str, now: float, n_events: int) -> tuple:
        """meta.updated (the publisher's change marker) and the event count, with the event limit."""
        return ("touch", {"Update": {
            "Key": {"pk": f"t#{tid}", "sk": "meta"},
            "UpdateExpression": "SET #u = :now ADD #ne :k",
            "ConditionExpression": "attribute_exists(pk) AND #ne <= :lim",
            "ExpressionAttributeNames": {"#u": "updated", "#ne": "n_events"},
            "ExpressionAttributeValues": {":now": _dec(now), ":k": n_events,
                                          ":lim": LIMITS["events_per_target"] - n_events}}})

    def _touch_failed(self, tid: str):
        m = self._meta(tid)
        if m is None:
            raise TargetError(404, "no such target")
        raise TargetError(429, f"this target has reached {LIMITS['events_per_target']} events")

    # profiles -------------------------------------------------------------------------------------
    def profile(self, owner: str) -> dict | None:
        r = self.table.get_item(Key={"pk": f"u#{owner}", "sk": "profile"}, ConsistentRead=True).get("Item")
        return _plain(r) if r else None

    def accept_licence(self, owner: str, licence: str) -> dict:
        if licence != LICENCE:
            raise TargetError(400, f"licence must be {LICENCE}", field="licence")
        p = self.profile(owner)
        if p and p.get("licence_accepted"):
            return p
        from botocore.exceptions import ClientError

        now = self.now()
        item = {"pk": f"u#{owner}", "sk": "profile", "contributor_id": "contributor-" + _rand(6),
                "licence_accepted": {"licence": LICENCE, "time": _dec(now)}, "created": _dec(now)}
        try:
            self.table.put_item(Item=item, ConditionExpression="attribute_not_exists(pk)")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
        return self.profile(owner)

    def writer(self, caller: dict) -> dict:
        """The caller with its contributor id; 403 licence_required before the licence."""
        p = self.profile(caller["owner"])
        if not p or not p.get("licence_accepted"):
            raise TargetError(403, f"accept the {LICENCE} licence first (PUT /targets/me)", code="licence_required")
        return {**caller, "display": p["contributor_id"]}

    # reads ----------------------------------------------------------------------------------------
    def _meta(self, tid: str) -> dict | None:
        r = self.table.get_item(Key={"pk": f"t#{tid}", "sk": "meta"}, ConsistentRead=True).get("Item")
        return r

    def _query_all(self, **kw) -> list[dict]:
        out, start = [], None
        while True:
            if start:
                kw["ExclusiveStartKey"] = start
            r = self.table.query(**kw)
            out.extend(r.get("Items", []))
            start = r.get("LastEvaluatedKey")
            if not start:
                return out

    def all_targets(self) -> list[dict]:
        from boto3.dynamodb.conditions import Key

        return self._query_all(IndexName="all-updated", KeyConditionExpression=Key("all").eq("t"),
                               ScanIndexForward=False)

    def page(self, index: str, key: str, value: str, cursor: str | None, limit: int) -> tuple[list, str | None]:
        from boto3.dynamodb.conditions import Key

        kw = {"IndexName": index, "KeyConditionExpression": Key(key).eq(value), "ScanIndexForward": False,
              "Limit": limit}
        start = _cursor_dec(cursor)
        if start:
            kw["ExclusiveStartKey"] = start
        r = self.table.query(**kw)
        return r.get("Items", []), _cursor_enc(r.get("LastEvaluatedKey"))

    def children(self, tid: str, prefix: str) -> list[dict]:
        from boto3.dynamodb.conditions import Key

        return self._query_all(KeyConditionExpression=Key("pk").eq(f"t#{tid}") & Key("sk").begins_with(prefix))

    def events(self, tid: str, cursor: str | None, limit: int) -> tuple[list, str | None]:
        from boto3.dynamodb.conditions import Key

        kw = {"KeyConditionExpression": Key("pk").eq(f"t#{tid}") & Key("sk").begins_with("ev#"),
              "ScanIndexForward": False, "Limit": limit}
        start = _cursor_dec(cursor)
        if start:
            kw["ExclusiveStartKey"] = start
        r = self.table.query(**kw)
        return r.get("Items", []), _cursor_enc(r.get("LastEvaluatedKey"))

    # writes ---------------------------------------------------------------------------------------
    def create(self, caller: dict, body: dict) -> dict:
        caller = self.writer(caller)
        unknown = set(body) - {"name", "position", "polygon", "components", "primary", "features", "confidence",
                               "lens_grade", "tags", "notes", "status", "close_reason", "duplicate_of", "source"}
        if unknown:
            raise TargetError(400, f"unknown fields: {', '.join(sorted(unknown))}", field=sorted(unknown)[0])
        geo = _check_geometry(body, required=True)
        primary, features, lens = _check_class(body.get("primary"), body.get("features"), body.get("lens_grade"))
        conf = body.get("confidence", "candidate")
        if conf not in [c["code"] for c in vocab()["confidence"]]:
            raise TargetError(400, "confidence: candidate, probable or confirmed", field="confidence")
        status, reason, dup = _check_status(body.get("status", "new"), body.get("close_reason"), body.get("duplicate_of"))
        source = _check_source(body.get("source"))
        now = self.now()
        tid = _rand(12)
        meta = {"pk": f"t#{tid}", "sk": "meta", "id": tid, "designation": designation(*geo["position"]),
                "name": _text(body.get("name"), "name", LIMITS["name_chars"]), "owner": caller["owner"],
                "owner_display": caller["display"], "all": "t", "source": source, "status": status,
                "close_reason": reason, "duplicate_of": dup, "position": geo["position"], "polygon": geo["polygon"],
                "components": _check_components(body.get("components")), "primary": primary, "features": features,
                "confidence": conf, "lens_grade": lens, "tags": _check_tags(body.get("tags")),
                "notes": _text(body.get("notes"), "notes", LIMITS["note_bytes"]),
                "created": now, "updated": now, "version": 1, "n_events": 1}
        meta = _dec(meta)
        ev = self._event(tid, now, caller, "created", {"designation": meta["designation"], "primary": primary})
        try:
            self._tx([("meta", {"Put": {"Item": meta, "ConditionExpression": "attribute_not_exists(pk)"}}), ev,
                      ("count", {"Update": {"Key": {"pk": f"u#{caller['owner']}", "sk": "count"},
                                            "UpdateExpression": "ADD #n :one",
                                            "ConditionExpression": "attribute_not_exists(#n) OR #n < :lim",
                                            "ExpressionAttributeNames": {"#n": "n"},
                                            "ExpressionAttributeValues": {":one": 1,
                                                                          ":lim": LIMITS["targets_per_member"]}}}),
                      self._rate(caller["owner"], now)])
        except _Conflict as c:
            raise c.as_error({"count": (429, f"limit of {LIMITS['targets_per_member']} targets reached"),
                              "meta": (409, "id collision; try again")}) from None
        return view_meta(_plain(meta), caller)

    def patch(self, caller: dict, tid: str, body: dict) -> tuple[dict, list]:
        caller = self.writer(caller)
        meta = self._meta(tid)
        if meta is None:
            raise TargetError(404, "no such target")
        meta = _plain(meta)
        if "version" not in body or not isinstance(body["version"], int):
            raise TargetError(400, "version (the version that you read) is required", field="version")
        allowed = {"name", "position", "polygon", "components", "primary", "features", "confidence", "lens_grade",
                   "tags", "notes", "status", "close_reason", "duplicate_of"}
        unknown = set(body) - allowed - {"version"}
        if unknown:
            raise TargetError(400, f"unknown or fixed fields: {', '.join(sorted(unknown))}", field=sorted(unknown)[0])
        owner = meta["owner"] == caller["owner"]
        if not owner:
            if not caller.get("admin"):
                raise TargetError(403, "only the owner changes a target (others: notes and links)")
            # admin moderation: close only
            if set(body) - {"version", "status", "close_reason", "duplicate_of"} or body.get("status") != "closed":
                raise TargetError(403, "an admin can only close another member's target")
        if body["version"] != meta["version"]:
            raise TargetError(409, "the target changed since you read it", extra={"current": view_meta(meta, caller)})
        new = dict(meta)
        if "name" in body:
            new["name"] = _text(body["name"], "name", LIMITS["name_chars"])
        if "notes" in body:
            new["notes"] = _text(body["notes"], "notes", LIMITS["note_bytes"])
        if "tags" in body:
            new["tags"] = _check_tags(body["tags"])
        if "components" in body:
            new["components"] = _check_components(body["components"])
        if "position" in body or "polygon" in body:
            geo = _check_geometry({"position": body.get("position"), "polygon": body.get("polygon")}, required=True)
            new.update(geo)
            new["designation"] = designation(*geo["position"])
        if {"primary", "features", "lens_grade"} & set(body):
            prim = body.get("primary", meta["primary"])
            keep = (meta["primary"], *meta["features"])            # codes already on the target stay valid
            new["primary"], new["features"], new["lens_grade"] = _check_class(
                prim, body.get("features", meta["features"]),
                body.get("lens_grade", meta.get("lens_grade") if prim in LENS_PRIMARY else None), allow_deprecated=keep)
        if "confidence" in body:
            if body["confidence"] not in [c["code"] for c in vocab()["confidence"]]:
                raise TargetError(400, "confidence: candidate, probable or confirmed", field="confidence")
            new["confidence"] = body["confidence"]
        if {"status", "close_reason", "duplicate_of"} & set(body):
            new["status"], new["close_reason"], new["duplicate_of"] = _check_status(
                body.get("status", meta["status"]), body.get("close_reason", meta.get("close_reason")),
                body.get("duplicate_of", meta.get("duplicate_of")))
        groups = {"classification": ("primary", "features", "confidence", "lens_grade"),
                  "status": ("status", "close_reason", "duplicate_of"),
                  "edited": ("name", "notes", "tags", "components", "position", "polygon", "designation")}
        changes = []
        for etype, fields in groups.items():
            diff = {f: {"old": meta.get(f), "new": new.get(f)} for f in fields if meta.get(f) != new.get(f)}
            if diff:
                changes.append((etype, diff))
        if not changes:
            return view_meta(meta, caller), []
        now = self.now()
        sets = {f: new[f] for f in allowed | {"designation"} if f in new and meta.get(f) != new.get(f)}
        names = {f"#f{i}": f for i, f in enumerate(sets)}
        vals = {f":v{i}": _dec(v) for i, v in enumerate(sets.values())}
        k = len(changes)
        upd = {"Key": {"pk": f"t#{tid}", "sk": "meta"},
               "UpdateExpression": "SET " + ", ".join(f"#f{i} = :v{i}" for i in range(len(sets)))
                                   + ", #u = :now, #ver = #ver + :one ADD #ne :k",
               "ConditionExpression": "#ver = :ver AND #ne <= :lim",
               "ExpressionAttributeNames": {**names, "#u": "updated", "#ver": "version", "#ne": "n_events"},
               "ExpressionAttributeValues": {**vals, ":now": _dec(now), ":one": 1, ":k": k, ":ver": meta["version"],
                                             ":lim": LIMITS["events_per_target"] - k}}
        evs = [self._event(tid, now + i * 1e-3, caller, et, d) for i, (et, d) in enumerate(changes)]
        try:
            self._tx([("meta", {"Update": upd}), *evs, self._rate(caller["owner"], now)])
        except _Conflict as c:
            if c.label == "meta":
                cur = _plain(self._meta(tid))
                if cur["version"] != meta["version"]:
                    raise TargetError(409, "the target changed since you read it",
                                      extra={"current": view_meta(cur, caller)}) from None
                raise TargetError(429, f"this target has reached {LIMITS['events_per_target']} events") from None
            raise c.as_error({}) from None
        cur = _plain(self._meta(tid))
        return view_meta(cur, caller), [view_event(_plain(e[1]["Put"]["Item"]), caller) for e in evs]

    def add_note(self, caller: dict, tid: str, text) -> dict:
        caller = self.writer(caller)
        text = _text(text, "text", LIMITS["note_bytes"], allow_empty=False)
        now = self.now()
        ev = self._event(tid, now, caller, "note", {"text": text})
        self._child_tx(tid, caller, now, [ev], 1)
        return view_event(_plain(ev[1]["Put"]["Item"]), caller)

    def hide_note(self, caller: dict, tid: str, event_id: str, reason) -> dict:
        if not caller.get("admin"):
            raise TargetError(403, "only an admin hides a note")
        caller = self.writer(caller)
        m = EVENT_RE.fullmatch(event_id or "")
        if not m:
            raise TargetError(400, "bad event id", field="event")
        reason = _text(reason, "reason", 500, allow_empty=False)
        now = self.now()
        sk = f"ev#{m.group(1)}#{m.group(2)}"
        hide = ("note", {"Update": {
            "Key": {"pk": f"t#{tid}", "sk": sk},
            "UpdateExpression": "SET #h = :h",
            "ConditionExpression": "attribute_exists(sk) AND #t = :note AND attribute_not_exists(#h)",
            "ExpressionAttributeNames": {"#t": "type", "#h": "hidden"},
            "ExpressionAttributeValues": {":h": {"reason": reason, "at": _dec(now), "by": caller["owner"],
                                                 "by_display": caller["display"]}, ":note": "note"}}})
        ev = self._event(tid, now, caller, "note_hidden", {"event": event_id, "reason": reason})
        try:
            self._child_tx(tid, caller, now, [hide, ev], 1)
        except _Conflict as c:
            raise c.as_error({"note": (409, "no such note, or it is hidden already")}) from None
        return view_event(_plain(ev[1]["Put"]["Item"]), caller)

    def add_link(self, caller: dict, tid: str, kind: str, key: str, region, where: str, info: dict | None) -> dict:
        caller = self.writer(caller)
        if kind not in LINK_KEY_RE:
            raise TargetError(400, f"kind: one of {', '.join(LINK_KEY_RE)}", field="kind")
        if not isinstance(key, str) or not LINK_KEY_RE[kind].fullmatch(key):
            raise TargetError(400, f"bad key for a {kind} link", field="key")
        if region is not None and (not isinstance(region, str) or not re.fullmatch(r"[A-Za-z0-9_ -]{1,40}", region)
                                   or kind != "analysis"):
            raise TargetError(400, "region: a region name (1-40 characters), analysis links only", field="region")
        now = self.now()
        info = info or {}
        vals = {":kind": kind, ":key": key, ":w": {where}, ":fp": _dec(info.get("footprint")),
                ":filters": info.get("filters"), ":programs": _dec(info.get("programs")), ":region": region,
                ":now": _dec(now), ":f": False, ":t": True, ":by": caller["owner"], ":byd": caller["display"]}
        th = ""
        if info.get("thumb"):                       # never store a null thumb: auto links fill it later
            vals[":th"] = info["thumb"]
            th = "#th = if_not_exists(#th, :th), "
        if info.get("numbers"):                     # analysis summary (made on the C240)
            vals[":nu"] = _dec(info["numbers"])
            th += "#nu = :nu, "
        link = ("link", {"Update": {
            "Key": {"pk": f"t#{tid}", "sk": f"ln#{kind}#{key}"},
            "UpdateExpression": "SET #kind = :kind, #k = :key, #fp = :fp, #fi = :filters, "
                                "#pr = :programs, #r = :region, " + th +
                                "#c = if_not_exists(#c, :now), #a = :f, #rm = :f, "
                                "#by = :by, #byd = :byd ADD #w :w",
            "ConditionExpression": "attribute_not_exists(sk) OR #rm = :t",
            "ExpressionAttributeNames": {"#kind": "kind", "#k": "key", "#w": "where", "#r": "region", "#fp": "footprint",
                                         "#fi": "filters", "#pr": "programs", "#c": "created", "#a": "auto",
                                         "#rm": "removed", "#by": "added_by", "#byd": "added_by_display",
                                         **({"#th": "thumb"} if "#th" in th else {}),
                                         **({"#nu": "numbers"} if "#nu" in th else {})},
            "ExpressionAttributeValues": vals}})
        ev = self._event(tid, now, caller, "linked", {"kind": kind, "key": key, "region": region}, ref=f"{kind}:{key}")
        try:
            self._child_tx(tid, caller, now, [link, ev], 1)
        except _Conflict as c:
            raise c.as_error({"link": (409, "this link exists already")}) from None
        it = self.table.get_item(Key={"pk": f"t#{tid}", "sk": f"ln#{kind}#{key}"}, ConsistentRead=True)["Item"]
        meta = _plain(self._meta(tid))
        return view_link(_plain(it), caller, meta, base="local" if where == "local" else "site")

    def auto_link(self, tid: str, kind: str, key: str, where: str, info: dict, thumb: str | None) -> str:
        """An automatic link (T2, section 7). Returns "new" (link + "linked" event), "updated" (where or
        thumb added to an existing link, no event) or "same". A link that a person removed stays removed;
        a person's manual link stays manual. No rate limit (the producer is not a member)."""
        now = self.now()
        actor = {"owner": "auto", "display": "automatic"}
        item = {"pk": f"t#{tid}", "sk": f"ln#{kind}#{key}", "kind": kind, "key": key, "where": {where},
                "footprint": info.get("footprint"), "filters": info.get("filters"), "programs": info.get("programs"),
                "region": None, "created": now, "auto": True, "removed": False, "added_by": "auto",
                "added_by_display": "automatic"}
        if thumb:
            item["thumb"] = thumb
        if info.get("numbers"):
            item["numbers"] = info["numbers"]
        ev = self._event(tid, now, actor, "linked", {"kind": kind, "key": key, "auto": True}, ref=f"{kind}:{key}")
        try:
            self._tx([("link", {"Put": {"Item": _dec(item), "ConditionExpression": "attribute_not_exists(sk)"}}), ev,
                      self._touch(tid, now, 1)])
            return "new"
        except _Conflict as c:
            if c.label == "touch":
                return "same"                       # target gone or at its event limit: no link
            if c.label != "link":
                raise
        names = {"#w": "where", "#th": "thumb", "#u": "updated"}
        vals = {":w": {where}, ":wv": where}
        upd = "ADD #w :w"
        cond = "attribute_exists(sk) AND (NOT contains(#w, :wv)"
        sets = []
        if thumb:
            sets.append("#th = if_not_exists(#th, :th)")
            vals[":th"] = thumb
            cond += " OR attribute_not_exists(#th)"
        if info.get("numbers"):
            sets.append("#nu = if_not_exists(#nu, :nu)")
            vals[":nu"] = _dec(info["numbers"])
            cond += " OR attribute_not_exists(#nu)"
            names["#nu"] = "numbers"
        if sets:
            upd += " SET " + ", ".join(sets)
        cond += ")"
        try:
            self._tx([("link", {"Update": {"Key": {"pk": f"t#{tid}", "sk": f"ln#{kind}#{key}"}, "UpdateExpression": upd,
                                           "ConditionExpression": cond, "ExpressionAttributeNames":
                                           {k: v for k, v in names.items() if k in upd or k in cond},
                                           "ExpressionAttributeValues": vals}}),
                      ("meta", {"Update": {"Key": {"pk": f"t#{tid}", "sk": "meta"},
                                           "UpdateExpression": "SET #u = :now", "ConditionExpression": "attribute_exists(pk)",
                                           "ExpressionAttributeNames": {"#u": "updated"},
                                           "ExpressionAttributeValues": {":now": _dec(now)}}})])
            return "updated"
        except _Conflict:
            return "same"

    def remove_link(self, caller: dict, tid: str, kind: str, key: str) -> dict:
        caller = self.writer(caller)
        meta = self._meta(tid)
        if meta is None:
            raise TargetError(404, "no such target")
        it = self.table.get_item(Key={"pk": f"t#{tid}", "sk": f"ln#{kind}#{key}"}, ConsistentRead=True).get("Item")
        if not it or it.get("removed"):
            raise TargetError(404, "no such link")
        if not can_remove(_plain(it), caller, _plain(meta)):
            raise TargetError(403, "you can remove only your own manual links of another member's target")
        now = self.now()
        upd = ("link", {"Update": {
            "Key": {"pk": f"t#{tid}", "sk": f"ln#{kind}#{key}"},
            "UpdateExpression": "SET #rm = :t, #ra = :now, #rb = :byd",
            "ConditionExpression": "#rm = :f",
            "ExpressionAttributeNames": {"#rm": "removed", "#ra": "removed_at", "#rb": "removed_by_display"},
            "ExpressionAttributeValues": {":t": True, ":f": False, ":now": _dec(now), ":byd": caller["display"]}}})
        ev = self._event(tid, now, caller, "unlinked", {"kind": kind, "key": key}, ref=f"{kind}:{key}")
        try:
            self._child_tx(tid, caller, now, [upd, ev], 1)
        except _Conflict as c:
            raise c.as_error({"link": (404, "no such link")}) from None
        return {"removed": True, "kind": kind, "key": key}

    def add_check(self, caller: dict, tid: str, body: dict) -> dict:
        caller = self.writer(caller)
        service = body.get("service")
        if not isinstance(service, str) or not SERVICE_RE.fullmatch(service):
            raise TargetError(400, "service: 1-32 characters from letters, digits and _ . -", field="service")
        if body.get("status") not in CHECK_STATUS:
            raise TargetError(400, "status: match, no_match or failed", field="status")
        q = body.get("query") or {}
        try:
            pos = sg.check_point([q.get("ra"), q.get("dec")])
            radius = float(q.get("radius_arcsec"))
            if not 0 < radius <= 3600:
                raise ValueError
        except (sg.GeomError, TypeError, ValueError):
            raise TargetError(400, "query: {ra, dec, radius_arcsec (0-3600)}", field="query") from None
        rows = body.get("rows") or []
        if not isinstance(rows, list) or len(rows) > LIMITS["check_rows"] or not all(isinstance(r, dict) for r in rows):
            raise TargetError(400, f"rows: at most {LIMITS['check_rows']} objects", field="rows")
        if len(json.dumps(rows)) > 32_000:
            raise TargetError(400, "rows: at most 32 kB", field="rows")
        now = self.now()
        ms = int(now * 1000)
        item = {"pk": f"t#{tid}", "sk": f"ck#{service}#{ms:013d}", "service": service,
                "mirror": _text(body.get("mirror"), "mirror", 200), "query": {"ra": pos[0], "dec": pos[1],
                                                                              "radius_arcsec": radius},
                "status": body["status"], "rows": rows, "error": _text(body.get("error"), "error", 2000),
                "note": _text(body.get("note"), "note", 2000), "manual": True, "time": now,
                "by": caller["owner"], "by_display": caller["display"]}
        put = ("check", {"Put": {"Item": _dec(json.loads(json.dumps(item))),
                                 "ConditionExpression": "attribute_not_exists(sk)"}})
        ev = self._event(tid, now, caller, "check", {"service": service, "status": body["status"]},
                         ref=f"ck#{service}#{ms:013d}")
        self._child_tx(tid, caller, now, [put, ev], 1)
        return view_check(_plain(put[1]["Put"]["Item"]))

    def _child_tx(self, tid: str, caller: dict, now: float, items: list, n_events: int) -> None:
        try:
            self._tx([*items, self._touch(tid, now, n_events), self._rate(caller["owner"], now)])
        except _Conflict as c:
            if c.label == "touch":
                self._touch_failed(tid)
            if c.label == "rate":
                raise c.as_error({}) from None
            raise


class _Conflict(Exception):
    def __init__(self, label: str):
        super().__init__(label)
        self.label = label

    def as_error(self, table: dict) -> TargetError:
        if self.label == "rate":
            return TargetError(429, f"at most {LIMITS['writes_per_minute']} writes a minute")
        st, text = table.get(self.label, (409, "conflict"))
        return TargetError(st, text)


# --- views (no owner sub, no email) ----------------------------------------------------------------

def flags(meta: dict, caller: dict | None) -> dict:
    if caller is None:
        return {"mine": False, "can_edit": False, "can_note": False, "can_link": False, "can_hide": False,
                "can_close": False}
    mine = meta.get("owner") == caller["owner"]
    admin = bool(caller.get("admin"))
    return {"mine": mine, "can_edit": mine, "can_note": True, "can_link": mine or not admin,
            "can_hide": admin, "can_close": mine or admin}


def can_remove(link: dict, caller: dict, meta: dict) -> bool:
    if meta.get("owner") == caller["owner"]:
        return True
    return not link.get("auto") and link.get("added_by") == caller["owner"] and not caller.get("admin")


def view_meta(meta: dict, caller: dict | None) -> dict:
    m = {k: v for k, v in _plain(meta).items() if k not in ("pk", "sk", "all", "owner", "n_events")}
    return {**m, **flags(meta, caller)}


COMPACT = ("id", "designation", "name", "position", "polygon", "primary", "features", "confidence", "status",
           "updated", "owner_display", "lens_grade")


def view_compact(meta: dict, caller: dict | None) -> dict:
    f = flags(meta, caller)
    return {**{k: _plain(meta.get(k)) for k in COMPACT}, "mine": f["mine"], "can_edit": f["can_edit"]}


def view_event(ev: dict, caller: dict | None) -> dict:
    ev = _plain(ev)
    _, ms, r4 = ev["sk"].split("#")
    out = {"event": f"{ms}-{r4}", "time": ev["time"], "actor_display": ev.get("actor_display"), "type": ev["type"],
           "data": ev.get("data") or {}}
    if ev.get("ref"):
        out["ref"] = ev["ref"]
    if ev.get("hidden"):
        h = ev["hidden"]
        out["hidden"] = {"reason": h.get("reason"), "at": h.get("at"), "by_display": h.get("by_display")}
        if not (caller and caller.get("admin")):
            out["data"] = {k: v for k, v in out["data"].items() if k != "text"}
            out["data"]["text"] = None
    return out


THUMB_BASE = "/data/catalog/targets/"


def view_link(link: dict, caller: dict | None, meta: dict, base: str = "site") -> dict:
    """base "site": public paths (the stored thumbnail copy; the public render PNG of a cloud render);
    base "local": the local API's own files."""
    link = _plain(link)
    out = {k: link.get(k) for k in ("kind", "key", "where", "footprint", "filters", "programs", "region", "created",
                                    "auto", "removed", "added_by_display")}
    if link.get("numbers"):
        out["numbers"] = link["numbers"]          # analysis links: the summary made on the C240 (T3)
    kind, key = link.get("kind"), str(link.get("key") or "")
    image = key.split("/")[0] if kind in ("render", "fits", "analysis", "composite") else None
    if base == "local":
        full = f"/files/{image}.png" if image else (f"/exports/{key}/image.png" if kind == "export" else None)
        out["thumb_url"] = full
        out["full_url"] = full
    else:
        out["thumb_url"] = THUMB_BASE + link["thumb"] if link.get("thumb") else None
        out["full_url"] = f"/data/skybox/{image}.png" if image and "cloud" in (out.get("where") or []) else None
    out["can_remove"] = bool(caller) and not link.get("removed") and can_remove(link, caller, meta)
    return out


def view_check(ck: dict) -> dict:
    ck = _plain(ck)
    return {k: ck.get(k) for k in ("service", "mirror", "query", "status", "rows", "error", "note", "manual", "time",
                                   "by_display")}


# --- the request handler (Lambda and local API) ----------------------------------------------------

def _int(q: dict, name: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(q.get(name, default))
    except (TypeError, ValueError):
        raise TargetError(400, f"{name} must be a whole number", field=name) from None
    return max(lo, min(hi, v))


def _floats(s: str, field: str) -> list[float]:
    try:
        return [float(x) for x in s.split(",")]
    except ValueError:
        raise TargetError(400, f"{field}: numbers separated by commas", field=field) from None


def _search(store: TargetStore, shp: dict, caller: dict) -> dict:
    hits = []
    for m in store.all_targets():
        m = _plain(m)
        try:
            if sg.intersects(sg.shape(m), shp):
                hits.append(view_compact(m, caller))
        except sg.GeomError:
            continue
    return {"targets": hits, "next": None}


def handle(store: TargetStore | None, method: str, parts: list[str], query: dict, body, caller: dict,
           render_info=None, where: str = "cloud", vocab_public: bool = True, thumb_bytes=None,
           dossier_out=None) -> tuple[int, dict]:
    """One request. parts = the path after /targets (["vocab"], ["<id>", "links"], ...). caller =
    {"owner": sub, "admin": bool}. render_info(kind, key) -> {"footprint", "filters", "programs"} | None.
    Returns (HTTP status, JSON body). Store failures (no answer, no credentials) give 503."""
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        return _handle(store, method, parts, query or {}, body, caller, render_info, where, vocab_public,
                       thumb_bytes, dossier_out)
    except TargetError as e:
        return e.status, e.body()
    except _Conflict:
        return 409, {"error": "the change met another change at the same moment; try again"}
    except (BotoCoreError, ClientError) as e:
        code = getattr(e, "response", {}).get("Error", {}).get("Code") if isinstance(e, ClientError) else None
        return 503, {"error": "the target registry does not answer; try again later",
                     "detail": code or type(e).__name__}


def _handle(store, method, parts, q, body, caller, render_info, where, vocab_public, thumb_bytes=None,
            dossier_out=None):
    body = body if isinstance(body, dict) else ({} if body in (None, b"", "") else None)
    if body is None:
        raise TargetError(400, "body must be a JSON object")
    if parts == ["vocab"] and method == "GET":
        v = vocab()
        if not v.get("approved") and not vocab_public:
            raise TargetError(503, "the vocabulary is waiting for the owner's approval", code="vocab_pending")
        return 200, {**{k: v[k] for k in v if k != "note"}, "limits": LIMITS}
    if store is None:
        raise TargetError(503, "the target registry is not configured on this server", code="not_configured")
    if parts == ["me"]:
        if method == "GET":
            p = store.profile(caller["owner"]) or {}
            la = p.get("licence_accepted") or {}
            return 200, {"contributor_id": p.get("contributor_id"), "licence": la.get("licence"),
                         "accepted_at": la.get("time")}
        if method == "PUT":
            p = store.accept_licence(caller["owner"], body.get("licence"))
            return 200, {"contributor_id": p["contributor_id"], "licence": p["licence_accepted"]["licence"],
                         "accepted_at": p["licence_accepted"]["time"]}
        raise TargetError(405, "method not allowed")
    if not parts:
        if method == "POST":
            return 201, store.create(caller, body)
        if method != "GET":
            raise TargetError(405, "method not allowed")
        limit = _int(q, "limit", LIMITS["page_default"], 1, LIMITS["page_max"])
        if q.get("near"):
            v = _floats(q["near"], "near")
            if len(v) != 3 or not 0 < v[2] <= LIMITS["near_radius_deg"]:
                raise TargetError(400, f"near=ra,dec,radius (radius 0-{LIMITS['near_radius_deg']:g} deg)", field="near")
            try:
                sg.check_point(v[:2])
            except sg.GeomError as e:
                raise TargetError(400, str(e), field="near") from None
            return 200, _search(store, sg.circle_shape(*v), caller)
        if q.get("poly"):
            v = _floats(q["poly"], "poly")
            if len(v) % 2:
                raise TargetError(400, "poly=ra1,dec1,ra2,dec2,...", field="poly")
            try:
                g = sg.check_polygon([v[i:i + 2] for i in range(0, len(v), 2)], max_radius=LIMITS["poly_radius_deg"],
                                     min_area_arcsec2=0.0)
            except sg.GeomError as e:
                raise TargetError(400, str(e), field="poly") from None
            return 200, _search(store, sg.footprint_shape(g["polygon"]), caller)
        if q.get("render"):
            key = q["render"]
            kind = "composite" if key.startswith("c") else "render"
            if not LINK_KEY_RE[kind].fullmatch(key):
                raise TargetError(400, "render must be a render key", field="render")
            info = render_info(kind, key) if render_info else None
            if not info or not info.get("footprint"):
                raise TargetError(404, "no such render")
            return 200, _search(store, sg.footprint_shape(info["footprint"]["corners"]), caller)
        if q.get("mine"):
            items, nxt = store.page("owner-updated", "owner", caller["owner"], q.get("cursor"), limit)
        else:
            items, nxt = store.page("all-updated", "all", "t", q.get("cursor"), limit)
        return 200, {"targets": [view_compact(_plain(m), caller) for m in items], "next": nxt}
    if parts == ["export"] and method == "GET":
        from .targets_publish import csv_text, votable_text

        fmt = q.get("format", "csv")
        if fmt not in ("csv", "votable"):
            raise TargetError(400, "format: csv or votable", field="format")
        metas = [_plain(m) for m in store.all_targets()]
        if fmt == "csv":
            return 200, raw(csv_text(metas), "text/csv; charset=utf-8", "targets.csv")
        return 200, raw(votable_text(metas), "application/x-votable+xml", "targets.vot")
    tid = parts[0]
    if not ID_RE.fullmatch(tid):
        raise TargetError(404, "no such target")
    rest = parts[1:]
    if rest in (["dossier.json"], ["dossier.html"]) and method == "GET":
        from . import targets_dossier as D

        d = D.build(store, tid)
        fname = d["designation"].replace(" ", "_")
        if rest == ["dossier.json"]:
            body_txt, ctype, fname = json.dumps(d, ensure_ascii=False, indent=1), "application/json", fname + ".json"
        else:
            body_txt = D.render_html(d, thumb_bytes or (lambda ln: None))
            ctype, fname = "text/html; charset=utf-8", fname + ".html"
        if dossier_out is not None:            # the site: an attachment in S3, the answer is its URL
            return 200, dossier_out(tid, rest[0], body_txt.encode(), ctype, fname)
        return 200, raw(body_txt, ctype, fname)
    if not rest:
        if method == "GET":
            meta = store._meta(tid)
            if meta is None:
                raise TargetError(404, "no such target")
            meta = _plain(meta)
            evs, nxt = store.events(tid, None, 100)
            return 200, {"target": view_meta(meta, caller),
                         "links": [view_link(x, caller, meta, base="local" if where == "local" else "site")
                                   for x in store.children(tid, "ln#")],
                         "checks": [view_check(x) for x in store.children(tid, "ck#")],
                         "events": [view_event(e, caller) for e in evs], "events_next": nxt}
        if method == "PATCH":
            m, evs = store.patch(caller, tid, body)
            return 200, {"target": m, "events": evs}
        raise TargetError(405, "method not allowed")
    if rest == ["events"] and method == "GET":
        if store._meta(tid) is None:
            raise TargetError(404, "no such target")
        evs, nxt = store.events(tid, q.get("cursor"), _int(q, "limit", 100, 1, LIMITS["page_max"]))
        return 200, {"events": [view_event(e, caller) for e in evs], "next": nxt}
    if rest == ["notes"] and method == "POST":
        _exists(store, tid)
        return 201, store.add_note(caller, tid, body.get("text"))
    if len(rest) == 3 and rest[0] == "notes" and rest[2] == "hide" and method == "POST":
        _exists(store, tid)
        return 200, store.hide_note(caller, tid, rest[1], body.get("reason"))
    if rest == ["links"] and method == "POST":
        meta = _exists(store, tid)
        kind, key = body.get("kind"), body.get("key")
        f = flags(meta, caller)
        if not f["can_link"]:
            raise TargetError(403, "an admin adds links only to own targets")
        info = None
        if render_info and kind in LINK_KEY_RE and isinstance(key, str) and LINK_KEY_RE[kind].fullmatch(key):
            info = render_info(kind, key, link=True)
        return 201, store.add_link(caller, tid, kind, key, body.get("region"), where, info)
    if len(rest) >= 3 and rest[0] == "links" and method == "DELETE":
        return 200, store.remove_link(caller, tid, rest[1], "/".join(rest[2:]))
    if rest == ["checks"] and method == "POST":
        _exists(store, tid)
        return 201, store.add_check(caller, tid, body)
    raise TargetError(404, "not found")


def _exists(store: TargetStore, tid: str) -> dict:
    m = store._meta(tid)
    if m is None:
        raise TargetError(404, "no such target")
    return _plain(m)



def raw(body: str | bytes, content_type: str, filename: str) -> dict:
    """A non-JSON answer: the entry point sends body with this type as an attachment."""
    return {"__raw__": True, "body": body.encode() if isinstance(body, str) else body, "content_type": content_type,
            "filename": filename}
