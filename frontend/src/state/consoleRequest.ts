interface Form {
  epTry: { id: string, method?: string }
  activeOrgId: number
  orgSequence: number
  epTryAuthMethod: string
  epTryAccess: { tier?: string } | null
  epTryVisibleParams: { name: string, location: string, value: string }[]
  epTryBodyType: string
  epTryBody: string
  epTryMultipart: { name: string, file: boolean, value: string }[]
  epTryFiles: Record<string, File[]>
  headers(): Record<string, string>
}

function requestKey() {
  if (crypto.randomUUID) return crypto.randomUUID()
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('')
}

export const managedHeader = (name: string) => name.toLowerCase() === 'idempotency-key'

export async function snapshot(form: Form) {
  const { activeOrgId, orgSequence, epTryAuthMethod, epTry: { id, method = 'GET' } } = form
  const tier = form.epTryAccess?.tier ?? 'unknown'
  const auth = { ...form.headers() }
  const headers = new Headers(auth)
  const query = []
  for (const { name, value, location } of form.epTryVisibleParams) {
    if (value == null || value === '') continue
    if (location === 'header' && !managedHeader(name)) headers.set(name, value)
    if (location === 'query' || location === 'path') query.push(encodeURIComponent(name) + '=' + encodeURIComponent(value))
  }
  if (epTryAuthMethod) headers.set('X-Treg-Authorization-Method', epTryAuthMethod)
  headers.set('Idempotency-Key', requestKey())
  const url = '/call/' + id + (query.length ? '?' + query.join('&') : '')
  let body: string | Blob | undefined
  if (form.epTryBodyType === 'multipart') {
    const parts = new FormData()
    for (const p of form.epTryMultipart) {
      if (p.file) {
        for (const file of form.epTryFiles[p.name] ?? []) parts.append(p.name, file, file.name)
      } else if (p.value !== '') parts.append(p.name, p.value)
    }
    // The server fingerprints multipart bytes, including the browser-generated boundary.
    const encoded = new Response(parts)
    headers.set('Content-Type', encoded.headers.get('Content-Type')!)
    body = await encoded.blob()
  } else if (method !== 'GET' && form.epTryBody.trim()) {
    body = form.epTryBody
    headers.set('Content-Type', 'application/json')
  }
  return { id, method, url, headers, body, auth, tier, activeOrgId, orgSequence, epTryAuthMethod }
}

export type Snapshot = Awaited<ReturnType<typeof snapshot>>

export function retryAfter(value: string | null, fallback = 5000) {
  if (!value) return fallback
  if (/^\d+$/.test(value)) return Number(value) * 1000
  const date = Date.parse(value)
  return Number.isFinite(date) ? Math.max(0, date - Date.now()) : fallback
}

export function pause(ms: number, signal: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    signal.throwIfAborted()
    const timer = setTimeout(ready, Math.min(ms, 180_000))
    function ready() {
      if (document.visibilityState === 'hidden') {
        document.addEventListener('visibilitychange', ready)
        return
      }
      cleanup()
      resolve()
    }
    function cleanup() {
      clearTimeout(timer)
      document.removeEventListener('visibilitychange', ready)
      signal.removeEventListener('abort', abort)
    }
    function abort() {
      cleanup()
      reject(signal.reason)
    }
    signal.addEventListener('abort', abort, { once: true })
  })
}

export function formatAnswer(text: string, status: number) {
  if (!text) return '(empty response body - status ' + status + ')'
  try { return JSON.stringify(JSON.parse(text), null, 2).slice(0, 20000) }
  catch { return text.slice(0, 8000) }
}

export function readAnswer(res: Response) {
  const type = res.headers.get('Content-Type')?.split(';')[0]?.toLowerCase() ?? ''
  return type.startsWith('audio/') || type.startsWith('image/') || type.startsWith('video/')
    || type === 'application/octet-stream' || type === 'application/pdf' ? res.blob() : res.text()
}
