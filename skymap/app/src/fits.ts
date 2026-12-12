// FITS of a stored skybox render: float32 science values in MJy/sr on the render's own pixel grid, one image
// extension per filter (EXTNAME = filter), the render's WCS, header RENDKEY; no display stretch, NaN where there is no
// data. Local API: POST /renders/{key}/fits starts a job, the file is /files/<key>.fits (a second request answers at
// once). Site, signed-in members: a cloud job {"kind": "export", "spec": {"render": key}}; the file URL in the job
// result is a signed same-origin link /members/... (valid 1 hour; before 2026-12-11 evening a presigned S3 URL of 15
// minutes); each GET of the job makes a new one, so the app asks the job again after 50 minutes.
// The state is per render key and outside React: the list row and the selection card of one render show the same
// state, and a job continues when its row leaves the page.

import { useSyncExternalStore } from 'react'
import * as auth from './auth'
import * as skybox from './skybox'

export type FitsMode = 'local' | 'member'

export type FitsState =
  | { s: 'working'; text: string }
  | { s: 'done'; url: string; bytes?: number; at: number; job?: string }
  | { s: 'error'; msg: string; job?: string }

/** A cloud file URL older than this gets a new one from the job (the URL is valid for 1 hour). */
export const CLOUD_URL_TTL_MS = 50 * 60_000
const POLL_MS = 5000

const states = new Map<string, FitsState>()
const subs = new Set<() => void>()
const set = (key: string, v: FitsState) => {
  states.set(key, v)
  for (const f of subs) f()
}
const subscribe = (f: () => void) => {
  subs.add(f)
  return () => void subs.delete(f)
}

export const getFits = (key: string): FitsState | undefined => states.get(key)

export function useFits(key: string): FitsState | undefined {
  return useSyncExternalStore(subscribe, () => getFits(key))
}

/** A usable link now: a local file, or a cloud URL that is not near its end. */
export const fresh = (v: FitsState | undefined, now = Date.now()): boolean =>
  v?.s === 'done' && (v.job == null || now - v.at < CLOUD_URL_TTL_MS)

const stepText = (stage?: string, p?: skybox.JobProgress | null) => {
  const f = skybox.progressFraction(p)
  const t = (stage && skybox.STAGE_TEXT[stage]) || 'working'
  return f != null ? `${t}, ${Math.round(f * 100)} %` : t
}

/** The job itself failed: a new try starts a new job. */
class JobFailed extends Error {}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))

async function local(key: string) {
  set(key, { s: 'working', text: 'starting' })
  let v = await skybox.startRenderFits(key)
  if (!skybox.isEnded(v.status)) v = await skybox.follow(v.job, (u) => set(key, { s: 'working', text: stepText(u.stage, u.progress) }))
  const r = v.result as { fits?: string; bytes?: number } | undefined
  if (v.status !== 'done' || !r?.fits) throw new Error(v.error || v.message || `the FITS job ended: ${v.status}`)
  set(key, { s: 'done', url: skybox.fileUrl(`/files/${encodeURIComponent(r.fits)}`), bytes: r.bytes, at: Date.now() })
}

/** The .fits file of a finished cloud job: a same-origin link (/members/...) or an https URL (an older presigned S3 one). */
function cloudFile(j: auth.CloudJob): { url: string; bytes?: number } {
  const f = j.result?.files?.find((x) => x.name?.endsWith('.fits') && x.url)
  if (!f?.url) throw new Error('the FITS job has no file')
  const u = new URL(f.url, window.location.href)
  if (u.protocol !== 'https:' && !(u.origin === window.location.origin)) throw new Error('the FITS job gave an unexpected file address')
  return { url: u.toString(), bytes: f.bytes }
}

async function cloud(key: string, job?: string) {
  set(key, { s: 'working', text: job ? 'new link' : 'starting' })
  let j = job ? await auth.getCloudJob(job) : await auth.submitCloudJob('export', { render: key }, `FITS ${key}`)
  for (;;) {
    if (j.status === 'done') break
    if (j.status === 'error' || j.status === 'cancelled') throw new JobFailed(j.error || `the FITS job ended: ${j.status}`)
    set(key, { s: 'working', text: j.status === 'queued' ? (j.queue_position ? `number ${j.queue_position} in the queue` : 'queued') : stepText(j.stage, j.progress) })
    await sleep(POLL_MS)
    j = await auth.getCloudJob(j.id)
  }
  set(key, { s: 'done', ...cloudFile(j), at: Date.now(), job: j.id })
}

function message(e: unknown, mode: FitsMode): string {
  if (e instanceof auth.AuthError) {
    if (e.status === 404) return 'This render is not on the site.'
    if (e.status === 401) return 'Sign in again, then try again.'
    return e.message
  }
  const m = e instanceof Error ? e.message : String(e)
  return mode === 'local' && /no such render/i.test(m) ? 'This render is not on this server.' : m
}

/** Start (or continue) the FITS of one render. A second call while one runs does nothing. */
export function requestFits(key: string, mode: FitsMode): void {
  const v = states.get(key)
  if (v?.s === 'working' || fresh(v)) return
  // a finished cloud job whose link is old (or whose new link failed): ask the same job again, start no new job
  const job = mode === 'member' ? v?.job : undefined
  ;(mode === 'local' ? local(key) : cloud(key, job)).catch((e: unknown) =>
    // keep the job only for a link renewal that failed on the way (a failed or unknown job starts again next time)
    set(key, { s: 'error', msg: message(e, mode), job: job && !(e instanceof JobFailed) && !(e instanceof auth.AuthError && e.status === 404) ? job : undefined }),
  )
}
