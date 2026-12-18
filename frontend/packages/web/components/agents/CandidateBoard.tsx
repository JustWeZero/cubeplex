'use client'

import { useRef, useState, type ReactNode } from 'react'
import { useTranslations } from 'next-intl'
import useSWR from 'swr'
import { useAuthStore } from '@cubeplex/core'
import { Plus, Minus, Maximize, X, Workflow, List } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { profileRequest, type ProfileRecord } from '@/lib/api/agents'

type Point = { x: number; y: number }
const width = 152
const height = 48

export function PublishedCandidates({ path, name }: { path: string; name: string }) {
  const user = useAuthStore((s) => s.user?.id)
  const { data, error } = useSWR([path + '/workers', user], ([url]) =>
    profileRequest<ProfileRecord[]>(url),
  )
  const t = useTranslations('agentCenter')
  if (error || !data) return <p>{t(error ? 'unavailable' : 'loading')}</p>
  return <CandidateBoard name={name} workers={data} ids={data.map((w) => w.id)} />
}

export function CandidateBoard({
  name,
  workers,
  ids,
  onChange,
  children,
}: {
  name: string
  workers: ProfileRecord[]
  ids: string[]
  onChange?: (ids: string[]) => void
  children?: ReactNode
}) {
  const t = useTranslations('agentCenter')
  const [search, setSearch] = useState('')
  const [list, setList] = useState(false)
  const [selected, select] = useState('')
  const [zoom, scale] = useState(1)
  const viewport = useRef<HTMLDivElement>(null)
  const drag = useRef<string | null>(null)
  const [positions, place] = useState<Record<string, Point>>({})
  const pool = new Map(workers.map((w) => [w.id, w]))
  const available = workers.filter((worker) => !ids.includes(worker.id))
  const matches = available.filter((worker) =>
    [worker.name, worker.description, worker.draft?.description, worker.id]
      .join(' ')
      .toLowerCase()
      .includes(search.trim().toLowerCase()),
  )
  const worker = pool.get(selected)
  const details = worker?.draft
  const labels = (id: string) =>
    id ? (pool.get(id)?.name ?? t('unavailable') + ' · ' + id) : name || t('lead')
  const nodes = ['', ...ids].map((id, i) => ({
    id,
    ...(positions[id] ?? {
      x: i ? 216 : 16,
      y: i ? 16 + (i - 1) * 68 : 16 + Math.max(0, ids.length - 1) * 34,
    }),
  }))
  const w = Math.max(...nodes.map((n) => n.x)) + width + 16
  const h = Math.max(...nodes.map((n) => n.y)) + height + 16
  function add(id: string) {
    if (!ids.includes(id)) onChange?.([...ids, id])
    select(id)
  }
  function remove(id: string) {
    onChange?.(ids.filter((k) => k !== id))
    if (id === selected) select('')
  }
  const removeButton = (id: string) =>
    id &&
    onChange && (
      <Button
        type="button"
        size="icon-sm"
        variant="ghost"
        aria-label={t('removeWorker', { name: labels(id) })}
        onClick={() => remove(id)}
      >
        <X />
      </Button>
    )
  const choice = (id: string) => (
    <button
      type="button"
      title={labels(id)}
      aria-pressed={id === selected}
      className="min-w-0 flex-1 truncate px-2 py-2 text-left font-medium hover:bg-accent aria-pressed:text-primary"
      onClick={() => select(id)}
    >
      {labels(id)}
    </button>
  )
  return (
    <section className="@container min-w-0 space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="mr-auto font-medium">
          {t('workerAgents')} · {ids.length}
        </h3>
        <Button type="button" variant="outline" size="sm" onClick={() => setList(!list)}>
          {list ? <Workflow /> : <List />}
          {t(list ? 'canvas' : 'candidateList')}
        </Button>
      </div>
      <p className="text-muted-foreground">{t('eligibility')}</p>
      <div
        className={
          'grid min-w-0 items-start gap-4 ' +
          (onChange
            ? '@3xl:grid-cols-[11rem_minmax(0,1fr)] @5xl:grid-cols-[11rem_minmax(0,1fr)_19rem]'
            : '@3xl:grid-cols-[minmax(0,1fr)_16rem]')
        }
      >
        {onChange && (
          <div className="grid min-w-0 gap-2">
            <Input
              type="search"
              placeholder={t('workerSearch')}
              aria-label={t('workerSearch')}
              value={search}
              onChange={(e) => {
                e.stopPropagation()
                setSearch(e.target.value)
              }}
              onKeyDown={(e) => {
                if (e.key === 'Enter') e.preventDefault()
              }}
            />
            <div className="max-h-64 overflow-y-auto">
              {matches.map((w) => (
                <Button
                  type="button"
                  className="w-full cursor-grab justify-start"
                  variant="ghost"
                  key={w.id}
                  draggable
                  onDragStart={(e) => {
                    drag.current = w.id
                    e.dataTransfer.setData('text/plain', w.id)
                  }}
                  onDragEnd={() => {
                    drag.current = null
                  }}
                  aria-label={t('addWorker', { name: w.name })}
                  onClick={() => add(w.id)}
                >
                  <Plus />
                  <span className="truncate">{w.name}</span>
                </Button>
              ))}
              {!matches.length && (
                <div role="status">
                  <p>
                    {t(!workers.length ? 'empty' : available.length ? 'noMatches' : 'allSelected')}
                  </p>
                  {search && (
                    <Button type="button" variant="ghost" size="sm" onClick={() => setSearch('')}>
                      {t('clearSearch')}
                    </Button>
                  )}
                </div>
              )}
            </div>
          </div>
        )}
        {list ? (
          <div className="divide-y rounded-lg border">
            {nodes.map(({ id }) => (
              <div key={id} className="flex items-center">
                {choice(id)}
                {removeButton(id)}
              </div>
            ))}
          </div>
        ) : (
          <div className="min-w-0 overflow-hidden rounded-lg border">
            <div className="flex flex-wrap items-center gap-1 border-b p-1">
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                aria-label={t('zoomOut')}
                onClick={() => scale(Math.max(0.1, zoom / 1.2))}
              >
                <Minus />
              </Button>
              <span className="text-xs tabular-nums">{Math.round(zoom * 100)}%</span>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                aria-label={t('zoomIn')}
                onClick={() => scale(Math.min(2, zoom * 1.2))}
              >
                <Plus />
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                aria-label={t('fit')}
                title={t('fit')}
                onClick={() =>
                  scale(Math.min(1, (viewport.current?.clientWidth || w) / w, 400 / h))
                }
              >
                <Maximize />
              </Button>
              {onChange && (
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  className="ml-auto"
                  onClick={() => {
                    place({})
                    scale(1)
                  }}
                >
                  {t('autoLayout')}
                </Button>
              )}
            </div>
            <div
              ref={viewport}
              className="max-h-[400px] min-h-48 overflow-auto bg-muted/40"
              aria-label={t('canvas')}
              role="region"
              onDragOver={(e) => {
                if (onChange && drag.current !== null) e.preventDefault()
              }}
              onDrop={(e) => {
                const id = drag.current
                if (!onChange || id === null) return
                e.preventDefault()
                const el = e.currentTarget
                const rect = el.getBoundingClientRect()
                const x = Math.max(0, (e.clientX - rect.left + el.scrollLeft) / zoom - width / 2)
                const y = Math.max(0, (e.clientY - rect.top + el.scrollTop) / zoom - height / 2)
                place({ ...positions, [id]: { x, y } })
                if (id) add(id)
                else select('')
                drag.current = null
              }}
            >
              <div style={{ width: w * zoom, height: h * zoom }} className="overflow-hidden">
                <div
                  className="relative origin-top-left"
                  style={{ width: w, height: h, transform: 'scale(' + zoom + ')' }}
                >
                  <svg width={w} height={h} className="text-muted-foreground" aria-hidden>
                    {nodes.slice(1).map((n) => (
                      <line
                        key={n.id}
                        x1={nodes[0].x + width / 2}
                        y1={nodes[0].y + height / 2}
                        x2={n.x + width / 2}
                        y2={n.y + height / 2}
                        stroke="currentColor"
                        strokeDasharray="4 3"
                      />
                    ))}
                  </svg>
                  {nodes.map(({ id, x, y }) => (
                    <div
                      key={id}
                      draggable={!!onChange}
                      onDragStart={(e) => {
                        drag.current = id
                        e.dataTransfer.setData('text/plain', id)
                      }}
                      onDragEnd={() => {
                        drag.current = null
                      }}
                      style={{ left: x, top: y, width, height }}
                      className={
                        'absolute flex items-center rounded-lg border bg-background px-1 ' +
                        (selected === id ? 'border-primary' : '')
                      }
                    >
                      {choice(id)}
                      {removeButton(id)}
                    </div>
                  ))}
                </div>
              </div>
              {!ids.length && (
                <p className="px-4 text-muted-foreground">{t(onChange ? 'dropHint' : 'none')}</p>
              )}
            </div>
          </div>
        )}
        <div className="min-w-0 space-y-3 @3xl:@max-5xl:col-span-full">
          {selected && (
            <div className="space-y-2 break-words rounded-lg border p-3">
              <h4 className="font-medium">{labels(selected)}</h4>
              {worker && (
                <>
                  <p>
                    {t(worker.kind)} · {worker.id}
                  </p>
                  <p>{details?.description || worker.description}</p>
                  {[
                    [
                      t('workerInputs'),
                      [
                        ...(worker.input_fields ??
                          Object.keys(details?.input_schema?.properties ?? {})),
                        ...(worker.a2a?.inputs ?? []),
                      ],
                    ],
                    [
                      t('workerOutputs'),
                      [
                        ...Object.keys(details?.output_schema?.properties ?? {}),
                        ...(worker.a2a?.outputs ?? []),
                      ],
                    ],
                    [
                      t('workerAbilities'),
                      [
                        ...(worker.a2a?.skills ?? []),
                        ...(details?.tools ?? []),
                        ...(details?.mcp_tools ?? []).map((a) => a.name),
                        ...(details?.skill_version_ids ?? []),
                      ],
                    ],
                  ].map(([label, values]) => (
                    <p key={String(label)}>
                      <span className="text-muted-foreground">{label}</span> ·{' '}
                      {Array.isArray(values) && values.length ? values.join(', ') : '—'}
                    </p>
                  ))}
                </>
              )}
              <Button type="button" size="sm" variant="outline" onClick={() => select('')}>
                {t('lead')}
              </Button>
            </div>
          )}
          <div onInvalidCapture={() => select('')} hidden={!!selected} className="grid gap-3">
            {children}
          </div>
        </div>
      </div>
    </section>
  )
}
