// Member login (Cognito, OpenID Connect code flow with PKCE) and calls to the cloud job API (/api/*).
// docs/login-and-mfa.md describes the flow and the rules. In short:
// - The hosted login pages (password, TOTP) are Cognito's; the app never shows a password field.
// - The token request goes to ./oauth2/token on the app's own address: CloudFront (and the dev and preview
//   servers) pass it to the login domain, so the CSP needs no login host and the site domain stays out of the repo.
//   The sign-in and sign-out pages are normal navigations to the login domain.
// - Tokens live in sessionStorage (closing the tab ends the session); the refresh token renews them, never an iframe.
// - The app shows the groups for display only; the API decides what a member may do.
// The library (oidc-client-ts, Apache-2.0) loads only when needed: a sign-in, the return from the login pages,
// or a session that already exists in this tab.

import type { User, UserManager } from 'oidc-client-ts'

const CLIENT_ID = import.meta.env.VITE_AUTH_CLIENT_ID as string | undefined
const ISSUER = import.meta.env.VITE_AUTH_ISSUER as string | undefined
const LOGIN_URL = (import.meta.env.VITE_AUTH_LOGIN_URL as string | undefined)?.replace(/\/$/, '')

/** The build has a login configuration (VITE_AUTH_* at build time). Without one, the app shows no sign-in. */
export const authConfigured = !!(CLIENT_ID && ISSUER && LOGIN_URL)

/** The app's root URL: the callback and sign-out URL. It must equal one of the app client's URLs exactly. */
const APP_URL = new URL(import.meta.env.BASE_URL, window.location.href).toString()
/** The cloud job API, on the app's own address (CloudFront /api/*; the dev and preview servers proxy it). */
export const CLOUD_API = new URL('api/', APP_URL).toString()

export interface Member {
  email: string
  /** cognito:groups of the ID token: for display only. */
  groups: string[]
  /** Seconds since the epoch when the access token expires. */
  expiresAt: number | null
}

let manager: Promise<UserManager> | null = null
function getManager(): Promise<UserManager> {
  manager ??= import('oidc-client-ts').then(
    ({ UserManager, WebStorageStateStore }) =>
      new UserManager({
        authority: ISSUER!,
        // the metadata in full: no discovery request (the CSP has no Cognito host), and the token endpoint on the
        // app's own address
        metadata: {
          issuer: ISSUER!,
          authorization_endpoint: `${LOGIN_URL}/oauth2/authorize`,
          token_endpoint: new URL('oauth2/token', APP_URL).toString(),
          revocation_endpoint: new URL('oauth2/revoke', APP_URL).toString(),
          end_session_endpoint: `${LOGIN_URL}/logout`,
        },
        client_id: CLIENT_ID!,
        redirect_uri: APP_URL,
        post_logout_redirect_uri: APP_URL,
        response_type: 'code',
        scope: 'openid email',
        userStore: new WebStorageStateStore({ store: window.sessionStorage }),
        // the PKCE verifier and the state of a sign-in in progress: this tab only (the library default is localStorage)
        stateStore: new WebStorageStateStore({ store: window.sessionStorage }),
        // renew with the refresh token shortly before the access token expires (no hidden iframe)
        automaticSilentRenew: true,
        loadUserInfo: false,
        monitorSession: false,
      }),
  )
  return manager
}

const memberOf = (u: User | null): Member | null =>
  u && !u.expired
    ? {
        email: String(u.profile.email ?? u.profile.sub),
        groups: ((u.profile['cognito:groups'] as string[] | undefined) ?? []).slice().sort(),
        expiresAt: u.expires_at ?? null,
      }
    : null

/** A session of this tab may exist: then the library loads at start-up to read and renew it. */
const sessionKey = () => `oidc.user:${ISSUER}:${CLIENT_ID}`
export const mayHaveSession = () => authConfigured && sessionStorage.getItem(sessionKey()) != null

/** The URL is the return from the login pages (?code=…&state=…, or ?error=…). */
export const isCallback = () => {
  const q = new URLSearchParams(window.location.search)
  return authConfigured && q.has('state') && (q.has('code') || q.has('error'))
}

const ERROR_KEY = 'skymap.auth.error'
/** OAuth 2.0 error codes (RFC 6749 4.1.2.1) that the sign-in can return, as fixed texts. */
const SIGNIN_ERRORS: Record<string, string> = {
  access_denied: 'the sign-in was cancelled or refused',
  invalid_request: 'the login service refused the request',
  unauthorized_client: 'the login service refused this app',
  unsupported_response_type: 'the login service refused the request',
  invalid_scope: 'the login service refused the request',
  server_error: 'the login service had an error; try again',
  temporarily_unavailable: 'the login service is not available now; try again later',
}

/**
 * Finish a return from the login pages: exchange the code (with the PKCE verifier), then remove ?code and ?state
 * from the address bar (a reload must not send a used code again) and restore the view (#ra=…&dec=…&fov=…) that
 * the sign-in carried. Call it before the app reads the URL.
 */
export async function completeCallback(): Promise<void> {
  const q = new URLSearchParams(window.location.search)
  let hash = ''
  try {
    // the page shows a fixed text for a known error code, never the URL's own text (a crafted link could set it)
    if (q.has('error')) throw new Error(SIGNIN_ERRORS[q.get('error') ?? ''] ?? 'the login service returned an error')
    const u = await (await getManager()).signinRedirectCallback()
    hash = (u.state as { hash?: string } | undefined)?.hash ?? ''
  } catch (e) {
    sessionStorage.setItem(ERROR_KEY, e instanceof Error ? e.message : String(e))
  }
  window.history.replaceState(null, '', new URL(APP_URL).pathname + hash)
}

/** The message of a failed sign-in, once (then it is gone). */
export function takeSignInError(): string | null {
  const m = sessionStorage.getItem(ERROR_KEY)
  sessionStorage.removeItem(ERROR_KEY)
  return m
}

/** The signed-in member of this tab, or null. */
export async function currentMember(): Promise<Member | null> {
  if (!authConfigured) return null
  return memberOf(await (await getManager()).getUser())
}

/** Changes of the member (sign-in, renewal, expiry, sign-out). Returns the unsubscribe function. */
export function onMemberChange(f: (m: Member | null) => void): () => void {
  if (!authConfigured) return () => {}
  let off = () => {}
  let gone = false
  void getManager().then((mgr) => {
    if (gone) return
    const loaded = (u: User) => f(memberOf(u))
    const unloaded = () => f(null)
    mgr.events.addUserLoaded(loaded)
    mgr.events.addUserUnloaded(unloaded)
    mgr.events.addAccessTokenExpired(unloaded)
    mgr.events.addSilentRenewError(unloaded)
    off = () => {
      mgr.events.removeUserLoaded(loaded)
      mgr.events.removeUserUnloaded(unloaded)
      mgr.events.removeAccessTokenExpired(unloaded)
      mgr.events.removeSilentRenewError(unloaded)
    }
  })
  return () => {
    gone = true
    off()
  }
}

/** Go to the login pages; the current view (URL hash) comes back with the member. */
export async function signIn(): Promise<void> {
  await (await getManager()).signinRedirect({ state: { hash: window.location.hash } })
}

/**
 * Sign out: revoke the refresh token (./oauth2/revoke, so it cannot renew the tokens again), delete the tokens of
 * this tab, then end Cognito's own session cookie on its /logout page, which comes back to the app. Cognito's
 * logout takes client_id and logout_uri (it must equal one of the client's URLs).
 */
export async function signOut(): Promise<void> {
  const mgr = await getManager()
  await mgr.revokeTokens(['refresh_token']).catch(() => {}) // the sign-out goes on if the revoke fails
  await mgr.removeUser()
  const u = new URL(`${LOGIN_URL}/logout`)
  u.searchParams.set('client_id', CLIENT_ID!)
  u.searchParams.set('logout_uri', APP_URL)
  window.location.assign(u.toString())
}

export class AuthError extends Error {
  readonly status: number
  /** The answer came from the API (JSON); false: from CloudFront's WAF (plain text: region, rate limit, breaker). */
  readonly fromApi: boolean
  /** A 400 of an analysis with regions: the refused region (null: a problem of the whole list); else undefined. */
  region?: string | null
  constructor(message: string, status: number, fromApi = true) {
    super(message)
    this.status = status
    this.fromApi = fromApi
  }
}

/**
 * The body of an /api answer: JSON from the API, or plain text from CloudFront's WAF (403 "This service is not
 * available in your region.", 429 "Too many requests…", 503 "Temporarily unavailable…"). `error` is the text to show.
 */
async function readAnswer<T>(r: Response, what: string): Promise<{ body: T & { error?: string }; error: string; fromApi: boolean }> {
  const text = await r.text().catch(() => '')
  try {
    const body = JSON.parse(text) as T & { error?: string; message?: string }
    return { body, error: body.error ?? body.message ?? `${what}: HTTP ${r.status}`, fromApi: true }
  } catch {
    const t = text.trim()
    return { body: {} as T & { error?: string }, error: t && t.length < 200 && !t.startsWith('<') ? t : `${what}: HTTP ${r.status}`, fromApi: false }
  }
}

/**
 * One token renewal at a time for the calls of this tab: several job rows poll at once, and with refresh token
 * rotation each refresh token works once, so parallel renewals with the same token would fail. The library's own
 * renewal (automaticSilentRenew, shortly before expiry) is separate; the user pool's rotation grace period covers
 * an overlap with it.
 */
let renewing: Promise<User | null> | null = null
function renewOnce(mgr: UserManager): Promise<User | null> {
  renewing ??= mgr
    .signinSilent()
    .catch(() => null)
    .finally(() => {
      renewing = null
    })
  return renewing
}

/**
 * A cloud API call with the member's access token (never the ID token). On HTTP 401 it renews the tokens once and
 * repeats the call once; a second 401 means the member must sign in again (AuthError 401).
 */
export async function cloudFetch(path: string, init: RequestInit = {}, signal?: AbortSignal): Promise<Response> {
  const mgr = await getManager()
  const call = async (u: User | null) => {
    if (!u || u.expired) throw new AuthError('sign in to use the cloud job API', 401)
    const headers = new Headers(init.headers)
    headers.set('Authorization', `Bearer ${u.access_token}`)
    return fetch(new URL(path.replace(/^\//, ''), CLOUD_API).toString(), { ...init, headers, signal })
  }
  let user = await mgr.getUser()
  if (user?.expired && user.refresh_token) user = await renewOnce(mgr)
  let r = await call(user)
  if (r.status === 401 && user?.refresh_token) {
    // a renewal that another call finished meanwhile is used as it is
    const now = await mgr.getUser()
    user = now && !now.expired && now.access_token !== user.access_token ? now : await renewOnce(mgr)
    r = await call(user)
  }
  if (r.status === 401) throw new AuthError('the sign-in has expired: sign in again', 401)
  return r
}

/** One cloud job, as GET /api/jobs lists it (src/roman_pipeline/cloud/jobs.py view()). */
export interface CloudJob {
  id: string
  kind: string
  status: string
  label?: string
  created: number
  started?: number
  finished?: number
  stage?: string
  detail?: string
  error?: string
  /** An analysis job that failed on a region: its name. */
  error_region?: string
  elapsed_s?: number
  cancel_requested?: boolean
  /** Progress of the running step (same fields as the local API's; the worker writes it at most every 10 s). */
  progress?: import('./skybox').JobProgress | null
  /** 1 = the next job to start. */
  queue_position?: number | null
  spec?: Record<string, unknown>
  result?: { files?: { name?: string; s3_key?: string; url?: string; bytes?: number }[] } & Record<string, unknown>
}

/** The member's cloud jobs, newest first as the API gives them. */
export async function myCloudJobs(signal?: AbortSignal): Promise<CloudJob[]> {
  const r = await cloudFetch('jobs', {}, signal)
  const { body, error, fromApi } = await readAnswer<{ jobs?: CloudJob[] }>(r, '/api/jobs')
  if (!r.ok) throw new AuthError(error, r.status, fromApi)
  return body.jobs ?? []
}

/** The member as the API sees it (GET /api/me): the groups, the tier and its limits. */
export interface CloudMe {
  sub: string
  email?: string
  groups: string[]
  /** In a member group: can submit jobs. */
  member: boolean
  tier: 'member' | 'trusted' | null
  limits: { jobs_per_day?: number; active_jobs?: number; max_budget_gb?: number; max_export_side?: number; max_upload_bytes?: number; runtime_s?: Record<string, number> } | null
}

export async function cloudMe(signal?: AbortSignal): Promise<CloudMe> {
  const r = await cloudFetch('me', {}, signal)
  const { body, error, fromApi } = await readAnswer<CloudMe>(r, '/api/me')
  if (!r.ok) throw new AuthError(error, r.status, fromApi)
  return body
}

/** Send a job to the cloud job API (POST /api/jobs). The API checks the spec and the member's limits. */
export async function submitCloudJob(kind: 'skybox' | 'batch' | 'export' | 'composite' | 'analyze', spec: Record<string, unknown>, label: string): Promise<CloudJob> {
  const r = await cloudFetch('jobs', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ kind, spec, label }) })
  const { body, error, fromApi } = await readAnswer<CloudJob & { region?: string | null }>(r, '/api/jobs')
  if (!r.ok) {
    const e = new AuthError(error, r.status, fromApi)
    if (r.status === 400 && 'region' in body) e.region = body.region ?? null
    throw e
  }
  return body
}

/** One cloud job (GET /api/jobs/{id}): with download URLs for the result files of an export. */
export async function getCloudJob(id: string, signal?: AbortSignal): Promise<CloudJob> {
  const r = await cloudFetch(`jobs/${encodeURIComponent(id)}`, {}, signal)
  const { body, error, fromApi } = await readAnswer<CloudJob>(r, `/api/jobs/${id}`)
  if (!r.ok) throw new AuthError(error, r.status, fromApi)
  return body
}

export async function cancelCloudJob(id: string): Promise<CloudJob> {
  const r = await cloudFetch(`jobs/${encodeURIComponent(id)}/cancel`, { method: 'POST' })
  const { body, error, fromApi } = await readAnswer<CloudJob>(r, 'cancel')
  if (!r.ok) throw new AuthError(error, r.status, fromApi)
  return body
}

/** GET /api/health (public, no token): the home worker, and whether public (anonymous) rendering is open. */
export interface CloudHealth {
  worker: 'online' | 'offline' | null
  /** busy: the public queue is full or the daily public total is reached; closed: off (also before the region lock). */
  public: 'open' | 'busy' | 'closed'
}

export async function cloudHealth(signal?: AbortSignal): Promise<CloudHealth> {
  try {
    const r = await fetch(new URL('health', CLOUD_API).toString(), { signal })
    if (!r.ok || !(r.headers.get('content-type') ?? '').includes('json')) return { worker: null, public: 'closed' }
    const j = (await r.json()) as { status?: string; public?: string }
    return {
      worker: j.status === 'online' ? 'online' : j.status === 'offline' ? 'offline' : null,
      public: j.public === 'open' || j.public === 'busy' ? j.public : 'closed',
    }
  } catch (e) {
    if (signal?.aborted) throw e
    return { worker: null, public: 'closed' }
  }
}

/** The home worker only (see cloudHealth). */
export const cloudWorker = (signal?: AbortSignal) => cloudHealth(signal).then((h) => h.worker)

// ---- public (anonymous) renders: POST /api/public/jobs; the job token in the header X-Job-Token. The server forces
// local data only (no MAST downloads), skybox only, a 5-min limit, and per-IP and daily limits.

/** An error of the public job API; `retryAfterS` with a 429 (rate limit, queue full, daily total). */
export class PublicJobError extends Error {
  readonly status: number
  readonly reason?: string
  readonly retryAfterS?: number
  constructor(message: string, status: number, reason?: string, retryAfterS?: number) {
    super(message)
    this.status = status
    this.reason = reason
    this.retryAfterS = retryAfterS
  }
}

const PUBLIC_REASON: Record<string, string> = {
  rate_limit: 'the limit of public renders from your address is reached',
  queue_full: 'the public queue is full',
  daily_cap: 'the daily total of public renders is reached',
}

async function publicCall(path: string, init: RequestInit = {}, token?: string, signal?: AbortSignal): Promise<CloudJob & { token?: string }> {
  const headers = new Headers(init.headers)
  if (token) headers.set('X-Job-Token', token)
  const r = await fetch(new URL(`public/${path}`, CLOUD_API).toString(), { ...init, headers, signal })
  const { body, error, fromApi } = await readAnswer<CloudJob & { token?: string; reason?: string; retry_after_s?: number }>(r, '/api/public/jobs')
  if (r.ok) return body
  const after = body.retry_after_s ?? (Number(r.headers.get('Retry-After')) || undefined)
  const why = body.reason ? PUBLIC_REASON[body.reason] : undefined
  const wait = after ? `; try again in ${after < 90 ? `${Math.ceil(after)} s` : `${Math.ceil(after / 60)} min`}` : ''
  // WAF answers (plain text) pass through: "Too many requests…", "Temporarily unavailable…", the region text
  const msg = !fromApi
    ? error
    : r.status === 429
      ? `Public rendering is busy: ${why ?? 'try again later'}${wait}.`
      : r.status === 404
        ? 'This public job is no longer available.'
        : error
  throw new PublicJobError(msg, r.status, body.reason, after)
}

/** Submit a public skybox render. The answer carries the job token (only here): keep it to follow the job. */
export const submitPublicJob = (spec: Record<string, unknown>, label: string) =>
  publicCall('jobs', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ kind: 'skybox', spec, label }) })
export const getPublicJob = (id: string, token: string, signal?: AbortSignal) => publicCall(`jobs/${encodeURIComponent(id)}`, {}, token, signal)
export const cancelPublicJob = (id: string, token: string) => publicCall(`jobs/${encodeURIComponent(id)}/cancel`, { method: 'POST' }, token)

/** A key of a site file: under data/, plain path parts only (no "..", no scheme, no host). */
export const isSiteFile = (s3Key: string) => /^\/?data(\/[A-Za-z0-9_-][A-Za-z0-9._-]*)+$/.test(s3Key) && !s3Key.split('/').includes('..')
/** A file of a finished cloud render (result.files[].s3_key under data/): CloudFront serves data/skybox/ on the site. */
export function cloudFileUrl(s3Key: string): string {
  if (!isSiteFile(s3Key)) throw new Error('the job result has a file outside the site data')
  return new URL(s3Key.replace(/^\//, ''), APP_URL).toString()
}

// ---- local coverage for public renders (data/catalog/local_cells.json, published by the C240): the same rule as
// the API's check (cloud/api.py _covered), so the app can disable "Render view" where a public render would fail.

export interface LocalCell {
  f: string
  ra: number
  dec: number
  /** Radius in arcmin. */
  r: number
}

let localCells: Promise<LocalCell[] | null> | null = null
/** The published local Roman cells, once per page; null when the file does not load (the API still decides). */
export function loadLocalCells(): Promise<LocalCell[] | null> {
  localCells ??= fetch(new URL('data/catalog/local_cells.json', APP_URL).toString())
    .then((r) => (r.ok ? (r.json() as Promise<{ cells?: LocalCell[] }>) : null))
    .then((j) => j?.cells ?? null)
    .catch(() => null)
  return localCells
}

const D2R = Math.PI / 180
const sepArcmin = (ra1: number, dec1: number, ra2: number, dec2: number) =>
  (Math.acos(Math.min(1, Math.max(-1, Math.sin(dec1 * D2R) * Math.sin(dec2 * D2R) + Math.cos(dec1 * D2R) * Math.cos(dec2 * D2R) * Math.cos((ra1 - ra2) * D2R)))) / D2R) * 60

/** A local cell of a requested filter (any, with none) overlaps the box: w, h in arcmin. Partial coverage is enough. */
export function publicCovered(cells: LocalCell[], box: { ra: number; dec: number; w: number; h: number }, filters: string[]): boolean {
  const half = 0.5 * Math.hypot(box.w, box.h)
  const want = new Set(filters.map((f) => f.toUpperCase()))
  return cells.some((c) => (!want.size || want.has(c.f)) && sepArcmin(box.ra, box.dec, c.ra, c.dec) <= half + c.r)
}
