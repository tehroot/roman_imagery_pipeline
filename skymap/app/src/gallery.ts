// Shared renders: each finished render (member, public or admin) that the C240 publishes in the site catalogue
// /data/catalog/renders.json (oldest first; public renders expire after 30 days). All visitors see them; the files
// are on the site under data/skybox/. The file has no owner or worker data.

import { CATALOG_BASE, type RenderJob, type SkyboxWcs, type Telescope } from './skybox'

export interface SharedRender {
  key: string
  /** Site-relative paths: data/skybox/<key>.png and .json (the JSON has the WCS, as a job result). */
  png: string
  json: string
  telescope: string
  filters: string[]
  profile: string | null
  ra: number
  dec: number
  /** Box size in arcmin, scale in arcsec per pixel. */
  w: number
  h: number
  scale: number
  /** Epoch seconds. */
  created: number
  /** Public renders only: the files are deleted at this time (epoch seconds). */
  expires?: number
  kind?: 'composite'
  base?: string
  top?: string
}

const SITE = new URL(import.meta.env.BASE_URL, window.location.href)
/** A catalogue path ("data/skybox/…" or "./data/skybox/…") as a URL on the site. */
export const sharedUrl = (p: string) => new URL(p.replace(/^\.?\/+/, ''), SITE).toString()

const isNum = (x: unknown): x is number => typeof x === 'number' && Number.isFinite(x)
/** The render files are site files under data/skybox/ only: no other path, host or scheme. */
const filePath = (p: unknown, ext: 'png' | 'json') => typeof p === 'string' && new RegExp(`^(\\./)?data/skybox/[0-9a-f]{16}\\.${ext}$`).test(p)
const valid = (s: SharedRender) =>
  typeof s?.key === 'string' && /^[0-9a-f]{16}$/.test(s.key) && filePath(s.png, 'png') && filePath(s.json, 'json') && [s.ra, s.dec, s.w, s.h, s.scale, s.created].every(isNum)

/** The catalogue (an empty list when the site has none, for example the dev server without the site proxy). */
export async function loadShared(signal?: AbortSignal): Promise<SharedRender[]> {
  const r = await fetch(CATALOG_BASE + 'renders.json', { signal })
  if (r.status === 403 || r.status === 404) return []
  if (!r.ok) throw new Error(`/data/catalog/renders.json: HTTP ${r.status}`)
  if (!(r.headers.get('content-type') ?? '').includes('json')) return []
  const j = (await r.json()) as { version?: number; renders?: SharedRender[] }
  if (j.version !== 1 || !Array.isArray(j.renders)) return []
  return j.renders.filter(valid)
}

/** The catalogue can be up to 60 s old: leave out the renders whose files are already deleted. */
export const notExpired = (s: SharedRender, nowMs: number) => s.expires == null || s.expires * 1000 > nowMs

/** A shared render as a finished render row, so the map can show its image (the full WCS comes from its JSON). */
export async function sharedAsRender(s: SharedRender, signal?: AbortSignal): Promise<RenderJob> {
  const r = await fetch(sharedUrl(s.json), { signal })
  if (!r.ok) throw new Error(r.status === 403 || r.status === 404 ? 'This render is no longer on the site.' : `${s.json}: HTTP ${r.status}`)
  const m = (await r.json()) as { wcs?: SkyboxWcs; programs?: number[] }
  if (!m.wcs) throw new Error('This render has no sky position (WCS).')
  const tel: Telescope = s.telescope === 'jwst' || s.telescope === 'mix' ? s.telescope : 'roman'
  return {
    id: `shared-${s.key}`,
    key: s.key,
    req: { telescope: tel, ra: s.ra, dec: s.dec, w: s.w, h: s.h, scale: s.scale, filters: s.filters ?? [], profile: s.profile ?? '', fetch: false },
    started: s.created * 1000,
    status: 'done',
    stage: 'done',
    pngUrl: sharedUrl(s.png),
    result: { key: s.key, png: s.png.replace(/^.*\//, ''), wcs: m.wcs, programs: m.programs, request: { filters: s.filters ?? [] } },
    shown: true,
  }
}

/** "Roman F213 / F158 / F062, core" */
export function sharedTitle(s: SharedRender): string {
  const tel = s.kind === 'composite' ? 'Composite' : s.telescope === 'jwst' ? 'JWST' : s.telescope === 'mix' ? 'Roman and JWST' : 'Roman'
  return [tel + (s.filters?.length ? ` ${s.filters.join(' / ')}` : ''), s.profile].filter(Boolean).join(', ')
}
