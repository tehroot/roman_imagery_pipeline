"""Cloud jobs (docs/cloud-design.md) against simulated AWS (moto). No real AWS access:
fake credentials, and the AWS config and credential files are /dev/null."""

import json
import threading
import time

import pytest

boto3 = pytest.importorskip("boto3")
moto = pytest.importorskip("moto")

from roman_pipeline.cloud import api, jobs
from roman_pipeline.config import Config

LIM = {"max_budget_gb": 20.0}
MEMBER = {"sub": "u-1", "email": "a@example.org", "cognito:groups": "[members]"}


@pytest.fixture
def aws(monkeypatch, tmp_path):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1", "AWS_REGION": "us-east-1", "AWS_CONFIG_FILE": "/dev/null",
                 "AWS_SHARED_CREDENTIALS_FILE": "/dev/null"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with moto.mock_aws():
        s = boto3.Session(region_name="us-east-1")
        s.client("dynamodb").create_table(
            TableName="jobs", BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"},
                                  {"AttributeName": "owner", "AttributeType": "S"},
                                  {"AttributeName": "created", "AttributeType": "N"}],
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            GlobalSecondaryIndexes=[{"IndexName": "owner-created", "Projection": {"ProjectionType": "ALL"},
                                     "KeySchema": [{"AttributeName": "owner", "KeyType": "HASH"},
                                                   {"AttributeName": "created", "KeyType": "RANGE"}]}])
        q = s.client("sqs").create_queue(QueueName="jobs")["QueueUrl"]
        s.client("s3").create_bucket(Bucket="roman-test-bucket")
        from roman_pipeline.cloud.aws import Cloud

        c = Cloud("jobs", q, "roman-test-bucket", session=s)
        monkeypatch.setattr(api, "_CLOUD", c)
        yield c


def ev(method, path, claims=None, body=None, query=None):
    e = {"rawPath": path, "requestContext": {"http": {"method": method}}}
    if claims:
        e["requestContext"]["authorizer"] = {"jwt": {"claims": claims}}
    if body is not None:
        e["body"] = json.dumps(body)
    if query:
        e["queryStringParameters"] = query
    return e


def call(*a, **k):
    r = api.handler(ev(*a, **k))
    return r["statusCode"], json.loads(r["body"])


SKY = {"ra": 50.6, "dec": -37.2, "w": 2, "h": 2, "scale": 0.11, "filters": "F213,F158,F062"}


# --- format and checks ---------------------------------------------------------------------

def test_limits_match_pipeline():
    from roman_pipeline import batch, export, skybox

    assert jobs.MAX_SIDE_PX == skybox.MAX_SIDE_PX and jobs.MAX_TILES == batch.MAX_TILES
    assert jobs.MAX_EXPORT_SIDE == export.MAX_EXPORT_SIDE and jobs.MAX_EXPORT_PX == export.MAX_EXPORT_PX
    assert set(jobs.EXPORT_FORMATS) == set(export.FORMATS)


def test_check_spec():
    s = jobs.check_spec("skybox", SKY, LIM)
    assert s["filters"] == ["F213", "F158", "F062"] and s["width_arcmin"] == 2 and s["budget_gb"] == 20
    bad = [("nope", SKY, "kind"), ("skybox", {**SKY, "filters": "F213,F158"}, "1 or 3"),
           ("skybox", {**SKY, "w": 30, "scale": 0.055}, "each side"), ("skybox", {**SKY, "budget_gb": 50}, "0..20"),
           ("skybox", {**SKY, "telescope": "mix", "filters": None}, "mix needs"),
           ("skybox", {**SKY, "ra": "x"}, "number"), ("skybox", {**SKY, "fetch": "yes"}, "true or false"),
           ("batch", {"tiles": [{"ra": 1, "dec": 2, "w": 1, "h": 1}], "skycells": ["052m38x10y10"]}, "either"),
           ("batch", {"skycells": ["../etc"]}, "skycell name"), ("batch", {"tiles": [{"ra": 1}]}, "tile 0"),
           ("export", {**SKY, "w": 50, "h": 50, "scale": 0.055}, "Gpx"),
           ("export", {**SKY, "formats": "tiff,gif"}, "formats"), ("export", {"batch": "b1"}, "batch region"),
           ("composite", {"base": "x", "top": "y"}, "render keys"),
           ("composite", {"base": "0123456789abcdef", "top": "c123456789abcdef", "mode": "add"}, "overlay")]
    for kind, spec, msg in bad:
        with pytest.raises(jobs.JobError, match=msg):
            jobs.check_spec(kind, spec, LIM)
    e = jobs.check_spec("export", {**SKY, "formats": "tiff, PNG", "overlay": {"telescope": "jwst", "opacity": 0.5,
                                                                              "fetch": False}}, LIM)
    assert e["formats"] == ["tiff", "png"] and e["overlay"] == {"telescope": "jwst", "opacity": 0.5}
    b = jobs.check_spec("batch", {"skycells": ["052m38x10y10"], "scale": 0.22}, LIM)
    assert b["skycells"] == ["052m38x10y10"] and b["scale"] == 0.22


# --- API Lambda ------------------------------------------------------------------------------

def test_api_submit_view_cancel_quota(aws, monkeypatch):
    monkeypatch.setenv("JOBS_PER_DAY", "2")
    assert call("POST", "/api/jobs", body={"kind": "skybox", "spec": SKY})[0] == 401
    assert call("POST", "/api/jobs", {"sub": "u-2", "cognito:groups": "[]"}, {"kind": "skybox", "spec": SKY})[0] == 403
    code, v = call("POST", "/api/jobs", MEMBER, {"kind": "skybox", "spec": SKY, "label": "t"})
    assert code == 202 and v["status"] == "queued" and v["spec"]["filters"] == ["F213", "F158", "F062"]
    msgs = aws.receive(wait_s=0)
    assert json.loads(msgs[0]["Body"]) == {"id": v["id"]}
    assert call("POST", "/api/jobs", MEMBER, {"kind": "skybox", "spec": {**SKY, "w": 900}})[0] == 400
    assert call("GET", f"/api/jobs/{v['id']}", MEMBER)[1]["id"] == v["id"]
    assert call("GET", f"/api/jobs/{v['id']}", {**MEMBER, "sub": "u-3"})[0] == 404       # not the owner
    assert call("GET", f"/api/jobs/{v['id']}", {**MEMBER, "sub": "u-9", "cognito:groups": "[admins]"})[0] == 200
    assert [j["id"] for j in call("GET", "/api/jobs", MEMBER)[1]["jobs"]] == [v["id"]]
    code, c = call("POST", f"/api/jobs/{v['id']}/cancel", MEMBER)
    assert code == 200 and c["status"] == "cancelled"
    assert call("POST", "/api/jobs", MEMBER, {"kind": "skybox", "spec": SKY})[0] == 202
    assert call("POST", "/api/jobs", MEMBER, {"kind": "skybox", "spec": SKY})[0] == 429  # 2 per day
    code, h = call("GET", "/api/health")
    assert code == 200 and h["online"] is False


# --- worker ------------------------------------------------------------------------------------

def fake_render(calls, empty=False, fail=None):
    def render_box(cfg, man, req, prog=None, max_fetch_gb=25.0):
        calls.append((req, max_fetch_gb))
        if fail:
            raise ValueError(fail)
        if empty:
            return {"status": "empty", "reason": "no Roman L3 skycell overlaps this box"}
        prog and prog.set("gpu", "1 cells")
        key = f"{abs(hash((req.ra, req.dec))) % 16 ** 16:016x}"
        d = cfg.products_dir / "skybox"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{key}.png").write_bytes(b"\x89PNG fake")
        info = {"status": "done", "key": key, "png": f"{key}.png", "telescope": req.telescope,
                "request": {"ra": req.ra, "dec": req.dec, "width_arcmin": req.width_arcmin,
                            "height_arcmin": req.height_arcmin, "scale_arcsec": req.scale_arcsec,
                            "filters": list(req.filters or [])},
                "profile": req.profile, "wcs": {"crval": [req.ra, req.dec]}, "bands": None,
                "fetch": {"download_gb": 1.5}}
        (d / f"{key}.json").write_text(json.dumps(info))
        return info
    return render_box


def submit(kind, spec):
    code, v = call("POST", "/api/jobs", MEMBER, {"kind": kind, "spec": spec})
    assert code == 202, v
    return v["id"]


def worker(aws, tmp_path, name="w1"):
    from roman_pipeline.cloud.worker import Worker

    return Worker(Config(root=tmp_path), aws, name)


def test_worker_skybox_to_s3_and_catalog(aws, tmp_path, monkeypatch):
    from roman_pipeline import skybox

    calls = []
    monkeypatch.setattr(skybox, "render_box", fake_render(calls))
    jid = submit("skybox", {**SKY, "budget_gb": 5})
    w = worker(aws, tmp_path)
    assert w.handle(aws.receive(wait_s=0)[0]) == "done"
    assert calls[0][1] == 5.0 and calls[0][0].filters == ("F213", "F158", "F062")
    v = call("GET", f"/api/jobs/{jid}", MEMBER)[1]
    assert v["status"] == "done" and v["worker"] == "w1"
    names = {f["name"]: f for f in v["result"]["files"]}
    key = v["result"]["key"]
    assert set(names) == {f"{key}.png", f"{key}.json"} and names[f"{key}.png"]["url"] == f"/data/skybox/{key}.png"
    assert aws.exists(f"data/skybox/{key}.png")
    cat = json.loads(aws.s3.get_object(Bucket=aws.bucket, Key="data/catalog/renders.json")["Body"].read())
    assert [r["key"] for r in cat["renders"]] == [key] and "owner" not in cat["renders"][0]
    assert aws.receive(wait_s=0) == []                       # message deleted


def test_worker_errors_cancel_and_duplicates(aws, tmp_path, monkeypatch):
    from roman_pipeline import skybox

    monkeypatch.setattr(skybox, "render_box", fake_render([], fail="unknown ROMAN filter(s) F999"))
    jid = submit("skybox", SKY)
    w = worker(aws, tmp_path)
    m = aws.receive(wait_s=0)[0]
    assert w.handle(m) == "error"
    assert "F999" in call("GET", f"/api/jobs/{jid}", MEMBER)[1]["error"]
    assert w.handle(m) == "already finished"                 # a duplicate delivery of the same message
    monkeypatch.setattr(skybox, "render_box", fake_render([], empty=True))
    jid2 = submit("skybox", SKY)
    assert w.handle(aws.receive(wait_s=0)[0]) == "empty"
    jid3 = submit("skybox", SKY)
    call("POST", f"/api/jobs/{jid3}/cancel", MEMBER)
    assert w.handle(aws.receive(wait_s=0)[0]) == "already finished"
    assert call("GET", f"/api/jobs/{jid3}", MEMBER)[1]["status"] == "cancelled"
    assert call("GET", f"/api/jobs/{jid2}", MEMBER)[1]["status"] == "empty"


def test_claim_takeover_of_a_dead_worker(aws):
    item = jobs.new_job("skybox", SKY, "u-1", "a")
    aws.put_job(item)
    now = time.time()
    assert aws.claim(item["id"], "w1", now - 3600)["worker"] == "w1"
    assert aws.claim(item["id"], "w2", now - 3000) is None   # heartbeat 10 min old only at now
    assert aws.claim(item["id"], "w2", now)["worker"] == "w2"
    assert aws.progress(item["id"], "w1", "gpu", "", now) is False
    assert aws.finish(item["id"], "w1", "done", now) is False
    assert aws.finish(item["id"], "w2", "done", now) is True


def test_batch_budget_and_export_presigned(aws, tmp_path, monkeypatch):
    from roman_pipeline import export, skybox

    calls = []
    monkeypatch.setattr(skybox, "render_box", fake_render(calls))
    tiles = [{"ra": 50.6 + i * 0.05, "dec": -37.2, "w": 2, "h": 2, "scale": 0.11} for i in range(3)]
    jid = submit("batch", {"tiles": tiles, "filters": ["F213", "F158", "F062"], "budget_gb": 2})
    w = worker(aws, tmp_path)
    assert w.handle(aws.receive(wait_s=0)[0]) == "done"
    v = call("GET", f"/api/jobs/{jid}", MEMBER)[1]
    assert v["result"]["counts"] == {"done": 3} and len(v["result"]["files"]) == 6
    # 1.5 GB per tile against a 2 GB budget: the third tile (at least) renders local data only
    assert any(not r.fetch for r, _ in calls) and v["result"]["download_gb"] >= 1.5

    def fake_export(cfg, man, ereq, out_dir, prog, cancelled=lambda: False):
        out_dir.mkdir(parents=True)
        (out_dir / "image.tif").write_bytes(b"II*\x00")
        (out_dir / "meta.json").write_text("{}")
        (out_dir / "work_rgba.npy").write_bytes(b"x")
        assert ereq.budget_gb == 20.0 and ereq.formats == ("tiff",)
        return {"status": "done", "size": [100, 80]}

    monkeypatch.setattr(export, "run_export", fake_export)
    jid = submit("export", SKY)
    assert w.handle(aws.receive(wait_s=0)[0]) == "done"
    v = call("GET", f"/api/jobs/{jid}", MEMBER)[1]
    files = {f["name"]: f for f in v["result"]["files"]}
    assert set(files) == {"image.tif", "meta.json"} and files["image.tif"]["s3_key"] == f"members/exports/{jid}/image.tif"
    assert files["image.tif"]["url"].startswith("https://") and "Signature" in files["image.tif"]["url"]


def test_catalog_concurrent_writers(aws):
    def add(t):
        for i in range(5):
            aws.catalog_add([{"key": f"{t}-{i}", "created": time.time()}])

    th = [threading.Thread(target=add, args=(t,)) for t in range(4)]
    [t.start() for t in th]
    [t.join() for t in th]
    cat = json.loads(aws.s3.get_object(Bucket=aws.bucket, Key="data/catalog/renders.json")["Body"].read())
    assert len(cat["renders"]) == 20


def test_worker_heartbeat_and_health(aws):
    aws.worker_heartbeat("c240", {"job": None}, time.time())
    aws.worker_heartbeat("cloud-gpu-1", {"job": "j1"}, time.time() - 600)
    _, h = call("GET", "/api/health")
    assert h["online"] is True and h["workers"]["c240"]["online"] and not h["workers"]["cloud-gpu-1"]["online"]
