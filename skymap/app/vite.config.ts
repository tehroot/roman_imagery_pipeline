import http from 'node:http'
import react from '@vitejs/plugin-react'
import { defineConfig, loadEnv } from 'vite'

// Proxy targets come from the environment or from the git-ignored file .env.local in this directory
// (see skymap/README.md). The defaults are local ports: an ssh tunnel or a local server.
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, import.meta.dirname, '')
  // Pipeline HiPS products. The app requests them at ./roman-hips/ (src/data.ts).
  const hipsTarget = env.ROMAN_HIPS_PROXY || 'http://127.0.0.1:8765'
  // The render API: the app's API calls go through this proxy, so they do not wait behind the live-tile requests
  // (the browser opens at most 6 connections per server; the live tiles use the API server's address directly).
  const apiTarget = env.SKYBOX_API_PROXY || 'http://127.0.0.1:8770'
  // Keep-alive: the proxy reuses its connections instead of opening one per request. Bursts of new connections from
  // this Mac lose packets on the way to the LAB network (2026-12-09: connect stalls of 1 to 19 s, ETIMEDOUT); reused
  // connections do not. 16 per target, so the job long polls (?wait=20 and 60) leave room for file downloads.
  const agent = () => new http.Agent({ keepAlive: true, maxSockets: 16 })
  const proxy = {
    '/roman-hips': { target: hipsTarget, changeOrigin: true, agent: agent(), rewrite: (p: string) => p.replace(/^\/roman-hips/, '') },
    '/skybox-api': { target: apiTarget, changeOrigin: true, agent: agent(), rewrite: (p: string) => p.replace(/^\/skybox-api/, '') },
  }
  return {
    // base './' so the built app works from any path (local server, C240, file share)
    base: './',
    plugins: [react()],
    server: { host: '127.0.0.1', port: 5174, proxy },
    preview: { host: '127.0.0.1', port: 4174, proxy },
    build: { chunkSizeWarningLimit: 4000 },
  }
})
