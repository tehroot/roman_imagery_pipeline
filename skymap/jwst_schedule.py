"""JWST weekly observing schedule: download, parse, and resolve target coordinates.

Sources (public, STScI):
- Schedule index: https://www.stsci.edu/jwst/science-execution/observing-schedules
  Each weekly file lists visits with a scheduled start time, duration, instrument
  mode, target name and category. It gives NO coordinates.
- Coordinates: the public APT file of each program,
  https://www.stsci.edu/jwst/phase2-public/<program>.aptx (a zip with <program>.xml).
  The <Targets> block gives EquatorialCoordinates per target.
- Moving targets (solar system): JPL Horizons, observer = JWST (id -170).
"""

from __future__ import annotations

import io
import json
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

BASE = "https://www.stsci.edu"
INDEX_URL = BASE + "/jwst/science-execution/observing-schedules"
APT_URL = BASE + "/jwst/phase2-public/{program}.aptx"
UA = {"User-Agent": "roman-imagery-pipeline-skymap/0.1"}


def _get(url: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))
    raise RuntimeError("unreachable")


@dataclass
class Visit:
    visit_id: str
    program: int
    observation: int
    visit: int
    pcs_mode: str
    visit_type: str
    start: str  # ISO UTC
    end: str  # ISO UTC
    duration_s: int
    instrument: str
    parallels: list[str] = field(default_factory=list)
    target: str = ""
    category: str = ""
    keywords: str = ""
    ra: float | None = None
    dec: float | None = None
    coord_source: str = ""  # apt | horizons | none


def latest_schedule_urls(n: int = 2) -> list[str]:
    """Return the URLs of the n newest weekly schedule files (by report date)."""
    html = _get(INDEX_URL).decode("utf-8", "replace")
    links = set(re.findall(r'href="([^"]*_documents/[^"]*_report_(\d{8})\.txt)"', html))
    ordered = sorted(links, key=lambda x: (x[1], x[0]))
    return [BASE + p for p, _ in ordered[-n:]]


def _parse_duration(s: str) -> int:
    # format DD/HH:MM:SS
    m = re.match(r"(\d+)/(\d+):(\d+):(\d+)", s.strip())
    if not m:
        return 0
    d, h, mi, se = map(int, m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + se


def parse_schedule(text: str) -> list[Visit]:
    lines = text.splitlines()
    hdr_i = next(i for i, ln in enumerate(lines) if ln.startswith("VISIT ID"))
    hdr = lines[hdr_i]
    names = ["VISIT ID", "PCS MODE", "VISIT TYPE", "SCHEDULED START TIME", "DURATION",
             "SCIENCE INSTRUMENT AND MODE", "TARGET NAME", "CATEGORY", "KEYWORDS"]
    starts = [hdr.index(n) for n in names]
    bounds = list(zip(starts, starts[1:] + [None]))

    def cols(ln: str) -> list[str]:
        return [ln[a:b].strip() if b else ln[a:].strip() for a, b in bounds]

    visits: list[Visit] = []
    for ln in lines[hdr_i + 2:]:
        if not ln.strip():
            continue
        c = cols(ln)
        if re.match(r"^\d+:\d+:\d+$", c[0]) and "ATTACHED" in c[3]:
            # pure parallel or slew calibration: it has no own pointing; keep it on the prime
            if visits:
                visits[-1].parallels.append(f"{c[2].title()} {c[0]}: {c[5]}")
            continue
        if re.match(r"^\d+:\d+:\d+$", c[0]):
            prog, obs, vis = map(int, c[0].split(":"))
            start = datetime.strptime(c[3], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            dur = _parse_duration(c[4])
            visits.append(Visit(
                visit_id=c[0], program=prog, observation=obs, visit=vis,
                pcs_mode=c[1], visit_type=c[2], start=start.isoformat().replace("+00:00", "Z"),
                end=(start + timedelta(seconds=dur)).isoformat().replace("+00:00", "Z"),
                duration_s=dur, instrument=c[5], target=c[6], category=c[7], keywords=c[8]))
        elif visits:
            # continuation line: parallel instrument mode and/or wrapped text
            if c[2] and "PARALLEL" in c[2] and c[5]:
                visits[-1].parallels.append(f"{c[2].title()}: {c[5]}")
            elif c[5]:
                visits[-1].parallels.append(c[5])
    return visits


_sexa = re.compile(r"^\s*(\d+)\s+(\d+)\s+([\d.]+)\s+([+-]?)(\d+)\s+(\d+)\s+([\d.]+)\s*$")


def _sexa_to_deg(v: str) -> tuple[float, float] | None:
    m = _sexa.match(v)
    if not m:
        return None
    rh, rm, rs, sgn, dd, dm, ds = m.groups()
    ra = 15.0 * (int(rh) + int(rm) / 60 + float(rs) / 3600)
    dec = int(dd) + int(dm) / 60 + float(ds) / 3600
    return ra, (-dec if sgn == "-" else dec)


def apt_targets(program: int, cache: Path) -> dict:
    """Return {"targets": {name: (ra, dec)}, "obs_target": {obs_number: target_name}}."""
    cache.mkdir(parents=True, exist_ok=True)
    jf = cache / f"{program}.json"
    if jf.exists() and time.time() - jf.stat().st_mtime < 7 * 86400:
        return json.loads(jf.read_text())
    try:
        raw = _get(APT_URL.format(program=program), timeout=120)
        z = zipfile.ZipFile(io.BytesIO(raw))
        xml_name = next(n for n in z.namelist() if n.endswith(".xml") and n.split("/")[-1].split(".")[0].isdigit())
        root = ET.fromstring(z.read(xml_name))
    except Exception as e:  # noqa: BLE001  program not public, download error, other format
        out = {"targets": {}, "obs_target": {}, "error": repr(e)[:200]}
        jf.write_text(json.dumps(out))
        return out

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    targets: dict[str, list[float]] = {}
    ids: dict[str, str] = {}
    for el in root.iter():
        if local(el.tag) != "Target":
            continue
        name = tid = None
        coo = None
        for ch in el:
            t = local(ch.tag)
            if t == "TargetName":
                name = (ch.text or "").strip()
            elif t == "TargetID":
                tid = (ch.text or "").strip()
            elif t == "EquatorialCoordinates":
                coo = _sexa_to_deg(ch.attrib.get("Value", ""))
        if name and coo:
            targets[name.upper()] = list(coo)
            if tid:
                targets[tid.upper()] = list(coo)
        if name and tid:
            ids[tid.upper()] = name.upper()

    obs_target: dict[str, str] = {}
    for el in root.iter():
        if local(el.tag) != "Observation":
            continue
        num = tgt = None
        for ch in el:
            t = local(ch.tag)
            if t == "Number":
                num = (ch.text or "").strip()
            elif t == "TargetID":
                tgt = (ch.text or "").strip()
        if num and tgt:
            # APT TargetID in an observation looks like "1 NGC-1234"
            tg = re.sub(r"^\d+\s+", "", tgt).upper()
            obs_target[num] = ids.get(tg, tg)
    out = {"targets": targets, "obs_target": obs_target}
    jf.write_text(json.dumps(out))
    return out


def horizons_radec(name: str, when_iso: str) -> tuple[float, float] | None:
    """Astrometric RA/Dec of a moving target as seen from JWST at a time (or None)."""
    try:
        from astropy.time import Time
        from astroquery.jplhorizons import Horizons

        jd = Time(when_iso.replace("Z", "")).jd
        for idtype in ("smallbody", None):
            try:
                kw = {"id_type": idtype} if idtype else {}
                eph = Horizons(id=name, location="500@-170", epochs=jd, **kw).ephemerides(quantities="1")
                return float(eph["RA"][0]), float(eph["DEC"][0])
            except Exception:  # noqa: BLE001, S112  try the next id type; Horizons rejects ambiguous names
                continue
    except Exception:  # noqa: BLE001  no ephemeris: the target shows "no fixed position"
        return None
    return None


def build_schedule(cache: Path, n_weeks: int = 2, use_horizons: bool = True) -> dict:
    visits: list[Visit] = []
    files = latest_schedule_urls(n_weeks)
    seen = set()
    for url in files:
        for v in parse_schedule(_get(url).decode("utf-8", "replace")):
            key = (v.visit_id, v.start)
            if key not in seen:
                seen.add(key)
                visits.append(v)
    visits.sort(key=lambda v: v.start)
    apt_cache = cache / "apt"
    for v in visits:
        if v.pcs_mode == "MOVING" or "MOVING" in v.visit_type:
            if use_horizons:
                rd = horizons_radec(v.target, v.start)
                if rd:
                    v.ra, v.dec = rd
                    v.coord_source = "horizons"
            continue
        info = apt_targets(v.program, apt_cache)
        name = v.target.upper()
        rd = info["targets"].get(name)
        if rd is None:
            alt = info["obs_target"].get(str(v.observation))
            if alt:
                rd = info["targets"].get(alt)
        if rd:
            v.ra, v.dec = rd
            v.coord_source = "apt"
        else:
            v.coord_source = "none"
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    return {"generated": now, "source_files": files, "visits": [asdict(v) for v in visits]}


if __name__ == "__main__":
    import sys

    out = build_schedule(Path(sys.argv[1] if len(sys.argv) > 1 else "skymap/.cache"))
    vs = out["visits"]
    print(len(vs), "visits;", sum(v["ra"] is not None for v in vs), "with coordinates")
    by = {}
    for v in vs:
        by[v["coord_source"]] = by.get(v["coord_source"], 0) + 1
    print(by)
    for v in vs:
        if v["start"] <= out["generated"] <= v["end"]:
            print("NOW:", v["visit_id"], v["target"], v["instrument"], v["ra"], v["dec"], v["start"], v["end"])
