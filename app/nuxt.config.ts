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

  // Local-only backend API. `apiBase` defaults to `/api` (same origin); in dev
  // the Nitro proxy below forwards `/api` + `/static` to the Flask backend on
  // :8900. Exposed via `public` so `useApi` can build URLs in both the browser
  // and during SSR.
  runtimeConfig: {
    public: {
      apiBase: '/api'
    }
  },

  nitro: {
    devProxy: {
      '/api': {
        target: 'http://localhost:8900',
        changeOrigin: true
      },
      '/static': {
        target: 'http://localhost:8900',
        changeOrigin: true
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
