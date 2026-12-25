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

export function releaseApiOrigin(value?: string) {
  const origin = apiOrigin(value)
  const { protocol, hostname } = new URL(origin)
  if (
    protocol !== 'https:' ||
    !hostname.includes('.') ||
    hostname.endsWith('.localhost') ||
    hostname.length > 253 ||
    hostname.split('.').some((label) => !/^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/.test(label)) ||
    /^127\.\d+\.\d+\.\d+$/.test(hostname) ||
    hostname === '0.0.0.0'
  )
    throw Error('Set VITE_API_BASE_URL to the hosted HTTPS API origin before publishing.')
  return origin
}
