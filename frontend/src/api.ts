/** Same-origin JSON transport. Credentials and team selection are supplied by the session. */
export interface RequestOptions extends Omit<RequestInit, 'headers'> {
  headers?: Record<string, string>
  encode?: boolean
}

function readable(detail: unknown): unknown {
  if (!Array.isArray(detail)) return detail
  const messages = detail.map(d => d?.msg).filter((m): m is string => typeof m === 'string')
  return messages.length ? messages.join('; ') : detail
}

export class ApiError extends Error {
  public detail: unknown
  constructor(public status: number, detail: unknown = undefined) {
    const shown = readable(detail)
    super(typeof shown === 'string' ? shown : `HTTP ${status}`)
    this.detail = shown
  }
}

function encodeBody(body: string): string {
  const bytes = new TextEncoder().encode(body)
  // Avoid argument spreading: imported skill folders can exceed the engine's argument limit.
  let binary = ''
  for (const byte of bytes) binary += String.fromCharCode(byte)
  return btoa(binary)
}

type Transport = [
  path: string,
  opts: RequestOptions,
  headers: Record<string, string>,
  expired: () => void,
  sessionMode: () => boolean,
]

export async function requestJson<T = unknown>(...args: Transport): Promise<T> {
  return (await request(...args)).json()
}

export async function requestBlob(...args: Transport): Promise<Blob> {
  return (await request(...args)).blob()
}

async function request(...[path, opts, headers, expired, sessionMode]: Transport): Promise<Response> {
  const { encode, ...rest } = opts
  const init: RequestInit = {
    credentials: 'include',
    ...rest,
    headers: { ...headers, ...opts.headers },
  }
  if (encode && typeof opts.body === 'string') {
    init.body = encodeBody(opts.body)
    init.headers = { ...headers, ...opts.headers, 'X-Treg-Body-Encoding': 'base64' }
  }
  let response = await fetch(path, init)
  if (response.status === 403 && typeof opts.body === 'string' && !encode &&
      response.headers.get('content-type')?.includes('html')) {
    try {
      response = await fetch(path, {
        ...init,
        body: encodeBody(opts.body),
        headers: { ...headers, ...opts.headers, 'X-Treg-Body-Encoding': 'base64' },
      })
    } catch {
      throw new ApiError(403, 'The edge blocked this request and the encoded retry failed - try a smaller folder')
    }
  }
  if (response.status === 401 && sessionMode() && !path.startsWith('/auth/')) {
    expired()
    // Navigation replaces the application; do not run downstream success handlers meanwhile.
    return new Promise(() => {})
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null)
    throw new ApiError(response.status, body?.detail)
  }
  return response
}

/** A dashboard report refused with 429 (its server-side gate is full, or it ran out of time) is
 * retried after each wait in turn; any other failure, or the last refusal, is thrown. */
export async function withReportRetry<T>(
  run: () => Promise<T>,
  waitsMs: readonly number[] = [1000, 2000, 4000],
  sleep: (ms: number) => Promise<void> = ms => new Promise(resolve => setTimeout(resolve, ms)),
): Promise<T> {
  for (let attempt = 0; ; attempt++) {
    try {
      return await run()
    } catch (err) {
      if (!(err instanceof ApiError) || err.status !== 429 || attempt >= waitsMs.length) throw err
      await sleep(waitsMs[attempt])
    }
  }
}
