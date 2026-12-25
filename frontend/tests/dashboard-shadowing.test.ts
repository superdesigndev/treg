import { expect, test, vi } from 'vitest'
import { globSync, readFileSync } from 'node:fs'
import { compileScript, parse } from '@vue/compiler-sfc'

// A component on `setup: useDashboard` reaches the shared dashboard state through setup bindings,
// which the SFC compiler cannot see. A local data, computed or method of the same name is bound in
// the template as `$options.<name>` and silently wins, so a button wired to the shared action runs
// the local one instead.
const INTENDED: Record<string, string[]> = {
  'src/pages/ActivityPage.vue': ['share'], // a row's percent of spend; the page has no Share dialog
  'src/pages/team/ManagedAuth.vue': ['when'], // a plain date, where the shared one says "3h ago"
  'src/components/CatalogSearch.vue': ['scope'], // a prop, passed in by each caller
}

test('no dashboard component shadows a shared name by accident', async () => {
  vi.stubGlobal('location', new URL('https://treg.to/app'))
  const controller = readFileSync('src/state/controller.js', 'utf8')
  const modules = [...controller.matchAll(/^import \w+(?:, \{ \w+ \})? from '\.\/(\w+)\.js'/gm)].map(m => m[1])
  const shared = new Set<string>()
  for (const file of modules) {
    const mod: Record<string, unknown> = await import(`../src/state/${file}.js`)
    for (const value of Object.values(mod)) {
      const names = typeof value === 'function' && file === 'data' ? (value as () => object).call({}) : value
      if (names && typeof names === 'object') Object.keys(names).forEach(name => shared.add(name))
    }
  }
  expect(shared.has('saveCap')).toBe(true)

  const found: Record<string, string[]> = {}
  for (const file of globSync('src/**/*.vue')) {
    const source = readFileSync(file, 'utf8')
    if (!/setup:\s*useDashboard/.test(source)) continue
    const { descriptor } = parse(source, { filename: file })
    const bindings = compileScript(descriptor, { id: file }).bindings ?? {}
    const hits = Object.keys(bindings).filter(name => name !== 'setup' && shared.has(name))
    if (hits.length) found[file] = hits
  }
  vi.unstubAllGlobals()
  expect(found).toEqual(INTENDED)
})
