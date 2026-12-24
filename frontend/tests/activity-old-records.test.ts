import { expect, test } from 'vitest'
import * as Vue from 'vue'
import { renderToString } from 'vue/server-renderer'
import { compileTemplate, parse } from '@vue/compiler-sfc'
import { readFileSync } from 'node:fs'
import activity from '../src/state/activity.js'

const note = 'Older call records are temporarily unavailable. Try again in a moment.'
const row = { source: 'call', id: 1 }

test('an outage of old records is shown, retried from the same place, and gone once they load', async () => {
  const asked: string[] = []
  const answers = [{ rows: [], next: 'cursor', old_records: note }, { rows: [], next: 'cursor', old_records: note },
    { rows: [row], next: null }]
  const state: any = {
    ...activity, apiKeys: [{}], activityKey: '', calls: [], runs: [], activityNext: null, activityOldNote: '',
    ticket: () => () => true, api: async (path: string) => { asked.push(path); return answers.shift() },
  }
  await state.loadCalls()
  expect([state.activityOldNote, state.activityNext]).toEqual([note, 'cursor'])
  await state.loadOlderActivity()
  expect([state.activityOldNote, state.activityNext]).toEqual([note, 'cursor'])
  await state.loadOlderActivity()
  expect([state.activityOldNote, state.activityNext, state.calls]).toEqual(['', null, [row]])
  expect(asked.slice(1)).toEqual(Array(2).fill('/activity?limit=100&before=cursor'))
})

function renderPage(state: Record<string, unknown>) {
  const { descriptor } = parse(readFileSync(new URL('../src/pages/ActivityPage.vue', import.meta.url), 'utf8'))
  const { code } = compileTemplate({ source: descriptor.template!.content, filename: 'ActivityPage.vue', id: 'ap',
    compilerOptions: { mode: 'function' } })
  const render = new Function('Vue', code)(Vue)
  const ctx = { actTab: 'feed', callsLoaded: true, activityRows: [], activityShown: [], activityOkRows: [], ...state }
  const app = Vue.createSSRApp({ render: () => render(ctx, []) })
  for (const name of ['PageTabs', 'SelectMenu', 'DataTable']) app.component(name, { render: () => null })
  return renderToString(app)
}

test('an outage never reads as an empty history, and leaves a way to try again', async () => {
  const outage = await renderPage({ activityOldNote: note, activityHasOlder: true })
  expect(outage).toContain(note)
  expect(outage).toContain('Load older activity')
  expect(outage).not.toContain('No activity yet')
  expect(await renderPage({ activityOldNote: '', activityHasOlder: false })).toContain('No activity yet')
})
