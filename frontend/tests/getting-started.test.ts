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
