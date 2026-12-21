import { ApiError, type ApiClient, fetchWithClient, toApiError } from './client'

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
  replace?: boolean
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
            onFragment?.({
              session_id,
              run_id,
              attempt_id,
              text,
              fragment_no,
              replace: data.replace === true,
            })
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

interface TimelinePage {
  items: ConversationEvent[]
  next_cursor: string
  through: string
  has_more: boolean
  history_complete: boolean
}

export interface TaskReplay {
  as_of: string
  nodes: Record<string, unknown>[]
  edges: Record<string, unknown>[]
  steps: Record<string, unknown>[]
  selected_event: ConversationEvent | null
  history_complete: boolean
}

async function historyRead<T>(client: ApiClient, path: string, signal: AbortSignal): Promise<T> {
  const workspace = client.workspaceId
  const response = await fetchWithClient(client, path, { cache: 'no-store', signal })
  if (!response.ok) throw await toApiError(response)
  const value = await response.json()
  signal.throwIfAborted()
  if (client.workspaceId !== workspace) throw Error('Workspace changed')
  return value
}

// Publish the window atomically. An authorization failure on a later page drops earlier pages.
export async function getTaskTimeline(client: ApiClient, root: string, signal: AbortSignal) {
  try {
    return await readWindow(client, root, signal)
  } catch (error) {
    if (!(error instanceof ApiError && error.status === 409)) throw error
    return readWindow(client, root, signal)
  }
}

async function readWindow(client: ApiClient, root: string, signal: AbortSignal) {
  let after = '0'
  let through: string | undefined
  let complete = true
  const events = new Map<string, ConversationEvent>()
  for (;;) {
    const query = new URLSearchParams({ after })
    if (through !== undefined) query.set('through', through)
    const page = await historyRead<TimelinePage>(
      client,
      `/api/v1/tasks/${encodeURIComponent(root)}/timeline?${query}`,
      signal,
    )
    through ??= page.through
    const cursor = position(page.next_cursor)
    if (
      page.through !== through ||
      cursor > position(through) ||
      (page.has_more && cursor <= position(after))
    ) {
      throw Error('Invalid history cursor')
    }
    for (const item of page.items) {
      if (item.root_task_id !== root || position(item.sequence) > cursor || !item.event_id) {
        throw Error('Invalid history event')
      }
      events.set(item.event_id, item)
    }
    complete &&= page.history_complete
    after = page.next_cursor
    if (!page.has_more) {
      const items = [...events.values()].sort((a, b) =>
        Number(position(a.sequence) - position(b.sequence)),
      )
      return { items, through, history_complete: complete }
    }
  }
}

export function getTaskReplay(
  client: ApiClient,
  root: string,
  signal: AbortSignal,
  at?: string,
  includeCandidates = false,
) {
  const query = new URLSearchParams()
  if (at !== undefined) query.set('at', position(at).toString())
  if (includeCandidates) query.set('include_candidates', 'true')
  return historyRead<TaskReplay>(
    client,
    `/api/v1/tasks/${encodeURIComponent(root)}/replay?${query}`,
    signal,
  )
}
