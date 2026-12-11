// Catalogued objects and recommended datasets from the render API of the pipeline (server.py on the C240).
// Objects: OpenNGC (CC-BY-SA 4.0), the Yale Bright Star Catalogue and Harris 2010 globular clusters, matched
// to the Roman skycells by the pipeline. The extent is the catalogue ellipse, not the real outline.

import { sepDeg } from './footprints'
import { apiError, apiOrCatalog, SKYBOX_URL } from './skybox'

export interface CatObject {
  id: string
  name: string
  type: string
  ra: number
  dec: number
  major_arcmin: number | null
  minor_arcmin: number | null
  pa_deg: number | null
  mag: number | null
  mag_band: string | null
  catalog: string
  aliases: string[]
  info: Record<string, string>
  /** /resolve gives objects; /objects gives names. */
  skycells?: ({ skycell: string; inside: boolean } | string)[]
  /** On /skycell/<name>/objects: the centre is inside the skycell (false: only the ellipse overlaps). */
  inside?: boolean
}

export interface DatasetField {
  name: string
  program: number
  ra: number
  dec: number
}

export interface Dataset {
  id: string
  title: string
  programs: number[]
  ra: number | null
  dec: number | null
  filters: string[]
  category: string
  fields?: DatasetField[]
  inventory?: Record<string, { skycell_datasets: number; refreshed_at: number } | null>
}

export interface DatasetIndex {
  source: string
  note: string
  datasets: Dataset[]
}

async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  const r = await fetch(`${SKYBOX_URL}${path}`, { signal })
  if (!r.ok) throw new Error(apiError(path.split('?')[0], r.status))
  return (await r.json()) as T
}

// ---- the published catalogue: the public site has no render API, so the object search, the object layer and
// the skycell cards read /data/catalog/objects.json (made on the C240 from the same tables, every 15 min). It
// loads once, at the first need, and only when the API does not answer.

/** `names`: all the normalised name forms of the server's index (optional; the file may cut the aliases to 8). */
type StaticObject = Omit<CatObject, 'skycells'> & { score: number; skycells: { skycell: string; inside: boolean }[]; names?: string[] }
const CATALOG_URL = new URL(`${import.meta.env.BASE_URL}data/catalog/objects.json`, window.location.href).toString()
/** null: not known yet; false: the API did not answer an object call, so the next calls go to the catalogue. */
let apiObjects: boolean | null = null
let catalog: Promise<{ objects: StaticObject[]; byName: Map<string, number[]> }> | null = null

/** As the server's norm_name: 'NGC 0224', 'ngc224', 'M 042' -> 'NGC224', 'M42'. */
export const normName = (s: string) => s.toUpperCase().replace(/[\s_-]+/g, '').replace(/(?<=[A-Z])0+(?=\d)/g, '')

function loadCatalog() {
  catalog ??= fetch(CATALOG_URL)
    .then((r) => {
      if (!r.ok) throw new Error(apiError('/data/catalog/objects.json', r.status))
      return r.json() as Promise<{ objects: StaticObject[] }>
    })
    .then(({ objects }) => {
      // the file lists the objects best score first, as the API orders its answers
      const byName = new Map<string, number[]>()
      objects.forEach((o, i) => {
        // as the server's name index: the name, the catalogue ID and the aliases, each split at parentheses
        const parts = [o.name, o.id.split(':').slice(1).join(':'), ...o.aliases].flatMap((x) => x.split(/[()]/)).filter((x) => x.trim())
        for (const n of new Set([...parts.map(normName), ...(o.names ?? []).map(normName)])) {
          const l = byName.get(n)
          if (l) l.push(i)
          else byName.set(n, [i])
        }
      })
      return { objects, byName }
    })
  catalog.catch(() => (catalog = null)) // a failed load is tried again at the next need
  return catalog
}

/** The API answer, or the catalogue's answer when the API does not answer (no API: the public site). */
async function withFallback<T>(api: () => Promise<T>, local: () => Promise<T>, signal?: AbortSignal): Promise<T> {
  if (apiObjects !== false) {
    try {
      const v = await api()
      apiObjects = true
      return v
    } catch (e) {
      if (signal?.aborted || apiObjects === true) throw e
      apiObjects = false
    }
  }
  return local()
}

export const resolve = (name: string, signal?: AbortSignal) =>
  withFallback(
    () => get<{ query: string; matches: CatObject[] }>(`/resolve?name=${encodeURIComponent(name)}`, signal).then((r) => r.matches),
    async () => {
      const c = await loadCatalog()
      return (c.byName.get(normName(name)) ?? []).map((i) => {
        const o = c.objects[i]
        return { ...o, skycells: [...o.skycells].sort((a, b) => Number(b.inside) - Number(a.inside)) }
      })
    },
    signal,
  )

export const objectsNear = (ra: number, dec: number, radiusDeg: number, limit: number, signal?: AbortSignal) =>
  withFallback(
    () => get<{ objects: CatObject[] }>(`/objects?ra=${ra}&dec=${dec}&radius=${Math.min(10, radiusDeg)}&limit=${limit}`, signal).then((r) => r.objects),
    async () => {
      const c = await loadCatalog()
      const r = Math.min(10, radiusDeg)
      const out: CatObject[] = []
      for (const o of c.objects) {
        if (Math.abs(o.dec - dec) > r || sepDeg(ra, dec, o.ra, o.dec) > r) continue
        out.push({ ...o, skycells: o.skycells.map((s) => s.skycell) })
        if (out.length >= limit) break
      }
      return out
    },
    signal,
  )

export const skycellObjects = (skycell: string, limit = 12, signal?: AbortSignal) =>
  withFallback(
    () => get<{ objects: CatObject[] }>(`/skycell/${encodeURIComponent(skycell)}/objects?limit=${limit}`, signal).then((r) => r.objects),
    async () => {
      const c = await loadCatalog()
      const out: CatObject[] = []
      for (const o of c.objects) {
        const link = o.skycells.find((s) => s.skycell === skycell)
        if (!link) continue
        const { skycells: _drop, ...rest } = o
        void _drop
        out.push({ ...rest, inside: link.inside })
        if (out.length >= limit) break
      }
      return out
    },
    signal,
  )

export const datasets = (signal?: AbortSignal) => apiOrCatalog<DatasetIndex>('/datasets', 'datasets.json', signal)

/** Readable type: "globular_cluster" -> "globular cluster". */
export const typeText = (t: string) => t.replace(/_/g, ' ')

/** Catalogue ellipse as a ring of [ra, dec] (small-field approximation; position angle east of north). */
export function ellipseRing(o: CatObject, n = 48): [number, number][] | null {
  if (!o.major_arcmin) return null
  const a = o.major_arcmin / 120 // semi-axes in degrees
  const b = (o.minor_arcmin ?? o.major_arcmin) / 120
  const pa = ((o.pa_deg ?? 0) * Math.PI) / 180
  const cosd = Math.cos((o.dec * Math.PI) / 180) || 1e-6
  const ring: [number, number][] = []
  for (let i = 0; i < n; i++) {
    const t = (2 * Math.PI * i) / n
    const u = a * Math.cos(t) // along the major axis
    const v = b * Math.sin(t)
    const east = u * Math.sin(pa) + v * Math.cos(pa)
    const north = u * Math.cos(pa) - v * Math.sin(pa)
    ring.push([o.ra + east / cosd, o.dec + north])
  }
  return ring
}

/** A field of view that shows the whole object with some sky around it (degrees). */
export const objectFov = (o: CatObject) => Math.min(30, Math.max(0.03, ((o.major_arcmin ?? 1) / 60) * 2.5))

export function skycellCount(o: CatObject): { all: number; inside: number } {
  const s = o.skycells ?? []
  return { all: s.length, inside: s.filter((x) => typeof x !== 'string' && x.inside).length }
}
