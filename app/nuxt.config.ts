// https://nuxt.com/docs/api/configuration/nuxt-config
export default defineNuxtConfig({
  modules: [
    '@nuxt/eslint',
    '@nuxt/ui'
  ],

  devtools: {
    enabled: true
  },

  css: ['~/assets/css/main.css'],

  compatibilityDate: '2025-01-15',

  // Local-only backend API. `apiBase` is same-origin (`/api`). The Flask
  // backend is now API-only (no HTML) and runs on :8901 as the `clawlytics`
  // PM2 app. `devProxy` covers dev; `routeRules` covers the production SSR
  // server so `/api/**` is forwarded to Flask in both modes.
  runtimeConfig: {
    public: {
      apiBase: '/api'
    },
    // Flask API target, overridable via NUXT_BACKEND_ORIGIN env at deploy.
    backendOrigin: 'http://127.0.0.1:8901'
  },

  nitro: {
    devProxy: {
      '/api': {
        target: 'http://localhost:8901',
        changeOrigin: true
      },
      '/static': {
        target: 'http://localhost:8901',
        changeOrigin: true
      }
    },
    routeRules: {
      '/api/**': {
        proxy: `${process.env.NUXT_BACKEND_ORIGIN || 'http://127.0.0.1:8901'}/api/**`
      },
      '/static/**': {
        proxy: `${process.env.NUXT_BACKEND_ORIGIN || 'http://127.0.0.1:8901'}/static/**`
      }
    }
  },

  eslint: {
    config: {
      stylistic: {
        commaDangle: 'never',
        braceStyle: '1tbs'
      }
    }
  }
})
