import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const BACKEND_ROUTES = [
  '/health',
  '/alerts',
  '/auth',
  '/calls',
  '/queue',
  '/incidents',
  '/ambulances',
  '/patients',
  '/audit-logs',
  '/recordings',
  '/followups',
  '/admin',
  '/triage',
  '/share-location',
  '/track',
  '/sessions',
  '/exotel',
]

const proxy = Object.fromEntries(
  BACKEND_ROUTES.map((route) => [
    route,
    {
      target: 'http://127.0.0.1:8000',
      changeOrigin: true,
    },
  ])
)

proxy['/ws'] = {
  target: 'ws://127.0.0.1:8000',
  ws: true,
}

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy,
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
  },
})
