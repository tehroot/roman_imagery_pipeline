// Target registry, phase T1 (docs/targets-design.md sections 10 and 13): members' targets on the sky map.
//
// Local API: /targets... through the dev proxy (the proxy adds the API token; the local API writes as its owner).
// Site: /api/targets... with the member's access token. One handler serves both, so the answers are the same.
// Signed-out visitors (mode 'public', phase T1b): read only, from the snapshot that the site publishes every 5 minutes
// under /data/catalog/targets/ (index.json = the signed-out ?visible=1 answer, t/<id>.json = the signed-out
// GET /targets/{id} answer). The API's vocabulary route is for members only, so public mode uses the vocabulary file
// of the server, bundled into the app at build time.
//
// The state is outside React (as src/fits.ts and src/analysis.ts): one snapshot object, replaced on each change.

import { useSyncExternalStore } from 'react'
import * as auth from './auth'
import * as skybox from './skybox'
// the server's vocabulary file (the same file that GET /targets/vocab answers from), for public mode
import vocabRaw from '../../../src/roman_pipeline/cloud/targets_vocab.json?raw'

export type TargetsMode = 'local' | 'member' | 'public'
/** Local API and members write; public mode only reads the snapshot. */
export const canWrite = (m: TargetsMode | null): m is 'local' | 'member' => m === 'local' || m === 'member'
export type Group = 'extragalactic' | 'galactic' | 'artefact'
export type Pos = [number, number]

export interface VocabPrimary {
  code: string
  name: string
  group: Group
  simbad?: string | null
  deprecated: boolean
}
export interface VocabFeature {
  code: string
  name: string
  family: string
  group: Group | null
  only_with_primary: string[] | null
  definition?: string
  source?: string | null
  deprecated: boolean
}
export interface Vocab {
  version: string
  approved: boolean
  primary: VocabPrimary[]
  features: VocabFeature[]
  max_features: number
  confidence: { code: string; guidance: string }[]
  lens_grades: { codes: string[]; names: Record<string, string>; only_with_primary: string[] }
  statuses: string[]
  close_reasons: string[]
  limits: Record<string, number>
}

/** A list item (GET /targets?visible=1 and the searches). */
export interface TargetCompact {
  id: string
  designation: string
  name: string
  position: Pos
  polygon: Pos[] | null
  primary: string
  features: string[]
  confidence: string
  status: string
  updated: number
  owner_display: string | null
  lens_grade: string | null
  mine: boolean
  can_edit: boolean
}
export interface TargetMeta extends TargetCompact {
  source?: string
  close_reason: string | null
  duplicate_of: string | null
  components: { name: string; position: Pos }[]
  tags: string[]
  notes: string
  created: number
  version: number
  can_note: boolean
  can_link: boolean
  can_hide: boolean
  can_close: boolean
}
export interface TargetEvent {
  event: string
  time: number
  actor_display: string | null
  type: string
  data: Record<string, unknown>
  ref?: string
  hidden?: { reason: string; at: number; by_display: string | null }
}
export interface Footprint {
  ra: number
  dec: number
  width: number
  height: number
  pa: number
  corners: Pos[]
}
export interface TargetLink {
  kind: string
  key: string
  where: string[]
  footprint: Footprint | null
  filters: string[] | null
  programs: string[] | null
  region: string | null
  created: number
  auto: boolean
  removed: boolean
  added_by_display: string | null
  thumb_url: string | null
  full_url: string | null
  can_remove: boolean
  /** Analysis links only: a summary of the result (made on the C240; T3). */
  numbers?: LinkNumbers | null
}
/** One band of an analysis (MJy/sr; mu and depths in AB mag, per arcsec² for surface brightness). */
export interface BandNumbers {
  sky_median?: number | null
  sky_mu?: number | null
  pixel_rms?: number | null
  point_5sigma?: number | null
  sb_1sigma_1arcsec?: number | null
  sb_1sigma_10arcsec?: number | null
  sources?: number | null
}
/** One region in one band; the values are there only for status "ok". */
export interface RegionNumbers {
  name: string
  band: string
  status: string
  npix?: number | null
  excess?: number | null
  error?: number | null
  snr?: number | null
  mu?: number | null
  background_systematic?: number | null
  control?: string | null
  minus_control?: { value: number | null; error: number | null; snr: number | null } | null
}
export interface LinkNumbers {
  analysis_version?: string | null
  units?: string
  bands?: Record<string, BandNumbers>
  regions?: RegionNumbers[]
}
export interface TargetCheck {
  service: string
  mirror: string | null
  query: { ra: number; dec: number; radius_arcsec: number } | null
  status: 'match' | 'no_match' | 'failed'
  rows: unknown[] | null
  error: string | null
  note: string | null
  manual: boolean
  time: number
  by_display: string | null
}
/** The licence lines of the public snapshot files. */
export interface PublicInfo {
  licence: string
  licence_url: string
  attribution: string
  notice: string
}
export interface TargetDetail extends Partial<PublicInfo> {
  target: TargetMeta
  links: TargetLink[]
  checks: TargetCheck[]
  events: TargetEvent[]
  events_next: string | null
}
export interface Me {
  contributor_id: string | null
  licence: string | null
  accepted_at: number | null
}

/** The fields of a new target or of a change (POST /targets, PATCH /targets/{id}). */
export interface TargetInput {
  name?: string
  position?: Pos
  polygon?: Pos[]
  primary?: string
  features?: string[]
  confidence?: string
  lens_grade?: string | null
  tags?: string[]
  notes?: string
  status?: string
  close_reason?: string | null
  duplicate_of?: string | null
  source?: CandidateSource
}

export const LICENCE = 'CC-BY-4.0'

export class TargetApiError extends Error {
  readonly status: number
  readonly code?: string
  readonly field?: string
  readonly current?: TargetMeta
  constructor(message: string, status: number, code?: string, field?: string, current?: TargetMeta) {
    super(message)
    this.status = status
    this.code = code
    this.field = field
    this.current = current
  }
}

// ---- API calls

const send = (mode: 'local' | 'member', path: string, init: RequestInit = {}, signal?: AbortSignal): Promise<Response> =>
  mode === 'local' ? fetch(`${skybox.SKYBOX_URL}/targets${path}`, { ...init, signal }) : auth.cloudFetch(`targets${path}`, init, signal)

async function call<T>(mode: 'local' | 'member', path: string, init: RequestInit = {}, signal?: AbortSignal): Promise<T> {
  const r = await send(mode, path, init, signal)
  const text = await r.text().catch(() => '')
  let body: (T & { error?: string; code?: string; field?: string; current?: TargetMeta }) | null = null
  try {
    body = text ? JSON.parse(text) : ({} as T)
  } catch {
    body = null
  }
  if (r.ok && body) return body
  throw apiError(mode, r, text, body)
}
function apiError(mode: 'local' | 'member', r: Response, text: string, body: { error?: string; code?: string; field?: string; current?: TargetMeta } | null): TargetApiError {
  const t = text.trim()
  // JSON from the API, or plain text from CloudFront's WAF (region, rate limit), or a proxy error page
  const msg = body?.error ?? (t && t.length < 200 && !t.startsWith('<') ? t : mode === 'local' ? skybox.apiError('/targets', r.status) : `/api/targets: HTTP ${r.status}`)
  return new TargetApiError(msg, r.status, body?.code, body?.field, body?.current)
}

// ---- downloads (T3: dossier and table export; members and the local API)

const SAFE_NAME = /^[A-Za-z0-9][A-Za-z0-9_.+-]{0,150}$/
function saveAs(href: string, name: string) {
  const a = document.createElement('a')
  a.href = href
  a.download = name
  a.rel = 'noopener'
  document.body.append(a)
  a.click()
  a.remove()
}
/** A GET that answers the file itself (Content-Disposition attachment): save it under the server's name. */
async function download(mode: 'local' | 'member', path: string, fallback: string): Promise<void> {
  const r = await send(mode, path)
  if (!r.ok) {
    const text = await r.text().catch(() => '')
    let body = null
    try {
      body = JSON.parse(text)
    } catch {
      /* not JSON */
    }
    throw apiError(mode, r, text, body)
  }
  const m = /filename="?([^";]+)"?/i.exec(r.headers.get('content-disposition') ?? '')
  const url = URL.createObjectURL(await r.blob())
  saveAs(url, m && SAFE_NAME.test(m[1]) ? m[1] : fallback)
  setTimeout(() => URL.revokeObjectURL(url), 60_000)
}

/** The dossier of one target (public view; hidden-note text is never in it). */
export async function downloadDossier(id: string, fmt: 'html' | 'json'): Promise<void> {
  const mode = snap.mode
  if (!canWrite(mode)) throw new TargetApiError('Sign in as a member to download a dossier.', 401)
  if (!/^[0-9a-z]{1,64}$/i.test(id)) throw new TargetApiError('not found', 404)
  if (mode === 'local') return download('local', `/${id}/dossier.${fmt}`, `${id}.${fmt}`)
  // the site writes the file to S3 (attachment) and answers its address
  const out = await call<{ url: string; filename: string; bytes: number }>('member', `/${id}/dossier.${fmt}`)
  const href = out.url?.startsWith('/data/catalog/targets/dossier/') ? linkImage('member', out.url) : null
  if (!href) throw new TargetApiError('The dossier answer has an unexpected address.', 502)
  saveAs(href, SAFE_NAME.test(out.filename ?? '') ? out.filename : `${id}.${fmt}`)
}

/** All targets as a table, current (the snapshot files can be about 6 minutes old). */
export function downloadTable(fmt: 'csv' | 'votable'): Promise<void> {
  const mode = snap.mode
  if (!canWrite(mode)) return Promise.reject(new TargetApiError('Sign in as a member to export the current table.', 401))
  return download(mode, `/export?format=${fmt}`, fmt === 'csv' ? 'targets.csv' : 'targets.vot')
}
const json = (method: string, body: unknown): RequestInit => ({ method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })

// ---- the public snapshot (read only)

const SNAPSHOT_BASE = new URL(`${import.meta.env.BASE_URL}data/catalog/targets/`, window.location.href).toString()
export const SNAPSHOT_CSV = SNAPSHOT_BASE + 'targets.csv'
export const SNAPSHOT_VOT = SNAPSHOT_BASE + 'targets.vot'

async function snapshot<T>(file: string, signal?: AbortSignal): Promise<T> {
  // no-cache: revalidate (the files change every 5 minutes; CloudFront keeps them 60 s)
  const r = await fetch(SNAPSHOT_BASE + file, { cache: 'no-cache', signal })
  const text = await r.text().catch(() => '')
  if (r.ok) {
    try {
      return JSON.parse(text) as T
    } catch {
      /* an HTML page or a proxy error */
    }
  }
  // S3 answers 403 (through CloudFront) or 404 for a file that is not there
  throw new TargetApiError(r.ok ? `/data/catalog/targets/${file}: not JSON` : `/data/catalog/targets/${file}: HTTP ${r.status}`, r.ok ? 502 : r.status === 403 ? 404 : r.status)
}

/**
 * A link's image (thumb_url, full_url) as the browser loads it. Site: a path under the app's own address
 * (/data/catalog/targets/thumbs/..., /data/skybox/...). Local API: its /files/... through the proxy. Other
 * addresses are not loaded.
 */
export function linkImage(mode: TargetsMode | null, u: string | null): string | null {
  if (!u || !mode) return null
  if (mode === 'local') return u.startsWith('/') ? skybox.apiUrl(u) : null
  if (/^https:\/\//i.test(u)) return new URL(u).origin === window.location.origin ? u : null
  return u.startsWith('/') ? new URL(u.slice(1), new URL(import.meta.env.BASE_URL, window.location.href)).toString() : null
}

let bundledVocab: Vocab | null = null
function publicVocab(): Vocab {
  // the API adds the server limits to its answer; the file has none (public mode has no forms)
  bundledVocab ??= { ...(JSON.parse(vocabRaw) as Omit<Vocab, 'limits'>), limits: {} }
  return bundledVocab
}

// ---- the store

export interface DetailState {
  d?: TargetDetail
  loading?: boolean
  err?: string
}
export interface Draft {
  position?: Pos
  polygon?: Pos[]
  /** Links to add after the target is made (from an analysis result). */
  attach?: { kind: string; key: string; region?: string | null }[]
  /** Where the draft came from, for the form's title. */
  from?: string
  /** The registry source of a target made from a candidate release (classifier design 9.2). */
  source?: CandidateSource
}
export interface CandidateSource {
  kind: 'candidate'
  release: string
  ra: number
  dec: number
  skycell: string
  mast_file: string
}
export interface Filter {
  groups: Group[]
  statuses: string[]
  owner: 'all' | 'mine'
  primary: string
}
export interface Snap {
  mode: TargetsMode | null
  vocab: Vocab | null
  vocabErr: string | null
  list: TargetCompact[]
  listState: 'idle' | 'loading' | 'done' | 'error'
  listErr: string | null
  me: Me | null
  meErr: string | null
  details: Record<string, DetailState>
  open: string | null
  markTool: boolean
  /** Why the last mark on the map was not taken. */
  markErr: string | null
  draft: Draft | null
  shown: boolean
  filter: Filter
  /** Public mode: the licence lines and the time of the snapshot. */
  info: (PublicInfo & { generated: number }) | null
}

const FILTER_KEY = 'skymap.targets.filter'
const SHOWN_KEY = 'skymap.targets.shown'
function savedFilter(): Filter {
  const all: Filter = { groups: ['extragalactic', 'galactic', 'artefact'], statuses: ['new', 'in_analysis', 'documented'], owner: 'all', primary: '' }
  try {
    const f = JSON.parse(localStorage.getItem(FILTER_KEY) ?? 'null') as Partial<Filter> | null
    return f ? { ...all, ...f } : all
  } catch {
    return all
  }
}

let snap: Snap = {
  mode: null,
  vocab: null,
  vocabErr: null,
  list: [],
  listState: 'idle',
  listErr: null,
  me: null,
  meErr: null,
  details: {},
  open: null,
  markTool: false,
  markErr: null,
  draft: null,
  shown: localStorage.getItem(SHOWN_KEY) !== '0',
  filter: savedFilter(),
  info: null,
}
const subs = new Set<() => void>()
function put(p: Partial<Snap>) {
  snap = { ...snap, ...p }
  for (const f of subs) f()
}
const subscribe = (f: () => void) => {
  subs.add(f)
  return () => void subs.delete(f)
}
export const useTargets = (): Snap => useSyncExternalStore(subscribe, () => snap)
export const getTargets = (): Snap => snap

const putDetail = (id: string, v: DetailState) => put({ details: { ...snap.details, [id]: v } })

const COMPACT_KEYS = ['id', 'designation', 'name', 'position', 'polygon', 'primary', 'features', 'confidence', 'status', 'updated', 'owner_display', 'lens_grade', 'mine', 'can_edit'] as const
const compactOf = (m: TargetMeta): TargetCompact => Object.fromEntries(COMPACT_KEYS.map((k) => [k, m[k]])) as unknown as TargetCompact
/** Put a target into the list (newest change first). The list GSI lags about 1 s, so the app adds its own writes. */
function upsert(m: TargetMeta) {
  const c = compactOf(m)
  put({ list: [c, ...snap.list.filter((t) => t.id !== c.id)] })
}

let loadSeq = 0
/** Set the API to use (null: signed out, no targets). A change loads the vocabulary, the list and the licence state. */
export function setMode(mode: TargetsMode | null) {
  if (mode === snap.mode) return
  loadSeq++
  put({ mode, vocab: null, vocabErr: null, list: [], listState: 'idle', listErr: null, me: null, meErr: null, details: {}, open: null, markTool: false, draft: null, info: null })
  if (mode) void reload()
}

export async function reload() {
  const mode = snap.mode
  if (!mode) return
  const seq = ++loadSeq
  put({ listState: 'loading', listErr: null })
  if (mode === 'public') {
    try {
      put({ vocab: publicVocab(), vocabErr: null })
    } catch (e) {
      put({ vocabErr: `The target categories did not load: ${errText(e)}` })
    }
    try {
      const idx = await snapshot<{ targets: TargetCompact[]; generated: number } & PublicInfo>('index.json')
      if (seq !== loadSeq) return
      const { targets, generated, licence, licence_url, attribution, notice } = idx
      put({ list: targets, listState: 'done', info: { generated, licence, licence_url, attribution, notice } })
    } catch (e) {
      if (seq === loadSeq) put({ listState: 'error', listErr: errText(e) })
    }
    return
  }
  call<Vocab>(mode, '/vocab')
    .then((v) => seq === loadSeq && put({ vocab: v, vocabErr: null }))
    .catch((e: unknown) => seq === loadSeq && put({ vocabErr: e instanceof TargetApiError && e.code === 'vocab_pending' ? 'The target categories are waiting for approval.' : errText(e) }))
  call<Me>(mode, '/me')
    .then((m) => seq === loadSeq && put({ me: m, meErr: null }))
    .catch((e: unknown) => seq === loadSeq && put({ meErr: errText(e) }))
  try {
    const out: TargetCompact[] = []
    let cursor: string | null = null
    do {
      const q: string = `?visible=1&limit=1000${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''}`
      const page: { targets: TargetCompact[]; next: string | null } = await call(mode, q)
      out.push(...page.targets)
      cursor = page.next
    } while (cursor && seq === loadSeq)
    if (seq !== loadSeq) return
    // writes of this tab that the list does not show yet (GSI lag) stay in
    const have = new Set(out.map((t) => t.id))
    const recent = snap.list.filter((t) => !have.has(t.id) && Date.now() / 1000 - t.updated < 30)
    put({ list: [...recent, ...out], listState: 'done' })
  } catch (e) {
    if (seq === loadSeq) put({ listState: 'error', listErr: errText(e) })
  }
}

export function errText(e: unknown): string {
  if (e instanceof auth.AuthError && e.status === 401) return 'Sign in again, then try again.'
  if (e instanceof TargetApiError) {
    if (e.code === 'licence_required') return 'Accept the licence first.'
    if (e.status === 429) return e.message || 'Too many changes in a short time. Wait a minute, then try again.'
    if (e.status === 503) return `The target registry does not answer: ${e.message}`
  }
  return e instanceof Error ? e.message : String(e)
}

/** A refused write because the licence is not accepted: the licence form shows again. */
function licenceCheck(e: unknown) {
  if (e instanceof TargetApiError && e.code === 'licence_required') put({ me: { contributor_id: snap.me?.contributor_id ?? null, licence: null, accepted_at: null } })
}

export async function acceptLicence(): Promise<void> {
  const mode = snap.mode
  if (!canWrite(mode)) return
  put({ me: await call<Me>(mode, '/me', json('PUT', { licence: LICENCE })), meErr: null })
}

export function setFilter(f: Partial<Filter>) {
  const filter = { ...snap.filter, ...f }
  localStorage.setItem(FILTER_KEY, JSON.stringify(filter))
  put({ filter })
}
export function setShown(shown: boolean) {
  localStorage.setItem(SHOWN_KEY, shown ? '1' : '0')
  put({ shown })
}
export const setMarkTool = (on: boolean) => put({ markTool: on, markErr: null, ...(on ? { open: null } : {}) })
/** A finished mark on the map: a point or a box polygon (normalised), or null and the reason. */
export function marked(m: { position?: Pos; polygon?: Pos[] } | null, why?: string) {
  if (!m) return put({ markErr: why ?? 'The mark was not taken.' })
  setDraft(m.polygon ? { polygon: m.polygon.map(normPos), from: 'marked on the map' } : { position: normPos(m.position!), from: 'marked on the map' })
}
export const setDraft = (d: Draft | null) => put({ draft: d, markTool: false, ...(d ? { open: null } : {}) })

// ---- one target

export function openTarget(id: string | null) {
  put({ open: id, ...(id ? { draft: null, markTool: false } : {}) })
  if (id && !snap.details[id]?.d) void loadDetail(id)
}

export async function loadDetail(id: string) {
  const mode = snap.mode
  if (!mode) return
  putDetail(id, { ...snap.details[id], loading: true, err: undefined })
  try {
    if (mode === 'public' && !/^[0-9a-z]{1,64}$/i.test(id)) throw new TargetApiError('not found', 404)
    const d = mode === 'public' ? await snapshot<TargetDetail>(`t/${id}.json`) : await call<TargetDetail>(mode, `/${encodeURIComponent(id)}`)
    putDetail(id, { d })
    upsert(d.target)
  } catch (e) {
    const gone = e instanceof TargetApiError && e.status === 404
    putDetail(id, { ...snap.details[id], loading: false, err: gone ? (mode === 'public' ? 'This target is not in the public list. A new target shows within about 6 minutes.' : 'This target does not exist.') : errText(e) })
  }
}

export async function olderEvents(id: string) {
  const mode = snap.mode
  const d = snap.details[id]?.d
  if (!canWrite(mode) || !d?.events_next) return
  const r = await call<{ events: TargetEvent[]; next: string | null }>(mode, `/${encodeURIComponent(id)}/events?cursor=${encodeURIComponent(d.events_next)}`)
  const cur = snap.details[id]?.d ?? d
  putDetail(id, { d: { ...cur, events: [...cur.events, ...r.events], events_next: r.next } })
}

function writeMode(): 'local' | 'member' {
  if (!canWrite(snap.mode)) throw new Error('Sign in first.')
  return snap.mode
}

/** POST /targets, then the links of the draft. Returns the new target's id. */
export async function create(body: TargetInput, attach?: Draft['attach']): Promise<{ id: string; linkErr?: string }> {
  const mode = writeMode()
  let m: TargetMeta
  try {
    m = await call<TargetMeta>(mode, '', json('POST', body))
  } catch (e) {
    licenceCheck(e)
    throw e
  }
  upsert(m)
  let linkErr: string | undefined
  for (const l of attach ?? []) {
    try {
      await call(mode, `/${m.id}/links`, json('POST', l))
    } catch (e) {
      if (!(e instanceof TargetApiError && e.status === 409)) linkErr = errText(e)
    }
  }
  put({ draft: null })
  openTarget(m.id)
  if (snap.details[m.id]?.d) void loadDetail(m.id)
  return { id: m.id, linkErr }
}

/**
 * PATCH /targets/{id} with the version on show. A stale version (409): the current values replace the ones on show,
 * and the error says so; the person then makes the change again.
 */
export async function patch(id: string, body: TargetInput): Promise<void> {
  const mode = writeMode()
  const d = snap.details[id]?.d
  if (!d) throw new Error('The target is not loaded.')
  try {
    const r = await call<{ target: TargetMeta; events: TargetEvent[] }>(mode, `/${encodeURIComponent(id)}`, json('PATCH', { version: d.target.version, ...body }))
    const cur = snap.details[id]?.d ?? d
    putDetail(id, { d: { ...cur, target: r.target, events: [...[...r.events].reverse(), ...cur.events] } })
    upsert(r.target)
  } catch (e) {
    licenceCheck(e)
    if (e instanceof TargetApiError && e.status === 409 && e.current) {
      const cur = snap.details[id]?.d ?? d
      putDetail(id, { d: { ...cur, target: e.current } })
      upsert(e.current)
      void loadDetail(id)
      throw new Error('Someone changed this target first. The current values are now on show. Make your change again.')
    }
    throw e
  }
}

export async function addNote(id: string, text: string): Promise<void> {
  const mode = writeMode()
  try {
    const ev = await call<TargetEvent>(mode, `/${encodeURIComponent(id)}/notes`, json('POST', { text }))
    const cur = snap.details[id]?.d
    if (cur) putDetail(id, { d: { ...cur, events: [ev, ...cur.events] } })
  } catch (e) {
    licenceCheck(e)
    throw e
  }
}

export async function hideNote(id: string, event: string, reason: string): Promise<void> {
  const mode = writeMode()
  await call(mode, `/${encodeURIComponent(id)}/notes/${encodeURIComponent(event)}/hide`, json('POST', { reason }))
  await loadDetail(id)
}

/** POST /targets/{id}/links. An existing link (409) is no error here. */
export async function addLink(id: string, link: { kind: string; key: string; region?: string | null }): Promise<'added' | 'exists'> {
  const mode = writeMode()
  try {
    await call(mode, `/${encodeURIComponent(id)}/links`, json('POST', link))
  } catch (e) {
    licenceCheck(e)
    if (e instanceof TargetApiError && e.status === 409) return 'exists'
    throw e
  }
  if (snap.details[id]) await loadDetail(id)
  return 'added'
}

/** DELETE /targets/{id}/links/{kind}/{key}. An analysis key keeps its "/" (the APIs take the rest of the path). */
export async function removeLink(id: string, kind: string, key: string): Promise<void> {
  const mode = writeMode()
  await call(mode, `/${encodeURIComponent(id)}/links/${encodeURIComponent(kind)}/${key.split('/').map(encodeURIComponent).join('/')}`, { method: 'DELETE' })
  await loadDetail(id)
}

export async function addCheck(id: string, body: { service: string; mirror?: string; status: string; query: { ra: number; dec: number; radius_arcsec: number }; note?: string }): Promise<void> {
  const mode = writeMode()
  try {
    await call(mode, `/${encodeURIComponent(id)}/checks`, json('POST', body))
  } catch (e) {
    licenceCheck(e)
    throw e
  }
  await loadDetail(id)
}

/**
 * The targets inside a render: GET ?render=key. The cloud API knows only renders in S3; for another render (404),
 * the render's corners go as ?poly=.
 */
export async function inRender(key: string, corners?: Pos[] | null): Promise<TargetCompact[]> {
  const mode = writeMode()
  try {
    return (await call<{ targets: TargetCompact[] }>(mode, `?render=${encodeURIComponent(key)}`)).targets
  } catch (e) {
    if (!(e instanceof TargetApiError && e.status === 404 && corners?.length)) throw e
    const poly = corners.map(([ra, dec]) => `${(((ra % 360) + 360) % 360).toFixed(7)},${dec.toFixed(7)}`).join(',')
    return (await call<{ targets: TargetCompact[] }>(mode, `?poly=${poly}`)).targets
  }
}

// ---- vocabulary helpers

export const primaryOf = (v: Vocab | null, code: string) => v?.primary.find((p) => p.code === code)
export const featureOf = (v: Vocab | null, code: string) => v?.features.find((f) => f.code === code)
export const groupOf = (v: Vocab | null, code: string): Group => primaryOf(v, code)?.group ?? (code === 'err' ? 'artefact' : 'extragalactic')
/** The features that go with a primary class (art_* only with err), without deprecated ones. */
export const featuresFor = (v: Vocab | null, primary: string) => (v?.features ?? []).filter((f) => !f.deprecated && (!f.only_with_primary || f.only_with_primary.includes(primary)))
export const hasLensGrade = (v: Vocab | null, primary: string) => !!v?.lens_grades.only_with_primary.includes(primary)

export const GROUP_TEXT: Record<Group, string> = { extragalactic: 'Extragalactic', galactic: 'Galactic', artefact: 'Artefact' }
/**
 * Map colours by group (validated with the dataviz palette script on the grey and the black sky: object groups pass all
 * checks). The artefact grey is neutral on purpose; each group also has its own marker shape and a text label.
 */
export const GROUP_COLOR: Record<Group, string> = { extragalactic: '#f2685f', galactic: '#9d8cf5', artefact: '#8f9bb0' }
export const GROUP_SHAPE: Record<Group, string> = { extragalactic: 'circle', galactic: 'rhomb', artefact: 'cross' }
export const STATUS_TEXT: Record<string, string> = { new: 'New', in_analysis: 'In analysis', documented: 'Documented', closed: 'Closed' }
export const CLOSE_TEXT: Record<string, string> = {
  known_object: 'Known object',
  artefact: 'Artefact',
  not_of_interest: 'Not of interest',
  published: 'Published',
  duplicate: 'Duplicate of another target',
}

/** The targets for the map with the filter applied (an empty list when the layer is off). */
export function mapItems(s: Snap): TargetCompact[] {
  if (!s.shown) return []
  const f = s.filter
  return s.list.filter((t) => f.groups.includes(groupOf(s.vocab, t.primary)) && f.statuses.includes(t.status) && (f.owner === 'all' || !canWrite(s.mode) || t.mine) && (!f.primary || t.primary === f.primary))
}

// ---- geometry: the checks of docs/targets-design.md 10.3 (port of src/roman_pipeline/cloud/skygeom.py)

const R = Math.PI / 180
export const MAX_VERTICES = 64
export const MAX_TARGET_RADIUS_DEG = 0.5
export const MIN_AREA_ARCSEC2 = 1

const unit = (ra: number, dec: number): [number, number, number] => [Math.cos(dec * R) * Math.cos(ra * R), Math.cos(dec * R) * Math.sin(ra * R), Math.sin(dec * R)]
export function separation(ra1: number, dec1: number, ra2: number, dec2: number): number {
  const a = unit(ra1, dec1)
  const b = unit(ra2, dec2)
  const c = [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
  return Math.atan2(Math.hypot(c[0], c[1], c[2]), a[0] * b[0] + a[1] * b[1] + a[2] * b[2]) / R
}
export function centre(pts: Pos[]): Pos | null {
  let [x, y, z] = [0, 0, 0]
  for (const [ra, dec] of pts) {
    const u = unit(ra, dec)
    x += u[0]
    y += u[1]
    z += u[2]
  }
  const n = Math.hypot(x, y, z)
  if (n === 0) return null
  return [(((Math.atan2(y, x) / R) % 360) + 360) % 360, Math.asin(Math.max(-1, Math.min(1, z / n))) / R]
}
function project(ra: number, dec: number, ra0: number, dec0: number): Pos | null {
  const [a, d, a0, d0] = [ra * R, dec * R, ra0 * R, dec0 * R]
  const cosc = Math.sin(d0) * Math.sin(d) + Math.cos(d0) * Math.cos(d) * Math.cos(a - a0)
  if (cosc <= 1e-9) return null
  return [(Math.cos(d) * Math.sin(a - a0)) / cosc / R, ((Math.cos(d0) * Math.sin(d) - Math.sin(d0) * Math.cos(d) * Math.cos(a - a0)) / cosc) / R]
}
const orient = (a: Pos, b: Pos, c: Pos) => {
  const v = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
  return Math.abs(v) < 1e-15 ? 0 : v > 0 ? 1 : -1
}
const onSegment = (a: Pos, b: Pos, p: Pos) =>
  Math.min(a[0], b[0]) - 1e-15 <= p[0] && p[0] <= Math.max(a[0], b[0]) + 1e-15 && Math.min(a[1], b[1]) - 1e-15 <= p[1] && p[1] <= Math.max(a[1], b[1]) + 1e-15
function segmentsIntersect(p1: Pos, p2: Pos, p3: Pos, p4: Pos) {
  const [o1, o2, o3, o4] = [orient(p1, p2, p3), orient(p1, p2, p4), orient(p3, p4, p1), orient(p3, p4, p2)]
  if (o1 !== o2 && o3 !== o4) return true
  return (o1 === 0 && onSegment(p1, p2, p3)) || (o2 === 0 && onSegment(p1, p2, p4)) || (o3 === 0 && onSegment(p3, p4, p1)) || (o4 === 0 && onSegment(p3, p4, p2))
}
function isSimple(pts: Pos[]) {
  const n = pts.length
  for (let i = 0; i < n; i++) {
    const [a, b] = [pts[i], pts[(i + 1) % n]]
    if (a[0] === b[0] && a[1] === b[1]) return false
    for (let j = i + 1; j < n; j++) {
      const [c, d] = [pts[j], pts[(j + 1) % n]]
      if (j === i + 1 || (i === 0 && j === n - 1)) {
        // neighbours share one vertex; they must not overlap along a line
        const shared = j === i + 1 ? b : a
        const oi = j === i + 1 ? a : b
        const oj = j === i + 1 ? d : c
        if (orient(oi, shared, oj) === 0 && (oj[0] - shared[0]) * (oi[0] - shared[0]) + (oj[1] - shared[1]) * (oi[1] - shared[1]) > 0) return false
        continue
      }
      if (segmentsIntersect(a, b, c, d)) return false
    }
  }
  return true
}

/** The server's polygon checks. Returns null when the polygon passes, or the rule that failed. */
export function polygonProblem(poly: Pos[]): string | null {
  if (poly.length < 3 || poly.length > MAX_VERTICES) return `A polygon has 3 to ${MAX_VERTICES} vertices.`
  const pts = poly.map(([ra, dec]) => [Math.round(ra * 1e7) / 1e7, Math.round(dec * 1e7) / 1e7] as Pos)
  if (pts.some(([ra, dec]) => !Number.isFinite(ra) || !Number.isFinite(dec) || ra < 0 || ra >= 360 || dec < -90 || dec > 90)) return 'Each vertex needs 0 ≤ RA < 360 and −90 ≤ Dec ≤ 90 degrees.'
  const c = centre(pts)
  if (!c) return 'The vertices have no defined centre.'
  const radius = Math.max(...pts.map(([ra, dec]) => separation(c[0], c[1], ra, dec)))
  if (radius > MAX_TARGET_RADIUS_DEG) return `The polygon must fit in ${MAX_TARGET_RADIUS_DEG}° from its centre (now ${radius.toFixed(3)}°). Draw a smaller box.`
  const plane = pts.map(([ra, dec]) => project(ra, dec, c[0], c[1]))
  if (plane.some((p) => !p)) return 'A vertex is 90° or more from the centre.'
  if (!isSimple(plane as Pos[])) return 'The polygon crosses itself.'
  const n = plane.length
  let area = 0
  for (let i = 0; i < n; i++) area += plane[i]![0] * plane[(i + 1) % n]![1] - plane[(i + 1) % n]![0] * plane[i]![1]
  if ((Math.abs(area) / 2) * 3600 ** 2 < MIN_AREA_ARCSEC2) return `The polygon area is below ${MIN_AREA_ARCSEC2} square arcsec.`
  return null
}

/** RA in [0, 360) and Dec in [-90, 90] (Aladin can give RA below 0 or from 360). */
export const normPos = ([ra, dec]: Pos): Pos => [(((ra % 360) + 360) % 360) % 360, Math.max(-90, Math.min(90, dec))]

// ---- text helpers

export const fmtTime = (t: number) => new Date(t * 1000).toISOString().slice(0, 16).replace('T', ' ') + ' UTC'
export function sexagesimal([ra, dec]: Pos): string {
  const h = ra / 15
  const hh = Math.floor(h)
  const mm = Math.floor((h - hh) * 60)
  const ss = ((h - hh) * 60 - mm) * 60
  const s = dec < 0 ? '−' : '+'
  const d = Math.abs(dec)
  const dd = Math.floor(d)
  const dm = Math.floor((d - dd) * 60)
  const ds = ((d - dd) * 60 - dm) * 60
  const p2 = (n: number) => String(n).padStart(2, '0')
  return `${p2(hh)}ʰ${p2(mm)}ᵐ${ss.toFixed(2).padStart(5, '0')}ˢ ${s}${p2(dd)}°${p2(dm)}′${ds.toFixed(1).padStart(4, '0')}″`
}
