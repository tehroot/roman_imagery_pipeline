// Download imagery as a zip: each item's files (a render: PNG and JSON with WCS, filters, provenance; a stored
// export: all its files) and one manifest.json.
// Store only (the PNGs are compressed already); Zip64, so a zip can be larger than 4 GB (client-zip).
// Chrome and Edge: the zip streams to a file the user picks (showSaveFilePicker), memory stays small.
// Other browsers: zips are built in memory, so they come as parts of at most PART_BYTES each.
import { makeZip } from 'client-zip'
import * as skybox from './skybox'
import type { RenderJob, StoredItem } from './skybox'

/** Fallback part size: a part closes after the item that passes it. */
export const PART_BYTES = 1e9
/** The part size in use; `window.__zipPartBytes` sets a smaller one for a test of the split. */
const partBytes = () => (window as unknown as { __zipPartBytes?: number }).__zipPartBytes ?? PART_BYTES
/** Items fetched ahead of the zip writer: few parallel requests, so the proxy reuses its connections. */
const AHEAD = 2

export interface ZipProgress {
  /** Items written so far, of all. */
  done: number
  total: number
  bytes: number
  /** Fallback only: the part being built (1-based). */
  part?: number
}

/** One zip item: its files (name in the zip, API URL) and its manifest entry. */
export interface ZipItem {
  key: string
  files: { name: string; url: string }[]
  manifest: Record<string, unknown>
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
const radec = (ra: number, dec: number) => `${ra.toFixed(4)}${dec < 0 ? '' : '+'}${dec.toFixed(4)}`
const extOf = (url: string) => url.replace(/[?#].*$/, '').match(/\.[A-Za-z0-9]+$/)?.[0] ?? ''

/** A render row of this browser: telescope, skycell or position, filters, profile and the start of the key. */
function renderItem(r: RenderJob): ZipItem {
  const b = skybox.renderedBox(r)
  const base = safe([skybox.telescopeOf(r.req), r.skycell ?? radec(b.ra, b.dec), skybox.usedFilters(r).join('-') || 'auto', r.req.profile, keyOf(r).slice(0, 8)].join('_'))
  const png = skybox.fileUrl(r.pngUrl!)
  return {
    key: keyOf(r),
    files: [
      { name: `${base}.png`, url: png },
      { name: `${base}.json`, url: png.replace(/\.png$/, '.json') },
    ],
    manifest: {
      kind: 'render',
      png: `${base}.png`,
      json: `${base}.json`,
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
      png_url: png,
    },
  }
}

/** A stored item of the server list (GET /renders): a render, a composite or an export with all its files. */
export function storedItem(s: StoredItem): ZipItem {
  const where = s.skycells?.length === 1 ? s.skycells[0] : s.wcs ? radec(s.wcs.crval[0], s.wcs.crval[1]) : 'nowcs'
  const base = safe([s.kind === 'render' ? s.telescope : s.kind, where, (s.filters ?? []).join('-') || (s.kind === 'composite' ? '' : 'auto'), s.profile ?? '', s.key.slice(0, 8)].filter(Boolean).join('_'))
  const files: ZipItem['files'] = []
  if (s.kind === 'export') {
    for (const [name, f] of Object.entries(s.files ?? {})) files.push({ name: `${base}_${safe(name)}`, url: skybox.fileUrl(f.url) })
  } else {
    if (s.png_url) files.push({ name: `${base}.png`, url: skybox.fileUrl(s.png_url) })
    if (s.json_url) files.push({ name: `${base}.json`, url: skybox.fileUrl(s.json_url) })
    if (s.bands_url) files.push({ name: `${base}_bands${extOf(s.bands_url)}`, url: skybox.fileUrl(s.bands_url) })
  }
  const { px, scale } = skybox.storedSize(s)
  return {
    key: s.key,
    files,
    manifest: {
      kind: s.kind,
      key: s.key,
      files: files.map((f) => f.name),
      created: s.created,
      telescope: s.telescope,
      skycells: s.skycells ?? [],
      filters: s.filters,
      profile: s.profile,
      programs: s.programs ?? null,
      center: s.wcs ? { ra: s.wcs.crval[0], dec: s.wcs.crval[1] } : null,
      px,
      scale_arcsec: scale,
      ...(s.kind === 'composite' ? { base: s.base ?? null, top: s.top ?? null } : {}),
    },
  }
}

type Entry = { name: string; input: Response; last: boolean }

/** Fetch the files of each item, AHEAD items in advance; yields the zip entries in order (`last`: an item's last file). */
async function* entries(items: ZipItem[], signal: AbortSignal, onItem: (it: ZipItem, bytes: number) => void): AsyncGenerator<Entry> {
  const get = async (url: string) => {
    const res = await fetch(url, { signal })
    if (!res.ok) throw new Error(`${url.replace(/^.*\//, '')}: HTTP ${res.status}`)
    return res
  }
  const queue: Promise<Response[]>[] = []
  // a fetch that fails while it waits in the queue must not count as unhandled before its turn comes
  const push = (it: ZipItem) => {
    const p = Promise.all(it.files.map((f) => get(f.url)))
    p.catch(() => {})
    queue.push(p)
  }
  items.slice(0, AHEAD).forEach(push)
  for (let i = 0; i < items.length; i++) {
    const res = await queue.shift()!
    if (i + AHEAD < items.length) push(items[i + AHEAD])
    // counted when the zip takes the item (the sizes come from the headers): a part limit then sees it at once
    onItem(items[i], res.reduce((s, r) => s + Number(r.headers.get('content-length') ?? 0), 0))
    for (let j = 0; j < res.length; j++) yield { name: `${items[i].files[j].name}`, input: res[j], last: j === res.length - 1 }
  }
}

const manifestFile = (dir: string, label: string, items: ZipItem[]) => ({
  name: `${dir}/manifest.json`,
  input: JSON.stringify(
    { label, created: new Date().toISOString(), note: 'Place each PNG by its JSON wcs (the API can render a box larger than asked).', items: items.map((i) => i.manifest) },
    null,
    1,
  ),
})

type SaveFilePicker = (o: { suggestedName: string; types: { description: string; accept: Record<string, string[]> }[] }) => Promise<{
  createWritable: () => Promise<WritableStream<Uint8Array>>
}>

export const canStreamToDisk = () => typeof (window as unknown as { showSaveFilePicker?: unknown }).showSaveFilePicker === 'function'

/**
 * Write items to zip files. Call it straight from a click handler: the file picker needs the user's click, so a
 * list that must load first comes as a function, called after the picker. Resolves with the number of items
 * written; rejects on a failed fetch, or with an AbortError on cancel.
 */
export async function saveZip(
  label: string,
  source: ZipItem[] | (() => Promise<ZipItem[]>),
  onProgress: (p: ZipProgress) => void,
  signal: AbortSignal,
): Promise<number> {
  const d = new Date()
  const p2 = (x: number) => String(x).padStart(2, '0')
  const stamp = `${d.getFullYear()}${p2(d.getMonth() + 1)}${p2(d.getDate())}-${p2(d.getHours())}${p2(d.getMinutes())}` // local time
  const dir = safe(`${label}_${stamp}`)
  const prog: ZipProgress = { done: 0, total: 0, bytes: 0 }
  const tick = (_: ZipItem, bytes: number) => {
    prog.done++
    prog.bytes += bytes
    onProgress({ ...prog })
  }
  const load = async () => {
    const items = typeof source === 'function' ? await source() : source
    prog.total = items.length
    onProgress({ ...prog })
    return items
  }
  const prefix = (e: Entry) => ({ name: `${dir}/${e.name}`, input: e.input })

  if (canStreamToDisk()) {
    if (Array.isArray(source) && !source.length) return 0
    const pick = (window as unknown as { showSaveFilePicker: SaveFilePicker }).showSaveFilePicker
    const handle = await pick({ suggestedName: `${dir}.zip`, types: [{ description: 'Zip archive', accept: { 'application/zip': ['.zip'] } }] })
    const out = await handle.createWritable()
    const items = await load().catch(async (e) => {
      await out.abort()
      throw e
    })
    async function* all() {
      yield manifestFile(dir, label, items)
      for await (const e of entries(items, signal, tick)) yield prefix(e)
    }
    // pipeTo aborts the file on cancel or error: no half-written zip stays under the chosen name
    await makeZip(all()).pipeTo(out, { signal })
    return items.length
  }

  // fallback: zips in memory, one part per PART_BYTES; each part has the manifest of its own items
  const items = await load()
  let i = 0
  let part = 1
  while (i < items.length) {
    const start = i
    let size = 0
    const mine: ZipItem[] = []
    prog.part = part
    // the fetches ahead of a part's last item are cancelled when the part closes; the next part fetches them again
    const ac = new AbortController()
    const stop = () => ac.abort()
    signal.addEventListener('abort', stop)
    const gen = entries(items.slice(start), ac.signal, (it, bytes) => {
      size += bytes
      mine.push(it)
      tick(it, bytes)
    })
    const label_ = `${label} part ${part}`
    async function* limited() {
      for await (const e of gen) {
        yield prefix(e)
        if (e.last && size >= partBytes()) break
      }
      yield manifestFile(dir, label_, mine)
    }
    try {
      const blob = await new Response(makeZip(limited())).blob()
      const more = start + mine.length < items.length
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
  return items.length
}

/** The finished renders of this browser as a zip (see saveZip). */
export const saveRendersZip = (label: string, renders: RenderJob[], onProgress: (p: ZipProgress) => void, signal: AbortSignal) =>
  saveZip(label, zipRenders(renders).map(renderItem), onProgress, signal)
