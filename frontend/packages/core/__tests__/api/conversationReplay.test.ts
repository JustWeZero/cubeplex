import { afterEach, expect, it, vi } from 'vitest'
import { createApiClient } from '../../src/api/client'
import { ConversationReplay } from '../../src/api/conversationReplay'
import { answerWorkerQuestion } from '../../src/api/runStreams'

afterEach(() => vi.unstubAllGlobals())

it('keeps the original approval identity across a lost answer response', async () => {
  const client = createApiClient('')
  client.setWorkspaceId('w')
  const fetch = vi
    .fn<typeof globalThis.fetch>()
    .mockRejectedValueOnce(new TypeError('connection closed'))
    .mockResolvedValueOnce(Response.json({ status: 'queued' }, { status: 202 }))
  vi.stubGlobal('fetch', fetch)
  const approval = {
    approval_id: 'a.7',
    attempt_id: 'a',
    question_id: 'q',
    session_id: 's',
    run_id: 'r',
    task_id: null,
    version: 7,
  }
  const send = () => answerWorkerQuestion(client, 'c', approval, { choice: 'yes' }, 'reply')
  await expect(send()).rejects.toThrow('connection closed')
  await send()
  for (const [url, init] of fetch.mock.calls) {
    expect(url).toBe('/api/v1/ws/w/conversations/c/approvals/a.7/answers')
    expect(JSON.parse(String(init?.body))).toEqual({
      attempt_id: 'a',
      question_id: 'q',
      version: 7,
      answers: { choice: 'yes' },
      answer_id: 'reply',
    })
  }
})

const a = '9007199254740992'
const b = '9007199254740993'
function frame(sequence: string, event_id = sequence, id = sequence) {
  const data = { sequence, event_id, conversation_id: 'c', type: 'task.completed', data: {} }
  return `id: ${id}\r\ndata: ${JSON.stringify(data)}\r\n\r\n`
}

it('reconnects at the last applied position even across adjacent unsafe integers', async () => {
  const client = createApiClient('')
  client.setWorkspaceId('w')
  const fetch = vi
    .fn<typeof globalThis.fetch>()
    .mockResolvedValueOnce(new Response(frame(a) + frame(b)))
    .mockResolvedValueOnce(new Response(': alive\n\n' + frame(b) + frame('9007199254740996', b)))
  vi.stubGlobal('fetch', fetch)
  const replay = new ConversationReplay('c', '100')
  const applied: string[] = []
  const signal = new AbortController().signal
  await expect(
    replay.read(client, signal, async (event) => {
      if (event.sequence === b) throw Error('failed update')
      applied.push(event.sequence)
    }),
  ).rejects.toThrow('failed update')
  await replay.read(client, signal, async (event) => {
    applied.push(event.sequence)
  })
  expect(fetch.mock.calls[1][0]).toContain('/ws/w/conversations/c/stream')
  expect(new Headers(fetch.mock.calls[1][1]?.headers).get('last-event-id')).toBe(a)
  expect(applied).toEqual([a, b])
  expect(replay.cursor).toBe('9007199254740996')
})

it.each([frame(b, 'x', '101'), 'id: 101\ndata: invalid\n\n', frame(b).replace('"' + b + '"', b)])(
  'stops on invalid frames before applying later events',
  async (bad) => {
    vi.stubGlobal('fetch', async () => new Response(frame('100') + bad + frame('200')))
    const replay = new ConversationReplay('c', '99')
    await expect(
      replay.read(createApiClient(''), new AbortController().signal, async () => {}),
    ).rejects.toThrow()
    expect(replay.cursor).toBe('100')
  },
)
