'use client'

import { useRef, useState, type ReactNode } from 'react'
import { useTranslations } from 'next-intl'
import type { ApiClient, ExecutionSnapshot, ExecutionTask } from '@cubeplex/core'
import { ExecutionGraph } from '@/components/chat/ExecutionGraph'
import { TaskResult } from '@/components/chat/ExecutionResults'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'

export type TrialExecution = Omit<ExecutionSnapshot, 'tasks'> & {
  execution_generation: number
  workers: { agent_id: string; name: string }[]
  tasks?: (ExecutionTask & { elapsed_ms?: number })[]
}

export function TrialLog({
  view,
  client,
  supervisor,
  children,
}: {
  view: TrialExecution
  client: ApiClient
  supervisor: string
  children: ReactNode
}) {
  const t = useTranslations('agentCenter')
  const statuses = useTranslations('executionTasks')
  const [worker, setWorker] = useState('')
  const graph = useRef<HTMLDivElement>(null)
  const log = useRef<HTMLDivElement>(null)
  const tasks = (view.tasks ?? []).filter((task) => !task.inbox_summary)
  const workers = view.workers ?? []
  const name = (task: ExecutionTask) =>
    task.agent_id === 'supervisor'
      ? supervisor
      : (workers.find((w) => w.agent_id === task.agent_id)?.name ?? task.agent_id)
  const filtered = tasks.filter((task) => !worker || task.agent_id === worker)
  function focusLog(id: string) {
    setWorker(id)
    requestAnimationFrame(() => {
      log.current?.focus({ preventScroll: true })
      log.current?.scrollIntoView?.({ block: 'nearest' })
      if (log.current) log.current.scrollTop = 0
    })
  }
  return (
    <div className="@container">
      <div className="grid gap-4 @2xl:grid-cols-2">
        <div className="min-w-0 space-y-3">
          {children}
          {!!tasks.length && (
            <>
              <div className="flex min-h-8 items-center justify-between gap-2">
                <h4 className="font-medium">
                  {t('trialLog')} · {filtered.length}
                </h4>
                {worker && (
                  <Button variant="outline" size="xs" onClick={() => focusLog('')}>
                    {t('trialAll')}
                  </Button>
                )}
              </div>
              <div
                className="max-h-[40dvh] divide-y divide-border overflow-auto rounded-lg border border-border focus-visible:ring-2 focus-visible:ring-ring"
                aria-label={t('trialLog')}
                role="region"
                tabIndex={0}
                ref={log}
              >
                {filtered.map((task) => {
                  const delivered = view.links?.some(
                    (link) =>
                      link.result_attempt_id === task.attempt_id &&
                      link.recipient_task_id === task.parent_task_id,
                  )
                  return (
                    <article key={task.task_id} className="break-words">
                      <button
                        type="button"
                        onClick={() => {
                          setWorker(task.agent_id)
                          requestAnimationFrame(() => {
                            const node = graph.current?.querySelector<HTMLButtonElement>(
                              'li button[aria-pressed="true"]',
                            )
                            node?.focus({ preventScroll: true })
                            node?.scrollIntoView?.({ block: 'nearest' })
                          })
                        }}
                        className="grid w-full gap-1 p-3 text-left hover:bg-accent focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                      >
                        <span className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                          <span className="font-medium text-foreground">{name(task)}</span>
                          <span className={cn(task.status === 'failed' && 'text-danger-fg')}>
                            {statuses(task.status)}
                          </span>
                          {task.elapsed_ms != null && (
                            <span className="ml-auto tabular-nums">{task.elapsed_ms} ms</span>
                          )}
                        </span>
                        <span className="whitespace-pre-wrap">{task.goal}</span>
                      </button>
                      {task.pause_reason && (
                        <p className="px-3 pb-2 text-xs text-warning-fg">
                          {statuses(task.pause_reason)}
                        </p>
                      )}
                      {delivered && (
                        <p className="px-3 pb-2 text-xs text-success-fg">{statuses('received')}</p>
                      )}
                      {task.result ? (
                        <p className="mx-3 mb-3 whitespace-pre-wrap border-l-2 border-primary/40 pl-3">
                          {task.result}
                        </p>
                      ) : task.result_ref ? (
                        <details className="px-3 pb-3">
                          <summary className="cursor-pointer">{statuses('preview')}</summary>
                          <TaskResult client={client} task={task} />
                        </details>
                      ) : null}
                    </article>
                  )
                })}
              </div>
            </>
          )}
        </div>
        <div className="min-w-0" ref={graph}>
          <ExecutionGraph
            execution={view}
            root={tasks.find((task) => !task.parent_task_id)?.task_id ?? ''}
            scope={tasks}
            role={worker}
            node=""
            agents
            name={name}
            select={focusLog}
            recorded={{
              history_complete: true,
              nodes: workers.map((row) => ({ ...row, candidate: true })),
            }}
          />
          <p className="text-xs text-muted-foreground">{t('trialGraphHint')}</p>
        </div>
      </div>
    </div>
  )
}
