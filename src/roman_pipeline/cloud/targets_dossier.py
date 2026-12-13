"""Target dossier, phase T3 (docs/targets-design.md 11). Standard library only (the Lambda builds it too).

A dossier is a download: dossier.json (the data) and dossier.html (a readable page). The HTML works
when saved and opened later: thumbnails are data: URLs, a meta CSP allows nothing else, no script,
at most 10 MB. The content is the PUBLIC view (the same as the snapshot): hidden-note text is never
in it, whoever asks, and people show as contributor ids only.

analysis_numbers() makes the compact summary of an analysis result that the C240 stores with each
analysis link, so that the site can show the numbers without the member files.
"""

from __future__ import annotations

import base64
import html
import json
import math
import time

from . import targets as T

MAX_HTML_BYTES = 10 * 1024 * 1024
MAX_REGIONS = 50
CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'"


# --- positions ---------------------------------------------------------------------------------------

def hms(ra: float) -> str:
    s = (ra % 360.0) / 15.0 * 3600.0
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return f"{int(h):02d}h{int(m):02d}m{s:06.3f}s"


def dms(dec: float) -> str:
    sign = "-" if dec < 0 else "+"
    s = abs(dec) * 3600.0
    d, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return f"{sign}{int(d):02d}°{int(m):02d}′{s:05.2f}″"


def sep_pa(a, b) -> tuple[float, float]:
    """Separation (arcsec) and position angle (deg, north through east) from a to b."""
    from .skygeom import separation

    ra1, d1, ra2, d2 = (math.radians(x) for x in (*a, *b))
    pa = math.degrees(math.atan2(math.sin(ra2 - ra1),
                                 math.cos(d1) * math.tan(d2) - math.sin(d1) * math.cos(ra2 - ra1))) % 360.0
    return separation(*a, *b) * 3600.0, pa


# --- analysis numbers (made on the C240, stored with the link) ---------------------------------------

def _r(v, n=6):
    return None if v is None or (isinstance(v, float) and not math.isfinite(v)) else (round(v, n) if isinstance(v, float) else v)


def analysis_numbers(result: dict) -> dict:
    """A small summary of an analysis result.json (phase 1 and regions)."""
    bands = {}
    for f, b in (result.get("bands") or {}).items():
        if "background" not in b:
            continue
        dp = b.get("depth") or {}
        sb = dp.get("sb_1sigma") or {}
        bands[f] = {"sky_median": _r(b["background"].get("median")), "sky_mu": _r(b["background"].get("median_mu"), 3),
                    "pixel_rms": _r((b.get("noise") or {}).get("pixel_rms")),
                    "point_5sigma": _r(dp.get("point_5sigma"), 3), "sb_1sigma_1arcsec": _r(sb.get("1arcsec"), 3),
                    "sb_1sigma_10arcsec": _r(sb.get("10arcsec"), 3),
                    "sources": (b.get("sources") or {}).get("n")}
    regions = []
    for r in (result.get("regions") or [])[:MAX_REGIONS]:
        for f, b in (r.get("bands") or {}).items():
            e = {"name": r.get("name"), "band": f, "status": b.get("status"), "npix": b.get("npix")}
            if b.get("status") == "ok":
                mc = b.get("minus_control")
                e.update({"excess": _r(b.get("excess"), 8), "error": _r(b.get("error"), 8), "snr": _r(b.get("snr"), 3),
                          "mu": _r(b.get("mu"), 3), "background_systematic": _r(b.get("background_systematic"), 8),
                          "control": r.get("control"),
                          "minus_control": {k: _r(mc.get(k), 8) for k in ("value", "error", "snr")} if mc else None})
            regions.append(e)
    return {"analysis_version": (result.get("versions") or {}).get("analysis"), "units": "MJy/sr; mu in AB mag/arcsec2",
            "bands": bands, "regions": regions}


# --- the dossier ---------------------------------------------------------------------------------------

def _vocab_names() -> tuple[dict, dict]:
    v = T.vocab()
    return {p["code"]: p for p in v["primary"]}, {f["code"]: f for f in v["features"]}


def external_links(ra: float, dec: float) -> list[dict]:
    return [{"name": "Legacy Survey viewer (DR10)",
             "url": f"https://www.legacysurvey.org/viewer?ra={ra:.6f}&dec={dec:.6f}&layer=ls-dr10&zoom=15"},
            {"name": "SIMBAD objects within 10 arcsec",
             "url": f"https://simbad.cds.unistra.fr/simbad/sim-coo?Coord={ra:.6f}%20{dec:+.6f}&Radius=10&Radius.unit=arcsec"},
            {"name": "IRSA Finder Chart (enter the position)", "url": "https://irsa.ipac.caltech.edu/applications/finderchart/",
             "position": f"{ra:.6f} {dec:+.6f}"}]


def build(store: T.TargetStore, tid: str, now: float | None = None) -> dict:
    """dossier.json content (public view)."""
    from .targets_publish import LICENCE, NOTICE, _attribution

    meta = store._meta(tid)
    if meta is None:
        raise T.TargetError(404, "no such target")
    meta = T._plain(meta)
    prim, feat = _vocab_names()
    ra, dec = meta["position"]
    links = [T.view_link(x, None, meta) for x in store.children(tid, "ln#") if x.get("kind") != "job"]
    raw_links = {(x["kind"], x["key"]): T._plain(x) for x in store.children(tid, "ln#")}
    for ln in links:
        n = raw_links.get((ln["kind"], ln["key"]), {}).get("numbers")
        if n:
            ln["numbers"] = n
    checks = [T.view_check(x) for x in store.children(tid, "ck#")]
    events = [T.view_event(e, None) for e in sorted(store.children(tid, "ev#"), key=lambda e: e["sk"], reverse=True)]
    comps = [{**c, "ra_hms": hms(c["position"][0]), "dec_dms": dms(c["position"][1])} for c in meta.get("components") or []]
    pair = None
    if len(comps) == 2:
        s, pa = sep_pa(comps[0]["position"], comps[1]["position"])
        pair = {"from": comps[0]["name"], "to": comps[1]["name"], "separation_arcsec": round(s, 2), "pa_deg": round(pa, 1)}
    p = prim.get(meta["primary"], {})
    ids = {meta.get("owner_display")} | {e.get("actor_display") for e in events} | {x.get("added_by_display") for x in links}
    return {"id": tid, "designation": meta["designation"], "name": meta.get("name"),
            "position": {"ra": ra, "dec": dec, "ra_hms": hms(ra), "dec_dms": dms(dec)}, "polygon": meta.get("polygon"),
            "components": comps, "pair": pair,
            "classification": {"primary": meta["primary"], "primary_name": p.get("name"), "simbad": p.get("simbad"),
                               "group": p.get("group"),
                               "features": [{"code": f, "name": (feat.get(f) or {}).get("name")} for f in meta["features"]],
                               "confidence": meta["confidence"], "lens_grade": meta.get("lens_grade")},
            "status": meta["status"], "close_reason": meta.get("close_reason"), "duplicate_of": meta.get("duplicate_of"),
            "tags": meta.get("tags") or [], "notes": meta.get("notes") or "", "owner_display": meta.get("owner_display"),
            "created": meta.get("created"), "updated": meta.get("updated"), "links": links, "checks": checks,
            "events": events, "external": external_links(ra, dec), "vocabulary_version": T.vocab().get("version"),
            "generated": time.time() if now is None else now, **LICENCE,
            "attribution": _attribution(ids), "notice": NOTICE}


def _t(v) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(v))) if v else ""


def _num(v, fmt="{:.3g}") -> str:
    return "" if v is None else fmt.format(v)


def render_html(d: dict, thumb_bytes, budget: int = MAX_HTML_BYTES) -> str:
    """dossier.html. thumb_bytes(link) -> PNG bytes or None. Thumbnails above the size budget are left
    out, and the page says how many."""
    e = html.escape
    imgs, used, left_out = {}, 0, 0
    for ln in d["links"]:
        k = ln.get("thumb_url") or ""
        if not k or k in imgs or ln.get("removed"):
            continue
        b = thumb_bytes(ln)
        if not b:
            continue
        uri = "data:image/png;base64," + base64.b64encode(b).decode()
        if used + len(uri) > budget - 400_000:          # keep room for the text
            left_out += 1
            continue
        imgs[k] = uri
        used += len(uri)
    c = d["classification"]
    out = ['<!doctype html><html lang="en"><head><meta charset="utf-8">',
           f'<meta http-equiv="Content-Security-Policy" content="{CSP}">',
           '<meta name="viewport" content="width=device-width, initial-scale=1">',
           f"<title>{e(d['designation'])} - target dossier</title>",
           "<style>body{font:14px/1.45 system-ui,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem;color:#1b1f24}"
           "h1{font-size:1.4rem;margin:0}h2{font-size:1.1rem;margin-top:2rem;border-bottom:1px solid #ccd}"
           "table{border-collapse:collapse;width:100%;margin:.5rem 0}td,th{border:1px solid #dde;padding:.25rem .4rem;"
           "text-align:left;vertical-align:top}th{background:#f3f4f7}.note{color:#555}.grid{display:flex;flex-wrap:wrap;gap:.75rem}"
           ".grid figure{margin:0;width:15rem}.grid img{width:100%;border:1px solid #ccd}figcaption{font-size:12px}"
           "code{font-size:12px}</style></head><body>",
           f"<h1>{e(d['designation'])}</h1><p>{e(d.get('name') or '')}</p>",
           f'<p class="note">{e(d["notice"])}</p>',
           "<h2>Position (ICRS)</h2><table>",
           f"<tr><th>Target</th><td>{e(d['position']['ra_hms'])} {e(d['position']['dec_dms'])}</td>"
           f"<td>{d['position']['ra']:.6f} {d['position']['dec']:+.6f}</td></tr>"]
    for comp in d["components"]:
        out.append(f"<tr><th>{e(comp.get('name') or 'component')}</th><td>{e(comp['ra_hms'])} {e(comp['dec_dms'])}</td>"
                   f"<td>{comp['position'][0]:.6f} {comp['position'][1]:+.6f}</td></tr>")
    out.append("</table>")
    if d["pair"]:
        pr = d["pair"]
        out.append(f"<p>Separation {pr['separation_arcsec']:.2f}″, position angle {pr['pa_deg']:.1f}° "
                   f"(from {e(pr['from'] or '')} to {e(pr['to'] or '')}, north through east).</p>")
    out += ["<h2>Classification</h2><table>",
            f"<tr><th>Primary class</th><td>{e(c['primary_name'] or c['primary'])} (SIMBAD <code>{e(c['primary'])}</code>)</td></tr>",
            f"<tr><th>Features</th><td>{e(', '.join(f['name'] or f['code'] for f in c['features']) or 'none')}</td></tr>",
            f"<tr><th>Confidence</th><td>{e(c['confidence'])}{' (lens grade ' + e(c['lens_grade']) + ')' if c.get('lens_grade') else ''}</td></tr>",
            f"<tr><th>Status</th><td>{e(d['status'])}{' (' + e(d['close_reason']) + ')' if d.get('close_reason') else ''}</td></tr>",
            f"<tr><th>Tags</th><td>{e(', '.join(d['tags']) or 'none')}</td></tr>",
            f"<tr><th>Owner</th><td>{e(d.get('owner_display') or '')}</td></tr>",
            f"<tr><th>Created / changed</th><td>{_t(d.get('created'))} / {_t(d.get('updated'))}</td></tr></table>"]
    if d["notes"]:
        out.append(f"<h3>Notes</h3><p>{e(d['notes']).replace(chr(10), '<br>')}</p>")
    live = [ln for ln in d["links"] if not ln.get("removed")]
    out.append(f"<h2>Linked images and analyses ({len(live)})</h2>")
    if left_out:
        out.append(f'<p class="note">{left_out} thumbnail(s) left out: the file stays below 10 MB.</p>')
    out.append('<div class="grid">')
    shown: set = set()
    for ln in live:
        k = ln.get("thumb_url") or ""
        img = imgs.get(k) if k not in shown else None      # each image once: the budget counts it once
        if img:
            shown.add(k)
        elif k in shown:
            ln = {**ln, "_same": True}
        cap = f"{e(ln['kind'])} <code>{e(ln['key'])}</code>" + (f" region {e(ln['region'])}" if ln.get("region") else "")
        cap += f"<br>{e(', '.join(ln.get('filters') or []))} {'automatic' if ln.get('auto') else 'manual'}"
        if ln.get("_same"):
            cap += "<br>(the same image as above)"
        tag = '<img alt="" src="' + img + '">' if img else ""
        out.append(f"<figure>{tag}<figcaption>{cap}</figcaption></figure>")
    out.append("</div>")
    nums = [ln for ln in live if ln.get("numbers")]
    if nums:
        out.append("<h2>Analysis numbers</h2>")
        for ln in nums:
            n = ln["numbers"]
            out.append(f"<h3><code>{e(ln['key'])}</code> (analysis version {e(str(n.get('analysis_version')))})</h3>"
                       "<table><tr><th>Band</th><th>Sky (MJy/sr)</th><th>Sky μ</th><th>Pixel RMS</th>"
                       "<th>Point 5σ (AB)</th><th>SB 1σ 1″ / 10″</th><th>Sources</th></tr>")
            for f, b in n["bands"].items():
                out.append(f"<tr><td>{e(f)}</td><td>{_num(b['sky_median'], '{:.4f}')}</td><td>{_num(b['sky_mu'], '{:.2f}')}</td>"
                           f"<td>{_num(b['pixel_rms'], '{:.2e}')}</td><td>{_num(b['point_5sigma'], '{:.2f}')}</td>"
                           f"<td>{_num(b['sb_1sigma_1arcsec'], '{:.2f}')} / {_num(b['sb_1sigma_10arcsec'], '{:.2f}')}</td>"
                           f"<td>{_num(b['sources'], '{}')}</td></tr>")
            out.append("</table>")
            regs = [r for r in n["regions"] if not ln.get("region") or r["name"] == ln["region"]]
            if regs:
                out.append("<table><tr><th>Region</th><th>Band</th><th>Excess ± error (1e-4 MJy/sr)</th><th>S/N</th>"
                           "<th>μ</th><th>Background systematic (1e-4)</th><th>Minus control</th></tr>")
                for r in regs:
                    if r.get("status") != "ok":
                        out.append(f"<tr><td>{e(r['name'])}</td><td>{e(r['band'])}</td><td colspan=5>{e(str(r.get('status')))}</td></tr>")
                        continue
                    mc = r.get("minus_control")
                    mct = (f"{mc['value'] * 1e4:.1f} ± {mc['error'] * 1e4:.1f} ({_num(mc['snr'], '{:.1f}')}σ) vs {e(r.get('control') or '')}"
                           if mc and mc.get("value") is not None else "")
                    out.append(f"<tr><td>{e(r['name'])}</td><td>{e(r['band'])}</td>"
                               f"<td>{r['excess'] * 1e4:.1f} ± {r['error'] * 1e4:.1f}</td><td>{_num(r['snr'], '{:.1f}')}</td>"
                               f"<td>{_num(r['mu'], '{:.2f}')}</td><td>{_num(r['background_systematic'] and r['background_systematic'] * 1e4, '{:.1f}')}</td>"
                               f"<td>{mct}</td></tr>")
                out.append("</table>")
    out.append("<h2>Archive checks</h2>")
    if d["checks"]:
        out.append("<table><tr><th>Service</th><th>Mirror</th><th>Date</th><th>Result</th><th>Note</th></tr>")
        for ck in d["checks"]:
            out.append(f"<tr><td>{e(ck['service'])}</td><td>{e(ck.get('mirror') or '')}</td><td>{_t(ck.get('time'))}</td>"
                       f"<td>{e(ck['status'])}</td><td>{e(ck.get('note') or ck.get('error') or '')}</td></tr>")
        out.append("</table>")
    else:
        out.append("<p>None recorded.</p>")
    out.append("<h2>External</h2><ul>")
    for x in d["external"]:
        extra = f" — position {e(x['position'])}" if x.get("position") else ""
        out.append(f'<li><a href="{e(x["url"])}">{e(x["name"])}</a>{extra}</li>')
    out.append("</ul><h2>Event log</h2><table><tr><th>Time</th><th>Who</th><th>Event</th><th>Detail</th></tr>")
    for ev in d["events"]:
        data = dict(ev.get("data") or {})
        if ev.get("hidden"):
            detail = "note hidden by a moderator"
        else:
            detail = data.get("text") if ev["type"] == "note" else json.dumps(data, ensure_ascii=False)[:300]
        out.append(f"<tr><td>{_t(ev['time'])}</td><td>{e(ev.get('actor_display') or '')}</td><td>{e(ev['type'])}</td>"
                   f"<td>{e(detail or '')}</td></tr>")
    out += ["</table>",
            f'<p class="note">Licence {e(d["licence"])} ({e(d["licence_url"])}). {e(d["attribution"])}. '
            f"Vocabulary version {e(str(d.get('vocabulary_version')))}. Generated {_t(d['generated'])}.</p>",
            "</body></html>"]
    return "\n".join(out)
