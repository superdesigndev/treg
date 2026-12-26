import { expect, test } from 'vitest'
import keys from '../src/state/keys.js'

const spendOf = (apiKeySpend: unknown, id: number) => keys.keySpend.call({ apiKeySpend }, { id })

test('a key shows nothing until spend has loaded and the rollup is ready', () => {
  expect(spendOf(null, 7)).toBeNull()
  expect(spendOf({ ready: false, keys: [], unattributed: null }, 7)).toBeNull()
})

test('a key with no billed charges reads as zero, not as missing', () => {
  const spend = { ready: true, keys: [{ id: 3, spent_micro: 4500, charges: 2 }], unattributed: null }
  expect(spendOf(spend, 3)).toEqual({ id: 3, spent_micro: 4500, charges: 2 })
  expect(spendOf(spend, 7)).toEqual({ id: 7, spent_micro: 0, charges: 0 })
})

import format from '../src/state/format.js'

const label = (k: object) => format.keyLabel.call({ short: format.short }, k)

test('a key is named by what it is, then whose', () => {
  expect(label({ name: 'Laptop', identity: 'dev@example.com', assigned_type: 'human' })).toBe('Laptop · dev')
  expect(label({ name: 'Agent key', assigned_name: 'scout', identity: 'agent-team-scout@agents.example',
    created_by: 'dev@example.com', assigned_type: 'agent' })).toBe('scout · dev')
})

test.each([
  ['default_human', 'disabled', true, undefined, false],
  ['default_human', 'disabled', false, true, true],
  ['additional_human', 'disabled', true, true, false],
  ['agent', 'disabled', true, undefined, true],
  ['default_human', 'active', true, undefined, true],
  ['additional_human', 'active', false, undefined, false],
] as const)('%s %s rotation follows team permissions (%s, %s)', (kind, state, can_rotate, can_rotate_disabled, allowed) => {
  expect(keys.canRotateKey({ kind, state, can_rotate, can_rotate_disabled })).toBe(allowed)
})

test.each([null, 'different'])('a bootstrap or wrong-team response (%s) cannot populate the Default key', async org => {
  const vm: any = {
    ...keys, activeOrgId: 4, activeOrg: { slug: 'team' }, activeSlugNow: 'team',
    ticket: () => () => true,
    api: async () => ({ org, token: 'unusable', default_key_id: 7, default_key_state: 'active' }),
  }
  await vm.loadDefaultToken()
  expect(vm).toMatchObject({ myToken: null, _myTokenOrg: null, defaultKeyId: null, defaultKeyState: null })
})

test('an API Keys confirmation cannot follow a change in state', async () => {
  const key = { id: 7, kind: 'agent', user_id: 3, state: 'active', can_rotate: true }
  const vm: any = { ...keys, activeOrgId: 1, apiKeys: [key], keyAction: () => { throw new Error('unexpected write') } }
  vm.requestKeyAction(key, 'rotate')
  key.state = 'disabled'
  await vm.confirmKeyAction()
  expect(vm.keyConfirm).toBeNull()
  expect(vm.keyErr).toContain('confirm rotation again')
})
