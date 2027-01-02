import { formatAnswer, pause, readAnswer, retryAfter, type Snapshot } from './consoleRequest'

type Stage = 'network' | 'body' | 'in_progress' | 'unavailable' | 'replay' | 'receipt'
type Outcome = 'recovered' | 'failed' | 'unavailable' | 'stopped' | 'timeout' | 'closed' | 'changed' | 'new'
type Track = (name: string, props: Record<string, string | boolean>) => void
type Detail = { error?: string, call_id?: string, charged_micro?: number }
interface History {
  call?: { status_code: number, credential_tier?: string, cost_charged_micro?: number }
  charged_micro?: number
  ledger?: { kind: string, amount_micro: number }[]
  async_task?: { status: string, reserved_micro?: number, settled_micro?: number }
}
interface Saved {
  stored: boolean
  note?: string
  response?: { status_code: number, body_text: string, next_offset?: number }
  download_url?: string
}
interface Result {
  status: number
  answer?: string | Blob
  empty?: boolean
  notice?: string
  uncertain?: boolean
  download?: string
}

const billed = (tier: string) => ['platform', 'routed', 'metered'].includes(tier)
const success = (status: number) => status >= 200 && status < 300
const callId = (id?: string | null) => typeof id === 'string' && /^[a-f0-9]{32}$/.test(id) ? id : ''
const micro = (value: unknown) => value != null && /^\d+$/.test(String(value)) && Number.isSafeInteger(Number(value)) ? Number(value) : null

function errorDetail(body: string | Blob): Detail {
  if (typeof body === 'string') {
    try { return JSON.parse(body)?.detail ?? {} } catch {}
  }
  return {}
}

const mismatch = 'This key belongs to a different request. Check Activity before starting a new call.'
const receipts: Record<string, string> = {
  too_large: 'The answer was too large to keep for replay.',
  lost: 'The replay copy is no longer available.',
  erased: 'The saved answer was erased.',
  not_retained: 'The original answer was not retained.',
  outcome_unknown: 'The outcome of the original call is unknown.',
}

export class ConsoleCall {
  private started = Date.now()
  private stage?: Stage
  private finished = false
  private polls = 0
  private replayAttempted = false
  private unavailable = false
  private providerBilled = false
  private taskKnown = false
  private nextRead = 0
  private receipt = ''
  private status = 0
  id = ''
  cost: number | null = null
  reserved: number | null = null
  pending = false
  replay = false

  constructor(private request: Snapshot, private track: Track) {}

  get onTregKey() { return billed(this.request.tier) && !this.providerBilled }
  get recovered() { return !!this.stage }
  get expired() { return Date.now() - this.started >= 24 * 60 * 60 * 1000 }

  private start(stage: Stage) {
    if (this.stage) return
    this.stage = stage
    const tier = this.request.tier
    this.track('console_call_recovery_started', {
      stage, had_call_id: !!this.id,
      access_tier: billed(tier) ? tier : ['tool', 'credential', 'byok', 'own_key'].includes(tier)
        ? 'byok' : ['anonymous', 'public'].includes(tier) ? 'public' : tier === 'sponsored' ? tier : 'unknown',
    })
  }

  finish(outcome: Outcome) {
    if (!this.stage || this.finished) return
    this.finished = true
    const seconds = (Date.now() - this.started) / 1000
    this.track('console_call_recovery_finished', {
      stage: this.stage, outcome, idempotent_replay: this.replay,
      elapsed_bucket: seconds < 5 ? 'under_5s' : seconds < 30 ? '5_30s' : seconds < 120 ? '30_120s' : '120s_plus',
      poll_count_bucket: !this.polls ? 'none' : this.polls === 1 ? 'one' : this.polls < 5 ? '2_4' : '5_plus',
    })
  }

  interrupted(notice: string): Result {
    return { status: this.status, notice, uncertain: !this.receipt && !this.expired }
  }

  private async send(signal: AbortSignal): Promise<Result | null> {
    const { method, url, headers, body } = this.request
    if (this.expired) return this.interrupted('The retry window has expired. Check Activity before starting a new call.')
    let res: Response
    try {
      res = await fetch(url, { method, headers, body, credentials: 'include', cache: 'no-store', signal })
    } catch {
      signal.throwIfAborted()
      this.start('network')
      return this.interrupted(this.onTregKey
        ? 'Connection lost. This call may still finish and be charged. Check for a saved result or retry the same request before starting a new one.'
        : 'Connection lost. Your provider may have completed and charged this request. Check Activity or your provider account before running it again.')
    }
    signal.throwIfAborted()
    const { status, headers: h } = res
    const replay = h.get('X-Treg-Idempotent-Replay') === 'true'
    const code = h.get('X-Treg-Error-Code') || h.get('X-Treg-Error')
    const ref = callId(h.get('X-Treg-Call-Id'))
    const original = micro(h.get('X-Treg-Original-Cost-Micro'))
    const cost = original ?? (replay ? null : micro(h.get('X-Treg-Cost-Micro')))
    const reserved = micro(h.get('X-Treg-Reserved-Micro'))
    if (reserved != null || (replay && !this.taskKnown && (status === 202 || h.has('X-Treg-Async')))) {
      this.pending = true
      this.reserved = reserved ?? this.reserved ?? original
    }
    this.replay ||= replay
    let value: string | Blob
    try {
      value = await readAnswer(res)
    } catch {
      signal.throwIfAborted()
      if (status === 422 && code === 'idempotency_mismatch') {
        this.start('body')
        return { status, notice: mismatch }
      }
      if (status !== 409 && code !== 'idempotency_response_unavailable') {
        if ((status === 502 || status === 503 || status === 504 || (status >= 520 && status <= 530))
        && !ref && !replay && !code) {
      // Every treg /call/ exit stamps X-Treg-Call-Id; its absence marks an edge/proxy cut while the call may still run.
      this.status = status
      this.start('network')
      return this.interrupted(this.onTregKey
        ? 'The proxy timed out or failed before the answer arrived. This call may still finish and be charged. Retry the same request before starting a new one.'
        : 'The proxy timed out or failed before the answer arrived. Your provider may have completed and charged this request. Check Activity or your provider account before running it again.')
    }
    this.id = ref || this.id
        this.cost = cost ?? this.cost
      }
      this.start('body')
      this.nextRead = Date.now() + retryAfter(h.get('Retry-After'), 0)
      if (status === 410 || h.has('X-Treg-Upstream-Failed')) this.unavailable = true
      return this.id ? null : this.interrupted('The connection closed before the answer arrived. Check Activity before running again.')
    }
    signal.throwIfAborted()
    const detail = success(status) ? {} : errorDetail(value)
    const error = code?.startsWith('idempotency_') ? code : detail.error || code
    if (status === 422 && error === 'idempotency_mismatch') {
      return { status, notice: mismatch }
    }
    if ((status === 409 && error === 'idempotency_in_progress') ||
        (status === 503 && error === 'idempotency_response_unavailable')) {
      // A refused attempt has its own X-Treg-Call-Id. Only detail identifies the owner.
      this.id = callId(detail.call_id) || this.id
      this.start(status === 409 ? 'in_progress' : 'unavailable')
      this.unavailable ||= status === 503
      this.nextRead = Date.now() + retryAfter(h.get('Retry-After'))
      if (!this.id) return this.interrupted('The original call ID is unavailable. Check Activity or retry the same request.')
      return null
    }
    if ((status === 502 || status === 503 || status === 504 || (status >= 520 && status <= 530))
        && !ref && !replay && !code) {
      // Every treg /call/ exit stamps X-Treg-Call-Id; its absence marks an edge/proxy cut while the call may still run.
      this.status = status
      this.start('network')
      return this.interrupted(this.onTregKey
        ? 'The proxy timed out or failed before the answer arrived. This call may still finish and be charged. Retry the same request before starting a new one.'
        : 'The proxy timed out or failed before the answer arrived. Your provider may have completed and charged this request. Check Activity or your provider account before running it again.')
    }
    this.id = ref || this.id
    this.status = status
    if (replay) this.start('replay')
    const reason = typeof error === 'string' ? error.replace(/^idempotency_(response_)?/, '') : ''
    if (status === 410 && Object.hasOwn(receipts, reason) && (reason !== error || replay || code)) {
      this.id = callId(detail.call_id) || this.id
      this.cost = original ?? micro(detail.charged_micro) ?? this.cost
      this.receipt = receipts[reason]!
      this.start('receipt')
      if (this.id && ['too_large', 'lost'].includes(reason)) return null
      return { status, notice: this.receipt }
    }
    if (!this.taskKnown) this.cost = cost ?? this.cost
    return { status, answer: typeof value === 'string' ? formatAnswer(value, status) : value,
      empty: h.get('X-Treg-Result-State') === 'empty' }
  }

  private read(path: string, signal: AbortSignal) {
    return fetch('/calls/' + this.id + path, {
      headers: this.request.auth, credentials: 'include', cache: 'no-store', signal,
    })
  }

  private async saved(signal: AbortSignal): Promise<Result> {
    const res = await this.read('/result?limit=20000', signal)
    signal.throwIfAborted()
    const data: Saved | null = res.ok ? await res.json() : null
    signal.throwIfAborted()
    if (data?.stored) {
      const status = data.response?.status_code ?? (success(this.status) ? this.status : 200)
      if (typeof data.response?.body_text === 'string') {
        return { status, answer: formatAnswer(data.response.body_text, status),
          notice: data.response.next_offset != null ? 'Showing the first part of the saved answer.' : this.receipt }
      }
      if (data.download_url) {
        const url = new URL(data.download_url, location.origin)
        if (['http:', 'https:'].includes(url.protocol) && url.pathname.startsWith('/m/'))
          return { status, answer: 'Saved file ready.', download: url.href }
      }
    }
    const notice = [this.receipt, data?.note || 'No saved answer is available. Check Activity.'].filter(Boolean).join(' ')
    return this.onTregKey ? this.interrupted(notice) : { status: this.status, notice }
  }

  private async recover(controller: AbortController, deadline: number): Promise<Result> {
    const { signal } = controller
    for (let n = 1; ; n++) {
      await pause(Math.max(0, this.nextRead - Date.now()), signal)
      if (Date.now() >= deadline) controller.abort('timeout')
      signal.throwIfAborted()
      this.polls++
      const res = await this.read('', signal)
      signal.throwIfAborted()
      if (!res.ok && res.status !== 404) return this.interrupted('Could not check the call. Check Activity or try again later.')
      const data: History = await res.json().catch(() => ({}))
      if (Date.now() >= deadline) controller.abort('timeout')
      signal.throwIfAborted()
      const ledger = Array.isArray(data.ledger) ? data.ledger : []
      const settled = ledger.some(e => e.kind === 'settle')
      const released = ledger.some(e => e.kind === 'release')
      if (data.call == null && !settled && !released) {
        if (this.receipt) return this.saved(signal)
        const backoff = Math.min(15000, (n + 1) * 5000) + Math.random() * 250
        this.nextRead = Date.now() + Math.max(retryAfter(res.headers.get('Retry-After'), 0), backoff)
        continue
      }
      const { call, async_task: task } = data
      this.status = call?.status_code ?? this.status
      if (task) {
        this.taskKnown = true
        this.pending = task.status === 'pending'
        this.reserved = this.pending ? micro(task.reserved_micro) ?? this.reserved : null
      }
      this.providerBilled ||= !!call?.credential_tier && !billed(call.credential_tier)
      const sum = ledger.reduce((v, e) => e.kind === 'settle' ? v - e.amount_micro : v, 0)
      const settledTask = micro(task?.settled_micro)
      const recorded = settledTask ?? micro(call?.cost_charged_micro) ?? micro(data.charged_micro)
        ?? (settled || released ? micro(sum) : null)
      if (settledTask != null) {
        this.cost = settledTask
      } else if (this.cost == null && recorded != null
          && (this.onTregKey || billed(call?.credential_tier ?? '') || settled || recorded > 0)) {
        this.cost = recorded
      }
      if (this.receipt) return this.saved(signal)
      const chargedRoute = (call?.credential_tier === 'routed' || this.request.tier === 'routed') && (this.cost ?? 0) > 0
      if (call ? !success(this.status) && !chargedRoute : !settled) {
        return { status: this.status, notice: call ? 'The original call failed.' : 'The original reservation was released.' }
      }
      if (this.onTregKey && !this.unavailable && !this.replayAttempted && !this.expired) {
        this.replayAttempted = true
        const answer = await this.send(signal)
        signal.throwIfAborted()
        if (answer) return answer
        if (!this.receipt && !this.unavailable) return this.interrupted('The saved answer is still being prepared. Check again later.')
      }
      return this.saved(signal)
    }
  }

  async execute(action: 'send' | 'check', controller: AbortController, waiting: () => void): Promise<Result> {
    const { signal } = controller
    if (action === 'send') {
      const result = await this.send(signal)
      signal.throwIfAborted()
      if (result) return result
    }
    waiting()
    const deadline = Date.now() + 150_000
    const timer = setTimeout(() => controller.abort('timeout'), 150_000)
    const clear = () => clearTimeout(timer)
    signal.addEventListener('abort', clear, { once: true })
    try {
      return await this.recover(controller, deadline)
    } catch {
      signal.throwIfAborted()
      return this.interrupted([this.receipt, 'Could not read the saved answer. Check Activity.'].filter(Boolean).join(' '))
    } finally {
      signal.removeEventListener('abort', clear)
      clear()
    }
  }
}
