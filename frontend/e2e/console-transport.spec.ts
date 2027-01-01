import { createServer } from 'node:http'
import type { AddressInfo } from 'node:net'
import { expect, test } from '@playwright/test'

test('Chromium retries a dropped POST on a reused socket with the same body and key', async ({ page }) => {
  const warmed = new Set()
  const requests: { key: string | undefined, body: string, reused: boolean }[] = []
  const running = new Set<string>()
  let executions = 0
  const server = createServer(async (req, res) => {
    if (req.method !== 'POST') {
      warmed.add(req.socket)
      res.writeHead(200, { 'content-type': 'text/html' }).end('<link rel="icon" href="data:,">')
      return
    }
    let body = ''
    for await (const chunk of req) body += chunk
    const key = req.headers['idempotency-key']?.toString()
    requests.push({ key, body, reused: warmed.has(req.socket) })
    if (key && running.has(key)) {
      res.writeHead(409, { 'content-type': 'application/json' })
        .end(JSON.stringify({ detail: { error: 'idempotency_in_progress' } }))
      return
    }
    executions++
    if (key) running.add(key)
    setTimeout(() => req.socket.destroy(), 100)
  })
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve))
  try {
    await page.goto('http://127.0.0.1:' + (server.address() as AddressInfo).port)
    const result = await page.evaluate(async () => {
      await fetch('/warm').then(r => r.text())
      const res = await fetch('/call/demo', {
        method: 'POST', headers: { 'Idempotency-Key': 'logical-run' }, body: '{"input":"same"}',
      })
      return [res.status, (await res.json()).detail.error]
    })
    expect(result).toEqual([409, 'idempotency_in_progress'])
    expect(requests).toHaveLength(2)
    expect(requests[0]?.reused).toBe(true)
    expect(requests.map(({ key, body }) => [key, body])).toEqual(Array(2).fill(['logical-run', '{"input":"same"}']))
    expect(executions).toBe(1)
  } finally {
    server.closeAllConnections()
    server.close()
  }
})
