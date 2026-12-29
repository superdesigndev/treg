import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { runInNewContext } from 'node:vm'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const SOURCE = readFileSync(resolve(__dirname, '../../src/treg/web/media/one-tap.js'), 'utf8')

function homepage({ arm = 'test', flagsLate = false, desktop = true, startOk = true } = {}) {
  const state = { visible: 'visible', arm: flagsLate ? undefined : arm as string | undefined, dialogOpen: false }
  const exposures: string[] = []
  const events: string[] = []
  const requests: string[] = []
  const forms: any[] = []
  const flagListeners: (() => void)[] = []
  let initialized: any = null
  const google = {
    initialize: (options: any) => { initialized = options },
    prompt: vi.fn(),
    cancel: vi.fn(),
  }
  const dialog = { classList: { contains: () => state.dialogOpen } }
  const window: any = {
    innerHeight: 900, scrollY: 0,
    matchMedia: () => ({ matches: desktop }),
    TregTracking: { capture: (event: string) => events.push(event) },
    posthog: {
      onFeatureFlags: (fn: () => void) => { flagListeners.push(fn); fn() },
      getFeatureFlag: (flag: string, options?: any) => {
        if (options?.send_event !== false) exposures.push(flag)
        return state.arm
      },
    },
  }
  const document = {
    get visibilityState() { return state.visible },
    getElementById: () => dialog,
    createElement: (tag: string) => {
      const el: any = { tag, children: [], appendChild: (c: any) => el.children.push(c) }
      el.submit = () => forms.push(el)
      return el
    },
    head: { appendChild: (s: any) => { window.google = { accounts: { id: google } }; s.onload() } },
    body: { appendChild: () => {} },
  }
  const fetch = async (url: string) => {
    requests.push(url)
    return { ok: startOk, json: async () => ({ client_id: 'gid', nonce: 'n1' }) }
  }
  Object.assign(window, { window, document, fetch, setInterval, clearInterval, Date, Promise, Math, Error })
  runInNewContext(SOURCE, window)
  return {
    state, window, google, exposures, events, requests, forms,
    options: () => initialized,
    flagsArrive: (value: string) => { state.arm = value; flagListeners.forEach(fn => fn()) },
  }
}

const pass = (ms: number) => vi.advanceTimersByTimeAsync(ms)

describe('one-tap.js', () => {
  beforeEach(() => { vi.useFakeTimers() })
  afterEach(() => { vi.useRealTimers() })

  it('prompts once after eight visible seconds', async () => {
    const page = homepage()
    await pass(7000)
    expect(page.google.prompt).not.toHaveBeenCalled()
    expect(page.exposures).toEqual([])
    await pass(1500)
    expect(page.google.prompt).toHaveBeenCalledTimes(1)
    expect(page.options()).toMatchObject({ client_id: 'gid', nonce: 'n1', auto_select: false })
    await pass(60000)
    expect(page.google.prompt).toHaveBeenCalledTimes(1)
    expect(page.exposures).toEqual(['google-one-tap'])
  })

  it('prompts early once the first screen is scrolled past', async () => {
    const page = homepage()
    await pass(1000)
    page.window.scrollY = 900
    await pass(500)
    expect(page.google.prompt).toHaveBeenCalledTimes(1)
  })

  it('does not count time in a background tab', async () => {
    const page = homepage()
    page.state.visible = 'hidden'
    await pass(60000)
    expect(page.exposures).toEqual([])
    page.state.visible = 'visible'
    await pass(8500)
    expect(page.google.prompt).toHaveBeenCalledTimes(1)
  })

  it('exposes the control arm at the same moment and never contacts Google', async () => {
    const page = homepage({ arm: 'control' })
    await pass(9000)
    expect(page.exposures).toEqual(['google-one-tap'])
    expect(page.requests).toEqual([])
    expect(page.window.google).toBeUndefined()
  })

  it('waits for flags that arrive late, without recording an empty exposure', async () => {
    const page = homepage({ flagsLate: true })
    await pass(9000)
    expect(page.exposures).toEqual([])
    page.flagsArrive('test')
    await pass(0)
    expect(page.google.prompt).toHaveBeenCalledTimes(1)
    expect(page.exposures).toEqual(['google-one-tap'])
  })

  it('prompts at once when the sign-in dialog opens', async () => {
    const page = homepage()
    await pass(1000)
    page.state.dialogOpen = true
    await pass(500)
    expect(page.google.prompt).toHaveBeenCalledTimes(1)
    expect(page.exposures).toEqual(['google-one-tap'])
  })

  it('stays up beside the dialog and does not ask twice', async () => {
    const page = homepage()
    await pass(9000)
    page.state.dialogOpen = true
    await pass(20000)
    expect(page.google.prompt).toHaveBeenCalledTimes(1)
    expect(page.google.cancel).not.toHaveBeenCalled()
  })

  it('leaves the control arm with only the dialog', async () => {
    const page = homepage({ arm: 'control' })
    page.state.dialogOpen = true
    await pass(500)
    expect(page.exposures).toEqual(['google-one-tap'])
    expect(page.requests).toEqual([])
  })

  it('stays quiet on phones and when the server has it off', async () => {
    const phone = homepage({ desktop: false })
    const off = homepage({ startOk: false })
    await pass(20000)
    expect(phone.exposures).toEqual([])
    expect(off.google.prompt).not.toHaveBeenCalled()
  })

  it('posts the credential to the server', async () => {
    const page = homepage()
    await pass(9000)
    page.options().callback({ credential: 'signed-token' })
    expect(page.forms[0]).toMatchObject({ method: 'post', action: '/auth/google/one-tap/callback' })
    expect(page.forms[0].children[0]).toMatchObject({ name: 'credential', value: 'signed-token' })
    expect(page.events).toEqual(['google_one_tap_requested', 'google_one_tap_accepted'])
  })
})
