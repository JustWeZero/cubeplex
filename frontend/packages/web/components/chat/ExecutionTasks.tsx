import { ToolTimeline } from './ExecutionCard'
import { ExternalOutcome, type Outcome } from './ExternalOutcome'
import { useEffect, useRef, useState, type ReactNode } from 'react'
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog'
import { PanelHeader } from '@/components/panel/PanelHeader'
import { Network } from 'lucide-react'
import { ExecutionGraph, type Recorded } from './ExecutionGraph'
import { FileHistory, TaskResult, useRead } from './ExecutionResults'
import { useTranslations } from 'next-intl'
import { toast } from 'sonner'
import {
  submitTaskAction,
  usePanelStore,
  getToolCalls,
  useMessageStore,
  type ApiClient,
  type ExecutionSnapshot,
  type ExecutionTask,
  type TaskAction,
} from '@cubeplex/core'
import { useAgentTarget } from '@/hooks/useAgentTarget'
import type { Assistant, WorkerChoice } from '@/hooks/useSuperagents'
import { Button } from '@/components/ui/button'
import { executionStatus } from './executionStatus'

interface Props {
  initialRoot?: string
  host?: HTMLDivElement | null
  assistant?: Assistant
  client: ApiClient
  conversationId: string
  workspaceId: string
  execution: ExecutionSnapshot
  renderApproval: (approval: ExecutionSnapshot['pending_approvals'][number]) => ReactNode
}

export function ExecutionTasks(props: Props) {
  const { execution, workspaceId, conversationId, renderApproval } = props
  const { agents } = useAgentTarget(workspaceId, conversationId, undefined, props.assistant)
  const t = useTranslations('executionTasks')
  const roles = useTranslations('specialists')
  const [full, setFull] = useState(false)
  const [view, setView] = useState<'tasks' | 'agents' | 'tools' | 'files' | 'results'>('agents')
  const [graphView, setGraphView] = useState<'tasks' | 'agents'>('agents')
  const [root, setRoot] = useState(props.initialRoot ?? '')
  const recorded = useRead<Recorded>(
    props.client,
    root
      ? '/api/v1/tasks/' +
          encodeURIComponent(root) +
          '/replay?at=' +
          encodeURIComponent(execution.cursor) +
          '&include_candidates=true'
      : '',
  )
  const [node, setNode] = useState('')
  const [fileTask, setFileTask] = useState('')
  const [role, setRole] = useState('')
  const [kind, setKind] = useState('')
  const [since, setSince] = useState('')
  const all = (execution.tasks ?? []).map((task) =>
    task.inbox_summary ? { ...task, goal: t('summary') } : task,
  )
  const scope = all.filter((task) => !root || task.root_task_id === root)
  const tasks = scope.filter(
    (task) => (!node || node === task.task_id) && (!role || role === task.agent_id),
  )
  const selected = new Set(tasks.map((task) => task.task_id))
  const messages = useMessageStore((s) => s.messages[conversationId])
  const runIds = new Set(
    execution.roots.filter((r) => r.task_id && selected.has(r.task_id)).map((r) => r.run_id),
  )
  const timelines = tasks.filter((task) => task.tool_calls?.length)
  const calls =
    messages?.flatMap((msg) =>
      msg.role === 'assistant' && msg.run_id && runIds.has(msg.run_id) ? getToolCalls(msg) : [],
    ) ?? []
  function name(task: ExecutionTask) {
    return task.agent_id === 'supervisor'
      ? roles('supervisor')
      : (agents.find((agent) => agent.id === task.agent_id)?.name ?? task.agent_id)
  }
  const endpoints = new Map(scope.map((task) => [task.task_id, task]))
  const links = (execution.links ?? []).filter(
    (link) =>
      endpoints.has(link.source_task_id) &&
      endpoints.has(link.recipient_task_id) &&
      (selected.has(link.source_task_id) || selected.has(link.recipient_task_id)) &&
      (!kind || kind === link.kind) &&
      (!since || Date.parse(link.created_at) >= Date.parse(since)),
  )
  const results = tasks.filter((task) => task.result_ref)
  const selectClass = 'min-w-0 max-w-full rounded border bg-background p-1 text-xs text-foreground'

  const byId = new Map(tasks.map((task) => [task.task_id, task]))
  const matches = (run: ExecutionSnapshot['active_runs'][number]) =>
    run.task_id && byId.get(run.task_id)?.attempt_id === run.attempt_id
  function focus(task: ExecutionTask) {
    setNode(task.task_id)
    setRole('')
  }
  function edge(source: string, target: string, label: string) {
    const from = endpoints.get(source)
    const to = endpoints.get(target)
    if (!from || !to) return null
    const nodeStyle = 'flex-1 rounded border px-2 py-1 break-words hover:bg-muted text-foreground'
    return (
      <div className="flex items-center gap-1 py-1 text-xs">
        <button type="button" className={nodeStyle} onClick={() => focus(from)}>
          {from.goal}
        </button>
        <span className="max-w-[35%] text-center break-words">{label} →</span>
        <button type="button" className={nodeStyle} onClick={() => focus(to)}>
          {to.goal}
        </button>
      </div>
    )
  }
  const content = (
    <>
      <div className="flex flex-wrap items-center gap-1 py-1">
        {(['agents', 'tasks', 'tools', 'files', 'results'] as const).map((key) => (
          <Button
            key={key}
            variant={view === key ? 'secondary' : 'ghost'}
            size="xs"
            aria-pressed={view === key}
            onClick={() => {
              if (key === 'tasks' || key === 'agents') setGraphView(key)
              setView(key)
            }}
          >
            {t(key)}
          </Button>
        ))}
        {view !== 'agents' && view !== 'tasks' && (
          <Button size="xs" variant="outline" onClick={() => setView(graphView)}>
            {t('back')}
          </Button>
        )}
      </div>
      <div className="flex flex-wrap gap-1 pb-2">
        <select
          className={selectClass}
          aria-label={t('root')}
          value={root}
          onChange={(e) => {
            setRoot(e.target.value)
            setRole('')
            setNode('')
          }}
        >
          <option value="">{t('root')}</option>
          {all
            .filter((task) => task.task_id === task.root_task_id)
            .map((task) => (
              <option key={task.task_id} value={task.task_id}>
                {task.goal}
              </option>
            ))}
        </select>
        <select
          className={selectClass}
          aria-label={t('node')}
          value={node}
          onChange={(e) => {
            setNode(e.target.value)
            setRole('')
          }}
        >
          <option value="">{t('node')}</option>
          {scope.map((task) => (
            <option key={task.task_id} value={task.task_id}>
              {task.goal}
            </option>
          ))}
        </select>
        <select
          className={selectClass}
          aria-label={t('role')}
          value={role}
          onChange={(e) => {
            setRole(e.target.value)
            setNode('')
          }}
        >
          <option value="">{t('role')}</option>
          {Array.from(new Map(all.map((task) => [task.agent_id, name(task)])), ([key, label]) => (
            <option key={key} value={key}>
              {label}
            </option>
          ))}
        </select>
        {view === 'agents' && (
          <>
            <select
              className={selectClass}
              aria-label={t('kind')}
              value={kind}
              onChange={(e) => setKind(e.target.value)}
            >
              <option value="">{t('kind')}</option>
              {(['subscribe', 'request', 'reply', 'publish'] as const).map((value) => (
                <option key={value} value={value}>
                  {t(value)}
                </option>
              ))}
            </select>
            <input
              type="datetime-local"
              className={selectClass}
              aria-label={t('since')}
              value={since}
              onChange={(e) => setSince(e.target.value)}
            />
          </>
        )}
      </div>
      <div hidden={view !== 'agents' && view !== 'tasks'}>
        <ExecutionGraph
          key={root}
          recorded={recorded}
          execution={execution}
          scope={scope}
          root={root}
          role={role}
          node={node}
          name={name}
          agents={graphView === 'agents'}
          select={(agent, id) => {
            setRole(agent)
            setNode(id)
          }}
        />
      </div>
      {!tasks.length && <p>{t('empty')}</p>}
      {view === 'agents' && (
        <>
          {links.map((link) => (
            <div key={link.id}>
              {edge(link.source_task_id, link.recipient_task_id, t(link.kind))}
              <p className="break-words text-xs">
                {link.topic} · {link.created_at}
              </p>
            </div>
          ))}
        </>
      )}
      {view === 'tools' && (
        <>
          {calls.map((call) => (
            <p key={call.id}>
              {call.name} · {call.id}
            </p>
          ))}
          {timelines.map((task) => (
            <section key={task.attempt_id} className="py-2 break-words">
              {name(task)} · {task.goal}
              <ToolTimeline task={task} />
            </section>
          ))}
          {!calls.length && !timelines.length && tasks.length > 0 && <p>{t('empty')}</p>}
        </>
      )}
      {view === 'results' &&
        (results.length
          ? results.map((task) => (
              <TaskResult key={task.result_ref} client={props.client} task={task} />
            ))
          : tasks.length > 0 && <p>{t('empty')}</p>)}
      {view === 'files' &&
        tasks.map((task) => (
          <details
            key={task.task_id}
            open={fileTask === task.task_id}
            onToggle={(event) => {
              if (event.currentTarget.open) setFileTask(task.task_id)
              else setFileTask((prev) => (prev === task.task_id ? '' : prev))
            }}
          >
            <summary className="cursor-pointer">{task.goal}</summary>
            {fileTask === task.task_id && (
              <FileHistory key={execution.cursor} client={props.client} taskId={task.task_id} />
            )}
          </details>
        ))}
      <div hidden={view !== 'tasks' && view !== 'agents'}>
        {tasks.map((task) => (
          <TaskRow
            key={JSON.stringify([
              conversationId,
              task.task_id,
              task.attempt_id,
              task.goal_revision,
            ])}
            {...props}
            task={task}
            steps={recorded?.steps}
            agents={agents}
            parent={endpoints.get(task.parent_task_id ?? task.follows ?? '')}
          />
        ))}
        {execution.pending_approvals
          .filter((a) => !a.task_id || !all.some((task) => task.task_id === a.task_id))
          .map(renderApproval)}
        {execution.active_runs.map(
          (run) =>
            run.text &&
            (!run.task_id || selected.has(run.task_id)) &&
            !matches(run) && (
              <p
                className="line-clamp-2"
                key={JSON.stringify([run.session_id, run.run_id, run.attempt_id])}
              >
                {run.text}
              </p>
            ),
        )}
      </div>
    </>
  )
  if (!props.host) return content
  return (
    <Dialog open={full} onOpenChange={setFull}>
      <DialogContent
        portalContainer={props.host}
        portalClassName="contents"
        keepMounted
        forceVisible
        showCloseButton={false}
        role={full ? 'dialog' : 'presentation'}
        aria-describedby={undefined}
        className={
          'flex flex-col gap-0 overflow-hidden bg-background p-0 rounded-none max-w-none sm:max-w-none ' +
          (full
            ? 'fixed w-screen h-dvh'
            : 'absolute inset-0 h-full w-full translate-x-0 translate-y-0 ring-0 data-closed:animate-none')
        }
      >
        <DialogTitle className="sr-only">{t('title')}</DialogTitle>
        <PanelHeader
          source={{
            kind: 'plain',
            icon: <Network aria-hidden className="size-4" />,
            title: t('title'),
          }}
          expand={{ active: full, onToggle: () => setFull(!full) }}
          expandClassName="hidden md:inline-flex"
          onClose={() => usePanelStore.getState().close()}
        />
        <div className="min-h-0 flex-1 overflow-auto p-3 text-sm text-muted-foreground">
          {content}
        </div>
      </DialogContent>
    </Dialog>
  )
}

function TaskTiming({ task, execution }: { task: ExecutionTask; execution: ExecutionSnapshot }) {
  const t = useTranslations('executionTasks')
  const { receivedAt, tasks } = execution
  const [now, setNow] = useState(Date.now)
  // Concurrent branches consume the same second of the goal budget.
  const running = Math.max(
    0,
    ...(tasks ?? [])
      .filter((other) => other.root_task_id === task.root_task_id && other.status === 'running')
      .map((other) => other.timing_live_seconds ?? 0),
  )
  const limit = task.timing_live_seconds ?? 0
  const until = receivedAt && receivedAt + Math.max(limit, running) * 1000
  useEffect(() => {
    if (!until || until <= Date.now()) return
    const timer = setInterval(() => {
      const tick = Date.now()
      setNow(tick)
      if (tick >= until) clearInterval(timer)
    }, 1000)
    return () => clearInterval(timer)
  }, [until])
  const delta = receivedAt ? Math.max(0, Math.floor((now - receivedAt) / 1000)) : 0
  const elapsed = Math.min(limit, delta)
  const timing = task.timing && {
    queue: task.timing.queue + (task.status === 'queued' ? elapsed : 0),
    execution: task.timing.execution + (task.status === 'running' ? elapsed : 0),
    waiting: task.timing.waiting + (task.status === 'waiting' ? elapsed : 0),
    remaining: Math.max(0, task.timing.remaining - Math.min(running, delta)),
  }
  return (
    <p className="mt-1 text-xs text-muted-foreground">
      {timing
        ? t(task.jobs?.length || task.wait_kind === 'tool_jobs' ? 'jobTiming' : 'timing', timing)
        : t('timingUnavailable')}
    </p>
  )
}

function TaskRow({
  task,
  steps,
  parent,
  client,
  conversationId,
  execution,
  renderApproval,
  agents,
}: Props & {
  steps?: Recorded['steps']
  task: ExecutionTask
  parent?: ExecutionTask
  agents: WorkerChoice[]
}) {
  const t = useTranslations('executionTasks')
  const roles = useTranslations('specialists')
  const [busy, setBusy] = useState(false)
  const [mode, setMode] = useState<'follow' | 'delegate'>()
  const [content, setContent] = useState('')
  const [agent, setAgent] = useState('')
  const request = useRef<{ signature: string; id: string } | null>(null)
  const active = ['queued', 'running', 'waiting'].includes(task.status)
  const canCancel = active || ['blocked', 'preparing', 'reconciling'].includes(task.status)
  const canDelegate = active && agents.length > 0
  const same = (run: { task_id: string | null; attempt_id: string | null }) =>
    run.task_id === task.task_id && run.attempt_id === task.attempt_id
  const text =
    task.result ?? (task.status === 'running' ? execution.active_runs.find(same)?.text : null)
  const name =
    task.agent_id === 'supervisor'
      ? roles('supervisor')
      : (agents.find((a) => a.id === task.agent_id)?.name ?? task.agent_id)

  async function send(action: TaskAction) {
    setBusy(true)
    try {
      await submitTaskAction(client, conversationId, task, action)
      setContent('')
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
  const attempts = new Map<string, { created_at?: string; status?: string }>(
    steps
      ?.filter((step) => step.task_id === task.task_id)
      .map((step) => [step.attempt_id, { created_at: step.first_seen, status: step.status }]),
  )
  for (const run of execution.roots) {
    if (run.task_id === task.task_id && run.attempt_id) attempts.set(run.attempt_id, run)
  }
  const canFollow = task.status !== 'cancelled' && task.status !== 'reconciling'
  const open = (mode === 'follow' && canFollow) || (mode === 'delegate' && canDelegate)
  const dependencies =
    mode === 'delegate'
      ? execution.tasks?.filter(
          (other) =>
            task.root_task_id !== null &&
            other.root_task_id === task.root_task_id &&
            other.status !== 'cancelled',
        )
      : undefined
  return (
    <article aria-label={task.goal} className="border-t py-2 text-foreground">
      {parent && (
        <p className="truncate text-xs text-muted-foreground">
          {t(task.follows ? 'following' : 'parent', { goal: parent.goal })}
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <span className="rounded bg-muted px-2 py-1 text-xs">
          {name} ·{' '}
          {task.protocol === 'agent' && task.status === 'cancelled'
            ? t('delivery.localCancelled')
            : t(executionStatus(task))}
          {task.status === 'queued' && task.queue_wait && <> · {t(task.queue_wait)}</>}
        </span>
        <strong className="min-w-0 flex-1 basis-40 break-words font-medium">{task.goal}</strong>
        {canFollow && (
          <Button
            size="xs"
            variant="outline"
            disabled={busy}
            onClick={() => setMode(mode === 'follow' ? undefined : 'follow')}
          >
            {t('follow')}
          </Button>
        )}
        {canDelegate && (
          <Button
            size="xs"
            variant="outline"
            disabled={busy}
            onClick={() => setMode(mode === 'delegate' ? undefined : 'delegate')}
          >
            {t('delegate')}
          </Button>
        )}
        {canCancel && (
          <Button
            size="xs"
            variant="ghost"
            disabled={busy}
            onClick={() => {
              if (task.status === 'reconciling' && !confirm(t('confirmRelease'))) return
              void send({ kind: 'cancel' })
            }}
          >
            {t('cancel')}
          </Button>
        )}
        {task.status === 'failed' && !task.external && task.timing?.remaining !== 0 && (
          <Button size="xs" disabled={busy} onClick={() => void send({ kind: 'retry' })}>
            {t('retry')}
          </Button>
        )}
      </div>
      {task.timing !== undefined && <TaskTiming task={task} execution={execution} />}
      {!!task.jobs?.length && (
        <section className="mt-2 space-y-1 text-sm">
          <p role="status">
            {t('jobCounts', {
              active: task.active_job_count ?? 0,
              ready: task.ready_job_count ?? 0,
            })}
          </p>
          {task.jobs.map((job) => (
            <JobRow
              key={[task.attempt_id, job.job_id, job.revision].join('/')}
              client={client}
              conversationId={conversationId}
              task={task}
              job={job}
            />
          ))}
        </section>
      )}
      {task.pause_reason && <p className="mt-1 text-sm">{t(task.pause_reason)}</p>}
      <details className="text-xs text-muted-foreground">
        <summary className="cursor-pointer">
          {t('attempts')} · <span className="font-mono">{task.instance_id}</span>
        </summary>
        {Array.from(attempts, ([id, run]) => (
          <p className="break-words" key={id}>
            {run.created_at} · {id}{' '}
            {run.status &&
              t.has(run.status as ExecutionTask['status']) &&
              ' · ' + t(run.status as ExecutionTask['status'])}
          </p>
        ))}
      </details>
      <ToolTimeline key={task.attempt_id} task={task} />
      {text && <p className="mt-1 whitespace-pre-wrap break-words text-muted-foreground">{text}</p>}
      {task.external &&
        ['running', 'completed', 'waiting', 'failed', 'cancelled'].includes(task.status) && (
          <ExternalDelivery
            key={task.status}
            client={client}
            task={task}
            conversationId={conversationId}
          />
        )}
      {execution.pending_approvals.filter(same).map(renderApproval)}
      {open && (
        <form
          className="mt-2 flex flex-wrap items-center gap-2"
          onSubmit={(event) => {
            event.preventDefault()
            if (!mode || busy || !content.trim()) return
            const form = new FormData(event.currentTarget)
            const selected = (gate: string) =>
              (dependencies ?? [])
                .filter((other) => form.get(other.task_id) === gate)
                .map((other) => other.task_id)
            const gates = {
              start_after: selected('start_after'),
              submit_after: selected('submit_after'),
            }
            const signature = JSON.stringify([mode, agent, content, gates])
            if (request.current?.signature !== signature) {
              request.current = { signature, id: crypto.randomUUID() }
            }
            const body = { content: content.trim(), client_message_id: request.current.id }
            void send(
              mode === 'follow'
                ? { kind: mode, ...body }
                : { kind: mode, ...body, agent_id: agent, ...gates },
            )
          }}
        >
          {mode === 'delegate' && (
            <select
              aria-label={roles('role')}
              value={agent}
              required
              className="max-w-full rounded border bg-background p-1"
              disabled={busy}
              onChange={(e) => setAgent(e.target.value)}
            >
              <option value="">{roles('role')}</option>
              {agents.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.name}
                </option>
              ))}
            </select>
          )}
          {!!dependencies?.length && (
            <details className="order-last basis-full">
              <summary className="cursor-pointer">{t('dependencies')}</summary>
              {dependencies.map((other) => (
                <label key={other.task_id} className="flex flex-wrap items-center gap-2 py-1">
                  <span className="min-w-0 flex-1 break-words">{other.goal}</span>
                  <select
                    name={other.task_id}
                    disabled={busy}
                    className="rounded border bg-background p-1"
                  >
                    <option value="">{t('independent')}</option>
                    <option value="start_after">{t('startAfter')}</option>
                    <option value="submit_after">{t('submitAfter')}</option>
                  </select>
                </label>
              ))}
            </details>
          )}
          <textarea
            aria-label={t(mode)}
            className="min-w-0 flex-1 basis-48 rounded border bg-background p-1"
            value={content}
            disabled={busy}
            required
            onChange={(e) => setContent(e.target.value)}
          />
          <Button
            type="submit"
            size="sm"
            disabled={
              busy ||
              !content.trim() ||
              (mode === 'delegate' && !agents.some((a) => a.id === agent))
            }
          >
            {t('submit')}
          </Button>
        </form>
      )}
    </article>
  )
}

type WorkflowLabels = (typeof import('@/messages/en.json'))['executionTasks']['delivery']

interface Delivery extends Outcome {
  target_revision?: string
  changes?: Array<'destination' | 'credential' | 'identity' | 'protocol' | 'inputs'>
  workflow_events?: Array<{
    event: keyof WorkflowLabels['events'] | 'tool.started' | 'tool.completed' | 'run.waiting'
    at: string
    node_id?: string
    status?: keyof WorkflowLabels['states']
    elapsed_ms?: number
  }>
  files?: Array<{ name: string; file_id: string; version: number }>
  missing?: Record<
    string,
    { description?: string; type: string; options?: string[]; max_length?: number }
  >
}

function ExternalDelivery({
  client,
  task,
  conversationId,
}: {
  client: ApiClient
  task: ExecutionTask
  conversationId: string
}) {
  const t = useTranslations('executionTasks.delivery')
  const [data, setData] = useState<Delivery>()
  const [busy, setBusy] = useState(false)
  const [version, refresh] = useState(0)
  const path = `/api/v1/tasks/${encodeURIComponent(task.task_id)}`
  useEffect(() => {
    let active = true
    client
      .get(path + '/external', { cache: 'no-store' })
      .then(async (response) => {
        if (!response.ok) throw new Error()
        const result = await response.json()
        if (active) setData(result)
      })
      .catch(() => {
        if (active) setData({ state: 'error' })
      })
    const timer =
      task.status === 'running' ? setTimeout(() => refresh((v) => v + 1), 3000) : undefined
    return () => {
      clearTimeout(timer)
      active = false
    }
  }, [client, path, task.status, version])
  if (!data) return null
  if (data.state === 'error')
    return (
      <Button size="xs" onClick={() => refresh((v) => v + 1)}>
        {t('refresh')}
      </Button>
    )
  const eventLabel = (event: NonNullable<Delivery['workflow_events']>[number]['event']) => {
    if (event === 'tool.started') return t('events.tool_started')
    if (event === 'tool.completed') return t('events.tool_completed')
    if (event === 'run.waiting') return t('events.run_waiting')
    return t.has(`events.${event}`) ? t(`events.${event}`) : t('workflowEvents')
  }
  const progress = data.workflow_events?.length ? (
    <details>
      <summary>{t('workflowEvents')}</summary>
      <ol className="space-y-1 break-words">
        {data.workflow_events.map((e, i) => (
          <li key={i}>
            {[
              new Date(e.at).toLocaleTimeString(),
              e.node_id,
              eventLabel(e.event),
              e.status && t.has(`states.${e.status}`) && t(`states.${e.status}`),
              e.elapsed_ms != null && e.elapsed_ms + ' ms',
            ]
              .filter(Boolean)
              .join(' · ')}
          </li>
        ))}
      </ol>
    </details>
  ) : null
  if (task.status === 'running' || task.status === 'completed') return progress
  if (data.state === 'unknown' || task.status !== 'waiting' || !data.target_revision)
    return (
      <>
        {progress}
        <ExternalOutcome data={data} />
      </>
    )
  const entries = Object.entries(data.missing ?? {})
  return (
    <form
      key={data.target_revision}
      className="grid gap-2 py-2"
      onSubmit={async (event) => {
        event.preventDefault()
        if (busy) return
        const form = new FormData(event.currentTarget)
        const inputs = Object.fromEntries(
          entries.map(([name, field], i) => {
            if (field.type === 'file' || field.type === 'file-list') {
              const refs = form.getAll('field' + i).map((index) => {
                const file = data.files![Number(index)]
                return { file_id: file.file_id, version: file.version }
              })
              return [name, field.type === 'file' ? refs[0] : refs]
            }
            const value = String(form.get('field' + i))
            return [
              name,
              field.type === 'number'
                ? Number(value)
                : ['checkbox', 'boolean'].includes(field.type)
                  ? value === 'true'
                  : value,
            ]
          }),
        )
        setBusy(true)
        try {
          const response = await client.post(path + '/confirm-target', {
            target_revision: data.target_revision,
            client_message_id: data.target_revision,
            inputs,
          })
          if (!response.ok) throw new Error()
          await useMessageStore.getState().loadMessages(client, conversationId, {
            force: true,
            preserveOtherConversationStream: true,
          })
        } catch {
          toast.error(t('failed'))
          refresh((v) => v + 1)
        } finally {
          setBusy(false)
        }
      }}
    >
      <p>
        {entries.length
          ? t('missing')
          : t('changed', { fields: data.changes?.map((k) => t(k)).join(', ') ?? '' })}
      </p>
      {entries.map(([name, field], i) => {
        const choices = ['checkbox', 'boolean'].includes(field.type)
          ? ['true', 'false']
          : field.options
        return (
          <label key={name} className="grid gap-1">
            {name}
            {field.description && <span>{field.description}</span>}
            {field.type === 'file' || field.type === 'file-list' ? (
              <select
                required
                name={'field' + i}
                multiple={field.type === 'file-list'}
                className="rounded border bg-background p-1"
              >
                {field.type === 'file' && <option value="">{t('choose')}</option>}
                {data.files?.map((file, index) => (
                  <option key={file.file_id + ':' + file.version} value={index}>
                    {file.name} · v{file.version}
                  </option>
                ))}
              </select>
            ) : choices?.length ? (
              <select required name={'field' + i} className="rounded border bg-background p-1">
                <option value="">{t('choose')}</option>
                {choices.map((choice) => (
                  <option key={choice}>{choice}</option>
                ))}
              </select>
            ) : field.type === 'paragraph' ? (
              <textarea
                required
                name={'field' + i}
                maxLength={field.max_length ?? undefined}
                className="min-w-0 rounded border bg-background p-1"
              />
            ) : (
              <input
                required
                type={field.type === 'number' ? 'number' : 'text'}
                step="any"
                name={'field' + i}
                maxLength={field.max_length ?? undefined}
                className="rounded border bg-background p-1"
              />
            )}
          </label>
        )
      })}
      <Button type="submit" size="xs" disabled={busy}>
        {t('confirm')}
      </Button>
    </form>
  )
}

function JobRow({
  client,
  conversationId,
  task,
  job,
}: Pick<Props, 'client' | 'conversationId'> & {
  task: ExecutionTask
  job: NonNullable<ExecutionTask['jobs']>[number]
}) {
  const t = useTranslations('executionTasks')
  const [busy, setBusy] = useState(false)
  const [approval, setApproval] = useState<{ key: string; action: string; details: unknown }>()
  async function cancel(options: { approval?: string; local_only?: boolean } = {}) {
    if (busy) return
    setBusy(true)
    try {
      const taskPath = `/api/v1/tasks/${encodeURIComponent(task.task_id)}`
      const path = `${taskPath}/jobs/${encodeURIComponent(job.job_id)}/cancel`
      const response = await client.post(path, {
        attempt_id: task.attempt_id,
        goal_revision: task.goal_revision,
        ...options,
      })
      if (!response.ok) throw new Error()
      const result = await response.json()
      if (result.remote_cancel === 'approval_required') {
        setApproval(result.approval)
        return
      }
      setApproval(undefined)
    } catch {
      setApproval(undefined)
      toast.error(t('failedAction'))
    } finally {
      setBusy(false)
    }
    await useMessageStore.getState().loadMessages(client, conversationId, {
      force: true,
      preserveOtherConversationStream: true,
    })
  }
  return (
    <div className="flex flex-wrap items-center gap-2 break-words">
      <span className="font-mono text-xs">{job.job_id}</span>
      <span>{t(`job.${job.state}`)}</span>
      {job.accepted_at && (
        <time className="text-xs text-muted-foreground" dateTime={job.accepted_at}>
          {t('job.accepted', { time: new Date(job.accepted_at).toLocaleString() })}
        </time>
      )}
      {job.remote_cancel && <span>{t(`job.${job.remote_cancel}`)}</span>}
      {job.state === 'tracking' &&
        ['running', 'waiting', 'queued'].includes(task.status) &&
        (approval ? (
          <>
            <p className="basis-full whitespace-pre-wrap">
              {t('job.approval', { action: approval.action })}
              {'\n'}
              {JSON.stringify(approval.details)}
            </p>
            <Button
              size="xs"
              disabled={busy}
              onClick={() => void cancel({ approval: approval.key })}
            >
              {t('job.approve')}
            </Button>
            <Button
              size="xs"
              variant="outline"
              disabled={busy}
              onClick={() => void cancel({ local_only: true })}
            >
              {t('job.local')}
            </Button>
          </>
        ) : (
          <Button
            size="xs"
            variant="outline"
            aria-label={t('job.cancel') + ' ' + job.job_id}
            disabled={busy}
            onClick={() => void cancel()}
          >
            {t('job.cancel')}
          </Button>
        ))}
    </div>
  )
}
