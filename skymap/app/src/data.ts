import { hullRing } from './footprints'
import type { ProductIndex, Ring, RomanVisit, SkyData } from './types'

const base = import.meta.env.BASE_URL

/**
 * Root URL of the pipeline HiPS products (index.json plus one directory per product).
 * Set VITE_ROMAN_HIPS_URL at build time to point elsewhere. The default is the
 * path `roman-hips/` next to the app: the dev server proxies it (vite.config.ts),
 * and a deployment serves /tank/roman/products/hips there.
 */
export const IMAGERY_BASE: string = (import.meta.env.VITE_ROMAN_HIPS_URL as string | undefined)?.replace(/\/?$/, '/') ?? `${base}roman-hips/`

/** The product index is optional: the sky map works without the pipeline. */
export async function loadImagery(): Promise<ProductIndex> {
  try {
    const r = await fetch(`${IMAGERY_BASE}index.json`, { cache: 'no-cache' })
    if (!r.ok) throw new Error(`HTTP ${r.status}`)
    const j = (await r.json()) as { generated?: string; products?: ProductIndex['products'] }
    return { base: IMAGERY_BASE, generated: j.generated ?? null, products: j.products ?? [], error: null }
  } catch (e) {
    return { base: IMAGERY_BASE, generated: null, products: [], error: `${IMAGERY_BASE}index.json: ${String(e instanceof Error ? e.message : e)}` }
  }
}

async function get<T>(name: string): Promise<T> {
  const r = await fetch(`${base}data/${name}`, { cache: 'no-cache' })
  if (!r.ok) throw new Error(`${name}: HTTP ${r.status}. Run skymap/build_footprints.py to make the data files.`)
  return r.json() as Promise<T>
}

/** An optional data file: null when it is missing or does not load (the app then works without that layer). */
const getOptional = <T,>(name: string): Promise<T | null> => get<T>(name).catch(() => null)

/**
 * The footprint data, loaded once per page. main.tsx starts it before the app code loads (the app code is a
 * separate chunk of about 3 MB), so the data and the code download in parallel; the app takes the same promise.
 */
let skyData: Promise<SkyData> | null = null
export const loadSkyData = (): Promise<SkyData> => (skyData ??= fetchSkyData())

async function fetchSkyData(): Promise<SkyData> {
  const [meta, roman, schedule, rm, jm, om, cLines, cNames, imagery, depth, jwstGroups] = await Promise.all([
    get<SkyData['meta']>('meta.json'),
    get<SkyData['roman']>('roman_visits.json'),
    get<SkyData['schedule']>('schedule.json'),
    get<object>('roman_moc.json'),
    get<object>('jwst_moc.json'),
    get<object>('overlap_moc.json'),
    get<SkyData['constellations']['lines']>('sky/constellation_lines.json'),
    get<SkyData['constellations']['names']>('sky/constellation_names.json'),
    loadImagery(),
    getOptional<SkyData['depth']>('depth_moc.json'),
    getOptional<SkyData['jwstGroups']>('jwst_groups.json'),
  ])
  return {
    meta,
    roman,
    jwst: [],
    overlaps: [],
    groups: [],
    loaded: { jwst: false, overlaps: false },
    schedule,
    mocs: { roman: rm, jwst: jm, overlap: om },
    depth,
    jwstGroups,
    constellations: { lines: cLines, names: cNames },
    imagery,
  }
}

// ---------- formatting helpers

export function fmtUtc(iso: string | null | undefined): string {
  if (!iso) return 'unknown'
  const d = new Date(iso.endsWith('Z') ? iso : iso + 'Z')
  if (Number.isNaN(d.getTime())) return iso
  return d.toISOString().slice(0, 16).replace('T', ' ') + ' UTC'
}

export function fmtDuration(ms: number): string {
  const s = Math.max(0, Math.round(ms / 1000))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  if (h >= 24) return `${Math.floor(h / 24)} d ${h % 24} h`
  if (h > 0) return `${h} h ${m} min`
  return `${m} min`
}

export function fmtAge(iso: string | null | undefined, now: number): string {
  if (!iso) return ''
  const t = new Date(iso.endsWith('Z') ? iso : iso + 'Z').getTime()
  const d = now - t
  return d >= 0 ? `${fmtDuration(d)} ago` : `in ${fmtDuration(-d)}`
}

export function fmtRaDec(ra: number | null, dec: number | null): string {
  if (ra == null || dec == null) return 'no fixed position'
  const h = ra / 15
  const hh = Math.floor(h)
  const mm = Math.floor((h - hh) * 60)
  const ss = ((h - hh) * 60 - mm) * 60
  const sg = dec < 0 ? '−' : '+'
  const ad = Math.abs(dec)
  const dd = Math.floor(ad)
  const dm = Math.floor((ad - dd) * 60)
  const ds = ((ad - dd) * 60 - dm) * 60
  const p = (n: number, w = 2) => String(n).padStart(w, '0')
  return `${p(hh)}ʰ${p(mm)}ᵐ${ss.toFixed(0).padStart(2, '0')}ˢ  ${sg}${p(dd)}°${p(dm)}′${ds.toFixed(0).padStart(2, '0')}″`
}

// ---------- Roman detector outlines (roman_rings.json)

/** The hull outline of a Roman visit (from the data, or computed from the detector outlines of an older build). */
export const romanHull = (v: RomanVisit): Ring => (v.hull ??= hullRing(v.rings ?? [], v.ra, v.dec))
/** The detector outlines of a visit when they are loaded, else its hull. */
export const romanRings = (v: RomanVisit): Ring[] => v.rings ?? [romanHull(v)]

let romanRingsLoad: Promise<boolean> | null = null
/**
 * Load the detector outlines (roman_rings.json, about 2.6 MB gzip) into the visits, once. The map needs them only
 * below 1.5 degrees and for the revisit depth list; the first file has one hull per visit. Resolves true when the
 * visits have their outlines (also with an older data build, where they came in roman_visits.json).
 */
export function loadRomanRings(roman: RomanVisit[]): Promise<boolean> {
  if (roman.every((v) => v.rings)) return Promise.resolve(true)
  romanRingsLoad ??= fetch(`${base}data/roman_rings.json`, { cache: 'no-cache' })
    .then((r) => {
      if (!r.ok) throw new Error(`roman_rings.json: HTTP ${r.status}`)
      return r.json() as Promise<Record<string, Ring[]>>
    })
    .then((rings) => {
      for (const v of roman) v.rings = rings[v.id] ?? [romanHull(v)]
      return true
    })
    .catch(() => {
      romanRingsLoad = null // try again at the next need
      return false
    })
  return romanRingsLoad
}

// ---------- files loaded at their first use

/**
 * The JWST visit file (0.63 MB gzip) and the overlap files (0.74 + 0.1 MB) are not on the start-up path: the
 * default map draws JWST programs from jwst_groups.json and the overlap area from overlap_moc.json. Each loads
 * once, at its first use; the arrays of `data` are filled in place (the map's start-up code holds that object),
 * then the listeners run (the app draws again).
 */
export type DeferredPart = keyof SkyData['loaded']
const deferredLoads: Partial<Record<DeferredPart, Promise<boolean>>> = {}
const deferredListeners = new Set<(part: DeferredPart) => void>()
export const onDeferred = (f: (part: DeferredPart) => void) => {
  deferredListeners.add(f)
  return () => void deferredListeners.delete(f)
}
export function loadDeferred(data: SkyData, part: DeferredPart): Promise<boolean> {
  if (data.loaded[part]) return Promise.resolve(true)
  deferredLoads[part] ??= (
    part === 'jwst'
      ? get<SkyData['jwst']>('jwst_visits.json').then((v) => {
          data.jwst = v
        })
      : Promise.all([get<SkyData['overlaps']>('overlaps.json'), get<SkyData['groups']>('overlap_groups.json')]).then(([o, g]) => {
          data.overlaps = o
          data.groups = g
        })
  ).then(
    () => {
      data.loaded[part] = true
      for (const f of deferredListeners) f(part)
      return true
    },
    () => {
      delete deferredLoads[part] // try again at the next use
      return false
    },
  )
  return deferredLoads[part]!
}
