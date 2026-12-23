import type { SendMessageRequest } from './stream'
import { executionQuery, type ExecutionFilter } from './conversationReplay'
import type { AgentEvent, AskQuestion, Message, PendingHitl, TodoItem } from '../types'
import type {
  BackgroundTaskEventPage,
  BackgroundTaskSummary,
  RunControlStatus,
  StopAllStatus,
} from '../types/background-task'
import { fetchWithClient, toApiError, type ApiClient } from './client'

export interface ActiveRunBootstrap {
  run_id: string
  status: string
  user_message?: string | null
  last_event_id?: string | null
  // ISO timestamp recorded when the run was claimed in Redis. Used by the
  // frontend to tell the active run's user message apart from a prior turn
  // with identical content (any history user message older than this
  // belongs to a completed turn, not the active one).
  started_at?: string | null
  error_code?: string | null
  error_params?: Record<string, unknown> | null
  error_message?: string | null
}

export interface LastRunError {
  run_id: string
  error_code: string
  error_params?: Record<string, unknown> | null
  error_message: string
}

export interface HistoryWindowPage {
  messages: Message[]
  /** seq of the oldest message in this slice (null when empty). Pass as
   *  ``before_seq`` to fetch the next older window. */
  oldest_seq: number | null
  /** True iff at least one message exists with ``seq < oldest_seq``. */
  has_more: boolean
}

export interface ExecutionLink {
  result_attempt_id?: string | null
  sequence?: string
  id: string
  source_task_id: string
  recipient_task_id: string
  kind: 'subscribe' | 'request' | 'reply' | 'publish'
  created_at: string
  topic: string
  message_id?: string
}

export interface ExecutionRun {
  created_at?: string
  agent_id?: string
  text?: string
  fragment_no?: number
  session_id: string
  run_id: string
  attempt_id: string | null
  task_id: string | null
  instance_id: string | null
  status: string
}

export interface ExecutionUsage {
  elapsed_ms: number
  delegations: number
  trial: boolean
  totals_micro?: Record<string, number>
  calls?: {
    id: string
    task_id: string
    attempt_id: string
    provider: string
    model?: string
    kind: 'llm_call' | 'compaction' | 'external'
    status: string
    duration_ms?: number
    input?: number | null
    output?: number | null
    cache_read?: number | null
    cache_write?: number | null
    currency?: string
    cost_micro: number | null
  }[]
}

export interface ExecutionTask {
  wait_kind?: string | null
  active_job_count?: number
  ready_job_count?: number
  jobs?: {
    job_id: string
    revision: number
    state: 'tracking' | 'ready' | 'failed' | 'expired' | 'needs_review' | 'cancelled'
    accepted_at: string | null
    remote_cancel:
      'unsupported' | 'not_requested' | 'requested' | 'unconfirmed' | 'confirmed' | null
  }[]
  tool_calls?: {
    position: number
    name: string | null
    status:
      'started' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'not_executed' | 'unknown'
    reason?: 'failed' | 'no_result' | null
  }[]
  usage?: ExecutionUsage | null
  protocol?: string | null
  inbox_summary?: boolean
  autonomous?: boolean
  external?: boolean
  timing_live_seconds?: number
  timing?: { queue: number; execution: number; waiting: number; remaining: number } | null
  pause_reason?:
    | 'queue_timeout'
    | 'input_timeout'
    | 'approval_timeout'
    | 'execution_timeout'
    | 'no_progress'
    | null
  queue_wait?: 'dispatcher' | 'broker' | 'worker' | null
  task_id: string
  parent_task_id: string | null
  root_task_id: string | null
  follows: string | null
  start_after: string[]
  submit_after: string[]
  goal_revision: number
  goal: string
  result: string | null
  result_ref?: string | null
  agent_id: string
  instance_id: string
  session_id: string
  run_id: string
  attempt_id: string
  status:
    | 'queued'
    | 'running'
    | 'waiting'
    | 'completed'
    | 'failed'
    | 'cancelled'
    | 'reconciling'
    | 'blocked'
    | 'preparing'
}

export type TaskAction =
  | { kind: 'retry' | 'cancel' }
  | { kind: 'supplement' | 'change_goal'; content: string; client_message_id: string }
  | { kind: 'follow'; content: string; client_message_id: string }
  | {
      kind: 'delegate'
      content: string
      client_message_id: string
      agent_id: string
      start_after: string[]
      submit_after: string[]
    }

export async function submitTaskAction(
  client: ApiClient,
  conversationId: string,
  task: ExecutionTask,
  action: TaskAction,
): Promise<void> {
  if (action.kind === 'follow') {
    await startMessageRun(client, conversationId, action.content, undefined, {
      client_message_id: action.client_message_id,
      recipient_instance_id: task.instance_id,
      instance_policy: 'reuse',
      task_id: task.task_id,
      goal_revision: task.goal_revision,
    })
    return
  }
  const path = `/api/v1/tasks/${encodeURIComponent(task.task_id)}`
  if (action.kind === 'supplement' || action.kind === 'change_goal') {
    const response = await client.post(`${path}/inputs`, {
      ...action,
      goal_revision: task.goal_revision,
      attempt_id: task.attempt_id,
    })
    if (!response.ok) throw await toApiError(response)
    return
  }
  const body =
    action.kind === 'delegate'
      ? {
          agent_id: action.agent_id,
          start_after: action.start_after,
          submit_after: action.submit_after,
          content: action.content,
          client_message_id: action.client_message_id,
        }
      : { goal_revision: task.goal_revision, attempt_id: task.attempt_id }
  const response = await client.post(`${path}/${action.kind}`, body)
  if (!response.ok) throw await toApiError(response)
}

export interface ExecutionSnapshot {
  receivedAt?: number
  links?: ExecutionLink[]
  tasks?: ExecutionTask[]
  cursor: string
  roots: ExecutionRun[]
  active_runs: ExecutionRun[]
  pending_approvals: Array<{
    approval_id: string
    payload?: { kind: 'ask'; questions: AskQuestion[] }
    question_id: string
    session_id: string
    run_id: string
    attempt_id: string
    task_id: string | null
    version: number
  }>
}

export async function answerWorkerQuestion(
  client: ApiClient,
  conversationId: string,
  approval: ExecutionSnapshot['pending_approvals'][number],
  answers: Record<string, string | string[]>,
  answerId: string,
): Promise<void> {
  const { approval_id, attempt_id, question_id, version } = approval
  const res = await client.post(
    `/api/v1/conversations/${conversationId}/approvals/${encodeURIComponent(approval_id)}/answers`,
    { attempt_id, question_id, version, answer_id: answerId, answers },
  )
  if (!res.ok) throw await toApiError(res)
}

export interface ConversationBootstrap extends HistoryWindowPage, Partial<ExecutionSnapshot> {
  /** Latest write_todos state, precomputed from the full history (not just
   *  the tail) so the panel hydrates correctly on long conversations.
   *  ``null`` when no write_todos has ever been observed for this thread. */
  todos: TodoItem[] | null
  active_run: ActiveRunBootstrap | null
  last_run_status: 'stale' | null
  last_run_error?: LastRunError | null
  usage_summary?: {
    turn?: {
      input_tokens: number
      output_tokens: number
      cache_read_tokens: number
      cache_write_tokens: number
    }
    session: {
      total_input_tokens: number
      total_output_tokens: number
      total_cache_read_tokens: number
      total_cache_write_tokens: number
    }
    context_window: number
    context_tokens?: number
  }
  /**
   * Cold-start fallback: when the Redis event stream has aged out but the
   * conversation has an unresolved HITL request, the backend serializes it
   * here so the UI can re-render the pending card without replaying SSE.
   * ``null`` when there is no pending HITL.
   */
  pending_hitl?: PendingHitl | null
  pending_steers?: Array<{
    steer_id: string
    content: string
    state: 'queued' | 'dispatched' | 'failed'
    created_at: string
  }>
  execution_generation: number
  stop_all: StopAllStatus | null
  run_control: RunControlStatus | null
  background_summary: BackgroundTaskSummary
  background_events: BackgroundTaskEventPage
}

export interface StartRunResponse {
  run_id: string
}

async function* readLines(reader: ReadableStreamDefaultReader<Uint8Array>): AsyncGenerator<string> {
  let buffer = ''
  const decoder = new TextDecoder()
  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    const lines = buffer.split('\n')
    buffer = lines.pop() || ''
    for (const line of lines) {
      yield line
    }
  }
  if (buffer) yield buffer
}

export async function getConversationBootstrap(
  client: ApiClient,
  conversationId: string,
  etag?: string,
  filter?: ExecutionFilter,
): Promise<{ bootstrap: ConversationBootstrap | null; etag: string | null }> {
  const res = await client.get(
    `/api/v1/conversations/${conversationId}/bootstrap${executionQuery(filter)}`,
    {
      // The store handles 304 itself; the browser must not substitute a cached body.
      cache: 'no-store',
      headers: etag ? { 'If-None-Match': etag } : {},
    },
  )
  if (res.status === 304 && etag) return { bootstrap: null, etag }
  if (!res.ok) throw await toApiError(res)
  return {
    bootstrap: (await res.json()) as ConversationBootstrap,
    etag: res.headers.get('ETag'),
  }
}

export async function getHistoryWindow(
  client: ApiClient,
  conversationId: string,
  opts: { beforeSeq: number; limit?: number },
): Promise<HistoryWindowPage> {
  const params = new URLSearchParams({ before_seq: String(opts.beforeSeq) })
  if (opts.limit != null) params.set('limit', String(opts.limit))
  const res = await client.get(
    `/api/v1/conversations/${conversationId}/messages?${params.toString()}`,
  )
  if (!res.ok) throw await toApiError(res)
  return res.json() as Promise<HistoryWindowPage>
}

export async function startMessageRun(
  client: ApiClient,
  conversationId: string,
  content: string,
  attachmentIds?: string[],
  options?: Omit<SendMessageRequest, 'content' | 'attachments'>,
): Promise<StartRunResponse> {
  const body: SendMessageRequest = {
    content,
    client_message_id: options?.client_message_id ?? globalThis.crypto.randomUUID(),
    ...options,
  }
  if (attachmentIds && attachmentIds.length) body.attachments = attachmentIds
  const res = await client.post(`/api/v1/conversations/${conversationId}/messages`, body)
  if (!res.ok) throw await toApiError(res)
  return res.json() as Promise<StartRunResponse>
}

export async function* streamRun(
  client: ApiClient,
  conversationId: string,
  runId: string,
  lastEventId?: string,
  signal?: AbortSignal,
  onOpen?: () => void,
): AsyncGenerator<AgentEvent> {
  const headers: Record<string, string> = {
    Accept: 'text/event-stream',
    'Cache-Control': 'no-cache',
  }
  if (lastEventId) headers['Last-Event-ID'] = lastEventId

  let res: Response
  try {
    res = await fetchWithClient(
      client,
      `/api/v1/conversations/${conversationId}/runs/${runId}/stream`,
      {
        method: 'GET',
        headers,
        cache: 'no-store',
        signal,
      },
    )
  } catch (err) {
    if ((err as Error).name === 'AbortError') return
    throw err
  }

  if (!res.ok || !res.body) {
    throw await toApiError(res)
  }
  onOpen?.()

  const reader = res.body.getReader()
  try {
    for await (const line of readLines(reader)) {
      if (!line.startsWith('data: ')) continue
      try {
        yield JSON.parse(line.slice(6)) as AgentEvent
      } catch {
        // Ignore malformed lines and keep the stream alive.
      }
    }
  } catch (err) {
    if ((err as Error).name !== 'AbortError') throw err
  } finally {
    reader.releaseLock()
  }
}
