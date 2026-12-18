'use client'

import { useEffect, useMemo, useRef, useState } from 'react'
import { History, Pause, Play, StepBack, StepForward } from 'lucide-react'
import { useTranslations } from 'next-intl'
import {
  createApiClient,
  getTaskReplay,
  getTaskTimeline,
  type ConversationEvent,
  type TaskReplay,
} from '@cubeplex/core'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog'

type Props = { root: string; workspaceId: string }

export function ExecutionReplay(props: Props) {
  const t = useTranslations('executionReplay')
  const [open, setOpen] = useState(false)
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <Button variant="ghost" size="sm" onClick={() => setOpen(true)}>
        <History aria-hidden />
        {t('title')}
      </Button>
      {open && (
        <DialogContent className="max-h-[92dvh] overflow-auto sm:max-w-4xl">
          <DialogTitle>{t('title')}</DialogTitle>
          <Player {...props} />
        </DialogContent>
      )}
    </Dialog>
  )
}

function recordedStatus(value: unknown) {
  const statuses = [
    'queued',
    'running',
    'waiting',
    'completed',
    'failed',
    'cancelled',
    'blocked',
    'preparing',
    'reconciling',
  ] as const
  return statuses.find((status) => status === value)
}

function gap(a: ConversationEvent, b: ConversationEvent) {
  return Math.max(0, Date.parse(b.occurred_at ?? '') - Date.parse(a.occurred_at ?? ''))
}
function duration(ms: number) {
  return Number.isFinite(ms) ? (ms / 1000).toFixed(2) + ' s' : '—'
}

function Player({ workspaceId, root }: Props) {
  const t = useTranslations('executionReplay')
  const tasks = useTranslations('executionTasks')
  const client = useMemo(() => {
    const api = createApiClient('')
    api.setWorkspaceId(workspaceId)
    return api
  }, [workspaceId])
  const [history, setHistory] = useState<Awaited<ReturnType<typeof getTaskTimeline>>>()
  const [index, setIndex] = useState(0)
  const elapsed = useRef(0)
  const [playing, setPlaying] = useState(false)
  const [speed, setSpeed] = useState(1)
  const [skip, setSkip] = useState(true)
  const [candidates, setCandidates] = useState(false)
  const [frame, setFrame] = useState<TaskReplay>()
  const [failed, setFailed] = useState(false)
  const event = history?.items[index]
  const next = history?.items[index + 1]

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    getTaskTimeline(client, root, signal)
      .then(setHistory)
      .catch(() => {
        if (!signal.aborted) setFailed(true)
      })
    return () => controller.abort()
  }, [client, root])

  useEffect(() => {
    elapsed.current = 0
    if (!event) return
    const controller = new AbortController()
    const { signal } = controller
    getTaskReplay(client, root, signal, event.sequence, candidates)
      .then((value) => {
        if (signal.aborted) return
        if (value.as_of !== event.sequence || value.selected_event?.event_id !== event.event_id)
          throw Error()
        setFrame(value)
      })
      .catch(() => {
        if (!signal.aborted) {
          setFailed(true)
          setFrame(undefined)
          setHistory(undefined)
        }
      })
    return () => controller.abort()
  }, [client, root, event, candidates])

  function seek(i: number, play = false) {
    if (i !== index) setFrame(undefined)
    setPlaying(play)
    setIndex(i)
  }
  useEffect(() => {
    if (!playing || !frame || !event || !next) return
    const wait = gap(event, next) || 0
    const start = performance.now()
    const played = elapsed.current
    const delay = Math.max(250, ((skip && wait > 3000 ? 1000 : wait) - played) / speed)
    const timer = setTimeout(
      () => {
        setFrame(undefined)
        setIndex(index + 1)
        setPlaying(!!history?.items[index + 2])
      },
      Math.min(delay, 2147483647),
    )
    return () => {
      clearTimeout(timer)
      elapsed.current = played + (performance.now() - start) * speed
    }
  }, [playing, frame, event, next, skip, speed, index, history])

  if (failed) return <p role="alert">{tasks('unavailable')}</p>
  if (!history) return <p role="status">{tasks('loading')}</p>
  if (!event) return <p>{tasks('partial')}</p>
  const { items } = history
  const first = items[0]
  const last = items.length - 1
  function label(item: ConversationEvent, future: boolean) {
    if (item.type === 'subscription_created') return tasks('subscribe')
    if (item.type === 'message_published') return tasks('publish')
    if (item.type === 'inbox_updated') return t('receipt')
    if (item.type === 'approval_requested') return t('approval')
    if (item.type === 'approval_resolved') return t('resolved')
    if (item.type === 'run_queued' && item.data.parent_task_id) return t('delegate')
    if (future) return t('update')
    const status = recordedStatus(item.data.status)
    return status ? tasks(status) : t('update')
  }
  return (
    <>
      <div className="grid min-w-0 gap-2 rounded-lg border bg-muted/30 p-3">
        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="icon-sm"
            variant="outline"
            aria-label={tasks('previous')}
            disabled={!index}
            onClick={() => seek(index - 1)}
          >
            <StepBack />
          </Button>
          <Button
            size="icon-sm"
            aria-label={t(playing ? 'pause' : 'play')}
            disabled={!last}
            onClick={() => seek(index === last ? 0 : index, !playing)}
          >
            {playing ? <Pause /> : <Play />}
          </Button>
          <Button
            size="icon-sm"
            variant="outline"
            aria-label={tasks('next')}
            disabled={!next}
            onClick={() => seek(index + 1)}
          >
            <StepForward />
          </Button>
          <select
            className="h-8 rounded-md border bg-background px-2"
            aria-label={t('speed')}
            value={speed}
            onChange={(e) => setSpeed(Number(e.target.value))}
          >
            {[0.5, 1, 2, 4].map((n) => (
              <option key={n} value={n}>
                {n}×
              </option>
            ))}
          </select>
          <label className="flex items-center gap-2 text-xs">
            <input type="checkbox" checked={skip} onChange={(e) => setSkip(e.target.checked)} />
            {t('skip')}
          </label>
          <span className="ml-auto text-xs tabular-nums">
            {t('elapsed')} {duration(gap(first, event))} / {duration(gap(first, items[last]))}
          </span>
        </div>
        <input
          type="range"
          className="w-full accent-primary"
          aria-label={t('events')}
          value={index}
          min={0}
          max={last}
          onChange={(e) => seek(Number(e.target.value))}
        />
      </div>
      {(!history.history_complete || frame?.history_complete === false || !event.occurred_at) && (
        <p>{tasks('partial')}</p>
      )}
      <div className="grid min-w-0 gap-4 sm:grid-cols-[13rem_minmax(0,1fr)]">
        <div className="min-w-0">
          <h3 className="mb-2 font-medium">
            {t('events')} · {index + 1} / {items.length}
          </h3>
          <div className="max-h-32 overflow-auto sm:max-h-[48dvh]">
            {items.map((item, i) => (
              <button
                key={item.event_id}
                type="button"
                aria-current={i === index ? 'step' : undefined}
                ref={(el) => {
                  if (i === index) el?.scrollIntoView?.({ block: 'nearest' })
                }}
                className="flex w-full items-center justify-between gap-1 rounded-md px-2 py-2 text-left text-xs hover:bg-muted aria-[current]:bg-accent aria-[current]:font-semibold"
                onClick={() => seek(i)}
              >
                <span>
                  {i + 1} · {label(item, i > index)}
                </span>
                <span className="tabular-nums text-muted-foreground">
                  {duration(gap(first, item))}
                </span>
              </button>
            ))}
          </div>
        </div>
        <section className="min-w-0">
          <label className="mb-3 flex items-center gap-2 text-xs">
            <input
              type="checkbox"
              checked={candidates}
              onChange={(e) => {
                setFrame(undefined)
                setCandidates(e.target.checked)
              }}
            />
            {t('candidates')}
          </label>
          {frame ? (
            <Graph key={event.event_id} frame={frame} />
          ) : (
            <p role="status">{tasks('loading')}</p>
          )}
        </section>
      </div>
    </>
  )
}

function Graph({ frame }: { frame: TaskReplay }) {
  const t = useTranslations('executionReplay')
  const tasks = useTranslations('executionTasks')
  const roles = useTranslations('specialists')
  const [selected, setSelected] = useState(frame.selected_event?.task_id)
  const names = new Map(
    frame.nodes
      .filter((n) => n.task_id)
      .map((n, i) => [
        n.task_id,
        String(
          n.name ??
            (n.agent_id === 'supervisor' ? roles('supervisor') : (n.agent_id ?? tasks('node'))),
        ) +
          ' · ' +
          (i + 1),
      ]),
  )
  const detail = frame.nodes.find((n) => n.task_id === selected)
  return (
    <div className="max-h-[50dvh] space-y-3 overflow-auto break-words">
      <div className="grid gap-2" aria-label={tasks('graph')}>
        {frame.nodes.map((n) => {
          const incoming = frame.edges.filter(
            (edge) => edge.recipient_task_id === n.task_id && names.has(edge.source_task_id),
          )
          const status = recordedStatus(n.status)
          if (n.candidate)
            return (
              <div
                className="rounded-lg border border-dashed p-2 text-muted-foreground"
                key={String(n.agent_id)}
              >
                {tasks('candidate')} · {String(n.name ?? n.agent_id)} · v{String(n.version)}
              </div>
            )
          return (
            <button
              key={String(n.task_id)}
              type="button"
              aria-pressed={selected === n.task_id}
              className="rounded-lg border p-3 text-left hover:bg-muted aria-pressed:border-primary aria-pressed:bg-accent data-[child=true]:ml-5"
              data-child={incoming.some((edge) => edge.kind === 'delegate')}
              onClick={() => setSelected(String(n.task_id))}
            >
              {incoming.map((edge, i) => (
                <span key={i} className="block text-xs text-muted-foreground">
                  {edge.kind === 'delegate' ? t('delegate') : t('receipt')} ·{' '}
                  {names.get(edge.source_task_id)} → {names.get(n.task_id)}
                </span>
              ))}
              <span className="font-medium">{names.get(n.task_id)}</span>
              {n.version != null && ' · v' + String(n.version)}
              {status && ' · ' + tasks(status)}
            </button>
          )
        })}
      </div>
      {detail &&
        (['input', 'output'] as const).map(
          (field) =>
            detail[field] != null && (
              <div key={field}>
                <h4 className="mb-1 text-xs font-medium text-muted-foreground">{t(field)}</h4>
                <p className="whitespace-pre-wrap">
                  {typeof detail[field] === 'string'
                    ? detail[field]
                    : JSON.stringify(detail[field], null, 2)}
                </p>
              </div>
            ),
        )}
    </div>
  )
}
