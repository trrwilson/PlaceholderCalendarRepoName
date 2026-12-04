import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'

// One id per production build, baked into the bundle and written beside it as
// version.json. The running kiosk polls that file and reloads itself when a
// redeploy (scripts/restart-dev.ps1) swaps in a different build — see
// src/buildReload.ts.
const buildId = new Date().toISOString()

function buildVersionFile(): Plugin {
  return {
    name: 'mission-control-build-version',
    apply: 'build',
    generateBundle() {
      this.emitFile({ type: 'asset', fileName: 'version.json', source: JSON.stringify({ build_id: buildId }) })
    },
  }
}

// https://vite.dev/config/
export default defineConfig({
  plugins: [react(), buildVersionFile()],
  define: { __BUILD_ID__: JSON.stringify(buildId) },
  // onnxruntime-web (wake-word detector, lazy-loaded) locates its own .wasm/.mjs
  // siblings via import.meta.url; pre-bundling breaks that path. Excluding it
  // keeps those served same-origin from node_modules — no CDN (CSP + offline).
  optimizeDeps: { exclude: ['onnxruntime-web'] },
  server: {
    proxy: {
      '/api': { target: 'http://127.0.0.1:8001', changeOrigin: true, ws: true },
    },
  },
})
