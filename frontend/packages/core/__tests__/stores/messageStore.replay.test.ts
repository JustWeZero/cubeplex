import { useArtifactStore } from '../../src/stores/artifactStore'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { createApiClient } from '../../src/api/client'
import { useMessageStore } from '../../src/stores/messageStore'

const client = createApiClient('')
client.setWorkspaceId('ws')
const fetch = vi.fn<typeof globalThis.fetch>()
const run = {
  session_id: 's',
  run_id: 'r',
  attempt_id: '2',
  task_id: 't',
  instance_id: null,
  status: 'running',
}
const snapshot = (cursor: string, waiting = false) =>
  Response.json({
    cursor,
    roots: [run],
    tasks: [{ ...run, goal: waiting ? 'updated' : 'original', goal_revision: 1 }],
    active_runs: [run],
    pending_approvals: waiting ? [{ ...run, approval_id: 'a', question_id: 'q', version: 1 }] : [],
    messages: [{ id: 'm', role: 'assistant', content: 'hello', seq: 1 }],
    oldest_seq: 1,
    has_more: false,
  })
const controller = () => new AbortController()
beforeEach(() => {
  fetch.mockReset()
  vi.stubGlobal('fetch', fetch)
  useMessageStore.setState(useMessageStore.getInitialState(), true)
})
afterEach(() => vi.unstubAllGlobals())

it('replaces expired snapshots and drops cached messages and approvals on revocation', async () => {
  let restored: import('../../src/api/runStreams').ExecutionSnapshot | undefined
  fetch
    .mockResolvedValueOnce(snapshot('100'))
    .mockResolvedValueOnce(new Response(null, { status: 409 }))
    .mockResolvedValueOnce(snapshot('102', true))
    .mockResolvedValueOnce(Response.json({ artifacts: [] }))
    .mockImplementationOnce(async (_, init) => {
      expect(new Headers(init?.headers).get('Last-Event-ID')).toBe('102')
      expect(useMessageStore.getState().executions.c?.pending_approvals[0].approval_id).toBe('a')
      restored = useMessageStore.getState().executions.c
      return new Response('data: {"type":"access_revoked"}\n\n')
    })
    .mockResolvedValueOnce(new Response(null, { status: 403 }))
  const result = await useMessageStore
    .getState()
    .watchConversation(client, 'c', controller().signal)
  expect(restored?.tasks?.[0].goal).toBe('updated')
  expect(result).toBe('forbidden')
  expect(fetch).toHaveBeenCalledTimes(6)
  expect(useMessageStore.getState().executions.c).toBeUndefined()
  expect(useMessageStore.getState().messages.c).toBeUndefined()
})

it('isolates fragments by attempt, ignores duplicates and replaces partial text on completion', async () => {
  const abort = controller()
  function delta(fragment_no: number, text: string, attempt_id = '2', replace = false) {
    const event = {
      ...run,
      attempt_id,
      type: 'text_delta',
      conversation_id: 'c',
      data: { fragment_no, text, replace },
    }
    return `data: ${JSON.stringify(event)}\n\n`
  }
  let sink!: ReadableStreamDefaultController<Uint8Array>
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      sink = controller
    },
  })
  fetch
    .mockResolvedValueOnce(snapshot('100'))
    .mockResolvedValueOnce(new Response(stream))
    .mockResolvedValueOnce(
      Response.json({
        cursor: '101',
        active_runs: [],
        roots: [],
        pending_approvals: [],
        messages: [{ id: 'final', seq: 2, role: 'assistant', content: 'final answer' }],
      }),
    )
  const watching = useMessageStore.getState().watchConversation(client, 'c', abort.signal)
  const encode = (s: string) => new TextEncoder().encode(s)
  sink.enqueue(
    encode(
      delta(1, 'hi') + delta(1, 'old', '1') + delta(1, 'hi') + delta(2, '!') + delta(4, 'gap'),
    ),
  )
  await vi.waitFor(() =>
    expect(useMessageStore.getState().executions.c?.active_runs[0].text).toBe('hi!'),
  )
  expect(useMessageStore.getState().executions.c?.cursor).toBe('100')
  sink.enqueue(encode(delta(3, 'corrected', '2', true) + delta(4, '!')))
  await vi.waitFor(() =>
    expect(useMessageStore.getState().executions.c?.active_runs[0].text).toBe('corrected!'),
  )
  const end = {
    conversation_id: 'c',
    type: 'task.completed',
    event_id: 'e',
    sequence: '101',
    data: {},
  }
  sink.enqueue(encode(`id: 101\ndata: ${JSON.stringify(end)}\n\n`))
  sink.close()
  await vi.waitFor(() => expect(useMessageStore.getState().executions.c?.active_runs).toEqual([]))
  expect(useMessageStore.getState().messages.c.at(-1)?.id).toBe('final')
  abort.abort()
  await watching
})

it('ignores artifact reads that finish after a scope change', async () => {
  const artifacts = useArtifactStore.getState()
  let resolve!: (response: Response) => void
  fetch.mockReturnValueOnce(
    new Promise<Response>((done) => {
      resolve = done
    }),
  )
  const pending = artifacts.loadArtifacts(client, 'c')
  artifacts.clearConversation('c')
  resolve(Response.json({ artifacts: [{ id: 'a', name: 'hidden' }] }))
  await pending
  expect(artifacts.getArtifacts('c')).toEqual([])
})

it('opens a new snapshot when switching from one task to all tasks at the same cursor', async () => {
  const seen: string[] = []
  fetch.mockImplementation(async (input, init) => {
    const url = new URL(String(input), 'https://example.test')
    seen.push(url.pathname.split('/').pop()! + url.search)
    if (url.pathname.endsWith('bootstrap')) return snapshot('103', !url.search)
    return new Response(
      new ReadableStream({
        start(sink) {
          init?.signal?.addEventListener('abort', () => sink.close())
        },
      }),
    )
  })
  const first = new AbortController()
  const focused = useMessageStore
    .getState()
    .watchConversation(client, 'c', first.signal, { task_id: 't' })
  await vi.waitFor(() => expect(seen.length).toBe(2))
  const approvals = useMessageStore.getState().executions.c?.pending_approvals
  first.abort()
  await focused
  const second = new AbortController()
  const all = useMessageStore.getState().watchConversation(client, 'c', second.signal)
  await vi.waitFor(() => expect(seen.length).toBe(4))
  second.abort()
  await all
  expect(seen).toEqual(['bootstrap?task_id=t', 'stream?task_id=t', 'bootstrap', 'stream'])
  expect(approvals).toEqual([])
  expect(useMessageStore.getState().executions.c?.pending_approvals[0].approval_id).toBe('a')
})

it('hands worker sends to the conversation stream without starting a legacy run tail', async () => {
  fetch.mockResolvedValueOnce(snapshot('1'))
  await useMessageStore.getState().loadMessages(client, 'c')
  fetch.mockResolvedValueOnce(Response.json({ ...run, status: 'queued' }))
  fetch.mockResolvedValueOnce(snapshot('2'))
  await useMessageStore.getState().send(client, 'c', 'next')
  expect(fetch.mock.calls.map(([url]) => String(url).split('/').pop())).toEqual([
    'bootstrap',
    'messages',
    'bootstrap',
  ])
  expect(useMessageStore.getState().isStreaming).toBe(false)
  expect(useMessageStore.getState().executions.c?.cursor).toBe('2')
})

it('routes a follow-up to the chosen specialist without overriding its model', async () => {
  fetch.mockResolvedValueOnce(snapshot('1'))
  await useMessageStore.getState().loadMessages(client, 'c')
  fetch.mockResolvedValueOnce(Response.json({ ...run, status: 'queued' }))
  fetch.mockResolvedValueOnce(snapshot('2'))
  await useMessageStore.getState().send(client, 'c', 'next', [], [], {
    model_key: 'composer',
    target: { agent_id: 'analyst', instance_policy: 'reuse', recipient_instance_id: 'i2' },
  })
  expect(JSON.parse(String(fetch.mock.calls[1][1]?.body))).toEqual({
    content: 'next',
    client_message_id: expect.any(String),
    agent_id: 'analyst',
    instance_policy: 'reuse',
    recipient_instance_id: 'i2',
  })
})

it('keeps a ready job after a delayed wait event without another bootstrap', async () => {
  const abort = controller()
  const frame = (sequence: string) => {
    const data = {
      ...run,
      sequence,
      type: 'task_updated',
      event_id: sequence,
      conversation_id: 'c',
    }
    return `id: ${sequence}\ndata: ${JSON.stringify(data)}\n\n`
  }
  fetch
    .mockResolvedValueOnce(snapshot('100'))
    .mockResolvedValueOnce(new Response(frame('102') + frame('101')))
    .mockResolvedValueOnce(
      Response.json({
        ...(await snapshot('102').json()),
        tasks: [{ ...run, ready_job_count: 1, active_job_count: 0, wait_kind: null }],
      }),
    )
  const watching = useMessageStore.getState().watchConversation(client, 'c', abort.signal)
  await vi.waitFor(() =>
    expect(useMessageStore.getState().executions.c?.tasks?.[0].ready_job_count).toBe(1),
  )
  abort.abort()
  await watching
  expect(fetch).toHaveBeenCalledTimes(3)
})
