import { readFileSync } from 'node:fs'
import { loadEnv } from 'vite'
import { releaseApiOrigin } from './config.ts'

// Check the tested artifact in place. Rebuilding here could publish different bytes.
const env = loadEnv('production', process.cwd(), 'VITE_API_BASE_URL')
const origin = releaseApiOrigin(env.VITE_API_BASE_URL)
const expected = readFileSync('public/_headers', 'utf8').replace('__API_ORIGIN__', origin)
if (readFileSync('dist/_headers', 'utf8') !== expected)
  throw Error('Static headers do not match the release API. Run npm run build and retest.')
