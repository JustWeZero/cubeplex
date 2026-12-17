import { type ApiClient, fetchWithClient, toApiError } from './client'

export interface ExecutionFilter {
  task_id?: string
  instance_id?: string
}

export function executionQuery(filter?: ExecutionFilter): string {
  const query = new URLSearchParams()
  if (filter?.task_id) query.set('task_id', filter.task_id)
  if (filter?.instance_id) query.set('instance_id', filter.instance_id)
  return query.size ? '?' + query.toString() : ''
}

export interface ConversationEvent {
  schema_version?: number
  occurred_at?: string
  root_task_id?: string | null
  event_id: string
  sequence: string
  conversation_id: string
  session_id?: string | null
  run_id?: string | null
  attempt_id?: string | null
  task_id?: string | null
  instance_id?: string | null
  type: string
  data: Record<string, unknown>
}

export interface TextFragment {
  session_id: string
  run_id: string
  attempt_id: string
  text: string
  fragment_no: number
}

async function* frames(body: ReadableStream<Uint8Array>) {
  const reader = body.getReader()
  const decoder = new TextDecoder('utf-8', { fatal: true })
  let buffer = ''
  let id: string | undefined
  let data: string[] = []
  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) return
      buffer += decoder.decode(value, { stream: true })
      const lines = buffer.split(/\r?\n/)
      buffer = lines.pop()!
      for (const line of lines) {
        if (!line) {
          if (data.length) yield { id, event: JSON.parse(data.join('\n')) as ConversationEvent }
          id = undefined
          data = []
        } else if (line.startsWith('data:')) {
          data.push(line.slice(5).replace(/^ /, ''))
        } else if (line.startsWith('id:')) {
          id = line.slice(3).replace(/^ /, '')
        }
      }
    }
  } finally {
    await reader.cancel().catch(() => undefined)
    reader.releaseLock()
  }
}

function position(value: string): bigint {
  if (typeof value !== 'string' || !/^(0|[1-9]\d*)$/.test(value)) {
    throw Error('Invalid conversation cursor')
  }
  return BigInt(value)
}

export class ConversationReplay {
  private readonly seen = new Set<string>()
  private applied: string

  constructor(
    readonly conversationId: string,
    cursor: string,
    private readonly filter?: ExecutionFilter,
  ) {
    position(cursor)
    this.applied = cursor
  }

  get cursor() {
    return this.applied
  }

  async read(
    client: ApiClient,
    signal: AbortSignal,
    apply: (event: ConversationEvent) => Promise<void>,
    onFragment?: (fragment: TextFragment) => void,
  ): Promise<'access_revoked' | 'snapshot_required' | 'disconnected'> {
    const res = await fetchWithClient(
      client,
      `/api/v1/conversations/${this.conversationId}/stream${executionQuery(this.filter)}`,
      {
        headers: { Accept: 'text/event-stream', 'Last-Event-ID': this.cursor },
        cache: 'no-store',
        signal,
      },
    )
    if (res.status === 409) return 'snapshot_required'
    if (!res.ok || !res.body) throw await toApiError(res)
    for await (const { id, event } of frames(res.body)) {
      if (signal.aborted) break
      if (id === undefined && event.sequence === undefined) {
        if (event.type === 'access_revoked' || event.type === 'snapshot_required') return event.type
        if (event.type === 'heartbeat') continue
        if (event.type === 'text_delta' && event.conversation_id === this.conversationId) {
          const { session_id, run_id, attempt_id, data } = event
          const { text, fragment_no } = data
          if (
            session_id &&
            run_id &&
            attempt_id &&
            typeof text === 'string' &&
            typeof fragment_no === 'number' &&
            Number.isSafeInteger(fragment_no)
          ) {
            onFragment?.({ session_id, run_id, attempt_id, text, fragment_no })
          }
          continue
        }
      }
      if (
        !id ||
        id !== event.sequence ||
        typeof event.event_id !== 'string' ||
        !event.event_id ||
        typeof event.type !== 'string' ||
        !event.type ||
        event.conversation_id !== this.conversationId
      ) {
        throw Error('Invalid conversation event')
      }
      if (position(id) <= position(this.cursor)) continue
      if (!this.seen.has(event.event_id)) {
        await apply(event)
        this.seen.add(event.event_id)
      }
      this.applied = id
    }
    return 'disconnected'
  }
}
