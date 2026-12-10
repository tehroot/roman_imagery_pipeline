"""Download progress (local API): Progress steps and counters, the byte counts of fetch.py and the
page cache, queue positions, the long poll with since=<seq>, and GET /downloads."""

import threading
import time

import pytest

from roman_pipeline import transfers
from roman_pipeline.skybox import Progress


def test_step_counts_rate_eta_and_end(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    p = Progress(job="j1")
    assert p.snapshot() is None
    p.set("download", "2 coadds")
    p.begin_step("download", files_total=2, bytes_total=40_000_000)
    for _ in range(4):
        now[0] += 1.0
        p.add_bytes(5_000_000)                                   # 5 MB/s
    p.file_done()
    s = p.snapshot()
    assert s["step"] == "download" and s["files_done"] == 1 and s["files_total"] == 2
    assert s["bytes_done"] == 20_000_000 and s["bytes_total"] == 40_000_000
    assert s["rate_bps"] == pytest.approx(5_000_000, rel=0.05) and s["eta_s"] == pytest.approx(4, abs=1)
    assert s["slow"] is False and s["shared_files"] == 0 and s["seq"] == p.seq
    seq = p.seq
    p.set("bin", "4 skycells")                                 # a new stage ends the step
    assert p.snapshot() is None and p.seq == seq + 1
    p.set_files("bin", 1, 4)
    assert p.snapshot() == {"step": "bin", "files_done": 1, "files_total": 4, "seq": p.seq}


def test_slow_after_30_s_below_1_mb_per_s(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    p = Progress()
    p.begin_step("download", files_total=1, bytes_total=10**9)
    for _ in range(40):
        now[0] += 1.0
        p.add_bytes(100_000)                                     # 0.1 MB/s
    assert p.snapshot()["slow"] is True


class FakeResponse:
    def __init__(self, data: bytes, status: int = 200):
        self.data, self.status_code = data, status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def raise_for_status(self):
        pass

    def iter_content(self, n):
        for i in range(0, len(self.data), 1000):
            yield self.data[i:i + 1000]


def test_fetch_counts_files_and_bytes(tmp_path, monkeypatch):
    from roman_pipeline import fetch

    data = b"x" * 5500
    monkeypatch.setattr(fetch.requests, "get", lambda *a, **k: FakeResponse(data))
    p = Progress(job="j2")
    p.begin_step("download", files_total=1, bytes_total=len(data))
    fetch._download("https://example.invalid/f", tmp_path / "a" / "f.asdf", len(data), 1, p)
    s = p.snapshot()
    assert s["files_done"] == 1 and s["bytes_done"] == len(data)
    assert transfers.snapshot() == []                           # the transfer ended
    fetch._download("https://example.invalid/f", tmp_path / "a" / "f.asdf", len(data), 1, p)
    assert p.snapshot()["files_done"] == 2                      # an existing file counts as done


def test_restarted_download_is_not_counted_twice(tmp_path, monkeypatch):
    from roman_pipeline import fetch

    data = b"y" * 4000
    dest = tmp_path / "g.asdf"
    dest.with_name("g.asdf.part").write_bytes(data[:1500])     # an old .part file
    calls = []

    def get(*a, **k):
        calls.append(k.get("headers"))
        return FakeResponse(data, status=200)                   # the server ignores the range

    monkeypatch.setattr(fetch.requests, "get", get)
    p = Progress()
    p.begin_step("download", files_total=1, bytes_total=len(data))
    fetch._download("https://example.invalid/g", dest, len(data), 1, p)
    assert calls[0] == {"Range": "bytes=1500-"} and p.snapshot()["bytes_done"] == len(data)


def test_shared_file_counts_while_waiting(tmp_path, monkeypatch):
    from roman_pipeline import fetch

    dest = tmp_path / "s.asdf"
    with fetch._LOCKS_GUARD:
        lock = fetch._LOCKS.setdefault(str(dest), threading.Lock())
    lock.acquire()                                              # "another job" downloads it
    dest.write_bytes(b"z" * 100)
    p = Progress(job="j3")
    p.begin_step("download", files_total=1, bytes_total=100)
    t = threading.Thread(target=fetch._download, args=("https://example.invalid/s", dest, 100, 1, p))
    t.start()
    time.sleep(0.2)
    assert p.snapshot()["shared_files"] == 1
    lock.release()
    t.join(5)
    s = p.snapshot()
    assert s["shared_files"] == 0 and s["files_done"] == 1


def test_page_cache_reports_bytes(tmp_path):
    from roman_pipeline.mastpages import PAGE, PageCache

    blob = b"p" * (2 * PAGE)
    c = PageCache(tmp_path / "pages", "c.asdf", len(blob), lambda a, b: blob[a:b])
    got = []
    c.on_bytes = got.append
    c.read(10, 100)
    assert sum(got) == PAGE and transfers.snapshot() == []


def test_job_view_seq_queue_and_long_poll(monkeypatch):
    from roman_pipeline import server

    jobs = {}
    monkeypatch.setattr(server, "JOBS", jobs)
    t0 = time.time()
    for i, st in enumerate(("running", "queued", "queued")):
        jobs[f"j{i}"] = {"id": f"j{i}", "status": st, "request": {}, "progress": Progress(job=f"j{i}"),
                         "created": t0 + i}
    p0 = jobs["j0"]["progress"]
    p0.begin_step("download", files_total=3, bytes_total=300)
    v = server._job_view("j0")
    assert v["seq"] == p0.seq and v["progress"]["files_total"] == 3 and "queue_position" not in v
    assert server._job_view("j1")["queue_position"] == 1 and server._job_view("j2")["queue_position"] == 2
    assert "progress" not in server._job_view("j1") and "seq" in server._job_view("j1")

    seq = p0.seq
    threading.Timer(0.3, lambda: p0.add_bytes(50)).start()
    t = time.time()
    v = server._wait("j0", 10, since=seq)
    assert v["seq"] > seq and 0.9 <= time.time() - t < 3       # returned on the change, after >= 1 s
    t = time.time()
    server._wait("j0", 0.5, since=v["seq"])                     # no change: the timeout
    assert time.time() - t >= 0.45


def test_downloads_route_lists_active_transfers():
    from roman_pipeline import server

    transfers.begin("t.asdf", "file", 1000, "jA")
    transfers.join("t.asdf", "jB")
    transfers.add("t.asdf", 400)
    try:
        d = server.downloads()["downloads"]
        assert d[0]["filename"] == "t.asdf" and d[0]["bytes_done"] == 400 and d[0]["jobs"] == ["jA", "jB"]
    finally:
        transfers.end("t.asdf")
    assert server.downloads()["downloads"] == []


def test_work_seq_is_monotonic_and_long_poll(tmp_path):
    """Batch and export views: seq grows with the live progress, does not go back when a part
    ends, and wait(since=) answers on a change after at least 1 s."""
    from roman_pipeline.batch import WorkQueue
    from roman_pipeline.config import Config

    q = WorkQueue(Config(root=tmp_path))
    q.man().db.execute("INSERT INTO work (id, kind, label, status, created, started, spec_json) "
                       "VALUES ('w1', 'export', 't', 'running', ?, ?, '{}')", [time.time(), time.time()])
    s0 = q.view("w1")["seq"]
    p = Progress(job="w1")
    q.live[("w1", None)] = p
    p.set_files("blocks", 1, 10)
    s1 = q.view("w1")["seq"]
    assert s1 > s0 and q.view("w1")["progress"]["files_done"] == 1
    q._retire(("w1", None))                                     # the part ends
    assert q.view("w1")["seq"] > s1
    s2 = q.view("w1")["seq"]
    threading.Timer(0.3, q._bump, args=("w1",)).start()
    t = time.time()
    v = q.wait("w1", 10, since=s2)
    assert v["seq"] > s2 and 0.9 <= time.time() - t < 3
