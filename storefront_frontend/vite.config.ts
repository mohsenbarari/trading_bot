import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// The standalone customer storefront build intentionally ships without a PWA
// plugin: the backend serves `/manifest.webmanifest` per tenant and injects the
// manifest link, title, theme-color and bootstrap payload into this shell.
const buildOutDir = process.env.STOREFRONT_BUILD_OUT_DIR?.trim() || '../storefront_dist'
const devProxyTarget = process.env.VITE_DEV_PROXY_TARGET?.trim() || 'http://127.0.0.1:8000'

export default defineConfig({
  plugins: [vue()],
  build: {
    outDir: buildOutDir,
    emptyOutDir: true,
  },
  server: {
    proxy: {
      '/api': {
        target: devProxyTarget,
        // Keep the tenant Host header intact so subdomain storefronts resolve.
        changeOrigin: false,
        ws: true,
      },
    },
  },
})
