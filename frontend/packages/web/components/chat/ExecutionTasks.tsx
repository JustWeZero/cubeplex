import { useRef, useState, type ReactNode } from 'react'
import { useTranslations } from 'next-intl'
import { toast } from 'sonner'
import {
  submitTaskAction,
  useMessageStore,
  type ApiClient,
  type ExecutionSnapshot,
  type ExecutionTask,
  type TaskAction,
} from '@cubeplex/core'
import { useAgentTarget } from '@/hooks/useAgentTarget'
import type { Specialist } from '@/lib/api/agents'
import { Button } from '@/components/ui/button'

interface Props {
  client: ApiClient
  conversationId: string
  workspaceId: string
  execution: ExecutionSnapshot
  renderApproval: (approval: ExecutionSnapshot['pending_approvals'][number]) => ReactNode
}

export function ExecutionTasks(props: Props) {
  const { execution, workspaceId, conversationId, renderApproval } = props
  const { agents } = useAgentTarget(workspaceId, conversationId)
  const tasks = execution.tasks ?? []
  const byId = new Map(tasks.map((task) => [task.task_id, task]))
  const matches = (run: ExecutionSnapshot['active_runs'][number]) =>
    run.task_id && byId.get(run.task_id)?.attempt_id === run.attempt_id
  return (
    <>
      {tasks.map((task) => (
        <TaskRow
          key={JSON.stringify([conversationId, task.task_id, task.attempt_id, task.goal_revision])}
          {...props}
          task={task}
          agents={agents}
          parent={byId.get(task.parent_task_id ?? task.follows ?? '')}
        />
      ))}
      {execution.pending_approvals
        .filter((a) => !a.task_id || !byId.has(a.task_id))
        .map(renderApproval)}
      {execution.active_runs.map(
        (run) =>
          run.text &&
          !matches(run) && (
            <p
              className="line-clamp-2"
              key={JSON.stringify([run.session_id, run.run_id, run.attempt_id])}
            >
              {run.text}
            </p>
          ),
      )}
    </>
  )
}

function TaskRow({
  task,
  parent,
  client,
  conversationId,
  execution,
  renderApproval,
  agents,
}: Props & { task: ExecutionTask; parent?: ExecutionTask; agents: Specialist[] }) {
  const t = useTranslations('executionTasks')
  const roles = useTranslations('specialists')
  const [busy, setBusy] = useState(false)
  const [mode, setMode] = useState<'follow' | 'delegate'>()
  const [content, setContent] = useState('')
  const [agent, setAgent] = useState('')
  const request = useRef<{ signature: string; id: string } | null>(null)
  const active = ['queued', 'running', 'waiting'].includes(task.status)
  const canCancel = active || task.status === 'blocked' || task.status === 'preparing'
  const canDelegate = active && agents.length > 0
  const same = (run: { task_id: string | null; attempt_id: string | null }) =>
    run.task_id === task.task_id && run.attempt_id === task.attempt_id
  const text = task.result ?? execution.active_runs.find(same)?.text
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
  const canFollow = task.status !== 'cancelled'
  const open = (mode === 'follow' && canFollow) || (mode === 'delegate' && canDelegate)
  const dependencies =
    mode === 'delegate'
      ? execution.tasks?.filter(
          (other) => other.root_task_id === task.root_task_id && other.status !== 'cancelled',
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
          {name} · {t(task.status)}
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
            onClick={() => void send({ kind: 'cancel' })}
          >
            {t('cancel')}
          </Button>
        )}
        {task.status === 'failed' && (
          <Button size="xs" disabled={busy} onClick={() => void send({ kind: 'retry' })}>
            {t('retry')}
          </Button>
        )}
      </div>
      {text && <p className="mt-1 whitespace-pre-wrap break-words text-muted-foreground">{text}</p>}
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
