'use client'

import { useState } from 'react'
import {
  ArrowLeft,
  ArrowRight,
  CornerDownRight,
  Circle,
  CircleCheck,
  CirclePause,
  CircleX,
  Clock,
  List,
  Network,
  Octagon,
  Play,
  RefreshCw,
  ZoomIn,
  ZoomOut,
} from 'lucide-react'
import { useTranslations } from 'next-intl'
import type { ExecutionSnapshot, ExecutionTask } from '@cubeplex/core'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import { executionStatus } from './executionStatus'

type Status = ExecutionTask['status'] | 'toolWait'
const icons = {
  queued: Clock,
  running: Play,
  waiting: CirclePause,
  toolWait: Clock,
  completed: CircleCheck,
  failed: CircleX,
  cancelled: Octagon,
  blocked: CirclePause,
  preparing: Clock,
  reconciling: RefreshCw,
}
const tones = {
  queued: 'text-primary',
  running: 'text-primary',
  waiting: 'text-warning-fg',
  toolWait: 'text-muted-foreground',
  completed: 'text-success-fg',
  failed: 'text-danger-fg',
  cancelled: 'text-muted-foreground',
  blocked: 'text-warning-fg',
  preparing: 'text-primary',
  reconciling: 'text-warning-fg',
}
export interface Recorded {
  nodes: { candidate?: boolean; agent_id?: string; name?: string }[]
  history_complete: boolean
  steps?: {
    task_id: string
    attempt_id: string
    first_seen: string
    last_seen: string
    status?: string
  }[]
}
interface Props {
  recorded?: Recorded | null
  root: string
  execution: ExecutionSnapshot
  scope: ExecutionTask[]
  role: string
  node: string
  agents: boolean
  name: (task: ExecutionTask) => string
  select: (role: string, node: string) => void
}
export function ExecutionGraph({
  recorded,
  root,
  execution,
  scope,
  role,
  node,
  agents,
  name,
  select,
}: Props) {
  const t = useTranslations('executionTasks')
  const [list, setList] = useState(false)
  const [zoom, setZoom] = useState(100)
  const groups = new Map<string, ExecutionTask[]>()
  const byId = new Map(scope.map((task) => [task.task_id, task]))
  const receipts = new Set(
    (execution.links ?? [])
      .filter((link) => byId.get(link.source_task_id)?.parent_task_id === link.recipient_task_id)
      .map((link) => link.result_attempt_id),
  )
  for (const task of scope) {
    if (task.inbox_summary && agents) continue
    const key = agents ? task.agent_id : task.task_id
    const group = groups.get(key) ?? []
    group.push(task)
    groups.set(key, group)
  }
  const candidates =
    recorded?.nodes.filter((n) => n.candidate && n.agent_id && !groups.has(n.agent_id)) ?? []
  const spans = new Map(
    recorded?.steps?.map((step) => [
      step.attempt_id,
      Date.parse(step.last_seen) - Date.parse(step.first_seen),
    ]),
  )
  const primary = byId.get(root)
  const rows = Array.from(groups.values()).sort(
    (a, b) => Number(!!primary && b.includes(primary)) - Number(!!primary && a.includes(primary)),
  )
  return (
    <section aria-label={t('graph')} className="my-2 text-foreground">
      {scope.map((task) => (task.usage ? <GoalUsage key={task.task_id} task={task} /> : null))}
      <div className="mb-2 flex flex-wrap items-center gap-1">
        <Button size="sm" variant="ghost" aria-pressed={list} onClick={() => setList(!list)}>
          {list ? <Network aria-hidden /> : <List aria-hidden />}
          {t(list ? 'graph' : 'list')}
        </Button>
        {!list && (
          <div className="ml-auto flex items-center">
            <Button
              size="icon-sm"
              variant="ghost"
              aria-label={t('zoomOut')}
              disabled={zoom <= 75}
              onClick={() => setZoom(zoom - 25)}
            >
              <ZoomOut aria-hidden />
            </Button>
            <Button size="sm" variant="ghost" aria-label={t('reset')} onClick={() => setZoom(100)}>
              {zoom}%
            </Button>
            <Button
              size="icon-sm"
              variant="ghost"
              aria-label={t('zoomIn')}
              disabled={zoom >= 175}
              onClick={() => setZoom(zoom + 25)}
            >
              <ZoomIn aria-hidden />
            </Button>
          </div>
        )}
      </div>
      <div
        role="region"
        aria-label={t('viewport')}
        tabIndex={0}
        className="max-h-[43dvh] overflow-auto rounded-lg border border-border bg-sunken p-2 focus-visible:ring-2 focus-visible:ring-ring"
      >
        <ul
          className={list ? 'divide-y' : 'min-w-64 space-y-2'}
          style={{ zoom: list ? 1 : zoom / 100 }}
        >
          {rows.map((group) => {
            const first = group[0]
            const active = agents
              ? role === first.agent_id || group.some((task) => task.task_id === node)
              : node === first.task_id
            const counts = new Map<Status, number>()
            for (const task of group) {
              const status = executionStatus(task)
              counts.set(status, (counts.get(status) ?? 0) + 1)
            }
            const parents = new Map<string, string>()
            for (const task of group) {
              const parent = byId.get(task.parent_task_id ?? '')
              if (parent && agents) parents.set(parent.agent_id, name(parent))
            }
            const span = group.reduce((acc, task) => acc + (spans.get(task.attempt_id) ?? 0), 0)
            const delivered = group.filter((task) => receipts.has(task.attempt_id)).length
            return (
              <li
                key={agents ? first.agent_id : first.task_id}
                className={cn(
                  !list &&
                    parents.size > 0 &&
                    'relative ml-3 before:absolute before:-top-2 before:h-[calc(100%+0.5rem)] before:border-l before:border-border-strong last:before:h-[calc(50%+0.5rem)]',
                )}
              >
                {!agents &&
                  (['start_after', 'submit_after'] as const).map((gate) =>
                    first[gate].map((id) => {
                      const source = byId.get(id)
                      if (!source) return null
                      return (
                        <div key={gate + id} className="flex items-center gap-2 px-2 py-1 text-xs">
                          <button
                            type="button"
                            onClick={() => select('', id)}
                            className="min-w-0 break-words text-left underline focus-visible:ring-2 focus-visible:ring-ring"
                          >
                            {source.goal}
                          </button>
                          <span className="ml-auto text-muted-foreground">
                            {t(gate === 'start_after' ? 'startAfter' : 'submitAfter')}
                          </span>
                          <CornerDownRight aria-hidden className="size-4 shrink-0" />
                        </div>
                      )
                    }),
                  )}
                <div className="flex items-center gap-1">
                  {!list && parents.size > 0 && (
                    <span className="w-3 shrink-0 border-t border-border-strong" />
                  )}
                  {parents.size > 0 && (
                    <span
                      className={cn(
                        'flex max-w-[30%] flex-col items-center break-words text-xs',
                        !list && 'w-1/4',
                      )}
                    >
                      <span className="max-w-full text-center">
                        {Array.from(parents.values()).join(', ')}
                      </span>
                      <ArrowRight
                        aria-label={t('delegate')}
                        className={cn(
                          'size-5 motion-safe:transition-colors motion-safe:duration-fast',
                          counts.size === 1 ? tones[first.status] : 'text-muted-foreground',
                          first.status === 'queued' && '[stroke-dasharray:3_3]',
                        )}
                      />
                      {delivered > 0 && (
                        <span className="flex items-center gap-1 text-success-fg">
                          <ArrowLeft className="size-4" aria-label={t('received')} />
                          {delivered}
                        </span>
                      )}
                    </span>
                  )}
                  <button
                    type="button"
                    aria-pressed={active}
                    onClick={() =>
                      agents
                        ? select(role === first.agent_id ? '' : first.agent_id, '')
                        : select('', node === first.task_id ? '' : first.task_id)
                    }
                    className={cn(
                      'min-w-0 flex-1 rounded-md p-2 text-left break-words hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring',
                      !list && 'border border-border bg-card',
                      active && 'border-primary/40 bg-primary/5 ring-1 ring-primary',
                    )}
                  >
                    <span className="block font-medium">{agents ? name(first) : first.goal}</span>
                    <span className="text-xs text-muted-foreground">
                      {!agents && name(first) + ' · '}
                      {first.protocol ?? t(first.external ? 'external' : 'native')}
                      {agents &&
                        parents.size > 0 &&
                        ' · ' + t('delegations', { count: group.length })}
                    </span>
                    <span className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-xs">
                      {Array.from(counts, ([status, count]) => {
                        const Icon = icons[status]
                        return (
                          <span
                            className={cn('inline-flex items-center gap-1', tones[status])}
                            key={status}
                          >
                            <Icon aria-hidden className="size-3.5" />
                            {t(status)} {count}
                          </span>
                        )
                      })}
                      {span > 0 && (
                        <span className="text-muted-foreground">
                          {t('span')} {span} ms
                        </span>
                      )}
                      {delivered > 0 && (
                        <span className="text-success-fg">
                          {t('received')} {delivered}
                        </span>
                      )}
                    </span>
                  </button>
                </div>
              </li>
            )
          })}
          {agents &&
            candidates.map((candidate) => (
              <li
                key={candidate.agent_id}
                className="flex items-center gap-2 p-2 text-muted-foreground"
              >
                <Circle aria-hidden className="size-4 shrink-0" />
                <span className="flex-1 border-t border-dashed" />
                <span className="max-w-[75%] break-words">
                  {candidate.name ?? candidate.agent_id}
                </span>
                {t('candidate')}
              </li>
            ))}
        </ul>
      </div>
      {(recorded === null || recorded?.history_complete === false) && (
        <p className="mt-1 text-xs text-muted-foreground">{t('partial')}</p>
      )}
    </section>
  )
}

function GoalUsage({ task }: { task: ExecutionTask }) {
  const t = useTranslations('executionTasks')
  const usage = task.usage
  if (!usage) return null
  const summary = (
    <>
      {t(usage.trial ? 'trialUsage' : 'goalUsage')} · {usage.elapsed_ms} ms ·{' '}
      {t('delegations', { count: usage.delegations })}
    </>
  )
  if (!usage.calls) return <p className="mb-2 text-xs text-muted-foreground">{summary}</p>
  const unknown = t('unknownUsage')
  const totals = Object.entries(usage.totals_micro ?? {})
    .map(([currency, amount]) => currency + ' ' + (amount / 1e6).toFixed(6))
    .join(' · ')
  const partial = usage.calls.some((call) => call.cost_micro == null)
  return (
    <details className="mb-2 text-xs tabular-nums">
      <summary className="cursor-pointer break-words py-1">
        {summary} · {t(partial && totals ? 'partialEstimate' : 'estimate')} {totals || unknown}
      </summary>
      <p className="break-words text-muted-foreground">{task.goal}</p>
      <ol className="max-h-64 divide-y divide-border overflow-auto">
        {usage.calls.map((call) => (
          <li key={call.id} className="break-words py-2">
            <p>
              {t(call.kind)} · {call.provider} {call.model} · {call.status} ·{' '}
              {call.cost_micro == null
                ? unknown
                : call.currency + ' ' + (call.cost_micro / 1e6).toFixed(6)}
            </p>
            <p className="text-muted-foreground">
              {t('ioTokens')} {call.input ?? unknown} / {call.output ?? unknown} ·{' '}
              {t('cacheTokens')} {call.cache_read ?? unknown} / {call.cache_write ?? unknown}
            </p>
            <p className="break-all font-mono text-muted-foreground">
              {call.task_id} / {call.attempt_id} / {call.id}
            </p>
          </li>
        ))}
      </ol>
    </details>
  )
}
