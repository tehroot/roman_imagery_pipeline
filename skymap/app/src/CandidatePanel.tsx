// The public candidate list (docs/classifier-design.md 9.2): a view of the Targets tab with the release selector, the
// ranked list and the candidate panel. Read only; members also get "Make target" (a registry draft with the release as
// the source).

import { useEffect } from 'react'
import * as C from './candidates'
import type { CandIndex, Candidate } from './candidates'
import * as T from './targets'

type Goto = (ra: number | null, dec: number | null, f?: number) => void

const fixed = (v: number | null | undefined, n: number) => (v == null || !Number.isFinite(v) ? '–' : v.toFixed(n))
/** The field of view for a candidate: 12 radii, at least 36″. */
const candFov = (c: Candidate) => Math.max((c.radius_arcsec * 12) / 3600, 0.01)

function marksOf(c: Candidate): string[] {
  const m = c.marks ?? ({} as Candidate['marks'])
  const out = (Object.keys(C.MARK_TEXT) as (keyof typeof m)[]).filter((k) => m[k] === true).map((k) => C.MARK_TEXT[k])
  if (m.level === 'parent' || m.level === 'child') out.push(m.level)
  return out
}

export function CandidatesView({ goto }: { goto: Goto }) {
  const s = C.useCandidates()
  useEffect(() => {
    if (s.relState === 'idle') void C.loadReleases()
  }, [s.relState])
  const rel = C.releaseOf(s)
  const ix = s.release ? s.index[s.release] : undefined
  const d = ix?.d ?? null
  const open = d && s.open != null ? (d.candidates.find((c) => c.rank === s.open) ?? null) : null
  const notes = (Array.isArray(d?.release_notes) ? d.release_notes : []).filter((n): n is string => typeof n === 'string' && n.length > 0)
  return (
    <div className="cand">
      <div className="cand-notice">
        <p>{C.NOT_REVIEWED}</p>
        {d && notes.length > 0 && (
          <>
            <p>Known limits of {d.release}:</p>
            <ul>
              {notes.map((n, i) => (
                <li key={i}>{n}</li>
              ))}
            </ul>
          </>
        )}
      </div>
      {s.relErr && <p className={s.relState === 'error' && s.relErr.startsWith('No candidate') ? 'fine' : 'warn'}>{s.relErr}</p>}
      {s.releases.length > 0 && (
        <label className="cand-release">
          Release{' '}
          <select value={s.release ?? ''} onChange={(e) => C.selectRelease(e.target.value || null)}>
            {!s.release && <option value="">Choose a release</option>}
            {s.releases.map((r) => (
              <option key={r.name} value={r.name}>
                {r.name}, {r.date} ({C.STATUS_TEXT[r.status]})
              </option>
            ))}
          </select>
        </label>
      )}
      {s.relState === 'ready' && !s.releases.some((r) => r.status === 'current') && <p className="fine">There is no current release.</p>}
      {s.releases
        .filter((r) => r.status === 'withdrawn')
        .map((r) => (
          <p key={r.name} className={r.name === s.release ? 'warn' : 'fine'}>
            {r.name} is withdrawn{r.reason ? `: ${r.reason}` : '.'}
          </p>
        ))}
      {ix?.loading && <p className="fine">Loading the release…</p>}
      {ix?.err && <p className="warn">{ix.err}</p>}
      {d && !open && <CandidateList d={d} shown={s.shown} goto={goto} />}
      {d && open && <CandidateCard d={d} c={open} withdrawn={rel?.status === 'withdrawn'} goto={goto} />}
      {d && s.open != null && !open && <p className="warn">Candidate #{s.open} is not in {d.release}.</p>}
      {d && <ReleaseInfo d={d} />}
    </div>
  )
}

function CandidateList({ d, shown, goto }: { d: CandIndex; shown: boolean; goto: Goto }) {
  const csv = C.csvUrl(d.release)
  return (
    <>
      <label className="toggle">
        <input type="checkbox" checked={shown} onChange={() => C.setShown(!shown)} /> Show candidates on the map
      </label>
      <p className="fine">{d.selection}</p>
      <span className="render-actions">
        {csv && (
          <a className="link-btn" href={csv} download>
            CSV
          </a>
        )}
      </span>
      <ul className="list">
        {d.candidates.map((c) => {
          const marks = marksOf(c)
          return (
            <li key={c.rank} className="render-row">
              <div className="render-body">
                <button
                  className="row-title link-btn"
                  title="Open the candidate and go to its position"
                  onClick={() => {
                    C.openCandidate(c.rank)
                    goto(c.ra, c.dec, candFov(c))
                  }}
                >
                  #{c.rank} · {fixed(c.mag_ab, 2)} AB · {fixed(c.radius_arcsec, 1)}″
                </button>
                <span className="row-meta">{T.sexagesimal([c.ra, c.dec])}</span>
                <span className="row-meta">{[`mag bin ${c.mag_bin}`, c.labels?.length ? c.labels.map((l) => C.SOURCE_TEXT[l.source] ?? l.source).join(', ') : null, ...marks].filter(Boolean).join(' · ')}</span>
              </div>
            </li>
          )
        })}
      </ul>
    </>
  )
}

function CandidateCard({ d, c, withdrawn, goto }: { d: CandIndex; c: Candidate; withdrawn: boolean; goto: Goto }) {
  const mode = T.useTargets().mode
  const cut = C.fileUrl(d.release, c.images?.cutout ?? '')
  const crop = C.fileUrl(d.release, c.images?.crop ?? '')
  const marks = marksOf(c)
  const rows: [string, string][] = [
    ['Position', `${T.sexagesimal([c.ra, c.dec])} (${fixed(c.ra, 6)}, ${fixed(c.dec, 6)})`],
    ['Magnitude', `${fixed(c.mag_ab, 2)} AB (${d.filter})`],
    ['Rank', `#${c.rank} of ${d.candidates.length}; mag bin ${c.mag_bin}, percentile ${fixed(c.pct_in_bin * 100, 1)} in the bin`],
    ['Radius', `${fixed(c.radius_arcsec, 2)}″ (${fixed(c.radius_px, 1)} px)`],
    ['Marks', marks.length ? marks.join(', ') : 'none'],
    ['Near a star', c.marks?.near_star === true ? 'yes' : c.marks?.near_star === false ? 'no' : typeof d.near_star === 'string' && d.near_star ? d.near_star : 'not computed'],
    ...(c.marks?.nearest_star_arcsec != null ? ([['Nearest star', `${fixed(c.marks.nearest_star_arcsec, 1)}″`]] as [string, string][]) : []),
    ['Skycell', c.skycell],
    ['MAST file', c.mast_file],
    ['Object id', `${c.version_detail?.object_id ?? '–'} (${c.version_detail?.detection_version ?? 'unknown version'}; changes with the detection version)`],
  ]
  const make = () =>
    T.setDraft({
      position: [c.ra, c.dec],
      from: `candidate #${c.rank} of ${d.release}`,
      source: C.targetSource(d.release, c),
    })
  return (
    <div className="cand-card">
      <span className="render-actions">
        <button className="link-btn" onClick={() => C.openCandidate(null)}>
          Back to the list
        </button>
      </span>
      <h3 className="tg-title">
        <i className="tg-key" style={{ background: C.COLOR }} aria-hidden="true" />
        Candidate #{c.rank} · {d.release}
      </h3>
      <div className="cand-imgs">
        {[
          [cut, `Cutout, 224 px`],
          [crop, `Crop, ${c.images?.crop_side_px ?? '?'} px`],
        ].map(([u, cap]) =>
          u ? (
            <figure key={cap}>
              <a href={u} target="_blank" rel="noreferrer" title="Open the full-size image">
                <img src={u} alt={`${cap} of candidate ${c.rank}`} width={160} height={160} loading="lazy" />
              </a>
              <figcaption>{cap}</figcaption>
            </figure>
          ) : null,
        )}
      </div>
      <p className="fine">North up, east left. {d.crop?.stretch ? `Crop stretch: ${d.crop.stretch}.` : ''}</p>
      <dl className="tg-dl">
        {rows.map(([k, v]) => (
          <div key={k}>
            <dt>{k}</dt>
            <dd className={k === 'MAST file' || k === 'Object id' ? 'mono' : undefined}>{v}</dd>
          </div>
        ))}
      </dl>
      <h4>Catalogue labels</h4>
      {!c.labels?.length && <p className="fine">No catalogue labels.</p>}
      <ul className="list">
        {(c.labels ?? []).map((l, i) => {
          const terms = d.label_terms?.[l.source]
          const termsText = terms ? [terms.attribution, terms.licence].filter(Boolean).join(', ') : ''
          return (
            <li key={i} className="tg-link">
              <span>
                {C.SOURCE_TEXT[l.source] ?? l.source}: {l.type || 'no type'} <span className="mono">{l.id}</span>
              </span>
              <span className="row-meta">
                {fixed(l.sep_arcsec, 2)}″ away · {l.tier === 'confirmed' ? 'confirmed' : 'catalogue entry'}
                {terms && (
                  <>
                    {' · terms: '}
                    {/^https:\/\//i.test(terms.url) ? (
                      <a href={terms.url} target="_blank" rel="noreferrer">
                        {termsText}
                      </a>
                    ) : (
                      termsText
                    )}
                  </>
                )}
              </span>
            </li>
          )
        })}
      </ul>
      <span className="render-actions">
        <button className="link-btn" onClick={() => goto(c.ra, c.dec, candFov(c))}>
          Go to
        </button>
        {T.canWrite(mode) && !withdrawn && (
          <button className="link-btn" onClick={make} title="A new target in the registry, with this release as its source">
            Make target
          </button>
        )}
      </span>
    </div>
  )
}

/** Always on show with a release: the notice, the name, the versions, the credits and the licences. */
function ReleaseInfo({ d }: { d: CandIndex }) {
  const versions = Object.entries(d.versions ?? {})
    .map(([k, v]) => `${k.replace(/_/g, ' ')} ${v ?? 'none'}`)
    .join(', ')
  const lic = d.licence
  return (
    <div className="cand-info fine">
      <p>
        {d.notice || C.NOT_REVIEWED} Release {d.release}, {d.date}. Program {d.program}, {d.filter}, {d.skycells?.length ?? 0} skycells. Versions: {versions}.
      </p>
      <p>
        Licence of the list, ranks, marks and images:{' '}
        <a href={lic?.url && /^https:\/\//i.test(lic.url) ? lic.url : 'https://creativecommons.org/licenses/by/4.0/'} target="_blank" rel="noreferrer">
          CC BY 4.0
        </a>
        . Catalogue labels keep the terms of their source.
      </p>
      {(d.credits ?? []).map((c) => (
        <p key={c.source}>
          {c.source}: {c.text}
        </p>
      ))}
    </div>
  )
}
