import fs from 'node:fs'
import http from 'node:http'
import https from 'node:https'
import path from 'node:path'
import react from '@vitejs/plugin-react'
import { defineConfig, loadEnv, searchForWorkspaceRoot, type Connect, type Plugin } from 'vite'

const DEV_PORT = 5174
const PREVIEW_PORT = 4174
/** The page origins of the dev and preview servers. The live tiles load under the other loopback name (src/skybox.ts). */
const APP_ORIGINS = ['127.0.0.1', 'localhost'].flatMap((h) => [DEV_PORT, PREVIEW_PORT].map((p) => `http://${h}:${p}`))
const PROXIED = /^\/(skybox-api|roman-hips|hips-cds|api|oauth2)(\/|$)/
const LOOPBACK = new Set(['127.0.0.1', '::1', '::ffff:127.0.0.1'])

/**
 * The proxy adds the API token, so it serves only the app. It refuses (403, not forwarded):
 * - a caller that is not on this machine (the servers listen on loopback; this also covers a --host start),
 * - a browser request that another site started: with an Origin header, the origin must be the app's;
 *   without one, Sec-Fetch-Site must be same-origin or none (an address typed by the user).
 * A request with neither header (curl on this machine) passes. Vite's host check stops DNS rebinding.
 */
const appOnly: Connect.NextHandleFunction = (req, res, next) => {
  if (!PROXIED.test(req.url ?? '')) return next()
  const origin = req.headers.origin
  const site = req.headers['sec-fetch-site']
  const local = LOOPBACK.has(req.socket.remoteAddress ?? '')
  const fromApp = origin != null ? APP_ORIGINS.includes(origin) : site == null || site === 'same-origin' || site === 'none'
  if (local && fromApp) return next()
  res.statusCode = 403
  res.setHeader('Content-Type', 'text/plain')
  res.end('Forbidden: this proxy serves only the sky map app on this machine.\n')
}

const proxyGuard: Plugin = {
  name: 'skymap-proxy-guard',
  // middlewares added here run before Vite's own, the proxy included
  configureServer: (s) => void s.middlewares.use(appOnly),
  configurePreviewServer: (s) => void s.middlewares.use(appOnly),
}

/** Stop a build that holds the API token: it belongs only to the proxy, never in the browser files. */
const noTokenInBuild = (token: string | undefined): Plugin => ({
  name: 'skymap-no-token-in-build',
  apply: 'build',
  generateBundle(_, bundle) {
    if (!token) return
    for (const f of Object.values(bundle)) {
      const text = f.type === 'chunk' ? f.code : typeof f.source === 'string' ? f.source : Buffer.from(f.source).toString('latin1')
      if (text.includes(token)) this.error(`${f.fileName} holds the value of SKYBOX_API_TOKEN; the token must stay in the dev proxy`)
    }
  },
})

/**
 * The Content-Security-Policy of the public site: csp.txt (one line), the single source for the CloudFront security
 * headers policy. The preview server sends it too, so a build that breaks it shows violations before a release.
 * The preview adds the loopback origins of the live tiles (src/skybox.ts tileUrl), which the public site does not have.
 */
function previewCsp(): string {
  const tiles = ['127.0.0.1', 'localhost'].map((h) => `http://${h}:${PREVIEW_PORT}`).join(' ')
  const csp = fs.readFileSync(path.join(import.meta.dirname, 'csp.txt'), 'utf8').trim()
  if (csp.includes('\n')) throw new Error('csp.txt must be one line')
  return csp.replace(/(^|; )(img-src|connect-src) ([^;]*)/g, (_, sep, d, v) => `${sep}${d} ${v} ${tiles}`)
}

/**
 * Link preview tags: og:image must be an absolute URL, so the build takes the site address from SITE_URL (a GitHub
 * repository variable; the site domain stays out of git). Without it the image URL is relative (some apps resolve
 * that) and there is no og:url.
 */
function linkPreview(siteUrl: string | undefined): Plugin {
  const base = siteUrl ? siteUrl.replace(/\/?$/, '/') : ''
  return {
    name: 'link-preview',
    transformIndexHtml(html) {
      const out = html.replace('%OG_IMAGE%', `${base || './'}og-image.jpg`)
      return base ? out.replace('<meta property="og:type"', `<meta property="og:url" content="${base}" />\n    <meta property="og:type"`) : out
    },
  }
}

// Proxy targets and the API token come from the environment or from the git-ignored file .env.local in this
// directory (see skymap/README.md). The defaults are local ports: an ssh tunnel or a local server.
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, import.meta.dirname, '')
  // Pipeline HiPS products. The app requests them at ./roman-hips/ (src/data.ts).
  const hipsTarget = env.ROMAN_HIPS_PROXY || 'http://127.0.0.1:8765'
  // The render API. All API requests, live tiles and files included, go through this proxy, which adds the token.
  const apiTarget = env.SKYBOX_API_PROXY || 'http://127.0.0.1:8770'
  // The API token (header X-RP-Token). No VITE_ prefix, so Vite never puts it into the app; empty: no header.
  const token = env.SKYBOX_API_TOKEN || undefined
  // Keep-alive: the proxy reuses its connections instead of opening one per request. Bursts of new connections from
  // this Mac lose packets on the way to the LAB network (2026-12-09: connect stalls of 1 to 19 s, ETIMEDOUT); reused
  // connections do not. 16 per target, so the job long polls (?wait=20 and 60) leave room for file downloads.
  const agent = () => new http.Agent({ keepAlive: true, maxSockets: 16 })
  // Member login and the cloud job API, at the same paths as on the public site (src/auth.ts): the token and revoke
  // endpoints of the login domain, and the HTTP API. From .env.local; without them these routes are not set.
  const loginTarget = env.VITE_AUTH_LOGIN_URL?.replace(/\/$/, '') || undefined
  const cloudApiTarget = env.CLOUD_API_PROXY || undefined
  const cloudRoutes = {
    ...(loginTarget
      ? {
          '/oauth2/token': { target: loginTarget, changeOrigin: true, secure: true },
          '/oauth2/revoke': { target: loginTarget, changeOrigin: true, secure: true },
        }
      : {}),
    ...(cloudApiTarget
      ? {
          '/api': { target: cloudApiTarget, changeOrigin: true, secure: true },
          // the shared renders catalogue and the render files of the site (src/gallery.ts; public files, no token)
          '/data/catalog/renders.json': { target: cloudApiTarget, changeOrigin: true, secure: true },
          // the public target snapshot (src/targets.ts, signed-out mode)
          '/data/catalog/targets': { target: cloudApiTarget, changeOrigin: true, secure: true },
          // the public candidate releases (src/candidates.ts)
          '/data/catalog/candidates': { target: cloudApiTarget, changeOrigin: true, secure: true },
          '/data/skybox': { target: cloudApiTarget, changeOrigin: true, secure: true },
          // member files (FITS, analysis) through the site's signed route; the signature covers the site's own URL
          '/members': { target: cloudApiTarget, changeOrigin: true, secure: true },
        }
      : {}),
  }
  const proxy = {
    ...cloudRoutes,
    // CDS sky surveys (HiPS tiles) at the same path as on the public site, where CloudFront caches them (src/SkyView.tsx)
    '/hips-cds': { target: 'https://alasky.cds.unistra.fr', changeOrigin: true, secure: true, agent: new https.Agent({ keepAlive: true, maxSockets: 16 }), rewrite: (p: string) => p.replace(/^\/hips-cds/, '') },
    '/roman-hips': { target: hipsTarget, changeOrigin: true, agent: agent(), rewrite: (p: string) => p.replace(/^\/roman-hips/, '') },
    '/skybox-api': {
      target: apiTarget,
      changeOrigin: true,
      agent: agent(),
      ...(token ? { headers: { 'X-RP-Token': token } } : {}),
      rewrite: (p: string) => p.replace(/^\/skybox-api/, ''),
    },
  }
  return {
    // base './' so the built app works from any path (local server, C240, file share)
    base: './',
    plugins: [react(), proxyGuard, noTokenInBuild(token), linkPreview(env.SITE_URL)],
    // loopback only: on another address, each device on that network could use the token through the proxy
    server: {
      host: '127.0.0.1',
      port: DEV_PORT,
      strictPort: true,
      proxy,
      // the server's target vocabulary, imported by src/targets.ts (outside the app folder): this one file only
      fs: { allow: [searchForWorkspaceRoot(process.cwd()), path.resolve(import.meta.dirname, '../../src/roman_pipeline/cloud/targets_vocab.json')] },
    },
    preview: { host: '127.0.0.1', port: PREVIEW_PORT, strictPort: true, proxy, headers: { 'Content-Security-Policy': previewCsp() } },
    // fonts stay separate files (Vite inlines small files as data: URLs): the CSP has font-src 'self', no data:
    build: { chunkSizeWarningLimit: 4000, assetsInlineLimit: (file: string) => (/\.woff2?$/.test(file) ? false : undefined) },
  }
})
