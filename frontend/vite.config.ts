import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vitest/config'

export default defineConfig({
  plugins: [vue()],
  server: {
    host: '127.0.0.1',
    port: 15173,
    strictPort: true,
    proxy: { '/api': process.env.VITE_BACKEND_PROXY || 'http://127.0.0.1:18000' },
  },
  test: { environment: 'jsdom', clearMocks: true, restoreMocks: true },
})