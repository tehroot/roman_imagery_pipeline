// Catalogued objects and recommended datasets from the render API of the pipeline (server.py on the C240).
// Objects: OpenNGC (CC-BY-SA 4.0), the Yale Bright Star Catalogue and Harris 2010 globular clusters, matched
// to the Roman skycells by the pipeline. The extent is the catalogue ellipse, not the real outline.

import { apiError, SKYBOX_URL } from './skybox'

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

export const resolve = (name: string, signal?: AbortSignal) =>
  get<{ query: string; matches: CatObject[] }>(`/resolve?name=${encodeURIComponent(name)}`, signal).then((r) => r.matches)

export const objectsNear = (ra: number, dec: number, radiusDeg: number, limit: number, signal?: AbortSignal) =>
  get<{ objects: CatObject[] }>(`/objects?ra=${ra}&dec=${dec}&radius=${Math.min(10, radiusDeg)}&limit=${limit}`, signal).then((r) => r.objects)

export const skycellObjects = (skycell: string, limit = 12, signal?: AbortSignal) =>
  get<{ objects: CatObject[] }>(`/skycell/${encodeURIComponent(skycell)}/objects?limit=${limit}`, signal).then((r) => r.objects)

export const datasets = (signal?: AbortSignal) => get<DatasetIndex>('/datasets', signal)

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
