import { GET } from '../../app/api/v1/ws/[wsId]/conversations/[id]/stream/route'

afterEach(() => vi.unstubAllGlobals())

it('streams scoped replay immediately and releases upstream on disconnect', async () => {
  const controller = new AbortController()
  const identity = {
    cookie: 'auth=c',
    'x-csrf-token': 'csrf',
    'x-user-id': 'user',
    'last-event-id': '9007199254740993',
  }
  const request = new Request('https://example.test/stream?task_id=t', {
    headers: identity,
    signal: controller.signal,
  })
  const stream = new ReadableStream({
    start(sink) {
      sink.enqueue(new TextEncoder().encode(': alive\n\n'))
    },
  })
  const upstream = vi.fn(async (_url: string, _init: RequestInit) => new Response(stream))
  vi.stubGlobal('fetch', upstream)
  const response = await GET(request, { params: Promise.resolve({ wsId: 'ws', id: 'c' }) })
  const [url, init] = upstream.mock.calls[0]
  expect(url).toContain('/api/v1/ws/ws/conversations/c/stream?task_id=t')
  for (const [key, value] of Object.entries(identity)) {
    expect(new Headers(init.headers).get(key)).toBe(value)
  }
  expect(response.headers.get('X-Accel-Buffering')).toBe('no')
  const reader = response.body!.getReader()
  expect(new TextDecoder().decode((await reader.read()).value)).toBe(': alive\n\n')
  controller.abort()
  expect(init.signal?.aborted).toBe(true)
  await reader.cancel()
})
