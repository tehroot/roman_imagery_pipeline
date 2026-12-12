// Analysis of a render (phase 1, docs/analysis-design.md): background, noise from empty apertures, depth, a source
// catalogue and a surface-brightness (SB) map of the render's science FITS. Members only on the site; the local API
// for the pipeline server. The numbers come with their method texts; the app shows numbers, never a verdict.
//
// Local API: POST /renders/{key}/analyze -> a job (GET /jobs/{id}); the result has the analysis inline and the files
// under /files/analysis/<key>/<hash>/. Site: a cloud job {"kind": "analyze", "spec": {"render": key}}; the result
// has the analysis inline and signed same-origin links /members/... (valid 1 hour; each GET of the job makes new
// ones). The state is per render key and outside React, as for the FITS (src/fits.ts).

import { useSyncExternalStore } from 'react'
import * as auth from './auth'
import * as gallery from './gallery'
import * as skybox from './skybox'
import type { SkyboxWcs } from './skybox'
import { setMark, specRegions, type Region } from './regions'

export type AnalysisMode = 'local' | 'member'

export interface ApertureNoise {
  side_px: number
  area_px: number
  sigma_mean: number
  std_mean?: number
  n: number
  min_valid?: number
}

export interface SbMapInfo {
  file: string
  black_mu: number
  white_mu: number
  smooth_px?: number
  contours: { mu: number; colour: string }[]
  band?: string
}

export interface BandResult {
  background?: { median: number; median_mu?: number | null; range?: [number, number]; block_px?: number; method?: string }
  noise?: { pixel_rms: number; pixel_std?: number; empty_apertures?: ApertureNoise[]; method?: string }
  depth?: { point_5sigma?: number | null; point_5sigma_white_noise?: number | null; point_aperture_px?: number; sb_1sigma?: Record<string, number | null>; method?: string }
  sources?: { n: number; file?: string }
  finite_fraction?: number
}

export interface Analysis {
  render: string
  versions?: Record<string, string>
  status?: Record<string, string>
  grid?: { width: number; height: number; scale_arcsec: number; filters: string[] }
  psf_matched?: boolean
  bands: Record<string, BandResult>
  colours?: { pairs: { colour: string; n_good: number; median: number | null; scatter: number | null }[]; psf_matched?: boolean; method?: string }
  sb_map?: SbMapInfo
  regions?: RegionResult[]
  regions_method?: string
}

/** Phase 2: one band of one region. Values in MJy/sr; mu in AB mag/arcsec² (null when the excess is not positive). */
export interface RegionBand {
  status: string
  npix?: number
  finite_fraction?: number
  n_masked?: number
  excess?: number
  error?: number
  snr?: number
  mu?: number | null
  local_background?: number | null
  excess_large?: number | null
  background_systematic?: number | null
  large_model?: string
  minus_control?: { value: number; error: number; snr: number } | null
}

export interface RegionResult {
  name: string
  control: string | null
  mask_sources: boolean
  npix_region?: number
  bands: Record<string, RegionBand>
}

export type AnalysisState =
  | { s: 'working'; text: string }
  | { s: 'done'; a: Analysis; files: Record<string, string>; at: number; job?: string; /** A run with regions is on its way. */ busy?: string; /** "<render key>/<hash>": the key of a target link of kind analysis (missing in old cloud jobs). */ id?: string }
  | { s: 'error'; msg: string; job?: string }

/** A signed link older than this gets new ones from the job (they are valid for 1 hour). */
export const LINK_TTL_MS = 50 * 60_000
const POLL_MS = 3000

const STAGES: Record<string, string> = {
  fits: 'making the FITS',
  background: 'background',
  apertures: 'empty apertures',
  detect: 'finding sources',
  analyze: 'analysis',
  figure: 'making the SB figure',
  regions: 'regions',
  catalogs: 'catalogues',
}

// ---- the store: one state per render key; the SB maps on the map

const states = new Map<string, AnalysisState>()
/** SB maps on the map: render key -> image URL and the render's WCS (the map is on the render's pixel grid). */
const maps = new Map<string, { url: string; wcs: SkyboxWcs }>()
const mapBusy = new Map<string, string | null>()
let mapList: { id: string; url: string; wcs: SkyboxWcs; shown: boolean }[] = []
const subs = new Set<() => void>()
const changed = () => {
  for (const f of subs) f()
}
const set = (key: string, v: AnalysisState) => {
  states.set(key, v)
  changed()
}
const subscribe = (f: () => void) => {
  subs.add(f)
  return () => void subs.delete(f)
}

export const getAnalysis = (key: string) => states.get(key)
export const useAnalysis = (key: string) => useSyncExternalStore(subscribe, () => states.get(key))
/** The SB map of a render is on the map. */
export const useSbMap = (key: string) => useSyncExternalStore(subscribe, () => maps.has(key))
/** The SB map of a render: loading (null), an error text, or nothing (undefined). */
export const useSbMapBusy = (key: string) => useSyncExternalStore(subscribe, () => mapBusy.get(key))
/** The result panel of a render is open (the row and the card share it). */
const open = new Set<string>()
let openList: string[] = []
export const useOpen = (key: string) => useSyncExternalStore(subscribe, () => open.has(key))
/** The render keys whose result panel is open (their regions show on the map). */
export const useOpenKeys = () => useSyncExternalStore(subscribe, () => openList)
export function setOpen(key: string, on: boolean) {
  if (on) open.add(key)
  else open.delete(key)
  openList = [...open]
  changed()
}
/** All SB maps on the map, for SkyView (the same list until a map is added or removed). */
export const useSbMaps = () => useSyncExternalStore(subscribe, () => mapList)

const fresh = (v: AnalysisState | undefined, now = Date.now()) => v?.s === 'done' && (v.job == null || now - v.at < LINK_TTL_MS)

const stepText = (stage?: string, p?: skybox.JobProgress | null) => {
  const f = skybox.progressFraction(p)
  const t = (stage && (STAGES[stage] ?? skybox.STAGE_TEXT[stage])) || 'working'
  return f != null ? `${t}, ${Math.round(f * 100)} %` : t
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))

/** The job itself failed: a new try starts a new job. */
class JobFailed extends Error {}

const isObj = (x: unknown): x is Record<string, unknown> => typeof x === 'object' && x != null && !Array.isArray(x)
function checked(a: unknown): Analysis {
  if (!isObj(a) || !isObj(a.bands)) throw new Error('the analysis result has no bands')
  return a as unknown as Analysis
}

/** A file link of a cloud job: same-origin only (the signed /members/... route). */
function siteLink(u: string | undefined): string | null {
  if (!u) return null
  const x = new URL(u, window.location.href)
  return x.origin === window.location.origin ? x.toString() : null
}

/** A region list that the server refused (HTTP 400 with the region name, or a job error with error_region). */
export class RegionRefused extends Error {
  readonly region: string | null
  constructor(msg: string, region: string | null) {
    super(msg)
    this.region = region
  }
}

/** Progress of a run: a first analysis shows it in place of the button; a run with regions keeps the result on show. */
function progress(key: string, prev: AnalysisState | undefined) {
  return (text: string) => set(key, prev?.s === 'done' ? { ...prev, busy: text } : { s: 'working', text })
}

/** The analysis id of a result ("<16 hex>/<12 hex>"), or undefined (results made before the id existed). */
const analysisId = (v: unknown): string | undefined => (typeof v === 'string' && /^[0-9a-f]{16}\/[0-9a-f]{12}$/.test(v) ? v : undefined)

async function local(key: string, prev: AnalysisState | undefined, rs?: Region[]) {
  const say = progress(key, prev)
  say('starting')
  let v: skybox.JobView
  try {
    v = await skybox.startRenderAnalysis(key, rs?.length ? specRegions(rs) : undefined)
  } catch (e) {
    if (rs?.length && e instanceof Error && 'region' in e) throw new RegionRefused(e.message, (e as { region: string | null }).region)
    throw e
  }
  if (!skybox.isEnded(v.status)) v = await skybox.follow(v.job, (u) => say(stepText(u.stage, u.progress)))
  const r = v.result as unknown as { analysis?: unknown; files?: Record<string, string>; analysis_id?: unknown; hash?: unknown } | undefined
  const er = (v as { error_region?: string }).error_region
  if (er) throw new RegionRefused(v.error || 'the region was refused', er)
  if (v.status !== 'done' || !r?.analysis) throw new Error(v.error || v.message || `the analysis job ended: ${v.status}`)
  const files: Record<string, string> = {}
  for (const [name, path] of Object.entries(r.files ?? {})) if (typeof path === 'string' && path.startsWith('/files/')) files[name] = skybox.fileUrl(path)
  set(key, { s: 'done', a: checked(r.analysis), files, at: Date.now(), id: analysisId(r.analysis_id) ?? analysisId(`${key}/${r.hash}`) })
}

async function cloud(key: string, prev: AnalysisState | undefined, job?: string, rs?: Region[]) {
  const say = progress(key, prev)
  say(job ? 'new links' : 'starting')
  let j: auth.CloudJob
  if (job) j = await auth.getCloudJob(job)
  else
    try {
      j = await auth.submitCloudJob('analyze', rs?.length ? { render: key, regions: specRegions(rs) } : { render: key }, `Analyze ${key}`)
    } catch (e) {
      // a 400 that names a region (or a list problem: region null)
      if (rs?.length && e instanceof auth.AuthError && e.status === 400 && e.region !== undefined) throw new RegionRefused(e.message, e.region)
      throw e
    }
  for (;;) {
    if (j.status === 'done') break
    if (j.status === 'error' || j.status === 'cancelled') {
      if (j.error_region) throw new RegionRefused(j.error || 'the region was refused', j.error_region)
      throw new JobFailed(j.error || `the analysis job ended: ${j.status}`)
    }
    say(j.status === 'queued' ? (j.queue_position ? `number ${j.queue_position} in the queue` : 'queued') : stepText(j.stage, j.progress))
    await sleep(POLL_MS)
    j = await auth.getCloudJob(j.id)
  }
  const files: Record<string, string> = {}
  for (const f of j.result?.files ?? []) {
    const u = siteLink(f.url)
    if (f.name && u) files[f.name] = u
  }
  set(key, { s: 'done', a: checked(j.result?.analysis), files, at: Date.now(), job: j.id, id: analysisId(j.result?.analysis_id) })
}

function message(e: unknown, mode: AnalysisMode): string {
  if (e instanceof auth.AuthError) {
    if (e.status === 404) return 'This render is not on the site.'
    if (e.status === 401) return 'Sign in again, then try again.'
    return e.message
  }
  const m = e instanceof Error ? e.message : String(e)
  return mode === 'local' && /no such render/i.test(m) ? 'This render is not on this server.' : m
}

/**
 * Start (or continue) the analysis of one render. A call while one runs does nothing. With regions, the job measures
 * them too (phase 2; the server reuses the stored phase-1 result); a failure keeps the earlier result on show.
 */
export function requestAnalysis(key: string, mode: AnalysisMode, rs?: Region[]): void {
  const v = states.get(key)
  if (v?.s === 'working' || (v?.s === 'done' && v.busy)) return
  if (!rs && fresh(v)) return
  if (!open.has(key)) {
    open.add(key)
    openList = [...open]
  }
  // a finished cloud job whose links are old: ask the same job again, start no new job
  const job = mode === 'member' && !rs ? v?.job : undefined
  if (rs) setMark(key, null)
  ;(mode === 'local' ? local(key, v, rs) : cloud(key, v, job, rs)).catch((e: unknown) => {
    const msg = e instanceof RegionRefused ? e.message : message(e, mode)
    if (rs) setMark(key, { name: e instanceof RegionRefused ? (e.region ?? '') : '', msg })
    if (v?.s === 'done') set(key, { ...v, busy: undefined })
    else set(key, { s: 'error', msg, job: job && !(e instanceof JobFailed) && !(e instanceof auth.AuthError && e.status === 404) ? job : undefined })
  })
}

/** Links of a done result that are still valid (local links always are). */
export const linksFresh = (v: AnalysisState | undefined) => fresh(v)

// ---- the SB map on the map

const isHex = (c: string) => /^#[0-9a-fA-F]{6}$/.test(c)
export const contourColour = (c: string) => (isHex(c) ? c : '#ffffff')

/** The render's WCS: local renders from the API (/files/<key>.json), site renders from data/skybox/<key>.json. */
async function loadRenderWcs(key: string, mode: AnalysisMode): Promise<SkyboxWcs> {
  if (mode === 'local') return skybox.renderWcs(`/files/${key}.png`)
  const r = await fetch(gallery.sharedUrl(`data/skybox/${key}.json`))
  if (!r.ok) throw new Error(`the render file: HTTP ${r.status}`)
  const m = (await r.json()) as { wcs?: SkyboxWcs }
  if (!m.wcs) throw new Error('the render has no sky position (WCS)')
  return m.wcs
}

const wcsCache = new Map<string, Promise<SkyboxWcs>>()
/** The render's WCS, once per key and mode (a failed load is tried again next time). */
export function renderWcs(key: string, mode: AnalysisMode): Promise<SkyboxWcs> {
  const k = `${mode}:${key}`
  let p = wcsCache.get(k)
  if (!p) {
    p = loadRenderWcs(key, mode)
    p.catch(() => wcsCache.delete(k))
    wcsCache.set(k, p)
  }
  return p
}

/** A signed link as a data: URL. The map layer can then load it again without the signature (a changed query fails). */
async function asDataUrl(url: string): Promise<string> {
  const r = await fetch(url)
  if (!r.ok) throw new Error(`the SB map: HTTP ${r.status}`)
  const b = await r.blob()
  return await new Promise<string>((ok, bad) => {
    const fr = new FileReader()
    fr.onload = () => ok(String(fr.result).replace(/^data:[^;,]*/, 'data:image/png'))
    fr.onerror = () => bad(fr.error)
    fr.readAsDataURL(b)
  })
}

const rebuild = () => {
  mapList = [...maps].map(([k, m]) => ({ id: `sb-${k}`, url: m.url, wcs: m.wcs, shown: true }))
  changed()
}

/** Show or hide the SB map of a render on the map. */
export async function toggleSbMap(key: string, mode: AnalysisMode): Promise<void> {
  if (maps.delete(key)) return rebuild()
  if (mapBusy.get(key) === null) return
  mapBusy.set(key, null)
  changed()
  try {
    let v = states.get(key)
    if (v?.s === 'done' && !fresh(v) && mode === 'member') {
      // old signed links: new ones from the same job
      requestAnalysis(key, mode)
      for (let i = 0; i < 100 && states.get(key)?.s === 'working'; i++) await sleep(200)
      v = states.get(key)
    }
    if (v?.s !== 'done') throw new Error('the analysis is not done')
    const png = v.files['sb_map.png']
    if (!png) throw new Error('the analysis has no SB map')
    const [wcs, url] = await Promise.all([renderWcs(key, mode), mode === 'member' ? asDataUrl(png) : Promise.resolve(png)])
    maps.set(key, { url, wcs })
    mapBusy.delete(key)
    rebuild()
  } catch (e) {
    mapBusy.set(key, e instanceof Error ? e.message : String(e))
    changed()
  }
}
