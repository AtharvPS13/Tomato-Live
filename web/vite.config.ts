import { readFileSync, writeFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'
import { apiOrigin } from './config.ts'

export default defineConfig(({ mode }) => {
  const origin = apiOrigin(loadEnv(mode, process.cwd(), 'VITE_API_BASE_URL').VITE_API_BASE_URL)
  return {
    envPrefix: 'VITE_API_BASE_URL',
    define: { 'import.meta.env.VITE_API_BASE_URL': JSON.stringify(origin) },
    server: { host: 'localhost', port: 5173, strictPort: true },
    plugins: [
      react(),
      {
        name: 'static-security-headers',
        writeBundle(options) {
          const headerPath = resolve(options.dir!, '_headers')
          writeFileSync(
            headerPath,
            readFileSync('public/_headers', 'utf8').replace('__API_ORIGIN__', origin),
          )
        },
        configurePreviewServer(server) {
          const entries = readFileSync('dist/_headers', 'utf8')
            .trim()
            .split('\n')
            .slice(1)
            .map((s) => s.trim().split(': '))
          server.middlewares.use((_req, res, next) => {
            for (const [key, value] of entries) res.setHeader(key, value)
            next()
          })
        },
      },
    ],
  }
})
