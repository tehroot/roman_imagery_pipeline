"""Target registry T1 (docs/targets-design.md): TargetStore and the shared handler, on moto."""

import json

import boto3
import moto
import pytest

from roman_pipeline.cloud import targets as T

OWNER = {"owner": "sub-owner-1111", "admin": False}
OTHER = {"owner": "sub-other-2222", "admin": False}
ADMIN = {"owner": "sub-admin-3333", "admin": True}
WCS_2716 = {"crval": [69.22535535213211, -61.813155555555554], "crpix": [640.5, 384.5],
            "cdelt": [1.5277777777777777e-05, 1.5277777777777777e-05], "pc": [[-1.0, 0.0], [0.0, 1.0]],
            "naxis": [1280, 768]}


def _corners(w):
    from roman_pipeline.skybox import tan_inverse_deg

    W, H = w["naxis"]
    s = w["cdelt"][0]
    cx, cy = (W - 1) / 2, (H - 1) / 2
    return [list(tan_inverse_deg(-(x - cx) * s, (y - cy) * s, *w["crval"]))
            for x, y in ((0, H - 1), (W - 1, H - 1), (W - 1, 0), (0, 0))]


WCS_2716["corners_display_order"] = _corners(WCS_2716)


class Clock:
    def __init__(self, t=1_765_500_000.0):
        self.t = t

    def __call__(self):
        self.t += 0.01
        return self.t


@pytest.fixture
def store(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1", "AWS_CONFIG_FILE": "/dev/null",
                 "AWS_SHARED_CREDENTIALS_FILE": "/dev/null"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with moto.mock_aws():
        s = boto3.Session(region_name="us-east-1")
        s.client("dynamodb").create_table(
            TableName="targets", BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": n, "AttributeType": t} for n, t in
                                  (("pk", "S"), ("sk", "S"), ("owner", "S"), ("all", "S"), ("updated", "N"))],
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            GlobalSecondaryIndexes=[
                {"IndexName": "owner-updated", "Projection": {"ProjectionType": "ALL"},
                 "KeySchema": [{"AttributeName": "owner", "KeyType": "HASH"},
                               {"AttributeName": "updated", "KeyType": "RANGE"}]},
                {"IndexName": "all-updated", "Projection": {"ProjectionType": "ALL"},
                 "KeySchema": [{"AttributeName": "all", "KeyType": "HASH"},
                               {"AttributeName": "updated", "KeyType": "RANGE"}]}])
        st = T.TargetStore("targets", session=s, now=Clock())
        yield st


def render_info(kind, key, link=False):
    if key.split("/")[0] == "2716747e3c5ccceb":
        return {"footprint": T.footprint_from_wcs(WCS_2716), "filters": ["F146"], "programs": [1023]}
    return None


def call(store, method, path, caller, body=None, query=None, **kw):
    parts = [p for p in path.strip("/").split("/") if p][1:]           # after "targets"
    code, out = T.handle(store, method, parts, query or {}, body, caller, render_info=render_info, **kw)
    if not (isinstance(out, dict) and out.get("__raw__")):
        json.dumps(out)                                                  # JSON-safe
    return code, out


def no_subs(out):
    txt = out if isinstance(out, str) else json.dumps(out)
    for c in (OWNER, OTHER, ADMIN):
        assert c["owner"] not in txt, txt[:300]


PAIR = {"name": "Interacting pair behind Abell 3266", "position": [69.229706, -61.813353], "primary": "IG",
        "features": ["bridge", "tail"], "confidence": "probable", "tags": ["behind-A3266"],
        "components": [{"name": "north", "position": [69.230295, -61.811695]},
                       {"name": "south", "position": [69.229116, -61.815010]}]}


def make(store, caller=OWNER, body=PAIR):
    call(store, "PUT", "/targets/me", caller, {"licence": "CC-BY-4.0"})
    code, t = call(store, "POST", "/targets", caller, body)
    assert code == 201, t
    return t


def test_designation_truncates():
    assert T.designation(69.229706, -61.813353) == "RJS J043655.12-614848.0"
    assert T.designation(359.9999999, 89.99999999) == "RJS J235959.99+895959.9"
    assert T.designation(0.0, -0.0000001) == "RJS J000000.00-000000.0"


def test_footprint_from_wcs():
    f = T.footprint_from_wcs(WCS_2716)
    assert f["pa"] == pytest.approx(0) and f["width"] == pytest.approx(1280 * 0.055 / 60)
    bl, br, tr, tl = f["corners"]
    assert bl[1] < tl[1] and bl[0] > br[0]          # north up; east left (RA larger at the left)


def test_licence_first_then_create_and_read(store):
    code, out = call(store, "POST", "/targets", OWNER, PAIR)
    assert code == 403 and out["code"] == "licence_required"
    assert call(store, "GET", "/targets/me", OWNER)[1] == {"contributor_id": None, "licence": None, "accepted_at": None}
    code, me = call(store, "PUT", "/targets/me", OWNER, {"licence": "CC-BY-4.0"})
    assert code == 200 and me["contributor_id"].startswith("contributor-") and len(me["contributor_id"]) == 18
    assert call(store, "PUT", "/targets/me", OWNER, {"licence": "CC-BY-4.0"})[1]["contributor_id"] == me["contributor_id"]
    assert call(store, "PUT", "/targets/me", OTHER, {"licence": "MIT"})[0] == 400
    code, t = call(store, "POST", "/targets", OWNER, PAIR)
    assert code == 201 and t["designation"] == "RJS J043655.12-614848.0" and t["version"] == 1
    assert t["mine"] and t["can_edit"] and t["owner_display"] == me["contributor_id"] and "owner" not in t
    code, full = call(store, "GET", f"/targets/{t['id']}", OTHER)
    assert code == 200 and not full["target"]["mine"] and full["target"]["can_note"]
    assert [e["type"] for e in full["events"]] == ["created"]
    no_subs(full)


def test_searches(store):
    t = make(store)
    ids = lambda r: [x["id"] for x in r[1]["targets"]]  # noqa: E731
    assert ids(call(store, "GET", "/targets", OTHER, query={"near": "69.2297,-61.8134,0.01"})) == [t["id"]]
    assert ids(call(store, "GET", "/targets", OTHER, query={"render": "2716747e3c5ccceb"})) == [t["id"]]
    assert call(store, "GET", "/targets", OTHER, query={"render": "0000000000000000"})[0] == 404
    assert ids(call(store, "GET", "/targets", OTHER, query={"near": "71.3,-61.8134,0.5"})) == []   # ~1 deg away
    assert call(store, "GET", "/targets", OTHER, query={"near": "69,-61,2"})[0] == 400
    assert call(store, "GET", "/targets", OTHER, query={"poly": "10,0,12.5,0,12.5,1,10,1"})[0] == 400
    r = call(store, "GET", "/targets", OTHER, query={"visible": "1"})
    assert ids(r) == [t["id"]] and r[1]["next"] is None and set(r[1]["targets"][0]) >= {"designation", "mine", "can_edit"}
    assert ids(call(store, "GET", "/targets", OWNER, query={"mine": "1"})) == [t["id"]]
    assert ids(call(store, "GET", "/targets", OTHER, query={"mine": "1"})) == []


def test_ra_zero_and_pole_targets(store):
    a = make(store, body={"polygon": [[359.95, 10.0], [0.05, 10.0], [0.05, 10.1], [359.95, 10.1]], "primary": "G"})
    b = make(store, body={"position": [123.0, 89.7], "primary": "*"})
    q = lambda **k: [x["id"] for x in call(store, "GET", "/targets", OTHER, query=k)[1]["targets"]]  # noqa: E731
    assert q(near="0.0,10.05,0.01") == [a["id"]]
    assert q(poly="359.99,10.04,0.01,10.04,0.01,10.06,359.99,10.06") == [a["id"]]
    assert q(near="303.0,89.7,0.7") == [b["id"]]                 # across the pole
    assert q(poly="0,89.5,90,89.5,180,89.5,270,89.5") == [b["id"]]


def test_patch_rights_version_and_events(store):
    t = make(store)
    code, out = call(store, "PATCH", f"/targets/{t['id']}", OWNER, {"version": 1, "status": "documented",
                                                                    "features": ["bridge", "stream"]})
    assert code == 200 and out["target"]["version"] == 2 and {e["type"] for e in out["events"]} == {"status", "classification"}
    code, stale = call(store, "PATCH", f"/targets/{t['id']}", OWNER, {"version": 1, "name": "x"})
    assert code == 409 and stale["current"]["version"] == 2
    evs = call(store, "GET", f"/targets/{t['id']}", OWNER)[1]["events"]
    assert len(evs) == 3 and all(e["type"] != "edited" for e in evs)          # nothing from the stale write
    make(store, OTHER, {"position": [1.0, 1.0], "primary": "G"})
    assert call(store, "PATCH", f"/targets/{t['id']}", OTHER, {"version": 2, "name": "mine now"})[0] == 403
    call(store, "PUT", "/targets/me", ADMIN, {"licence": "CC-BY-4.0"})
    assert call(store, "PATCH", f"/targets/{t['id']}", ADMIN, {"version": 2, "name": "spam"})[0] == 403
    code, out = call(store, "PATCH", f"/targets/{t['id']}", ADMIN,
                     {"version": 2, "status": "closed", "close_reason": "not_of_interest"})
    assert code == 200 and out["target"]["status"] == "closed"
    assert call(store, "PATCH", f"/targets/{t['id']}", OWNER,
                {"version": 3, "status": "closed", "close_reason": "bored"})[0] == 400
    for bad in ({"primary": "XX"}, {"features": ["art_seam"]}, {"lens_grade": "A"}, {"tags": ["a b"]},
                {"polygon": [[0, 0], [1, 1]]}, {"owner": "x"}):
        assert call(store, "PATCH", f"/targets/{t['id']}", OWNER, {"version": 3, **bad})[0] == 400, bad


def test_notes_hide_links_checks(store):
    t = make(store)
    call(store, "PUT", "/targets/me", OTHER, {"licence": "CC-BY-4.0"})
    call(store, "PUT", "/targets/me", ADMIN, {"licence": "CC-BY-4.0"})
    code, note = call(store, "POST", f"/targets/{t['id']}/notes", OTHER, {"text": "LEDA 127174 is foreground."})
    assert code == 201 and note["type"] == "note"
    assert call(store, "POST", f"/targets/{t['id']}/notes/{note['event']}/hide", OTHER, {"reason": "x"})[0] == 403
    code, h = call(store, "POST", f"/targets/{t['id']}/notes/{note['event']}/hide", ADMIN, {"reason": "test"})
    assert code == 200 and h["type"] == "note_hidden"
    assert call(store, "POST", f"/targets/{t['id']}/notes/{note['event']}/hide", ADMIN, {"reason": "again"})[0] == 409
    ev_m = next(e for e in call(store, "GET", f"/targets/{t['id']}", OWNER)[1]["events"] if e["type"] == "note")
    ev_a = next(e for e in call(store, "GET", f"/targets/{t['id']}", ADMIN)[1]["events"] if e["type"] == "note")
    assert ev_m["data"]["text"] is None and ev_m["hidden"]["reason"] == "test"
    assert ev_a["data"]["text"] == "LEDA 127174 is foreground."            # the text stays in the table
    # links: owner and other member add; other member removes own manual link only; admin not
    code, ln = call(store, "POST", f"/targets/{t['id']}/links", OWNER, {"kind": "render", "key": "2716747e3c5ccceb"},
                    where="local")
    assert code == 201 and ln["where"] == ["local"] and ln["footprint"]["corners"] and ln["can_remove"]
    assert call(store, "POST", f"/targets/{t['id']}/links", OWNER, {"kind": "render", "key": "2716747e3c5ccceb"})[0] == 409
    code, ln2 = call(store, "POST", f"/targets/{t['id']}/links", OTHER,
                     {"kind": "analysis", "key": "2716747e3c5ccceb/6aa563026824", "region": "stream_ridge"})
    assert code == 201 and ln2["region"] == "stream_ridge"
    assert call(store, "POST", f"/targets/{t['id']}/links", ADMIN, {"kind": "render", "key": "96dd376d58ff0bc0"})[0] == 403
    assert call(store, "DELETE", f"/targets/{t['id']}/links/render/2716747e3c5ccceb", OTHER)[0] == 403
    assert call(store, "DELETE", f"/targets/{t['id']}/links/analysis/2716747e3c5ccceb/6aa563026824", OTHER)[0] == 200
    code, again = call(store, "POST", f"/targets/{t['id']}/links", OWNER,
                       {"kind": "analysis", "key": "2716747e3c5ccceb/6aa563026824"}, where="cloud")
    assert code == 201 and again["removed"] is False                      # a removed link can come back
    for bad in ({"kind": "render", "key": "zz"}, {"kind": "x", "key": "a"},
                {"kind": "render", "key": "2716747e3c5ccceb", "region": "r"}):
        assert call(store, "POST", f"/targets/{t['id']}/links", OWNER, bad)[0] == 400
    code, ck = call(store, "POST", f"/targets/{t['id']}/checks", OTHER,
                    {"service": "SIMBAD", "mirror": "Harvard", "status": "no_match",
                     "query": {"ra": 69.2297, "dec": -61.8134, "radius_arcsec": 10}})
    assert code == 201 and ck["manual"] and ck["status"] == "no_match"
    full = call(store, "GET", f"/targets/{t['id']}", OTHER)[1]
    assert len(full["links"]) == 2 and len(full["checks"]) == 1
    types = [e["type"] for e in full["events"]]
    assert types.count("linked") == 3 and "unlinked" in types and "check" in types
    no_subs(full)
    no_subs(call(store, "GET", f"/targets/{t['id']}", ADMIN)[1])


def test_limits_rate_count_events(store):
    t = make(store)
    store.now = lambda: 1_765_600_000.0                      # one minute
    codes = [call(store, "POST", f"/targets/{t['id']}/notes", OWNER, {"text": f"n{i}"})[0] for i in range(61)]
    assert codes[:60] == [201] * 60 and codes[60] == 429
    store.now = Clock(1_765_700_000.0)
    store.table.put_item(Item={"pk": f"u#{OWNER['owner']}", "sk": "count", "n": 2000})
    assert call(store, "POST", "/targets", OWNER, PAIR)[0] == 429
    store.table.update_item(Key={"pk": f"t#{t['id']}", "sk": "meta"}, UpdateExpression="SET n_events = :n",
                            ExpressionAttributeValues={":n": 5000})
    assert call(store, "POST", f"/targets/{t['id']}/notes", OWNER, {"text": "one more"})[0] == 429
    # events paging
    code, p1 = call(store, "GET", f"/targets/{t['id']}/events", OWNER, query={"limit": "25"})
    code, p2 = call(store, "GET", f"/targets/{t['id']}/events", OWNER, query={"limit": "25", "cursor": p1["next"]})
    assert code == 200 and len(p1["events"]) == 25 and len(p2["events"]) == 25
    assert p1["events"][-1]["time"] >= p2["events"][0]["time"]


def test_vocab_gate_and_unconfigured(store):
    code, v = call(store, "GET", "/targets/vocab", OWNER)
    assert code == 200 and any(p["code"] == "IG" for p in v["primary"]) and v["limits"]["writes_per_minute"] == 60
    assert v["approved"] and {"fan", "cirrus", "jet"} <= {f["code"] for f in v["features"]}
    assert all(f["definition"] for f in v["features"]) and any(p["code"] == "Cld" for p in v["primary"])
    assert call(store, "GET", "/targets/vocab", OWNER, vocab_public=False)[0] == 200       # approved: on the site
    unapproved = {**T.vocab(), "approved": False}
    import pytest as _pt
    mp = _pt.MonkeyPatch()
    mp.setattr(T, "_VOCAB", unapproved)
    try:
        code, v = call(store, "GET", "/targets/vocab", OWNER, vocab_public=False)
        assert code == 503 and v["code"] == "vocab_pending"
    finally:
        mp.undo()
    assert T.handle(None, "GET", [], {}, None, OWNER)[0] == 503
    bad = T.TargetStore("no-such-table", session=boto3.Session(region_name="us-east-1"))
    assert T.handle(bad, "GET", [], {}, None, OWNER)[0] == 503


# --- the two entry points: the API Lambda and the local API ------------------------------------------

def test_lambda_routes(store, monkeypatch):
    from roman_pipeline.cloud import api
    from roman_pipeline.cloud.aws import Cloud

    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket="roman-test-targets")
    s3.put_object(Bucket="roman-test-targets", Key="data/skybox/2716747e3c5ccceb.json",
                  Body=json.dumps({"wcs": WCS_2716, "request": {"filters": ["F146"]}, "programs": [1023]}).encode())
    monkeypatch.setattr(api, "_CLOUD", Cloud("jobs", "roman-test-targets", session=boto3.Session(region_name="us-east-1")))
    monkeypatch.setattr(api, "_TSTORE", store)
    monkeypatch.setenv("ROMAN_TARGETS_TABLE", "targets")

    def lam(method, path, claims=None, body=None, query=None):
        e = {"rawPath": path, "requestContext": {"http": {"method": method}}}
        if claims:
            e["requestContext"]["authorizer"] = {"jwt": {"claims": claims}}
        if body is not None:
            e["body"] = json.dumps(body)
        if query:
            e["queryStringParameters"] = query
        r = api.handler(e)
        return r["statusCode"], json.loads(r["body"])

    member = {"sub": OWNER["owner"], "email": "m@example.org", "cognito:groups": "[members]"}
    assert lam("GET", "/api/targets")[0] == 401
    assert lam("GET", "/api/targets", {"sub": "x", "cognito:groups": "[]"})[0] == 403
    code, v = lam("GET", "/api/targets/vocab", member)
    assert code == 200 and v["approved"] and v["version"] == "1.0"
    assert lam("PUT", "/api/targets/me", member, {"licence": "CC-BY-4.0"})[0] == 200
    code, t = lam("POST", "/api/targets", member, PAIR)
    assert code == 201 and "m@example.org" not in json.dumps(t)
    code, r = lam("GET", "/api/targets", member, query={"render": "2716747e3c5ccceb"})
    assert code == 200 and [x["id"] for x in r["targets"]] == [t["id"]]
    code, ln = lam("POST", f"/api/targets/{t['id']}/links", member, {"kind": "analysis",
                                                                     "key": "2716747e3c5ccceb/6aa563026824"})
    assert code == 201 and ln["where"] == ["cloud"] and ln["filters"] == ["F146"]
    assert lam("DELETE", f"/api/targets/{t['id']}/links/analysis/2716747e3c5ccceb/6aa563026824", member)[0] == 200
    assert lam("POST", "/api/targets", member, None)[0] == 400                   # no body: no position
    r = api.handler({"rawPath": "/api/targets", "requestContext": {"http": {"method": "POST"},
                     "authorizer": {"jwt": {"claims": member}}}, "body": "x" * 70000})
    assert r["statusCode"] == 413


def test_local_routes(store, monkeypatch):
    import anyio

    from roman_pipeline import server

    tok = "test-token-0123456789abcdef"
    monkeypatch.setattr(server, "_API_TOKEN", tok)
    monkeypatch.setattr(server, "_target_render_info", render_info)

    def local(method, path, body=None, query="", token=tok):
        raw = json.dumps(body).encode() if body is not None else b""
        hdr = [(b"x-rp-token", token.encode())] + ([(b"content-type", b"application/json")] if raw else [])
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
                 "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": query.encode(),
                 "root_path": "", "server": ("t", 80), "client": ("127.0.0.1", 5), "headers": hdr}
        out = {"status": None, "body": b""}

        async def receive():
            return {"type": "http.request", "body": raw, "more_body": False}

        async def send(m):
            if m["type"] == "http.response.start":
                out["status"] = m["status"]
            elif m["type"] == "http.response.body":
                out["body"] += m.get("body", b"")

        anyio.run(server.app, scope, receive, send)
        return out["status"], json.loads(out["body"] or b"null")

    assert local("GET", "/targets", token="wrong")[0] == 401
    for k in ("ROMAN_TARGETS_TABLE", "ROMAN_LOCAL_OWNER", "ROMAN_TARGETS_KEY_ID", "ROMAN_TARGETS_KEY_SECRET"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(server, "_TSTORE", {})
    code, out = local("GET", "/targets")
    assert code == 503 and out["code"] == "not_configured"
    assert local("GET", "/targets/vocab")[0] == 200                        # local: the codes for development
    for k, v in {"ROMAN_TARGETS_TABLE": "targets", "ROMAN_LOCAL_OWNER": OWNER["owner"], "ROMAN_TARGETS_KEY_ID": "k",
                 "ROMAN_TARGETS_KEY_SECRET": "s"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(server, "_TSTORE", {"s": store})
    assert local("PUT", "/targets/me", {"licence": "CC-BY-4.0"})[0] == 200
    code, t = local("POST", "/targets", PAIR)
    assert code == 201 and t["mine"]
    code, r = local("GET", "/targets", query="render=2716747e3c5ccceb")
    assert code == 200 and [x["id"] for x in r["targets"]] == [t["id"]]
    code, out = local("PATCH", f"/targets/{t['id']}", {"version": 1, "status": "documented"})
    assert code == 200 and out["target"]["version"] == 2
    code, ln = local("POST", f"/targets/{t['id']}/links", {"kind": "render", "key": "2716747e3c5ccceb"})
    assert code == 201 and ln["where"] == ["local"]
    assert local("GET", "/targets/zzzz")[0] == 404


# --- T1b: the public snapshot ----------------------------------------------------------------------

def test_publisher_snapshot(store):
    from roman_pipeline.cloud import targets_publish as P

    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket="roman-test-snapshot")
    get = lambda k: s3.get_object(Bucket="roman-test-snapshot", Key=P.PREFIX + k)  # noqa: E731
    # first run, empty table: index.json exists (the signed-out Targets tab relies on it)
    assert P.publish(store, s3, "roman-test-snapshot", now=1_765_500_100.0) == {"changed": 0, "index_rebuilt": True}
    idx = json.loads(get("index.json")["Body"].read())
    assert idx["targets"] == [] and idx["licence"] == "CC-BY-4.0" and get("index.json")["CacheControl"] == P.CACHE
    t = make(store, body={**PAIR, "name": "=HYPERLINK(1)"})
    call(store, "PUT", "/targets/me", ADMIN, {"licence": "CC-BY-4.0"})
    call(store, "POST", f"/targets/{t['id']}/links", OWNER, {"kind": "job", "key": "j0123456789abcde"})
    _, note = call(store, "POST", f"/targets/{t['id']}/notes", OWNER, {"text": "secret phone 555"})
    call(store, "POST", f"/targets/{t['id']}/notes/{note['event']}/hide", ADMIN, {"reason": "personal data"})
    out = P.publish(store, s3, "roman-test-snapshot", now=store.now() + 1)
    assert out == {"changed": 1, "index_rebuilt": True}
    tf = json.loads(get(f"t/{t['id']}.json")["Body"].read())
    assert tf["target"]["designation"] == "RJS J043655.12-614848.0" and not tf["target"]["mine"]
    assert tf["links"] == [] and tf["events_next"] is None                # job links stay out
    assert "secret phone" not in json.dumps(tf) and any(e.get("hidden") for e in tf["events"])
    assert tf["attribution"].count("contributor-") == 2                   # owner + admin (the hide)
    for k in ("index.json", f"t/{t['id']}.json", "targets.csv", "targets.vot"):
        body = get(k)["Body"].read().decode()
        no_subs(body)
        assert "@example" not in body
    csvt = get("targets.csv")["Body"].read().decode()
    assert "'=HYPERLINK(1)" in csvt and get("targets.csv")["ContentType"].startswith("text/csv")
    vot = get("targets.vot")["Body"].read().decode()
    import xml.etree.ElementTree as ET
    root = ET.fromstring(vot)
    ns = {"v": "http://www.ivoa.net/xml/VOTable/v1.3"}
    assert len(root.findall(".//v:TR", ns)) == 1 and len(root.findall(".//v:FIELD", ns)) == len(P.VOT_FIELDS)
    # nothing changed: no rewrite of the index (the 10-minute overlap still rereads recent targets)
    store.table.update_item(Key={"pk": "sys#publisher", "sk": "state"}, UpdateExpression="SET watermark = :w",
                            ExpressionAttributeValues={":w": __import__("decimal").Decimal("1999999999")})
    assert P.publish(store, s3, "roman-test-snapshot", now=2_000_000_000.0) == {"changed": 0, "index_rebuilt": False}
    # a write that commits late with an older "updated" (within 10 minutes) is still found
    store.table.update_item(Key={"pk": f"t#{t['id']}", "sk": "meta"}, UpdateExpression="SET updated = :u",
                            ExpressionAttributeValues={":u": __import__("decimal").Decimal("1999999700")})
    assert P.publish(store, s3, "roman-test-snapshot", now=2_000_000_300.0)["changed"] == 1


# --- T2: automatic links, thumbnails, outbox, back-fill --------------------------------------------

def _products(tmp_path):
    from PIL import Image

    sky = tmp_path / "skybox"
    sky.mkdir(parents=True)
    Image.new("RGBA", (1280, 768), (90, 90, 90, 255)).save(sky / "2716747e3c5ccceb.png")
    (sky / "2716747e3c5ccceb.json").write_text(json.dumps({"key": "2716747e3c5ccceb", "png": "2716747e3c5ccceb.png",
                                                           "wcs": WCS_2716, "request": {"filters": ["F146"]},
                                                           "programs": [1023]}))
    far = {**WCS_2716, "crval": [80.0, -61.8]}
    far["corners_display_order"] = _corners(far)
    Image.new("RGBA", (64, 64)).save(sky / "00000000000000aa.png")
    (sky / "00000000000000aa.json").write_text(json.dumps({"key": "00000000000000aa", "png": "00000000000000aa.png",
                                                           "wcs": far}))
    ana = tmp_path / "analysis" / "2716747e3c5ccceb" / "4bd3c4048c0f"
    ana.mkdir(parents=True)
    (ana / "result.json").write_text("{}")
    return tmp_path


def _linker(store, tmp_path, where="local", outbox=True):
    from roman_pipeline import target_links as TL

    s3 = boto3.client("s3", region_name="us-east-1")
    try:
        s3.create_bucket(Bucket="roman-test-thumbs")
    except Exception:  # noqa: BLE001
        pass
    return TL.Linker(store, s3, "roman-test-thumbs", _products(tmp_path) if not (tmp_path / "skybox").exists()
                     else tmp_path, where, tmp_path / "outbox.jsonl" if outbox else None), s3


def test_auto_link_rules(store):
    t = make(store)
    info = render_info("render", "2716747e3c5ccceb")
    assert store.auto_link(t["id"], "render", "2716747e3c5ccceb", "local", info, None) == "new"
    assert store.auto_link(t["id"], "render", "2716747e3c5ccceb", "local", info, None) == "same"
    assert store.auto_link(t["id"], "render", "2716747e3c5ccceb", "cloud", info, "thumbs/render-x.png") == "updated"
    full = call(store, "GET", f"/targets/{t['id']}", OTHER)[1]
    ln = full["links"][0]
    assert ln["auto"] and ln["where"] == ["cloud", "local"] and ln["added_by_display"] == "automatic"
    assert ln["thumb_url"] == "/data/catalog/targets/thumbs/render-x.png"
    assert ln["full_url"] == "/data/skybox/2716747e3c5ccceb.png"
    ev = [e for e in full["events"] if e["type"] == "linked"]
    assert len(ev) == 1 and ev[0]["data"]["auto"] and ev[0]["actor_display"] == "automatic"
    no_subs(full)
    # a person removes it: an automatic link never brings it back
    assert call(store, "DELETE", f"/targets/{t['id']}/links/render/2716747e3c5ccceb", OWNER)[0] == 200
    assert store.auto_link(t["id"], "render", "2716747e3c5ccceb", "cloud", info, None) == "same"
    assert call(store, "GET", f"/targets/{t['id']}", OTHER)[1]["links"][0]["removed"] is True
    # a manual link stays manual; the automatic producer only adds the place and the thumbnail
    call(store, "POST", f"/targets/{t['id']}/links", OWNER, {"kind": "fits", "key": "2716747e3c5ccceb"}, where="cloud")
    assert store.auto_link(t["id"], "fits", "2716747e3c5ccceb", "local", info, "thumbs/render-x.png") == "updated"
    fl = next(x for x in call(store, "GET", f"/targets/{t['id']}", OWNER)[1]["links"] if x["kind"] == "fits")
    assert fl["auto"] is False and fl["where"] == ["cloud", "local"] and fl["thumb_url"]
    # local API views: its own files
    lf = next(x for x in call(store, "GET", f"/targets/{t['id']}", OWNER, where="local")[1]["links"] if x["kind"] == "fits")
    assert lf["thumb_url"] == lf["full_url"] == "/files/2716747e3c5ccceb.png"


def test_linker_notify_thumbnail_and_far_render(store, tmp_path):
    t = make(store)
    lk, s3 = _linker(store, tmp_path)
    fut = lk.notify("render", "2716747e3c5ccceb")
    assert fut.result(timeout=30) == [t["id"]]
    o = s3.get_object(Bucket="roman-test-thumbs", Key="data/catalog/targets/thumbs/render-2716747e3c5ccceb.png")
    from PIL import Image
    import io as _io

    im = Image.open(_io.BytesIO(o["Body"].read()))
    assert max(im.size) == 512 and o["CacheControl"] == "public, max-age=86400" and o["ContentType"] == "image/png"
    assert lk.notify("render", "00000000000000aa").result(timeout=30) == []         # far away: no link
    assert lk.notify("analysis", "2716747e3c5ccceb/4bd3c4048c0f").result(timeout=30) == [t["id"]]
    links = call(store, "GET", f"/targets/{t['id']}", OTHER)[1]["links"]
    assert {(x["kind"], x["key"]) for x in links} == {("render", "2716747e3c5ccceb"),
                                                      ("analysis", "2716747e3c5ccceb/4bd3c4048c0f")}
    assert all(x["thumb_url"].endswith("thumbs/render-2716747e3c5ccceb.png") for x in links)


def test_outbox_when_the_registry_is_down(store, tmp_path, monkeypatch):
    from botocore.exceptions import EndpointConnectionError

    t = make(store)
    lk, _ = _linker(store, tmp_path)
    real = store.all_targets
    monkeypatch.setattr(store, "all_targets", lambda: (_ for _ in ()).throw(
        EndpointConnectionError(endpoint_url="https://dynamodb.us-east-1.amazonaws.com")))
    assert lk.notify("render", "2716747e3c5ccceb").result(timeout=30) is None
    lines = (tmp_path / "outbox.jsonl").read_text().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["key"] == "2716747e3c5ccceb"
    assert lk.drain() == (0, 1)                                                     # still down: kept
    assert len((tmp_path / "outbox.jsonl").read_text().splitlines()) == 1
    monkeypatch.setattr(store, "all_targets", real)
    assert lk.drain() == (1, 0)                                                     # back: linked, outbox empty
    assert (tmp_path / "outbox.jsonl").read_text().strip() == ""
    assert call(store, "GET", f"/targets/{t['id']}", OTHER)[1]["links"][0]["key"] == "2716747e3c5ccceb"


def test_backfill(store, tmp_path):
    t = make(store)
    lk, _ = _linker(store, tmp_path, outbox=False)
    n = lk.backfill(cloud_keys={"2716747e3c5ccceb"})
    assert n["products"] == 3 and n["links"] >= 2
    links = call(store, "GET", f"/targets/{t['id']}", OTHER)[1]["links"]
    r = next(x for x in links if x["kind"] == "render")
    assert r["where"] == ["cloud", "local"]
    assert lk.backfill()["links"] == 0                                              # again: nothing new


# --- T3: dossier and export ------------------------------------------------------------------------

RESULT = {"versions": {"analysis": "1"},
          "bands": {"F146": {"background": {"median": 0.19584, "median_mu": 22.24},
                             "noise": {"pixel_rms": 0.00424},
                             "depth": {"point_5sigma": 28.05, "sb_1sigma": {"1arcsec": 27.59, "10arcsec": 28.15}},
                             "sources": {"n": 592}}},
          "regions": [{"name": "stream_ridge", "control": "west", "bands": {"F146": {
              "status": "ok", "npix": 7676, "excess": 0.00539, "error": 0.00093, "snr": 5.81, "mu": 26.14,
              "background_systematic": 0.00059, "minus_control": {"value": 0.00629, "error": 0.00131, "snr": 4.8}}}},
                      {"name": "west", "control": None, "bands": {"F146": {"status": "failed: only 50 good pixels",
                                                                            "npix": 50}}}]}


def test_dossier_pair_numbers_and_privacy(store, monkeypatch):
    from roman_pipeline.cloud import targets_dossier as D

    n = D.analysis_numbers(RESULT)
    assert n["bands"]["F146"]["point_5sigma"] == 28.05 and len(n["regions"]) == 2
    assert n["regions"][0]["minus_control"]["snr"] == 4.8 and "excess" not in n["regions"][1]
    t = make(store)
    call(store, "PUT", "/targets/me", ADMIN, {"licence": "CC-BY-4.0"})
    info = {**render_info("analysis", "2716747e3c5ccceb/4bd3c4048c0f"), "numbers": n}
    assert store.auto_link(t["id"], "analysis", "2716747e3c5ccceb/4bd3c4048c0f", "local", info, "thumbs/render-a.png") == "new"
    store.auto_link(t["id"], "render", "2716747e3c5ccceb", "local", render_info("render", "2716747e3c5ccceb"), None)
    assert store.auto_link(t["id"], "render", "2716747e3c5ccceb", "local",
                           {**render_info("render", "2716747e3c5ccceb"), "numbers": n}, None) == "updated"
    _, note = call(store, "POST", f"/targets/{t['id']}/notes", OWNER, {"text": "private phone 555"})
    call(store, "POST", f"/targets/{t['id']}/notes/{note['event']}/hide", ADMIN, {"reason": "personal"})
    # admin asks: the dossier is still the public view
    code, out = call(store, "GET", f"/targets/{t['id']}/dossier.json", ADMIN)
    assert code == 200 and out["__raw__"] and out["filename"] == "RJS_J043655.12-614848.0.json"
    d = json.loads(out["body"])
    assert d["pair"]["separation_arcsec"] == pytest.approx(12.1, abs=0.05)
    assert d["pair"]["pa_deg"] == pytest.approx(189.5, abs=0.1)
    assert d["position"]["ra_hms"].startswith("04h36m55.1") and d["classification"]["primary_name"] == "Interacting galaxies"
    assert [f["name"] for f in d["classification"]["features"]] == ["Bridge", "Tidal tail"]
    an = next(x for x in d["links"] if x["kind"] == "analysis")
    assert an["numbers"]["bands"]["F146"]["sources"] == 592
    api_an = next(x for x in call(store, "GET", f"/targets/{t['id']}", OTHER)[1]["links"] if x["kind"] == "analysis")
    assert api_an["numbers"]["regions"][0]["name"] == "stream_ridge"       # the API (and the snapshot) carry them
    assert "private phone" not in out["body"].decode() and d["licence"] == "CC-BY-4.0"
    no_subs(out["body"].decode())
    # html: CSP, no script, data: thumbnail; a tiny budget leaves it out and says so
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 100
    code, h = call(store, "GET", f"/targets/{t['id']}/dossier.html", OTHER, thumb_bytes=lambda ln: png)
    html_txt = h["body"].decode()
    assert code == 200 and h["content_type"].startswith("text/html")
    assert D.CSP in html_txt and "<script" not in html_txt.lower() and "data:image/png;base64," in html_txt
    assert "stream_ridge" in html_txt and "53.9 ± 9.3" in html_txt and "note hidden by a moderator" in html_txt
    assert "private phone" not in html_txt and "legacysurvey.org/viewer?ra=69.229706" in html_txt
    assert html_txt.count("data:image/png;base64,") == 1
    small = D.render_html(d, lambda ln: png * 5000, budget=420_000)
    assert "thumbnail(s) left out" in small
    # site delivery: the route writes the file and answers its URL
    saved = {}
    code, u = call(store, "GET", f"/targets/{t['id']}/dossier.html", OTHER,
                   dossier_out=lambda tid, name, data, ct, fn: saved.update(tid=tid, ct=ct, fn=fn) or {"url": f"/x/{tid}.html"})
    assert code == 200 and u == {"url": f"/x/{t['id']}.html"} and saved["fn"].endswith(".html")


def test_export_routes(store):
    make(store)
    code, out = call(store, "GET", "/targets/export", OTHER, query={"format": "csv"})
    assert code == 200 and out["filename"] == "targets.csv" and b"RJS J043655.12-614848.0" in out["body"]
    code, out = call(store, "GET", "/targets/export", OTHER, query={"format": "votable"})
    assert code == 200 and out["content_type"] == "application/x-votable+xml" and b"<TR>" in out["body"]
    assert call(store, "GET", "/targets/export", OTHER, query={"format": "xls"})[0] == 400


def test_lambda_export_and_dossier_delivery(store, monkeypatch):
    from roman_pipeline.cloud import api
    from roman_pipeline.cloud.aws import Cloud

    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket="roman-test-dossier")
    s3.put_object(Bucket="roman-test-dossier", Key="data/catalog/targets/thumbs/render-2716747e3c5ccceb.png",
                  Body=b"\x89PNG\r\n\x1a\nxx")
    monkeypatch.setattr(api, "_CLOUD", Cloud("jobs", "roman-test-dossier", session=boto3.Session(region_name="us-east-1")))
    monkeypatch.setattr(api, "_TSTORE", store)
    monkeypatch.setenv("ROMAN_TARGETS_TABLE", "targets")
    member = {"sub": OWNER["owner"], "cognito:groups": "[members]"}
    t = make(store)
    store.auto_link(t["id"], "render", "2716747e3c5ccceb", "cloud", render_info("render", "2716747e3c5ccceb"),
                    "thumbs/render-2716747e3c5ccceb.png")

    def lam(path, query=None):
        e = {"rawPath": path, "requestContext": {"http": {"method": "GET"}, "authorizer": {"jwt": {"claims": member}}}}
        if query:
            e["queryStringParameters"] = query
        return api.handler(e)

    r = lam("/api/targets/export", {"format": "csv"})
    assert r["statusCode"] == 200 and r["headers"]["Content-Type"].startswith("text/csv")
    assert 'filename="targets.csv"' in r["headers"]["Content-Disposition"] and "RJS J0436" in r["body"]
    r = lam(f"/api/targets/{t['id']}/dossier.html")
    out = json.loads(r["body"])
    assert r["statusCode"] == 200 and out["url"] == f"/data/catalog/targets/dossier/{t['id']}.html"
    o = s3.get_object(Bucket="roman-test-dossier", Key=out["url"].lstrip("/"))
    assert o["ContentDisposition"] == 'attachment; filename="RJS_J043655.12-614848.0.html"'
    assert o["ContentType"].startswith("text/html") and b"data:image/png;base64," in o["Body"].read()


def test_candidate_source_kind(store):
    src = {"kind": "candidate", "release": "cand-r1", "ra": 50.546814, "dec": -37.164935, "skycell": "052m38x65y61",
           "mast_file": "r01060_p_v01001001003001_052m38x65y61_f158_coadd.asdf"}
    t = make(store, body={**PAIR, "source": src})
    assert t["source"] == src and t["mine"]
    assert call(store, "GET", f"/targets/{t['id']}", OTHER)[1]["target"]["source"]["release"] == "cand-r1"
    for bad in ({**src, "release": "r1"}, {**src, "skycell": "x"}, {**src, "mast_file": "a.fits"}, {**src, "extra": 1},
                {**src, "dec": 99}, {"kind": "classifier"}):
        code, out = call(store, "POST", "/targets", OWNER, {**PAIR, "source": bad})
        assert code == 400 and out["field"] == "source", bad
