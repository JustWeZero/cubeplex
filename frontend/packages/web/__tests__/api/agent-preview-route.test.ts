// @vitest-environment node
import { once } from 'node:events'
import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http'
import { text } from 'node:stream/consumers'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { POST } from '../../app/api/v1/ws/[wsId]/agents/[id]/test/route'

const body = JSON.stringify({ message: '审阅草稿' })
const path = '/api/v1/ws/ws-1/agents/adef-2/test'
let backend: Server

beforeEach(async () => {
  backend = createServer()
  backend.listen(0, '127.0.0.1')
  await once(backend, 'listening')
  const address = backend.address()
  if (!address || typeof address === 'string') throw new Error('Missing HTTP port')
  vi.stubEnv('CUBEPLEX_API_URL', `http://127.0.0.1:${address.port}/prefix/`)
})

afterEach(() => {
  vi.unstubAllEnvs()
  backend.close()
  backend.closeAllConnections()
})

function preview(headers: Record<string, string>, signal?: AbortSignal) {
  const request = new Request(`http://frontend.invalid${path}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json', ...headers },
    body,
    signal,
  })
  return POST(request, { params: Promise.resolve({ wsId: 'ws-1', id: 'adef-2' }) })
}

function incoming() {
  return once(backend, 'request') as Promise<[IncomingMessage, ServerResponse]>
}

it('keeps the session, CSRF, scoped path and backend validation error intact', async () => {
  const headers = {
    cookie: 'cubeplex_auth=fixture; cubeplex_csrf=abc',
    'x-user-id': 'user-1',
    'x-csrf-token': 'abc',
  }
  const result = preview({ ...headers, 'x-forwarded-host': 'other.invalid' })
  const [request, response] = await incoming()
  expect(request.method).toBe('POST')
  expect(request.url).toBe('/prefix' + path)
  expect(request.headers).toMatchObject({ ...headers, 'content-type': 'application/json' })
  expect(request.headers['x-forwarded-host']).toBeUndefined()
  expect(await text(request)).toBe(body)
  const cookies = ['cubeplex_auth=new; HttpOnly', 'cubeplex_csrf=new']
  const error = { detail: 'Model unavailable' }
  response.writeHead(422, { 'content-type': 'application/json', 'set-cookie': cookies })
  response.end(JSON.stringify(error))
  const answer = await result
  expect(answer.status).toBe(422)
  expect(answer.headers.getSetCookie()).toEqual(cookies)
  await expect(answer.json()).resolves.toEqual(error)
})

it('stops the upstream call when the preview client disconnects', async () => {
  const controller = new AbortController()
  const result = preview({}, controller.signal)
  const [, response] = await incoming()
  const closed = once(response, 'close')
  controller.abort()
  expect((await result).status).toBe(499)
  await closed
  expect(response.writableFinished).toBe(false)
})

it('stops reading an unfinished upload when the preview deadline expires', async () => {
  vi.stubEnv('CUBEPLEX_AGENT_PREVIEW_TIMEOUT_SECONDS', '1')
  let cancelled = false
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode('{"message":"'))
    },
    cancel() {
      cancelled = true
    },
  })
  const init = { method: 'POST', body: stream, duplex: 'half' }
  const request = new Request(`http://frontend.invalid${path}`, init)
  const params = Promise.resolve({ wsId: 'ws-1', id: 'adef-2' })
  const result = await POST(request, { params })
  expect(result.status).toBe(504)
  expect(cancelled).toBe(true)
})

it('passes 32,000 escaped characters and preserves the backend retry delay', async () => {
  const payload = '{"message":"' + '\\ud83d\\ude00'.repeat(32_000) + '"}'
  const request = new Request(`http://frontend.invalid${path}`, { method: 'POST', body: payload })
  const result = POST(request, { params: Promise.resolve({ wsId: 'ws-1', id: 'adef-2' }) })
  const [received, response] = await incoming()
  expect(await text(received)).toBe(payload)
  response.writeHead(503, { 'retry-after': '15' })
  response.end('{"detail":"Busy"}')
  const error = await result
  expect(error.status).toBe(503)
  expect(error.headers.get('retry-after')).toBe('15')
  await expect(error.json()).resolves.toEqual({ detail: 'Busy' })
})

it.each(['headers', 'body'])('times out stalled %s and accepts the next preview', async (phase) => {
  vi.stubEnv('CUBEPLEX_AGENT_PREVIEW_TIMEOUT_SECONDS', '1')
  const stalled = preview({})
  const [, partial] = await incoming()
  const closed = once(partial, 'close')
  if (phase === 'body') partial.write('{"answer":')
  const timeout = await stalled
  expect(timeout.status).toBe(504)
  await expect(timeout.json()).resolves.toHaveProperty('detail')
  await closed

  const result = preview({ authorization: 'Bearer fixture' })
  const [request, response] = await incoming()
  expect(request.headers.authorization).toBe('Bearer fixture')
  response.end('{"answer":"完成"}')
  const answer = await result
  expect(answer.status).toBe(200)
  await expect(answer.json()).resolves.toEqual({ answer: '完成' })
})

it('never forwards credentials or retries the POST on an upstream redirect', async () => {
  const result = preview({ authorization: 'Bearer fixture' })
  const [, response] = await incoming()
  response.writeHead(307, { location: '/other' })
  response.end()
  const failure = await result
  expect(failure.status).toBe(502)
  expect(failure.headers.has('location')).toBe(false)
})

it('rejects a decoded separator before it can alter the workspace route', async () => {
  const request = new Request(`http://frontend.invalid${path}`, { method: 'POST', body })
  const params = Promise.resolve({ wsId: 'ws-1', id: '../other' })
  expect((await POST(request, { params })).status).toBe(400)
})
