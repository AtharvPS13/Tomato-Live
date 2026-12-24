export function apiOrigin(value = 'http://localhost:8080') {
  if (value === 'http://localhost:8080') return value
  const url = new URL(value)
  if (
    url.protocol !== 'https:' ||
    url.origin !== value ||
    url.port === '0' ||
    !/^https:\/\/[a-z0-9.-]+(:[0-9]+)?$/.test(value)
  )
    throw Error('VITE_API_BASE_URL must be an exact HTTPS origin or http://localhost:8080')
  return url.origin
}
