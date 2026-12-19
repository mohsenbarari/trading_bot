import { defineConfig, type HtmlTagDescriptor, type Plugin } from 'vite'
import vue from '@vitejs/plugin-vue'

// The standalone customer storefront build intentionally ships without a PWA
// plugin: the backend serves `/manifest.webmanifest` per tenant and injects the
// manifest link, title, theme-color and bootstrap payload into this shell.
const buildOutDir = process.env.STOREFRONT_BUILD_OUT_DIR?.trim() || '../storefront_dist'
const devProxyTarget = process.env.VITE_DEV_PROXY_TARGET?.trim() || 'http://127.0.0.1:8000'

// Preload the emitted Vazirmatn variable font with a relative same-origin path.
function preloadVariableFontPlugin(): Plugin {
  return {
    name: 'preload-variable-font',
    enforce: 'post',
    transformIndexHtml: {
      order: 'post',
      handler(_html, ctx) {
        const bundle = ctx.bundle
        if (!bundle) return []
        const tags: HtmlTagDescriptor[] = []
        for (const fileName of Object.keys(bundle)) {
          if (/^assets\/Vazirmatn.*\.woff2$/.test(fileName)) {
            tags.push({
              tag: 'link',
              attrs: {
                rel: 'preload',
                as: 'font',
                type: 'font/woff2',
                href: '/' + fileName,
                crossorigin: '',
              },
              injectTo: 'head',
            })
          }
        }
        return tags
      },
    },
  }
}

export default defineConfig({
  plugins: [vue(), preloadVariableFontPlugin()],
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
