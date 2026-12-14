/**
 * The public candidate list (docs/classifier-design.md 9.2, decision C6): fixed, versioned releases of the automatic
 * ranking, as static files under /data/catalog/candidates/. Read only: nothing here writes. "Make target" goes
 * through the target registry (targets.ts), with the release as the source.
 *
 * releases.json: {releases: [{name, date, status, reason}]}, at most one "current".
 * <release>/index.json: release metadata and one row for each candidate; <release>/img/: 2 PNGs for each row.
 */
import { useSyncExternalStore } from 'react'
import type { Pos } from './targets'

export type ReleaseStatus = 'current' | 'superseded' | 'withdrawn' | 'draft'
export interface Release {
  name: string
  date: string
  status: ReleaseStatus
  reason: string | null
}
export interface CandMarks {
  blend: boolean
  shallow: boolean
  /** null: not computed in this release (never "no"). */
  near_star: boolean | null
  ours_only: boolean
  stsci_only: boolean
  level: 'single' | 'parent' | 'child'
  nearest_star_arcsec: number | null
}
export interface CandLabel {
  source: string
  type: string
  tier: string
  sep_arcsec: number
  id: string
}
export interface Candidate {
  rank: number
  mag_bin: number
  pct_in_bin: number
  ra: number
  dec: number
  skycell: string
  mast_file: string
  mag_ab: number
  radius_px: number
  radius_arcsec: number
  marks: CandMarks
  labels: CandLabel[]
  images: { cutout: string; crop: string; crop_side_px: number }
  version_detail: { object_id: string; detection_version: string }
}
export interface LabelTerms {
  /** For example "ESA/Gaia/DPAC"; shown with the licence. */
  attribution?: string | null
  licence: string
  url: string
  open: string | null
}
export interface CandIndex {
  release: string
  date: string
  notice: string
  /** Known limits of this release, shown with the notice. */
  release_notes?: string[]
  /** Text when near_star is not computed, for example "not computed in this release". */
  near_star?: string | null
  versions: Record<string, string | null>
  skycells: string[]
  program: number
  filter: string
  selection: string
  crop: { side: string; stretch: string; orientation: string }
  credits: { source: string; text: string }[]
  licence: { licence: string; url: string; scope: string }
  label_terms: Record<string, LabelTerms>
  count: number
  candidates: Candidate[]
}

/** The not-reviewed text: always shown, also when the release file has no notice. */
export const NOT_REVIEWED = 'Automatic ranking, not reviewed, not a classification.'
export const COLOR = '#c8f05a'
export const STATUS_TEXT: Record<ReleaseStatus, string> = { current: 'current', superseded: 'superseded', withdrawn: 'withdrawn', draft: 'draft, not published' }
export const MARK_TEXT: Record<string, string> = {
  blend: 'blend',
  shallow: 'shallow data',
  near_star: 'near a star',
  ours_only: 'in our detections only',
  stsci_only: 'in the STScI catalogue only',
}
export const SOURCE_TEXT: Record<string, string> = { gaia: 'Gaia DR4', ned: 'NED', simbad: 'SIMBAD' }

const BASE = new URL(`${import.meta.env.BASE_URL}data/catalog/candidates/`, window.location.href).toString()
const RELEASE_RE = /^cand-[a-z0-9][a-z0-9-]{0,39}$/
const IMG_RE = /^img\/[A-Za-z0-9_.-]{1,80}\.png$/

/** A release file, or null when the path is not a plain release path (the app loads only its own files). */
export function fileUrl(release: string, rel: string): string | null {
  return RELEASE_RE.test(release) && IMG_RE.test(rel) ? `${BASE}${release}/${rel}` : null
}
export const csvUrl = (release: string): string | null => (RELEASE_RE.test(release) ? `${BASE}${release}/candidates.csv` : null)

export interface Snap {
  releases: Release[]
  relState: 'idle' | 'loading' | 'ready' | 'error'
  relErr: string | null
  /** The release on show (null: none; for example no current release). */
  release: string | null
  index: Record<string, { d?: CandIndex; err?: string; loading?: boolean }>
  /** The rank of the open candidate. */
  open: number | null
  shown: boolean
  /** The view of the Targets tab: the registry or the candidate list. */
  view: 'targets' | 'candidates'
}
const SHOWN_KEY = 'skymap.candidates.shown'
let snap: Snap = { releases: [], relState: 'idle', relErr: null, release: null, index: {}, open: null, shown: localStorage.getItem(SHOWN_KEY) !== '0', view: 'targets' }
const subs = new Set<() => void>()
function put(p: Partial<Snap>) {
  snap = { ...snap, ...p }
  for (const f of subs) f()
}
const subscribe = (f: () => void) => {
  subs.add(f)
  return () => void subs.delete(f)
}
export const useCandidates = (): Snap => useSyncExternalStore(subscribe, () => snap)

async function getJson<T>(url: string, cache: RequestCache): Promise<T> {
  const r = await fetch(url, { cache })
  const text = await r.text().catch(() => '')
  // S3 answers 403 through CloudFront for a file that is not there
  if (r.status === 403 || r.status === 404) throw new Error('not published')
  if (!r.ok) throw new Error(`HTTP ${r.status}`)
  try {
    return JSON.parse(text) as T
  } catch {
    throw new Error('not JSON')
  }
}

function cleanReleases(x: unknown): Release[] {
  const list = (x as { releases?: unknown })?.releases
  if (!Array.isArray(list)) throw new Error('releases.json has no release list')
  const ok = (r: Release) => typeof r?.name === 'string' && RELEASE_RE.test(r.name) && ['current', 'superseded', 'withdrawn', 'draft'].includes(r.status)
  return (list as Release[]).filter(ok).map((r) => ({ name: r.name, date: String(r.date ?? ''), status: r.status, reason: typeof r.reason === 'string' ? r.reason : null }))
}

/** Load releases.json; show the current release (none when there is no current one). */
export async function loadReleases(): Promise<void> {
  if (snap.relState === 'loading') return
  put({ relState: 'loading', relErr: null })
  try {
    const releases = cleanReleases(await getJson(`${BASE}releases.json`, 'no-cache'))
    const keep = snap.release && releases.some((r) => r.name === snap.release) ? snap.release : null
    put({ releases, relState: 'ready' })
    selectRelease(keep ?? releases.find((r) => r.status === 'current')?.name ?? null)
  } catch (e) {
    put({ relState: 'error', relErr: e instanceof Error && e.message === 'not published' ? 'No candidate list is published yet.' : `The release list did not load: ${e instanceof Error ? e.message : String(e)}` })
  }
}

export function selectRelease(name: string | null) {
  put({ release: name, open: null })
  if (name && !snap.index[name]?.d && !snap.index[name]?.loading) void loadIndex(name)
}

async function loadIndex(name: string) {
  const setIdx = (v: Snap['index'][string]) => put({ index: { ...snap.index, [name]: v } })
  if (!RELEASE_RE.test(name)) return setIdx({ err: 'Not a release name.' })
  setIdx({ loading: true })
  try {
    // release files never change (immutable): the browser cache is right
    const d = await getJson<CandIndex>(`${BASE}${name}/index.json`, 'default')
    if (!Array.isArray(d?.candidates)) throw new Error('index.json has no candidate list')
    d.candidates = d.candidates.filter((c) => Number.isFinite(c?.ra) && Number.isFinite(c?.dec) && Number.isFinite(c?.rank)).sort((a, b) => a.rank - b.rank)
    setIdx({ d })
  } catch (e) {
    setIdx({ err: `The release ${name} did not load: ${e instanceof Error ? e.message : String(e)}` })
  }
}

export function openCandidate(rank: number | null) {
  put({ open: rank, ...(rank != null ? { view: 'candidates' as const } : {}) })
}
export function setView(view: Snap['view']) {
  if (view !== snap.view) put({ view })
}
export function setShown(shown: boolean) {
  localStorage.setItem(SHOWN_KEY, shown ? '1' : '0')
  put({ shown })
}
export const current = (s: Snap): CandIndex | null => (s.release ? (s.index[s.release]?.d ?? null) : null)
export const releaseOf = (s: Snap): Release | null => s.releases.find((r) => r.name === s.release) ?? null

/** The markers on the map: the rows of the release on show, when the layer is on. */
export function mapItems(s: Snap): { release: string; rank: number; position: Pos; label: string }[] {
  const d = current(s)
  if (!s.shown || !d) return []
  return d.candidates.map((c) => ({ release: d.release, rank: c.rank, position: [c.ra, c.dec] as Pos, label: `#${c.rank}` }))
}

/** The registry source of a target made from a candidate (exact keys; backend targets.py). */
export const targetSource = (release: string, c: Candidate) => ({ kind: 'candidate' as const, release, ra: c.ra, dec: c.dec, skycell: c.skycell, mast_file: c.mast_file })
