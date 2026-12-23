import { ExternalOutcome, type Outcome } from './ExternalOutcome'
import { useMemo, useRef, useState, type ReactNode } from 'react'
import { ChevronRight } from 'lucide-react'
import { useTranslations } from 'next-intl'
import { toast } from 'sonner'
import { createApiClient, submitTaskAction, useMessageStore } from '@cubeplex/core'
import type { ExecutionTask, ExecutionSnapshot, Message } from '@cubeplex/core'
import { TaskResult, useRead } from './ExecutionResults'
import { Button } from '@/components/ui/button'

// A summary can arrive after the user has already started another goal.
function inProgress(task: ExecutionTask) {
  return !['completed', 'cancelled', 'failed'].includes(task.status)
}

export function executionHistory(
  history: Message[],
  execution?: ExecutionSnapshot,
  hasMore = false,
) {
  const groups = new Map<string, ExecutionTask[]>()
  const byTask = new Map<string, ExecutionTask>()
  for (const task of execution?.tasks ?? []) {
    const root = task.root_task_id ?? task.task_id
    const group = groups.get(root) ?? []
    group.push(task)
    groups.set(root, group)
    byTask.set(task.task_id, task)
  }
  const runs = new Map<string, ExecutionTask>()
  for (const run of execution?.roots ?? []) {
    const task = run.task_id && byTask.get(run.task_id)
    if (task) runs.set(run.run_id, task)
  }
  for (const task of byTask.values()) runs.set(task.run_id, task)

  const anchors = new Map<string, string>()
  const lastByRoot = new Map<string, string>()
  const summaries = new Map<string, Message[]>()
  const visible = history.filter((message) => {
    const task = message.run_id && runs.get(message.run_id)
    if (!task) return true
    const root = task.root_task_id ?? task.task_id
    if (task.inbox_summary) {
      if (message.role === 'assistant' && task.agent_id === 'supervisor') {
        const batch = summaries.get(root) ?? []
        batch.push(message)
        summaries.set(root, batch)
      }
      return false
    }
    if (task.parent_task_id) return false
    if (message.role !== 'tool_result') {
      if (!anchors.has(root)) anchors.set(root, message.id)
      lastByRoot.set(root, message.id)
    }
    return true
  })
  const cards = new Map<string, ExecutionTask[]>()
  const detached: ExecutionTask[][] = []
  const replies = new Map<string, Message[]>()
  for (const [root, tasks] of groups) {
    const batch = summaries.get(root)
    const anchor = anchors.get(root) ?? batch?.[0].id
    if (anchor) cards.set(anchor, tasks)
    else if (!hasMore || tasks.some(inProgress)) detached.push(tasks)
    if (!batch) continue
    const last = lastByRoot.get(root)
    if (last) replies.set(last, batch)
    else visible.push(...batch)
  }
  const messages = groups.size ? visible.flatMap((m) => [m, ...(replies.get(m.id) ?? [])]) : history
  const receipts = new Set<string>()
  for (const link of execution?.links ?? []) {
    const task = byTask.get(link.source_task_id)
    if (task?.parent_task_id === link.recipient_task_id && link.result_attempt_id) {
      receipts.add(link.result_attempt_id)
    }
  }
  const answers = new Map<string, string>()
  for (const message of messages) {
    if (message.role !== 'assistant' || !message.run_id) continue
    const task = runs.get(message.run_id)
    if (task && !inProgress(task)) answers.set(task.root_task_id ?? task.task_id, message.id)
  }
  const replayRoots = new Map([...answers].map(([root, id]) => [id, root]))
  return { messages, cards, detached, receipts, replayRoots }
}

export function ToolTimeline({ task }: { task: Pick<ExecutionTask, 'status' | 'tool_calls'> }) {
  const t = useTranslations('executionTasks.toolTimeline')
  if (!task.tool_calls?.length) return null
  return (
    <details className="mt-2 text-sm" open={task.status === 'running'}>
      <summary className="cursor-pointer font-medium">{t('title')}</summary>
      <ol className="mt-1 list-decimal space-y-1 pl-5" aria-live="polite">
        {task.tool_calls.map((call) => (
          <li key={call.position} className="break-words">
            {call.name ?? t('unnamed')}
            <span className="text-muted-foreground"> · {t(call.reason ?? call.status)}</span>
          </li>
        ))}
      </ol>
    </details>
  )
}

function useWorkspaceClient(workspaceId: string) {
  return useMemo(() => {
    const api = createApiClient('')
    api.setWorkspaceId(workspaceId)
    return api
  }, [workspaceId])
}

function FullAnswer({ workspaceId, task }: { workspaceId: string; task: ExecutionTask }) {
  const client = useWorkspaceClient(workspaceId)
  return <TaskResult client={client} task={task} answerOnly />
}

function AgentOutcome({ workspaceId, task }: { workspaceId: string; task: ExecutionTask }) {
  const t = useTranslations('executionTasks.delivery')
  const client = useWorkspaceClient(workspaceId)
  const data = useRead<Outcome>(
    client,
    '/api/v1/tasks/' + encodeURIComponent(task.task_id) + '/external',
  )
  if (data === undefined) return null
  return data ? <ExternalOutcome data={data} /> : <p role="status">{t('unknown')}</p>
}

function StopAgent({
  workspaceId,
  conversationId,
  task,
}: {
  workspaceId: string
  conversationId: string
  task: ExecutionTask
}) {
  const t = useTranslations('executionTasks')
  const client = useWorkspaceClient(workspaceId)
  const [busy, setBusy] = useState(false)
  async function stop() {
    setBusy(true)
    try {
      await submitTaskAction(client, conversationId, task, { kind: 'cancel' })
    } catch {
      setBusy(false)
      toast.error(t('failedAction'))
    } finally {
      await useMessageStore.getState().loadMessages(client, conversationId, {
        force: true,
        preserveOtherConversationStream: true,
      })
    }
  }
  return (
    <Button size="xs" variant="outline" disabled={busy} onClick={() => void stop()}>
      {t(busy ? 'delivery.requested' : 'delivery.stop')}
    </Button>
  )
}

interface Props {
  workspaceId?: string | null
  conversationId: string
  tasks: ExecutionTask[]
  activeRuns?: ExecutionSnapshot['active_runs']
  receipts: Set<string>
  onDetails: (root: string) => void
  children?: ReactNode
}

function ExternalProgress({
  task,
  workspaceId,
  activeRuns,
}: Pick<Props, 'workspaceId' | 'activeRuns'> & { task: ExecutionTask }) {
  const answer =
    task.status === 'completed'
      ? task.result
      : task.status === 'running'
        ? activeRuns?.find(
            (run) => run.task_id === task.task_id && run.attempt_id === task.attempt_id,
          )?.text
        : null
  return (
    <>
      {task.protocol === 'agent' &&
        workspaceId &&
        ['failed', 'cancelled'].includes(task.status) && (
          <AgentOutcome workspaceId={workspaceId} task={task} />
        )}
      <ToolTimeline key={task.attempt_id} task={task} />
      {answer && <p className="mt-2 break-words whitespace-pre-wrap">{answer}</p>}
      {task.status === 'completed' && !answer && task.result_ref && workspaceId && (
        <FullAnswer key={task.result_ref} workspaceId={workspaceId} task={task} />
      )}
    </>
  )
}

export function ExecutionCard({
  workspaceId,
  conversationId,
  tasks,
  activeRuns,
  receipts,
  onDetails,
  children,
}: Props) {
  const t = useTranslations('executionTasks')
  const root = tasks.find((task) => task.task_id === task.root_task_id) ?? tasks[0]
  const agent = root.external && !root.parent_task_id && root.protocol === 'agent'
  const storageKey = JSON.stringify(['execution', conversationId, root.task_id])
  const [manual, setManual] = useState<boolean | null>(() => {
    try {
      const value = sessionStorage.getItem(storageKey)
      return value === null ? null : value === 'open'
    } catch {
      return null
    }
  })
  const active = tasks.find(inProgress)
  const issue = tasks.find((task) => task.status === 'failed' || task.status === 'cancelled')
  const displayed = active ?? issue ?? root
  const expanded = manual ?? !!active
  const toggle = () => {
    setManual(!expanded)
    try {
      sessionStorage.setItem(storageKey, expanded ? 'closed' : 'open')
    } catch {
      /* Storage can be disabled in private browsing. */
    }
  }
  return (
    <section aria-label={root.goal} className="my-3 rounded-lg border bg-background p-3 text-sm">
      <div className="flex items-center gap-2">
        <button
          type="button"
          className="flex min-w-0 flex-1 items-center gap-2 text-left"
          aria-expanded={expanded}
          onClick={toggle}
        >
          <ChevronRight
            aria-hidden
            className={expanded ? 'size-4 shrink-0 rotate-90' : 'size-4 shrink-0'}
          />
          <span className="truncate font-medium">{root.goal || t('summary')}</span>
          <span className="shrink-0 text-xs text-muted-foreground" role="status">
            {active?.inbox_summary && t('summary') + ' · '}
            {agent && !active && root.status === 'cancelled'
              ? t('delivery.localCancelled')
              : t(displayed.wait_kind === 'tool_jobs' ? 'toolWait' : displayed.status)}
          </span>
        </button>
        {agent && workspaceId && ['queued', 'running'].includes(root.status) && (
          <StopAgent
            key={root.attempt_id}
            workspaceId={workspaceId}
            conversationId={conversationId}
            task={root}
          />
        )}
        <Button size="xs" variant="outline" onClick={() => onDetails(root.root_task_id ?? '')}>
          {t('expand')}
        </Button>
      </div>
      {tasks.some((task) => task.jobs?.length) && (
        <p className="mt-1 text-xs text-muted-foreground">
          {t('jobCounts', {
            active: tasks.reduce((n, task) => n + (task.active_job_count ?? 0), 0),
            ready: tasks.reduce((n, task) => n + (task.ready_job_count ?? 0), 0),
          })}
        </p>
      )}
      {root.external && !root.parent_task_id && (
        <ExternalProgress task={root} workspaceId={workspaceId} activeRuns={activeRuns} />
      )}
      {expanded &&
        tasks
          .filter((task) => task !== root || tasks.length > 1)
          .map((task) => (
            <div
              key={task.task_id}
              role="group"
              aria-label={task.goal}
              className="mt-2 border-t pt-2 break-words"
            >
              <span>
                {task === root ? t('root') : task.inbox_summary ? t('summary') : task.goal}
              </span>
              <span className="text-muted-foreground">
                {' '}
                ·{' '}
                {task.protocol === 'agent' && task.status === 'cancelled'
                  ? t('delivery.localCancelled')
                  : t(task.wait_kind === 'tool_jobs' ? 'toolWait' : task.status)}
                {receipts.has(task.attempt_id) && (
                  <>
                    {' '}
                    · <span>{t('received')}</span>
                  </>
                )}
              </span>
              {task.parent_task_id && task.external && task.protocol === 'agent' ? (
                <>
                  {workspaceId && ['queued', 'running'].includes(task.status) && (
                    <StopAgent
                      key={task.attempt_id}
                      workspaceId={workspaceId}
                      conversationId={conversationId}
                      task={task}
                    />
                  )}
                  <ExternalProgress task={task} workspaceId={workspaceId} activeRuns={activeRuns} />
                </>
              ) : (
                task.parent_task_id &&
                task.result && <p className="whitespace-pre-wrap">{task.result}</p>
              )}
            </div>
          ))}
      {workspaceId &&
        root.autonomous &&
        !root.parent_task_id &&
        ['queued', 'running', 'waiting'].includes(root.status) && (
          <GoalInput
            key={root.goal_revision}
            workspaceId={workspaceId}
            conversationId={conversationId}
            task={root}
          />
        )}
      {children}
    </section>
  )
}

function GoalInput({
  workspaceId,
  conversationId,
  task,
}: {
  workspaceId: string
  conversationId: string
  task: ExecutionTask
}) {
  const t = useTranslations('executionTasks')
  const [mode, setMode] = useState<'supplement' | 'change_goal'>()
  const [draft, setDraft] = useState({ supplement: '', change_goal: '' })
  const [busy, setBusy] = useState(false)
  const request = useRef<{ signature: string; id: string } | null>(null)

  async function submit() {
    if (!mode || busy || !draft[mode].trim()) return
    const client = createApiClient('')
    client.setWorkspaceId(workspaceId)
    const content = draft[mode].trim()
    const signature = JSON.stringify([task.attempt_id, mode, content])
    if (request.current?.signature !== signature) {
      request.current = { signature, id: crypto.randomUUID() }
    }
    setBusy(true)
    try {
      await submitTaskAction(client, conversationId, task, {
        kind: mode,
        content,
        client_message_id: request.current.id,
      })
      setDraft({ ...draft, [mode]: '' })
      setMode(undefined)
      request.current = null
    } catch {
      toast.error(t('failedAction'))
    } finally {
      setBusy(false)
      await useMessageStore.getState().loadMessages(client, conversationId, {
        force: true,
        preserveOtherConversationStream: true,
      })
    }
  }

  return (
    <form
      className="mt-2 flex flex-wrap items-center gap-2"
      onSubmit={(event) => {
        event.preventDefault()
        void submit()
      }}
    >
      {(['supplement', 'change_goal'] as const).map((kind) => (
        <Button
          key={kind}
          type="button"
          size="xs"
          variant="outline"
          disabled={busy}
          aria-pressed={mode === kind}
          onClick={() => setMode(mode === kind ? undefined : kind)}
        >
          {t(kind)}
        </Button>
      ))}
      {mode && (
        <>
          <textarea
            aria-label={t(mode)}
            className="min-w-0 flex-1 basis-48 rounded border bg-background p-1"
            value={draft[mode]}
            onChange={(e) => setDraft({ ...draft, [mode]: e.target.value })}
            maxLength={32000}
            disabled={busy}
            required
          />
          <Button type="submit" size="sm" disabled={busy || !draft[mode].trim()}>
            {t('submit')}
          </Button>
        </>
      )}
    </form>
  )
}
