import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { runInNewContext } from 'node:vm'
import keys from '../src/state/keys.js'
import { expect, test, vi } from 'vitest'
import { exampleBanners } from '../src/pages/getting-started-art'

vi.stubGlobal('location', { origin: 'http://localhost' })
const { examples } = await import('../src/agent-setup/data')

test('every Try it out card has its banner', () => {
  expect(examples.length).toBeGreaterThan(0)
  expect(examples.filter(ex => !exampleBanners[ex.k]).map(ex => ex.k)).toEqual([])
})

test('the video example says the signup credit does not cover it', () => {
  const ugc = examples.find(ex => ex.k === 'ugc')
  expect(ugc?.note).toMatch(/signup credit/)
  expect(ugc?.prompt).toMatch(/what the clips will cost/)
})

test('a new team remembers that its signup credit was withheld', async () => {
  const { default: onboarding } = await import('../src/state/onboarding.js')
  const noop = () => {}
  const vm: any = {
    ...onboarding, firstTeam: { busy: false, err: '', name: '' }, welcome: { on: false, step: 0, campaignMicro: 0 },
    signupCredit: 'pending', _welcomeAgentFromRef: noop, loadAll: async () => {}, switchOrg: noop,
    analyticsIdentify: noop, intercomUpdate: noop, track: noop,
    api: async () => ({ created: true, org: 'held', org_id: 7, name: 'Held', signup_credit: 'withheld' }),
  }
  await vm.autoTeam()
  expect(vm.signupCredit).toBe('withheld')
  expect(vm.welcome.on).toBe(true)
})

const SAMPLE = 'example-'.repeat(4)

async function setup(state: object) {
  const { default: computed } = await import('../src/state/onboardingComputed.js')
  const { default: sharing } = await import('../src/state/sharing.js')
  const vm: any = { ...sharing, proxy: 'https://treg.test', welcome: { agent: 'claude-code' }, startTokenShow: false,
    activeSlugNow: 'acme', _myTokenOrg: 'acme', myToken: SAMPLE, ...state }
  for (const [name, get] of Object.entries(computed)) Object.defineProperty(vm, name, { get: get as () => unknown })
  return { copy: vm.welcomeSetupCopy as string, shown: vm.welcomeSetupShown as string }
}

test('Getting started copies the same setup as the Welcome dialog, team and key included, masked until shown', async () => {
  const { setupText, command } = await import('../src/agent-setup/data')
  const line = command('https://treg.test')
  const { copy, shown } = await setup({})
  expect(copy).toBe(setupText(line, 'acme', SAMPLE))
  expect(copy).toContain(`with team acme token: ${SAMPLE}`)
  expect(shown).toBe(setupText(line, 'acme', SAMPLE, true))
  expect(shown).not.toContain(SAMPLE)
  expect((await setup({ startTokenShow: true })).shown).toBe(copy)
})

test.each([
  ['a disabled or refused key', { myToken: null }],
  ['a key still loaded for the previous team', { activeSlugNow: 'other' }],
  ['an account with no team', { activeSlugNow: null, _myTokenOrg: null }],
])('%s leaves the bare setup line', async (_, state) => {
  const { command } = await import('../src/agent-setup/data')
  const line = command('https://treg.test')
  expect(await setup(state)).toEqual({ copy: line, shown: line })
  const steps = await setup({ ...state, welcome: { agent: 'other' } })
  expect(steps.copy).toContain('treg login')
  expect(steps.copy).not.toContain(SAMPLE)
})

test.each([[false, 7], [true, null]])('Enable requires both admin rights and an id (%s, %s)', async (canAdmin, defaultKeyId) => {
  const api = vi.fn()
  await keys.enableDefaultKey.call({ canAdmin, defaultKeyId, api })
  expect(api).not.toHaveBeenCalled()
})

for (const arena of ['enrich-arena', 'web-arena']) {
  const source = readFileSync(resolve(__dirname, '../../src/treg/web', arena, 'arena.js'), 'utf8')
  let prepareSetup: (this: any) => Promise<void>
  const Vue = { createApp: ({ methods }: any) => { prepareSetup = methods.prepareSetup; return { mount() {} } } }
  runInNewContext(source, { window: { Vue }, Vue, TregAgentSetup: {} })
  test.each([
    ['disabled', null, 1], ['disabled', 'ignore', 1], ['active', null, 1], ['active', 'usable', 2],
  ] as const)(arena + ' setup handles a %s Default with token %s', async (state, token, step) => {
    const vm = { user: {}, team: 'selected', setupStep: 1, setupSequence: 0, setupLoading: false,
      setupToken: 'cached', setupCopied: true, setupShowToken: true, setupError: '', setupExampleCopied: 'x',
      api: vi.fn().mockResolvedValue({ default_key_state: state, token }) }
    await prepareSetup.call(vm)
    expect(vm.api).toHaveBeenCalledWith('/auth/cli-token', {}, 'selected')
    expect(vm).toMatchObject({ setupStep: step, setupToken: step === 2 ? token : null, setupShowToken: false,
      setupCopied: false, setupExampleCopied: '', setupLoading: false, setupDisabled: state === 'disabled' })
    if (state === 'disabled') expect(vm.setupError).toMatch(/disabled.*team admin.*Team > API Keys/)
    else if (!token) expect(vm.setupError).toContain('Could not load')
    else expect(vm.setupError).toBe('')
  })

  test.each(['team', 'user', 'setupSequence'])(arena + ' ignores disabled replies after a %s change', async field => {
    const vm: any = { user: {}, team: 'selected', setupStep: 1, setupSequence: 0,
      api: async () => { vm[field] = null; return { default_key_state: 'disabled', token: 'old' } } }
    await prepareSetup.call(vm)
    expect(vm.setupDisabled).toBe(false)
    expect(vm.setupError).toBe('')
  })
}
