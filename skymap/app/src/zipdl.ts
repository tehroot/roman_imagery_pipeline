// Download finished renders as a zip: each PNG, its JSON (WCS, filters, provenance) and one manifest.json.
// Store only (the PNGs are compressed already); Zip64, so a zip can be larger than 4 GB (client-zip).
// Chrome and Edge: the zip streams to a file the user picks (showSaveFilePicker), memory stays small.
// Other browsers: zips are built in memory, so they come as parts of at most PART_BYTES each.
import { makeZip } from 'client-zip'
import * as skybox from './skybox'
import type { RenderJob } from './skybox'

/** Fallback part size: a part closes after the file that passes it. */
export const PART_BYTES = 1e9
/** The part size in use; `window.__zipPartBytes` sets a smaller one for a test of the split. */
const partBytes = () => (window as unknown as { __zipPartBytes?: number }).__zipPartBytes ?? PART_BYTES
/** Renders (PNG + JSON) fetched ahead of the zip writer: few parallel requests, so the proxy reuses its connections. */
const AHEAD = 2

export interface ZipProgress {
  /** Renders written so far, of all. */
  done: number
  total: number
  bytes: number
  /** Fallback only: the part being built (1-based). */
  part?: number
}

/** The finished renders with a PNG, one per render key (two rows can share a key when the API reused a render). */
export function zipRenders(renders: RenderJob[]): RenderJob[] {
  const seen = new Set<string>()
  return renders.filter((r) => {
    if (r.status !== 'done' || !r.pngUrl) return false
    const k = keyOf(r)
    if (seen.has(k)) return false
    seen.add(k)
    return true
  })
}

const keyOf = (r: RenderJob) => r.key || r.pngUrl!.replace(/^.*\//, '').replace(/\.png$/, '')
const safe = (s: string) => s.replace(/[^A-Za-z0-9._+-]+/g, '_').replace(/^_+|_+$/g, '')

/** A readable file name: telescope, skycell or position, filters, profile and the start of the key. */
function baseName(r: RenderJob): string {
  const b = skybox.renderedBox(r)
  const where = r.skycell ?? `${b.ra.toFixed(4)}${b.dec < 0 ? '' : '+'}${b.dec.toFixed(4)}`
  const parts = [skybox.telescopeOf(r.req), where, skybox.usedFilters(r).join('-') || 'auto', r.req.profile, keyOf(r).slice(0, 8)]
  return safe(parts.join('_'))
}

function manifestEntry(r: RenderJob, file: string) {
  const b = skybox.renderedBox(r)
  return {
    png: `${file}.png`,
    json: `${file}.json`,
    key: keyOf(r),
    telescope: skybox.telescopeOf(r.req),
    skycell: r.skycell ?? null,
    filters: skybox.usedFilters(r),
    profile: r.req.profile,
    rendered: { ra: b.ra, dec: b.dec, w_arcmin: b.w, h_arcmin: b.h, scale_arcsec: b.scale, px: b.px },
    asked: { ra: r.req.ra, dec: r.req.dec, w_arcmin: r.req.w, h_arcmin: r.req.h, scale_arcsec: r.req.scale },
    snapped: !!r.snapped,
    programs: r.result?.programs ?? null,
    batch: r.batch ?? null,
    pair: r.pair ?? null,
    png_url: skybox.fileUrl(r.pngUrl!),
  }
}

type Entry = { name: string; input: Response }

/** Fetch the PNG and JSON of each render, AHEAD renders in advance; yields the zip entries in order. */
async function* entries(rs: RenderJob[], dir: string, signal: AbortSignal, onFile: (r: RenderJob, bytes: number) => void): AsyncGenerator<Entry> {
  const get = async (url: string) => {
    const res = await fetch(url, { signal })
    if (!res.ok) throw new Error(`${url.replace(/^.*\//, '')}: HTTP ${res.status}`)
    return res
  }
  const start = (r: RenderJob) => {
    const png = skybox.fileUrl(r.pngUrl!)
    return Promise.all([get(png), get(png.replace(/\.png$/, '.json'))])
  }
  const queue: Promise<[Response, Response]>[] = []
  // a fetch that fails while it waits in the queue must not count as unhandled before its turn comes
  const push = (r: RenderJob) => {
    const p = start(r)
    p.catch(() => {})
    queue.push(p)
  }
  rs.slice(0, AHEAD).forEach(push)
  for (let i = 0; i < rs.length; i++) {
    const [png, json] = await queue.shift()!
    if (i + AHEAD < rs.length) push(rs[i + AHEAD])
    const name = `${dir}/${baseName(rs[i])}`
    // counted when the zip takes the file (the sizes come from the headers): a part limit then sees it at once
    onFile(rs[i], Number(png.headers.get('content-length') ?? 0) + Number(json.headers.get('content-length') ?? 0))
    yield { name: `${name}.png`, input: png }
    yield { name: `${name}.json`, input: json }
  }
}

const manifestEntryFile = (dir: string, label: string, rs: RenderJob[]) => ({
  name: `${dir}/manifest.json`,
  input: JSON.stringify(
    { label, created: new Date().toISOString(), note: 'Place each PNG by its JSON wcs (the API can render a box larger than asked).', renders: rs.map((r) => manifestEntry(r, baseName(r))) },
    null,
    1,
  ),
})

type SaveFilePicker = (o: { suggestedName: string; types: { description: string; accept: Record<string, string[]> }[] }) => Promise<{
  createWritable: () => Promise<WritableStream<Uint8Array>>
}>

export const canStreamToDisk = () => typeof (window as unknown as { showSaveFilePicker?: unknown }).showSaveFilePicker === 'function'

/**
 * Write the renders to zip files. Call it straight from a click handler: the file picker needs the user's click.
 * Resolves with the number of files written; rejects on a failed fetch, or with an AbortError on cancel.
 */
export async function saveRendersZip(label: string, renders: RenderJob[], onProgress: (p: ZipProgress) => void, signal: AbortSignal): Promise<number> {
  const rs = zipRenders(renders)
  if (!rs.length) return 0
  const d = new Date()
  const p2 = (x: number) => String(x).padStart(2, '0')
  const stamp = `${d.getFullYear()}${p2(d.getMonth() + 1)}${p2(d.getDate())}-${p2(d.getHours())}${p2(d.getMinutes())}` // local time
  const dir = safe(`${label}_${stamp}`)
  const prog: ZipProgress = { done: 0, total: rs.length, bytes: 0 }
  const tick = (_r: RenderJob, bytes: number) => {
    prog.done++
    prog.bytes += bytes
    onProgress({ ...prog })
  }
  onProgress({ ...prog })

  if (canStreamToDisk()) {
    const pick = (window as unknown as { showSaveFilePicker: SaveFilePicker }).showSaveFilePicker
    const handle = await pick({ suggestedName: `${dir}.zip`, types: [{ description: 'Zip archive', accept: { 'application/zip': ['.zip'] } }] })
    const out = await handle.createWritable()
    async function* all() {
      yield manifestEntryFile(dir, label, rs)
      yield* entries(rs, dir, signal, tick)
    }
    // pipeTo aborts the file on cancel or error: no half-written zip stays under the chosen name
    await makeZip(all()).pipeTo(out, { signal })
    return rs.length
  }

  // fallback: zips in memory, one part per PART_BYTES; each part has the manifest of its own renders
  let i = 0
  let part = 1
  while (i < rs.length) {
    const start = i
    let size = 0
    const mine: RenderJob[] = []
    prog.part = part
    // the fetches ahead of a part's last file are cancelled when the part closes; the next part fetches them again
    const ac = new AbortController()
    const stop = () => ac.abort()
    signal.addEventListener('abort', stop)
    const gen = entries(rs.slice(start), dir, ac.signal, (r, bytes) => {
      size += bytes
      mine.push(r)
      tick(r, bytes)
    })
    const label_ = `${label} part ${part}`
    async function* limited() {
      for await (const e of gen) {
        yield e
        if (e.name.endsWith('.json') && size >= partBytes()) break
      }
      yield manifestEntryFile(dir, label_, mine)
    }
    try {
      const blob = await new Response(makeZip(limited())).blob()
      const more = start + mine.length < rs.length
      const a = document.createElement('a')
      a.href = URL.createObjectURL(blob)
      a.download = part === 1 && !more ? `${dir}.zip` : `${dir}_part-${String(part).padStart(3, '0')}.zip`
      a.click()
      setTimeout(() => URL.revokeObjectURL(a.href), 60_000)
    } finally {
      ac.abort()
      signal.removeEventListener('abort', stop)
    }
    if (signal.aborted) throw new DOMException('cancelled', 'AbortError')
    i = start + mine.length
    part++
  }
  return rs.length
}
