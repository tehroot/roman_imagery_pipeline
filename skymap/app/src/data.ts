import type { ProductIndex, SkyData } from './types'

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

export async function loadSkyData(): Promise<SkyData> {
  const [meta, roman, jwst, overlaps, groups, schedule, rm, jm, om, cLines, cNames, imagery, depth, jwstGroups] = await Promise.all([
    get<SkyData['meta']>('meta.json'),
    get<SkyData['roman']>('roman_visits.json'),
    get<SkyData['jwst']>('jwst_visits.json'),
    get<SkyData['overlaps']>('overlaps.json'),
    get<SkyData['groups']>('overlap_groups.json'),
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
  return { meta, roman, jwst, overlaps, groups, schedule, mocs: { roman: rm, jwst: jm, overlap: om }, depth, jwstGroups, constellations: { lines: cLines, names: cNames }, imagery }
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
