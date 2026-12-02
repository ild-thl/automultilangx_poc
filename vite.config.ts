import { defineConfig, loadEnv } from 'vite'

export default defineConfig(({ mode }) => ({
  server: {
    proxy: {
      '/api': loadEnv(mode, '.', '').VITE_API_PROXY_TARGET || 'http://127.0.0.1:8000',
    },
  },
}))