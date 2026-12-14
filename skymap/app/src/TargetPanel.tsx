// Target registry UI (docs/targets-design.md section 13): the Targets tab (list, filters, the Mark tool, the form for a
// new target), the target panel with its timeline, and "Attach to target" in an analysis result.

import { useEffect, useState, type ReactNode } from 'react'
import * as analysis from './analysis'
import * as C from './candidates'
import { CandidatesView } from './CandidatePanel'
import * as regionsLib from './regions'
import type { SkyboxWcs } from './skybox'
import * as T from './targets'
import type { Group, Pos, TargetCompact, TargetDetail, TargetEvent, TargetInput, TargetMeta, Vocab } from './targets'

type Goto = (ra: number | null, dec: number | null, f?: number) => void

const GROUPS: Group[] = ['extragalactic', 'galactic', 'artefact']
const TAG_RE = /^[A-Za-z0-9][A-Za-z0-9_.+-]{0,31}$/
const bytes = (s: string) => new TextEncoder().encode(s).length

/** Field of view for a target: 4 × the polygon radius (at least 1.5′), or 3′ for a point. */
function targetFov(t: Pick<TargetCompact, 'position' | 'polygon'>): number {
  if (!t.polygon) return 0.05
  return Math.max(0.025, 4 * Math.max(...t.polygon.map(([ra, dec]) => T.separation(t.position[0], t.position[1], ra, dec))))
}
const primaryName = (v: Vocab | null, code: string) => T.primaryOf(v, code)?.name ?? code
const featureName = (v: Vocab | null, code: string) => T.featureOf(v, code)?.name ?? code
const fmtDeg = ([ra, dec]: Pos) => `${ra.toFixed(6)}, ${dec >= 0 ? '+' : ''}${dec.toFixed(6)}`

/** Public mode: the snapshot's notice, licence and attribution (they come with every snapshot file). */
function PublicInfo({ info, generated }: { info: T.PublicInfo; generated?: number }) {
  const url = /^https:\/\//.test(info.licence_url) ? info.licence_url : 'https://creativecommons.org/licenses/by/4.0/'
  return (
    <div className="tg-public">
      <p className="fine">{info.notice}</p>
      <p className="fine">
        Licence:{' '}
        <a href={url} target="_blank" rel="noreferrer">
          {info.licence === T.LICENCE ? 'CC BY 4.0' : info.licence}
        </a>
        . Attribution: {info.attribution}.
      </p>
      {generated != null && <p className="fine">Published {T.fmtTime(generated)}. A change shows here within about 6 minutes.</p>}
    </div>
  )
}

/** The line that every target view carries (section 10.6): status, not peer reviewed, internal designation, licence. */
function TargetNotice({ t }: { t: Pick<TargetCompact, 'status' | 'confidence'> }) {
  return (
    <p className="fine">
      {T.STATUS_TEXT[t.status] ?? t.status}, {t.confidence}. Not peer reviewed. The designation is internal, not an IAU name. Records: CC BY 4.0.
    </p>
  )
}

// ---------------------------------------------------------------- the tab

export function TargetsTab({ goto }: { goto: Goto }) {
  const s = T.useTargets()
  const view = C.useCandidates().view
  // an opened target or a new-target form belongs to the registry view
  useEffect(() => {
    if (s.open) C.setView('targets')
  }, [s.open])
  if (!s.mode) return null
  const cands = view === 'candidates' && !s.draft
  return (
    <section className="block tg">
      <h2>Targets</h2>
      <div className="seg" role="group" aria-label="View">
        <button aria-pressed={!cands} className={!cands ? 'on' : ''} onClick={() => C.setView('targets')}>
          Registry
        </button>
        <button aria-pressed={cands} className={cands ? 'on' : ''} onClick={() => C.setView('candidates')} disabled={!!s.draft}>
          Candidates
        </button>
      </div>
      {cands ? (
        <CandidatesView goto={goto} />
      ) : (
        <>
          {s.vocabErr && <p className="warn">{s.vocabErr}</p>}
          {s.draft ? <TargetForm draft={s.draft} vocab={s.vocab} /> : s.open ? <TargetPanel id={s.open} goto={goto} /> : <TargetList s={s} goto={goto} />}
        </>
      )}
    </section>
  )
}

/** A download button with its own busy and error state (dossier, table export). */
function useDownload(): [string | null, string | null, (what: string, f: () => Promise<void>) => void] {
  const [busy, setBusy] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const run = (what: string, f: () => Promise<void>) => {
    setErr(null)
    setBusy(what)
    f()
      .catch((e) => setErr(T.errText(e)))
      .finally(() => setBusy(null))
  }
  return [busy, err, run]
}

function TargetList({ s, goto }: { s: T.Snap; goto: Goto }) {
  const [busy, dlErr, dl] = useDownload()
  const f = s.filter
  const shownOnMap = T.mapItems({ ...s, shown: true })
  const primaries = [...new Set(s.list.map((t) => t.primary))].sort()
  const toggle = <K extends 'groups' | 'statuses'>(k: K, v: string) => T.setFilter({ [k]: f[k].includes(v as never) ? f[k].filter((x) => x !== v) : [...f[k], v] } as Partial<T.Filter>)
  return (
    <>
      <p className="fine">Sky positions and areas that members marked for a closer look, with their class, notes, links and archive checks.</p>
      {s.mode === 'public' && s.info && <PublicInfo info={s.info} generated={s.info.generated} />}
      <span className="render-actions">
        {T.canWrite(s.mode) && (
          <button className="action" onClick={() => T.setMarkTool(!s.markTool)} aria-pressed={s.markTool} disabled={!s.vocab}>
            {s.markTool ? 'Marking: click or drag on the map (Esc cancels)' : 'Mark target'}
          </button>
        )}
        {T.canWrite(s.mode) && (
          <>
            <button className="link-btn" disabled={!!busy} onClick={() => dl('csv', () => T.downloadTable('csv'))} title="All targets as they are now">
              {busy === 'csv' ? 'CSV…' : 'CSV'}
            </button>
            <button className="link-btn" disabled={!!busy} onClick={() => dl('vot', () => T.downloadTable('votable'))} title="All targets as they are now">
              {busy === 'vot' ? 'VOTable…' : 'VOTable'}
            </button>
          </>
        )}
        {s.mode === 'public' && (
          <>
            <a className="link-btn" href={T.SNAPSHOT_CSV} download>
              CSV
            </a>
            <a className="link-btn" href={T.SNAPSHOT_VOT} download>
              VOTable
            </a>
          </>
        )}
        <button className="link-btn" onClick={() => void T.reload()} disabled={s.listState === 'loading'}>
          {s.listState === 'loading' ? 'Loading…' : 'Reload'}
        </button>
      </span>
      {dlErr && <p className="warn">{dlErr}</p>}
      {s.markErr && <p className="warn">{s.markErr}</p>}
      <label className="toggle">
        <input type="checkbox" checked={s.shown} onChange={() => T.setShown(!s.shown)} /> Show targets on the map
      </label>
      <div className="tg-filter">
        <span className="fine">Group</span>
        {GROUPS.map((g) => (
          <label key={g} className="toggle">
            <input type="checkbox" checked={f.groups.includes(g)} onChange={() => toggle('groups', g)} />
            <i className="tg-key" style={{ background: T.GROUP_COLOR[g] }} aria-hidden="true" />
            {T.GROUP_TEXT[g]}
          </label>
        ))}
      </div>
      <div className="tg-filter">
        <span className="fine">Status</span>
        {(s.vocab?.statuses ?? Object.keys(T.STATUS_TEXT)).map((st) => (
          <label key={st} className="toggle">
            <input type="checkbox" checked={f.statuses.includes(st)} onChange={() => toggle('statuses', st)} />
            {T.STATUS_TEXT[st] ?? st}
          </label>
        ))}
      </div>
      <div className="tg-filter">
        {T.canWrite(s.mode) && (
          <label className="fine">
            Made by{' '}
            <select value={f.owner} onChange={(e) => T.setFilter({ owner: e.target.value as 'all' | 'mine' })}>
              <option value="all">all members</option>
              <option value="mine">me</option>
            </select>
          </label>
        )}
        <label className="fine">
          Class{' '}
          <select value={f.primary} onChange={(e) => T.setFilter({ primary: e.target.value })}>
            <option value="">all</option>
            {primaries.map((c) => (
              <option key={c} value={c}>
                {primaryName(s.vocab, c)}
              </option>
            ))}
          </select>
        </label>
      </div>
      {s.listErr && <p className="warn">{s.listErr}</p>}
      {s.listState === 'done' && !s.list.length && <p className="fine">No targets yet.</p>}
      {s.list.length > 0 && (
        <p className="fine">
          {shownOnMap.length} of {s.list.length} targets match the filter.
        </p>
      )}
      <ul className="list">
        {shownOnMap.map((t) => (
          <li key={t.id} className="render-row">
            <div className="render-body">
              <button
                className="row-title link-btn"
                onClick={() => {
                  T.openTarget(t.id)
                  goto(t.position[0], t.position[1], targetFov(t))
                }}
              >
                <i className="tg-key" style={{ background: T.GROUP_COLOR[T.groupOf(s.vocab, t.primary)] }} aria-hidden="true" />
                {t.name || t.designation}
              </button>
              <span className="row-meta">
                {[t.name ? t.designation : null, primaryName(s.vocab, t.primary), T.STATUS_TEXT[t.status] ?? t.status, t.confidence, t.mine ? 'mine' : t.owner_display].filter(Boolean).join(' · ')}
              </span>
            </div>
          </li>
        ))}
      </ul>
    </>
  )
}

// ---------------------------------------------------------------- licence

/** The write controls show only after the member accepted CC BY 4.0 (once). */
function LicenceGate({ children }: { children: ReactNode }) {
  const s = T.useTargets()
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  if (s.meErr) return <p className="warn">{s.meErr}</p>
  if (!s.me) return <p className="fine">Loading…</p>
  if (s.me.licence) return <>{children}</>
  const accept = async () => {
    setBusy(true)
    setErr(null)
    try {
      await T.acceptLicence()
    } catch (e) {
      setErr(T.errText(e))
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="tg-licence">
      <p className="fine">
        Targets are open data. Before your first change, accept that what you enter is published under the Creative Commons Attribution 4.0 licence (CC BY 4.0). Your
        entries show with an automatic contributor id, never with your name or e-mail address. Records are kept permanently, except where the law requires removal.
      </p>
      <span className="render-actions">
        <button className="action" onClick={() => void accept()} disabled={busy}>
          Accept CC BY 4.0
        </button>
        <a className="link-btn" href="https://creativecommons.org/licenses/by/4.0/" target="_blank" rel="noreferrer">
          Licence text
        </a>
      </span>
      {err && <p className="warn">{err}</p>}
    </div>
  )
}

// ---------------------------------------------------------------- form: new target or edit

interface FormState {
  name: string
  primary: string
  features: string[]
  confidence: string
  lens_grade: string
  tags: string
  notes: string
  status: string
  close_reason: string
  duplicate_of: string
}
const formOf = (m?: TargetMeta): FormState => ({
  name: m?.name ?? '',
  primary: m?.primary ?? '',
  features: m?.features ?? [],
  confidence: m?.confidence ?? 'candidate',
  lens_grade: m?.lens_grade ?? '',
  tags: (m?.tags ?? []).join(', '),
  notes: m?.notes ?? '',
  status: m?.status ?? 'new',
  close_reason: m?.close_reason ?? '',
  duplicate_of: m?.duplicate_of ?? '',
})
function formProblem(f: FormState, v: Vocab | null): string | null {
  if (!f.primary) return 'Choose a class.'
  if (v && f.features.length > v.max_features) return `At most ${v.max_features} features.`
  const tags = splitTags(f.tags)
  if (tags.length > (v?.limits.tags ?? 10)) return `At most ${v?.limits.tags ?? 10} tags.`
  if (tags.some((t) => !TAG_RE.test(t))) return 'A tag has 1 to 32 characters: letters, digits and _ . + -, and starts with a letter or a digit.'
  if (bytes(f.notes) > (v?.limits.note_bytes ?? 8192)) return `The notes are longer than ${v?.limits.note_bytes ?? 8192} bytes.`
  if (f.name.length > (v?.limits.name_chars ?? 120)) return `The name has more than ${v?.limits.name_chars ?? 120} characters.`
  if (f.status === 'closed' && !f.close_reason) return 'A closed target needs a reason.'
  if (f.status === 'closed' && f.close_reason === 'duplicate' && !/^[a-z2-7]{12}$/.test(f.duplicate_of.trim())) return 'Give the id of the other target (12 characters).'
  return null
}
const splitTags = (s: string) =>
  s
    .split(',')
    .map((t) => t.trim())
    .filter(Boolean)

/** The classification fields, shared by the new-target form and the edit form. */
function ClassFields({ f, set, v, withStatus }: { f: FormState; set: (p: Partial<FormState>) => void; v: Vocab | null; withStatus: boolean }) {
  const feats = T.featuresFor(v, f.primary)
  const max = v?.max_features ?? 3
  const conf = v?.confidence.find((c) => c.code === f.confidence)
  return (
    <>
      <label className="tg-field">
        <span className="fine">Name (optional)</span>
        <input type="text" value={f.name} onChange={(e) => set({ name: e.target.value })} maxLength={v?.limits.name_chars ?? 120} />
      </label>
      <label className="tg-field">
        <span className="fine">Class</span>
        <select
          value={f.primary}
          onChange={(e) => {
            const primary = e.target.value
            // features that do not go with the new class drop out; a lens grade only with a lens class
            const ok = new Set(T.featuresFor(v, primary).map((x) => x.code))
            set({ primary, features: f.features.filter((x) => ok.has(x)), lens_grade: T.hasLensGrade(v, primary) ? f.lens_grade : '' })
          }}
        >
          <option value="">choose</option>
          {GROUPS.map((g) => (
            <optgroup key={g} label={T.GROUP_TEXT[g]}>
              {(v?.primary ?? [])
                .filter((p) => p.group === g && (!p.deprecated || p.code === f.primary))
                .map((p) => (
                  <option key={p.code} value={p.code}>
                    {p.name} ({p.code})
                  </option>
                ))}
            </optgroup>
          ))}
        </select>
      </label>
      {f.primary && feats.length > 0 && (
        <fieldset className="tg-feats">
          <legend className="fine">Features (at most {max})</legend>
          {feats.map((x) => {
            const on = f.features.includes(x.code)
            return (
              <label key={x.code} className="toggle" title={[x.definition, x.source ? `Source: ${x.source}` : null].filter(Boolean).join(' ')}>
                <input type="checkbox" checked={on} disabled={!on && f.features.length >= max} onChange={() => set({ features: on ? f.features.filter((c) => c !== x.code) : [...f.features, x.code] })} />
                {x.name}
              </label>
            )
          })}
        </fieldset>
      )}
      <label className="tg-field">
        <span className="fine">Confidence</span>
        <select value={f.confidence} onChange={(e) => set({ confidence: e.target.value })}>
          {(v?.confidence ?? [{ code: 'candidate', guidance: '' }]).map((c) => (
            <option key={c.code} value={c.code}>
              {c.code}
            </option>
          ))}
        </select>
      </label>
      {conf?.guidance && <p className="fine">{conf.guidance}</p>}
      {T.hasLensGrade(v, f.primary) && v && (
        <label className="tg-field">
          <span className="fine">Lens grade</span>
          <select value={f.lens_grade} onChange={(e) => set({ lens_grade: e.target.value })}>
            <option value="">none</option>
            {v.lens_grades.codes.map((c) => (
              <option key={c} value={c}>
                {c}: {v.lens_grades.names[c] ?? c}
              </option>
            ))}
          </select>
        </label>
      )}
      {withStatus && (
        <>
          <label className="tg-field">
            <span className="fine">Status</span>
            <select value={f.status} onChange={(e) => set({ status: e.target.value })}>
              {(v?.statuses ?? Object.keys(T.STATUS_TEXT)).map((st) => (
                <option key={st} value={st}>
                  {T.STATUS_TEXT[st] ?? st}
                </option>
              ))}
            </select>
          </label>
          {f.status === 'closed' && <CloseFields f={f} set={set} v={v} />}
        </>
      )}
      <label className="tg-field">
        <span className="fine">Tags (comma between tags)</span>
        <input type="text" value={f.tags} onChange={(e) => set({ tags: e.target.value })} />
      </label>
      <label className="tg-field">
        <span className="fine">Notes</span>
        <textarea value={f.notes} onChange={(e) => set({ notes: e.target.value })} rows={4} />
      </label>
    </>
  )
}

function CloseFields({ f, set, v }: { f: FormState; set: (p: Partial<FormState>) => void; v: Vocab | null }) {
  return (
    <>
      <label className="tg-field">
        <span className="fine">Reason</span>
        <select value={f.close_reason} onChange={(e) => set({ close_reason: e.target.value })}>
          <option value="">choose</option>
          {(v?.close_reasons ?? Object.keys(T.CLOSE_TEXT)).map((r) => (
            <option key={r} value={r}>
              {T.CLOSE_TEXT[r] ?? r}
            </option>
          ))}
        </select>
      </label>
      {f.close_reason === 'duplicate' && (
        <label className="tg-field">
          <span className="fine">Id of the other target</span>
          <input type="text" value={f.duplicate_of} onChange={(e) => set({ duplicate_of: e.target.value })} maxLength={12} />
        </label>
      )}
    </>
  )
}

function TargetForm({ draft, vocab }: { draft: T.Draft; vocab: Vocab | null }) {
  const [f, setF] = useState<FormState>(formOf())
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const set = (p: Partial<FormState>) => setF((x) => ({ ...x, ...p }))
  const geo = draft.polygon ? T.polygonProblem(draft.polygon) : null
  const problem = geo ?? formProblem(f, vocab)
  const save = async () => {
    setBusy(true)
    setErr(null)
    const body: TargetInput = {
      ...(draft.polygon ? { polygon: draft.polygon } : { position: draft.position }),
      primary: f.primary,
      features: f.features,
      confidence: f.confidence,
      ...(f.name.trim() ? { name: f.name.trim() } : {}),
      ...(f.lens_grade ? { lens_grade: f.lens_grade } : {}),
      ...(splitTags(f.tags).length ? { tags: splitTags(f.tags) } : {}),
      ...(f.notes.trim() ? { notes: f.notes.trim() } : {}),
      ...(draft.source ? { source: draft.source } : {}),
    }
    try {
      const r = await T.create(body, draft.attach)
      if (r.linkErr) setErr(`The target is made, but a link failed: ${r.linkErr}`)
    } catch (e) {
      setErr(T.errText(e))
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="tg-form">
      <h3>New target{draft.from ? `: ${draft.from}` : ''}</h3>
      <p className="fine">
        {draft.polygon
          ? `Area with ${draft.polygon.length} corners, centre ${fmtDeg(T.centre(draft.polygon) ?? draft.polygon[0])}`
          : draft.position
            ? `Point at ${T.sexagesimal(draft.position)} (${fmtDeg(draft.position)})`
            : ''}
      </p>
      {draft.attach?.length ? <p className="fine">Links after saving: {draft.attach.map((l) => `${l.kind} ${l.key}${l.region ? ` (${l.region})` : ''}`).join(', ')}</p> : null}
      <LicenceGate>
        <ClassFields f={f} set={set} v={vocab} withStatus={false} />
        {problem && <p className="warn">{problem}</p>}
        {err && <p className="warn">{err}</p>}
        <span className="render-actions">
          <button className="action" onClick={() => void save()} disabled={busy || !!problem}>
            {busy ? 'Saving…' : 'Save target'}
          </button>
          <button className="link-btn" onClick={() => T.setDraft(null)}>
            Cancel
          </button>
        </span>
      </LicenceGate>
    </div>
  )
}

// ---------------------------------------------------------------- one target

function TargetPanel({ id, goto }: { id: string; goto: Goto }) {
  const s = T.useTargets()
  const ds = s.details[id]
  const d = ds?.d
  const [mode, setMode] = useState<'view' | 'edit' | 'close'>('view')
  // another target: back to the view
  const [shownId, setShownId] = useState(id)
  if (shownId !== id) {
    setShownId(id)
    setMode('view')
  }
  return (
    <div className="tg-panel">
      <span className="render-actions">
        <button className="link-btn" onClick={() => T.openTarget(null)}>
          Back to the list
        </button>
        <button className="link-btn" onClick={() => void T.loadDetail(id)} disabled={ds?.loading}>
          {ds?.loading ? 'Loading…' : 'Reload'}
        </button>
      </span>
      {ds?.err && <p className="warn">{ds.err}</p>}
      {d && mode === 'edit' && <EditForm d={d} vocab={s.vocab} done={() => setMode('view')} />}
      {d && mode === 'close' && <CloseForm d={d} vocab={s.vocab} done={() => setMode('view')} />}
      {d && mode === 'view' && <TargetView d={d} vocab={s.vocab} goto={goto} edit={() => setMode('edit')} close={() => setMode('close')} />}
      {d && s.mode === 'public' && d.licence && d.licence_url && d.attribution && d.notice && <PublicInfo info={{ licence: d.licence, licence_url: d.licence_url, attribution: d.attribution, notice: d.notice }} />}
    </div>
  )
}

function TargetView({ d, vocab, goto, edit, close }: { d: TargetDetail; vocab: Vocab | null; goto: Goto; edit: () => void; close: () => void }) {
  const mode = T.useTargets().mode
  const [busy, dlErr, dl] = useDownload()
  const t = d.target
  const g = T.groupOf(vocab, t.primary)
  const rows: [string, ReactNode][] = [
    ['Position', `${T.sexagesimal(t.position)} (${fmtDeg(t.position)})`],
    ['Shape', t.polygon ? `Area with ${t.polygon.length} corners` : 'Point (searches use a 5″ circle)'],
    ['Class', `${primaryName(vocab, t.primary)} (${t.primary}), ${T.GROUP_TEXT[g].toLowerCase()}`],
    ...(t.features.length ? ([['Features', t.features.map((c) => featureName(vocab, c)).join(', ')]] as [string, ReactNode][]) : []),
    ['Confidence', t.confidence],
    ...(t.lens_grade ? ([['Lens grade', `${t.lens_grade}: ${vocab?.lens_grades.names[t.lens_grade] ?? ''}`]] as [string, ReactNode][]) : []),
    [
      'Status',
      <>
        {T.STATUS_TEXT[t.status] ?? t.status}
        {t.close_reason ? `: ${T.CLOSE_TEXT[t.close_reason] ?? t.close_reason}` : ''}
        {t.duplicate_of && (
          <>
            {' '}
            <button className="link-btn" onClick={() => T.openTarget(t.duplicate_of)}>
              {t.duplicate_of}
            </button>
          </>
        )}
      </>,
    ],
    ...(t.components.length ? ([['Components', t.components.map((c) => `${c.name} ${fmtDeg(c.position)}`).join('; ')]] as [string, ReactNode][]) : []),
    ...(t.tags.length ? ([['Tags', t.tags.join(', ')]] as [string, ReactNode][]) : []),
    ['Made by', `${t.mine ? 'me, ' : ''}${t.owner_display ?? 'unknown'}, ${T.fmtTime(t.created)}`],
    ['Changed', T.fmtTime(t.updated)],
    ['Id', <span key="id" className="mono">{t.id}</span>],
  ]
  return (
    <>
      <h3 className="tg-title">
        <i className="tg-key" style={{ background: T.GROUP_COLOR[g] }} aria-hidden="true" />
        {t.designation}
        {t.name ? ` · ${t.name}` : ''}
      </h3>
      <TargetNotice t={t} />
      <dl className="tg-dl">
        {rows.map(([k, v]) => (
          <div key={k}>
            <dt>{k}</dt>
            <dd>{v}</dd>
          </div>
        ))}
      </dl>
      {t.notes && <p className="tg-notes">{t.notes}</p>}
      <span className="render-actions">
        <button className="link-btn" onClick={() => goto(t.position[0], t.position[1], targetFov(t))}>
          Go to
        </button>
        {t.can_edit && (
          <button className="link-btn" onClick={edit}>
            Edit
          </button>
        )}
        {!t.can_edit && t.can_close && t.status !== 'closed' && (
          <button className="link-btn" onClick={close}>
            Close
          </button>
        )}
        {T.canWrite(mode) && (
          <>
            <button className="link-btn" disabled={!!busy} onClick={() => dl('html', () => T.downloadDossier(t.id, 'html'))} title="One HTML file with the images, for reading and printing">
              {busy === 'html' ? 'Dossier…' : 'Dossier'}
            </button>
            <button className="link-btn" disabled={!!busy} onClick={() => dl('json', () => T.downloadDossier(t.id, 'json'))} title="The same content as JSON">
              {busy === 'json' ? 'JSON…' : 'JSON'}
            </button>
          </>
        )}
      </span>
      {dlErr && <p className="warn">{dlErr}</p>}
      <Links d={d} goto={goto} />
      <Checks d={d} />
      <Timeline d={d} />
    </>
  )
}

function EditForm({ d, vocab, done }: { d: TargetDetail; vocab: Vocab | null; done: () => void }) {
  const t = d.target
  const [f, setF] = useState<FormState>(formOf(t))
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  // a 409 puts the current values on show: the form starts again from them
  const [base, setBase] = useState(t.version)
  if (base !== t.version) {
    setBase(t.version)
    setF(formOf(t))
  }
  const set = (p: Partial<FormState>) => setF((x) => ({ ...x, ...p }))
  const problem = formProblem(f, vocab)
  const save = async () => {
    const was = formOf(t)
    const body: TargetInput = {}
    if (f.name.trim() !== was.name) body.name = f.name.trim()
    if (f.primary !== was.primary) body.primary = f.primary
    if (f.features.join() !== was.features.join()) body.features = f.features
    if (f.confidence !== was.confidence) body.confidence = f.confidence
    if (f.lens_grade !== was.lens_grade) body.lens_grade = f.lens_grade || null
    if (splitTags(f.tags).join() !== t.tags.join()) body.tags = splitTags(f.tags)
    if (f.notes.trim() !== was.notes) body.notes = f.notes.trim()
    if (f.status !== was.status || f.close_reason !== was.close_reason || f.duplicate_of.trim() !== was.duplicate_of) {
      body.status = f.status
      body.close_reason = f.status === 'closed' ? f.close_reason : null
      body.duplicate_of = f.status === 'closed' && f.close_reason === 'duplicate' ? f.duplicate_of.trim() : null
    }
    if (!Object.keys(body).length) return done()
    setBusy(true)
    setErr(null)
    try {
      await T.patch(t.id, body)
      done()
    } catch (e) {
      setErr(T.errText(e))
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="tg-form">
      <h3>Edit {t.designation}</h3>
      <LicenceGate>
        <ClassFields f={f} set={set} v={vocab} withStatus />
        {problem && <p className="warn">{problem}</p>}
        {err && <p className="warn">{err}</p>}
        <span className="render-actions">
          <button className="action" onClick={() => void save()} disabled={busy || !!problem}>
            {busy ? 'Saving…' : 'Save changes'}
          </button>
          <button className="link-btn" onClick={done}>
            Cancel
          </button>
        </span>
      </LicenceGate>
    </div>
  )
}

/** An admin closes another member's target (moderation): status closed with a reason, nothing else. */
function CloseForm({ d, vocab, done }: { d: TargetDetail; vocab: Vocab | null; done: () => void }) {
  const [f, setF] = useState<FormState>({ ...formOf(d.target), status: 'closed', close_reason: '' })
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const problem = formProblem(f, vocab)
  const save = async () => {
    setBusy(true)
    setErr(null)
    try {
      await T.patch(d.target.id, { status: 'closed', close_reason: f.close_reason, duplicate_of: f.close_reason === 'duplicate' ? f.duplicate_of.trim() : null })
      done()
    } catch (e) {
      setErr(T.errText(e))
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="tg-form">
      <h3>Close {d.target.designation}</h3>
      <LicenceGate>
        <CloseFields f={f} set={(p) => setF((x) => ({ ...x, ...p }))} v={vocab} />
        {problem && <p className="warn">{problem}</p>}
        {err && <p className="warn">{err}</p>}
        <span className="render-actions">
          <button className="action" onClick={() => void save()} disabled={busy || !!problem}>
            Close the target
          </button>
          <button className="link-btn" onClick={done}>
            Cancel
          </button>
        </span>
      </LicenceGate>
    </div>
  )
}

const LINKS_SHOWN = 8

/** 3 significant digits; small values in exponent form. */
function num(v: number | null | undefined, digits = 3): string {
  if (v == null || !Number.isFinite(v)) return '–'
  if (v !== 0 && (Math.abs(v) < 0.01 || Math.abs(v) >= 1e5)) return v.toExponential(digits - 1)
  return Number(v.toPrecision(digits)).toString()
}
/** A region name that may break after each "_" (and nowhere else). */
const breakable = (name: string) => name.split('_').flatMap((p, i, a) => (i < a.length - 1 ? [p + '_', <wbr key={i} />] : [p]))
const mag = (v: number | null | undefined) => (v == null || !Number.isFinite(v) ? '–' : v.toFixed(2))

const BAND_ROWS: [keyof T.BandNumbers, string, (v: number | null | undefined) => string][] = [
  ['sky_median', 'Sky median (MJy/sr)', num],
  ['sky_mu', 'Sky (AB mag/arcsec²)', mag],
  ['pixel_rms', 'Pixel RMS (MJy/sr)', num],
  ['point_5sigma', 'Point source 5σ (AB mag)', mag],
  ['sb_1sigma_1arcsec', 'SB 1σ, 1″ (AB mag/arcsec²)', mag],
  ['sb_1sigma_10arcsec', 'SB 1σ, 10″ (AB mag/arcsec²)', mag],
  ['sources', 'Sources', (v) => (v == null ? '–' : String(v))],
]

/** The values of an analysis link (T3 "numbers"): bands, then the regions (only the linked region when there is one). */
function LinkNumbers({ n, region }: { n: T.LinkNumbers; region: string | null }) {
  const bands = Object.keys(n.bands ?? {}).sort()
  const all = n.regions ?? []
  const regions = region && all.some((r) => r.name === region) ? all.filter((r) => r.name === region) : all
  const oneBand = new Set(regions.map((r) => r.band)).size <= 1
  if (!bands.length && !regions.length) return null
  return (
    <details className="tg-nums">
      <summary>Measured values{n.analysis_version ? ` (analysis ${n.analysis_version})` : ''}</summary>
      {bands.length > 0 && (
        <table className="tg-num-table">
          <thead>
            <tr>
              <th />
              {bands.map((b) => (
                <th key={b}>{b}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {BAND_ROWS.map(([k, label, f]) => (
              <tr key={k}>
                <th scope="row">{label}</th>
                {bands.map((b) => (
                  <td key={b}>{f(n.bands![b][k])}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {regions.length > 0 && (
        <table className="tg-num-table tg-num-regions">
          <thead>
            <tr>
              <th>{oneBand && regions[0] ? `Region (${regions[0].band})` : 'Region'}</th>
              <th>Excess ± error (MJy/sr)</th>
              <th>SNR</th>
              <th>μ</th>
              <th title="The region minus its control region">Minus control (SNR)</th>
            </tr>
          </thead>
          <tbody>
            {regions.map((r, i) =>
              r.status === 'ok' ? (
                <tr key={i}>
                  <th scope="row">
                    {breakable(r.name)}
                    {oneBand ? '' : ` ${r.band}`}
                  </th>
                  <td>
                    {num(r.excess)} ± {num(r.error, 2)}
                  </td>
                  <td>{num(r.snr)}</td>
                  <td>{mag(r.mu)}</td>
                  <td title={r.control ? `Control region: ${r.control}` : undefined}>{r.minus_control ? `${num(r.minus_control.value)} ± ${num(r.minus_control.error, 2)} (${num(r.minus_control.snr)})` : '–'}</td>
                </tr>
              ) : (
                <tr key={i}>
                  <th scope="row">
                    {breakable(r.name)}
                    {oneBand ? '' : ` ${r.band}`}
                  </th>
                  <td colSpan={4}>{r.status.replace(/_/g, ' ')}</td>
                </tr>
              ),
            )}
          </tbody>
        </table>
      )}
      <p className="fine">
        Units: {n.units ?? 'MJy/sr; mu in AB mag/arcsec²'}. The full result is in the analysis files.
      </p>
    </details>
  )
}

function Links({ d, goto }: { d: TargetDetail; goto: Goto }) {
  const mode = T.useTargets().mode
  const [err, setErr] = useState<string | null>(null)
  const [all, setAll] = useState(false)
  const links = d.links.filter((l) => !l.removed)
  const removed = d.links.length - links.length
  const remove = async (kind: string, key: string) => {
    setErr(null)
    try {
      await T.removeLink(d.target.id, kind, key)
    } catch (e) {
      setErr(T.errText(e))
    }
  }
  return (
    <>
      <h4>Links</h4>
      {!links.length && <p className="fine">{d.target.can_link ? 'No links. Use "Attach to target" in the analysis result of a render.' : 'No links.'}</p>}
      <ul className="list">
        {(all ? links : links.slice(0, LINKS_SHOWN)).map((l) => {
          const thumb = T.linkImage(mode, l.thumb_url)
          const full = T.linkImage(mode, l.full_url) ?? thumb
          return (
            <li key={`${l.kind}/${l.key}`} className={thumb ? 'tg-link tg-link-img' : 'tg-link'}>
              {thumb && full && (
                <a href={full} target="_blank" rel="noreferrer" className="tg-thumb" title="Open the image">
                  <img src={thumb} alt={`Image of ${l.kind} ${l.key}`} loading="lazy" width={56} height={56} />
                </a>
              )}
              <div className="tg-link-body">
                <span>
                  {l.kind} <span className="mono">{l.key}</span>
                  {l.region ? `, region ${l.region}` : ''}
                </span>
                <span className="row-meta">
                  {[l.where.join(' and '), l.filters?.join(', '), l.auto ? 'automatic' : `by ${l.added_by_display ?? 'unknown'}`, T.fmtTime(l.created)].filter(Boolean).join(' · ')}
                </span>
                <span className="render-actions">
                  {l.footprint && (
                    <button className="link-btn" onClick={() => goto(l.footprint!.ra, l.footprint!.dec, (Math.max(l.footprint!.width, l.footprint!.height) / 60) * 1.4)}>
                      Go to
                    </button>
                  )}
                  {l.can_remove && (
                    <button className="link-btn" onClick={() => void remove(l.kind, l.key)}>
                      Remove
                    </button>
                  )}
                </span>
              </div>
              {l.numbers && <LinkNumbers n={l.numbers} region={l.region} />}
            </li>
          )
        })}
      </ul>
      {links.length > LINKS_SHOWN && (
        <button className="link-btn" onClick={() => setAll(!all)}>
          {all ? 'Show fewer links' : `Show all ${links.length} links`}
        </button>
      )}
      {removed > 0 && <p className="fine">{removed} removed link{removed > 1 ? 's' : ''} (in the timeline).</p>}
      {err && <p className="warn">{err}</p>}
    </>
  )
}

const CHECK_TEXT: Record<string, string> = { match: 'match', no_match: 'no match', failed: 'failed (not a "no match")' }

function Checks({ d }: { d: TargetDetail }) {
  const t = d.target
  const [open, setOpen] = useState(false)
  const [c, setC] = useState({ service: '', mirror: '', status: 'no_match', radius: '5', note: '' })
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const radius = Number(c.radius)
  const problem = !/^[A-Za-z0-9_.-]{1,32}$/.test(c.service.trim())
    ? 'The service name has 1 to 32 characters: letters, digits and _ . -'
    : !(radius > 0 && radius <= 3600)
      ? 'The radius is more than 0 and at most 3600 arcsec.'
      : null
  const save = async () => {
    setBusy(true)
    setErr(null)
    try {
      await T.addCheck(t.id, {
        service: c.service.trim(),
        ...(c.mirror.trim() ? { mirror: c.mirror.trim() } : {}),
        status: c.status,
        query: { ra: t.position[0], dec: t.position[1], radius_arcsec: radius },
        ...(c.note.trim() ? { note: c.note.trim() } : {}),
      })
      setOpen(false)
      setC({ service: '', mirror: '', status: 'no_match', radius: '5', note: '' })
    } catch (e) {
      setErr(T.errText(e))
    } finally {
      setBusy(false)
    }
  }
  return (
    <>
      <h4>Archive checks</h4>
      {!d.checks.length && <p className="fine">No checks.</p>}
      <ul className="list">
        {d.checks.map((k, i) => (
          <li key={i} className="tg-link">
            <span>
              {k.service}
              {k.mirror ? ` (${k.mirror})` : ''}: {CHECK_TEXT[k.status] ?? k.status}
              {k.query ? `, ${k.query.radius_arcsec}″ radius` : ''}
            </span>
            <span className="row-meta">{[k.manual ? `by ${k.by_display ?? 'unknown'}` : 'automatic', T.fmtTime(k.time), k.rows?.length ? `${k.rows.length} rows` : null].filter(Boolean).join(' · ')}</span>
            {k.error && <span className="row-meta warn">{k.error}</span>}
            {k.note && <span className="row-meta">{k.note}</span>}
          </li>
        ))}
      </ul>
      {t.can_note &&
        (open ? (
          <LicenceGate>
            <div className="tg-form">
              <label className="tg-field">
                <span className="fine">Service (for example SIMBAD, NED, VizieR, MAST)</span>
                <input type="text" value={c.service} onChange={(e) => setC({ ...c, service: e.target.value })} maxLength={32} />
              </label>
              <label className="tg-field">
                <span className="fine">Mirror (optional)</span>
                <input type="text" value={c.mirror} onChange={(e) => setC({ ...c, mirror: e.target.value })} />
              </label>
              <label className="tg-field">
                <span className="fine">Result</span>
                <select value={c.status} onChange={(e) => setC({ ...c, status: e.target.value })}>
                  <option value="match">match</option>
                  <option value="no_match">no match</option>
                  <option value="failed">failed (the service did not answer)</option>
                </select>
              </label>
              <label className="tg-field">
                <span className="fine">Search radius around the target position (arcsec)</span>
                <input type="text" inputMode="decimal" value={c.radius} onChange={(e) => setC({ ...c, radius: e.target.value })} />
              </label>
              <label className="tg-field">
                <span className="fine">Note (optional)</span>
                <input type="text" value={c.note} onChange={(e) => setC({ ...c, note: e.target.value })} />
              </label>
              {problem && <p className="warn">{problem}</p>}
              {err && <p className="warn">{err}</p>}
              <span className="render-actions">
                <button className="action" onClick={() => void save()} disabled={busy || !!problem}>
                  Save check
                </button>
                <button className="link-btn" onClick={() => setOpen(false)}>
                  Cancel
                </button>
              </span>
            </div>
          </LicenceGate>
        ) : (
          <button className="link-btn" onClick={() => setOpen(true)}>
            Add a manual check
          </button>
        ))}
    </>
  )
}

function eventText(e: TargetEvent, vocab: Vocab | null): string {
  const d = e.data
  const changed = () => Object.keys(d).join(', ')
  switch (e.type) {
    case 'created':
      return `made the target (${primaryName(vocab, String(d.primary ?? ''))})`
    case 'edited':
      return `changed ${changed()}`
    case 'classification': {
      const p = d.primary as { new?: string } | undefined
      return `changed the class${p?.new ? ` to ${primaryName(vocab, p.new)}` : ''} (${changed()})`
    }
    case 'status': {
      const st = d.status as { new?: string } | undefined
      const r = d.close_reason as { new?: string } | undefined
      return `set the status to ${st?.new ? (T.STATUS_TEXT[st.new] ?? st.new) : '?'}${r?.new ? ` (${T.CLOSE_TEXT[r.new] ?? r.new})` : ''}`
    }
    case 'note':
      return 'added a note'
    case 'note_hidden':
      return `hid a note: ${String(d.reason ?? '')}`
    case 'linked':
      return `linked ${String(d.kind)} ${String(d.key)}${d.region ? ` (${String(d.region)})` : ''}`
    case 'unlinked':
      return `removed the link ${String(d.kind)} ${String(d.key)}`
    case 'check':
      return `added a ${String(d.service)} check: ${CHECK_TEXT[String(d.status)] ?? String(d.status)}`
    default:
      return e.type
  }
}

function Timeline({ d }: { d: TargetDetail }) {
  const s = T.useTargets()
  const t = d.target
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [hiding, setHiding] = useState<{ event: string; reason: string } | null>(null)
  const max = s.vocab?.limits.note_bytes ?? 8192
  const send = async () => {
    setBusy(true)
    setErr(null)
    try {
      await T.addNote(t.id, note.trim())
      setNote('')
    } catch (e) {
      setErr(T.errText(e))
    } finally {
      setBusy(false)
    }
  }
  const hide = async () => {
    if (!hiding) return
    setErr(null)
    try {
      await T.hideNote(t.id, hiding.event, hiding.reason.trim())
      setHiding(null)
    } catch (e) {
      setErr(T.errText(e))
    }
  }
  return (
    <>
      <h4>Timeline</h4>
      {t.can_note && (
        <LicenceGate>
          <div className="tg-form">
            <textarea aria-label="New note" value={note} onChange={(e) => setNote(e.target.value)} rows={3} placeholder="Add a note" />
            {bytes(note) > max && <p className="warn">The note is longer than {max} bytes.</p>}
            <span className="render-actions">
              <button className="action" onClick={() => void send()} disabled={busy || !note.trim() || bytes(note) > max}>
                Add note
              </button>
            </span>
          </div>
        </LicenceGate>
      )}
      {err && <p className="warn">{err}</p>}
      <ol className="tg-events">
        {d.events.map((e) => (
          <li key={e.event}>
            <span className="row-meta">
              {T.fmtTime(e.time)} · {e.actor_display ?? 'unknown'}
            </span>
            <span>{eventText(e, s.vocab)}</span>
            {e.type === 'note' && e.hidden && (
              <span className="row-meta">
                Hidden by {e.hidden.by_display ?? 'an admin'}: {e.hidden.reason}
              </span>
            )}
            {e.type === 'note' && typeof e.data.text === 'string' && <p className="tg-notes">{e.data.text}</p>}
            {e.type === 'note' && t.can_hide && !e.hidden && (
              hiding?.event === e.event ? (
                <span className="render-actions">
                  <input type="text" aria-label="Reason to hide the note" value={hiding.reason} onChange={(x) => setHiding({ ...hiding, reason: x.target.value })} placeholder="Reason" />
                  <button className="link-btn" onClick={() => void hide()} disabled={!hiding.reason.trim()}>
                    Hide note
                  </button>
                  <button className="link-btn" onClick={() => setHiding(null)}>
                    Cancel
                  </button>
                </span>
              ) : (
                <button className="link-btn" onClick={() => setHiding({ event: e.event, reason: '' })}>
                  Hide
                </button>
              )
            )}
          </li>
        ))}
      </ol>
      {d.events_next && (
        <button className="link-btn" onClick={() => void T.olderEvents(t.id).catch((e: unknown) => setErr(T.errText(e)))}>
          Older events
        </button>
      )}
    </>
  )
}

// ---------------------------------------------------------------- in an analysis result

/**
 * "Attach to target": the targets inside the render, and a new target from a region or the render centre. The link
 * is the analysis (kind analysis, with the region) when the result has its id; else the render only.
 */
export function AttachToTarget({ k, mode, analysisId, regionNames }: { k: string; mode: analysis.AnalysisMode; analysisId?: string; regionNames: string[] }) {
  const s = T.useTargets()
  const drawn = regionsLib.useRegions(k)
  // the measured regions with their sky polygons (the editor's boxes of the same names)
  const regions = regionNames.flatMap((n) => drawn.filter((r) => r.name === n).map((r) => ({ name: n, poly: r.poly as Pos[] })))
  const [wcs, setWcs] = useState<SkyboxWcs | null>(null)
  const [open, setOpen] = useState(false)
  const [list, setList] = useState<TargetCompact[] | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [region, setRegion] = useState('')
  const [msg, setMsg] = useState<string | null>(null)
  useEffect(() => {
    if (!open || !T.canWrite(s.mode)) return
    let live = true
    // the render's outline: for the ?poly= search when the API does not know the render, and for its centre
    analysis
      .renderWcs(k, mode)
      .catch(() => null)
      .then((w) => {
        if (!live) return
        setWcs(w)
        return T.inRender(k, w?.corners_display_order ?? null).then((l) => live && setList(l))
      })
      .catch((e: unknown) => live && setErr(T.errText(e)))
    return () => {
      live = false
    }
  }, [open, k, mode, s.mode])
  if (!T.canWrite(s.mode)) return null
  const centre: Pos | null = wcs ? [wcs.crval[0], wcs.crval[1]] : null
  const renderKind = k.startsWith('c') ? 'composite' : 'render'
  const links = (): { kind: string; key: string; region?: string | null }[] => [
    { kind: renderKind, key: k },
    ...(analysisId ? [{ kind: 'analysis', key: analysisId, region: region || null }] : []),
  ]
  const attach = async (id: string) => {
    setErr(null)
    setMsg(null)
    try {
      const r = await Promise.all(links().map((l) => T.addLink(id, l)))
      setMsg(r.every((x) => x === 'exists') ? 'These links were already on the target.' : 'Linked.')
    } catch (e) {
      setErr(T.errText(e))
    }
  }
  const newTarget = () => {
    const r = regions.find((x) => x.name === region)
    const p = r ? r.poly.map(T.normPos) : null
    T.setDraft({ ...(p ? { polygon: p } : { position: centre ? T.normPos(centre) : [0, 0] }), attach: links(), from: r ? `region ${r.name} of ${k}` : `centre of ${k}` })
  }
  if (!open)
    return (
      <span className="render-actions">
        <button
          className="link-btn"
          onClick={() => {
            setList(null)
            setErr(null)
            setMsg(null)
            setOpen(true)
          }}
          disabled={!s.vocab}
        >
          Attach to target
        </button>
      </span>
    )
  return (
    <div className="rg tg-attach">
      <h4>Attach to target</h4>
      {!analysisId && <p className="fine">This result has no analysis id (an older job). The link goes to the render only. Analyze again to link the analysis.</p>}
      {regions.length > 0 && (
        <label className="fine">
          Region{' '}
          <select value={region} onChange={(e) => setRegion(e.target.value)}>
            <option value="">whole render</option>
            {regions.map((r) => (
              <option key={r.name} value={r.name}>
                {r.name}
              </option>
            ))}
          </select>
        </label>
      )}
      {!list && !err && <p className="fine">Loading the targets in this render…</p>}
      {list && !list.length && <p className="fine">No target in this render yet.</p>}
      <ul className="list">
        {list?.map((t) => (
          <li key={t.id} className="tg-link">
            <span>
              {t.name || t.designation} <span className="row-meta">{primaryName(s.vocab, t.primary)}</span>
            </span>
            <span className="render-actions">
              <button className="link-btn" onClick={() => void attach(t.id)}>
                Attach here
              </button>
              <button className="link-btn" onClick={() => T.openTarget(t.id)}>
                Open
              </button>
            </span>
          </li>
        ))}
      </ul>
      {err && <p className="warn">{err}</p>}
      {msg && <p className="fine">{msg}</p>}
      <span className="render-actions">
        <button className="link-btn" onClick={newTarget} disabled={!region && !centre}>
          {region ? `New target from region ${region}` : 'New target at the render centre'}
        </button>
        <button className="link-btn" onClick={() => setOpen(false)}>
          Close
        </button>
      </span>
    </div>
  )
}
