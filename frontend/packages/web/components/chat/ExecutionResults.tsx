import { useEffect, useState } from 'react'
import type { ApiClient, ExecutionTask } from '@cubeplex/core'
import { useTranslations } from 'next-intl'
import { Button } from '@/components/ui/button'

interface Result {
  result_id: string
  schema_version: string
  type: string
  data: unknown
  validation: { source: string; status: string }
  producer: { instance_id: string; attempt_id: string }
  artifacts: { file_id: string; version: number }[]
}

interface Operation {
  operation_id: string
  task_id: string
  actor_user_id: string
  instance_id: string
  operation: string
  recipient_id: string | null
  created_at: string
  outcome: string
  file_id: string | null
  name: string
  previous_version: number | null
  version: number | null
}

// Keep authorization-sensitive responses local to this mounted selection.
function useRead<T>(client: ApiClient, path: string) {
  const [response, setResponse] = useState<{ path: string; value: T | null }>()
  useEffect(() => {
    const controller = new AbortController()
    void client
      .fetchRaw(path, { signal: controller.signal, cache: 'no-store' })
      .then(async (res) => {
        const value = res.ok ? ((await res.json()) as T) : null
        if (!controller.signal.aborted) setResponse({ path, value })
      })
      .catch(() => {
        if (!controller.signal.aborted) setResponse({ path, value: null })
      })
    return () => controller.abort()
  }, [client, path])
  return response?.path === path ? response.value : undefined
}

function renderData({ type, schema_version, data }: Result) {
  if (
    schema_version === '1' &&
    ['table', 'chart', 'json'].includes(type) &&
    Array.isArray(data) &&
    data.length &&
    data.length <= 200 &&
    data.every((row) => row && typeof row === 'object' && !Array.isArray(row))
  ) {
    const rows = data as Record<string, unknown>[]
    const columns = Array.from(new Set(rows.flatMap((row) => Object.keys(row))))
    if (
      type !== 'table' &&
      columns.length === 2 &&
      rows.every(
        (row) =>
          typeof row.label === 'string' &&
          typeof row.value === 'number' &&
          Number.isFinite(row.value) &&
          row.value >= 0,
      )
    ) {
      const max = Math.max(1, ...rows.map((row) => Number(row.value)))
      return rows.map((row, i) => (
        <label key={i} className="flex items-center gap-2">
          {String(row.label)}{' '}
          <meter className="flex-1" min={0} max={max} value={Number(row.value)} />
          {String(row.value)}
        </label>
      ))
    }
    if (type !== 'chart' && columns.length && columns.length <= 20) {
      return (
        <div className="overflow-auto">
          <table className="w-full text-left">
            <thead>
              <tr>
                {columns.map((key) => (
                  <th key={key} className="p-1">
                    {key}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row, i) => (
                <tr key={i} className="border-t">
                  {columns.map((key) => (
                    <td key={key} className="p-1">
                      {Object.hasOwn(row, key)
                        ? typeof row[key] === 'string'
                          ? row[key]
                          : JSON.stringify(row[key])
                        : ''}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )
    }
  }
  return (
    <pre className="whitespace-pre-wrap break-words">
      {typeof data === 'string' ? data : JSON.stringify(data, null, 2)}
    </pre>
  )
}

function download(client: ApiClient, file: string, version: number) {
  const url = '/api/v1/managed-files/' + encodeURIComponent(file) + '/versions/' + version
  return (
    <a className="underline" key={url} download href={client.resolvePath(url)}>
      {file} · v{version}
    </a>
  )
}

export function TaskResult({ client, task }: { client: ApiClient; task: ExecutionTask }) {
  const t = useTranslations('executionTasks')
  const result = useRead<Result>(client, '/api/v1/results/' + encodeURIComponent(task.result_ref!))
  if (result === undefined) return <p>{t('loading')}</p>
  if (
    !result ||
    result.result_id !== task.result_ref ||
    result.producer.instance_id !== task.instance_id ||
    result.producer.attempt_id !== task.attempt_id
  )
    return <p>{t('unavailable')}</p>
  return (
    <section className="space-y-1 border-t py-2 text-foreground">
      <strong>{task.goal}</strong>
      <p className="text-xs text-muted-foreground">
        {result.type} · v{result.schema_version}
        {' · '}
        {t('validation')} {result.validation.status} ({result.validation.source})
      </p>
      {renderData(result)}
      {result.artifacts.map((a) => download(client, a.file_id, a.version))}
    </section>
  )
}

export function FileHistory({ client, taskId }: { client: ApiClient; taskId: string }) {
  const t = useTranslations('executionTasks')
  const [offset, setOffset] = useState(0)
  const [file, setFile] = useState('')
  const filter: Record<string, string> = file ? { file_id: file } : { task_id: taskId }
  const params = new URLSearchParams({ ...filter, limit: '25', offset: String(offset) })
  const operations = useRead<Operation[]>(client, '/api/v1/file-operations?' + params)
  function select(id: string) {
    setFile(id)
    setOffset(0)
  }
  return (
    <section className="space-y-1 py-2">
      {file && (
        <Button variant="outline" size="xs" onClick={() => select('')}>
          {t('taskHistory')}
        </Button>
      )}
      {!operations ? (
        <p>{t(operations === null ? 'unavailable' : 'loading')}</p>
      ) : operations.length === 0 ? (
        <p>{t('empty')}</p>
      ) : (
        operations.map((op) => (
          <div key={op.operation_id} className="border-t py-1 break-words">
            <strong className="text-foreground">
              {op.operation} · {op.name} · {op.outcome} {op.recipient_id && '→ ' + op.recipient_id}
            </strong>
            <p>
              {op.created_at} · {op.actor_user_id} · {op.instance_id} · {op.task_id}
            </p>
            <p>
              {op.previous_version ?? '—'} → {op.version ?? '—'}
            </p>
            {op.file_id &&
              op.version &&
              op.operation !== 'delete' &&
              download(client, op.file_id, op.version)}
            {!file && op.file_id && (
              <Button variant="ghost" size="xs" onClick={() => select(op.file_id!)}>
                {t('fileHistory')}
              </Button>
            )}
          </div>
        ))
      )}
      {offset > 0 && (
        <Button size="xs" onClick={() => setOffset(offset - 25)}>
          {t('previous')}
        </Button>
      )}
      {operations?.length === 25 && (
        <Button size="xs" onClick={() => setOffset(offset + 25)}>
          {t('next')}
        </Button>
      )}
    </section>
  )
}
