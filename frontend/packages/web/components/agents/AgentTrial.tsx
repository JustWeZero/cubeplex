import { useState } from 'react'
import { createApiClient, type ExecutionTask } from '@cubeplex/core'
import { useTranslations } from 'next-intl'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { type ProfileRecord, profileRequest } from '@/lib/api/agents'
import { useAgentForm } from '../chat/AgentForm'
import { ToolTimeline } from '../chat/ExecutionCard'

type Tool = NonNullable<ExecutionTask['tool_calls']>[number]
type Entry = { query: string; tools: Tool[]; answer?: string }

export function AgentTrial({ path, record }: { path: string; record: ProfileRecord }) {
  const t = useTranslations('agentCenter')
  const [reset, setReset] = useState(0)
  return (
    <details className="grid gap-3">
      <summary className="cursor-pointer font-medium">{t('trial')}</summary>
      <TrialChat key={reset} path={path} record={record} restart={() => setReset(reset + 1)} />
    </details>
  )
}

function TrialChat({
  path,
  record,
  restart,
}: {
  path: string
  record: ProfileRecord
  restart: () => void
}) {
  const t = useTranslations('agentCenter')
  const [confirmed, setConfirmed] = useState(false)
  const [query, setQuery] = useState('')
  const [files, setFiles] = useState<File[]>([])
  const [history, setHistory] = useState<Entry[]>([])
  const [continuation, setContinuation] = useState<string>()
  const [turn, setTurn] = useState<string>()
  const [failed, setFailed] = useState(false)
  const [stopping, setStopping] = useState(false)
  const caps = record.last_check?.capabilities
  const { panel, blocked, inputs } = useAgentForm(
    record.id,
    {
      ...caps,
      name: record.name,
      avatar: record.draft?.avatar ?? '',
      description: record.draft?.description ?? '',
      user_input_form: caps?.user_input_form ?? [],
    },
    !continuation,
    setQuery,
    files.map((file, i) => ({
      status: 'done',
      serverFile: {
        id: String(i),
        filename: file.name,
        size_bytes: file.size,
        mime_type: file.type,
        kind: /\.(pdf|txt|md|csv|docx|xlsx|json|yaml)$/i.test(file.name) ? 'document' : 'other',
      },
    })),
    true,
  )

  async function send() {
    if (!confirmed || !query.trim() || blocked || turn || failed) return
    const id = crypto.randomUUID()
    setTurn(id)
    const body = new FormData()
    body.set(
      'payload',
      JSON.stringify({
        version: record.draft_version,
        turn: id,
        query,
        inputs,
        confirmed,
        continuation,
      }),
    )
    files.forEach((file) => body.append('files', file))
    const tools: Tool[] = []
    setHistory([...history, { query, tools }])
    try {
      const response = await createApiClient('').fetchRaw(path, { method: 'POST', body })
      if (!response.ok || !response.body) throw new Error()
      const reader = response.body.pipeThrough(new TextDecoderStream()).getReader()
      let pending = ''
      for (;;) {
        const { value, done } = await reader.read()
        if (done) throw new Error()
        pending += value
        const lines = pending.split('\n')
        pending = lines.pop() ?? ''
        for (const line of lines) {
          const event = JSON.parse(line)
          if (event.event === 'tool_activity') {
            tools[event.position - 1] = event
            setHistory([...history, { query, tools: [...tools] }])
          } else if (event.continuation) {
            setHistory([...history, { query, tools, answer: event.answer }])
            setContinuation(event.continuation)
            setQuery('')
            setFiles([])
            return
          } else throw new Error()
        }
      }
    } catch {
      setFailed(true)
    } finally {
      setTurn(undefined)
      setStopping(false)
    }
  }

  async function stop() {
    setStopping(true)
    try {
      await profileRequest(path + '/' + turn + '/stop', 'POST')
    } catch {
      setStopping(false)
    }
  }

  return (
    <form
      className="grid min-w-0 gap-3 py-3 text-sm"
      onSubmit={(e) => {
        e.preventDefault()
        void send()
      }}
    >
      {history.map((entry, index) => (
        <section className="whitespace-pre-wrap wrap-anywhere" key={index}>
          <p className="text-muted-foreground">
            {t('trialYou')} · {entry.query}
          </p>
          <ToolTimeline
            task={{
              status: entry.answer != null ? 'completed' : turn ? 'running' : 'failed',
              tool_calls: entry.tools,
            }}
          />
          <p>{entry.answer}</p>
        </section>
      ))}
      {failed ? (
        <p role="alert">{t('agentTrialUnknown')}</p>
      ) : (
        <fieldset disabled={!!turn} className="grid min-w-0 gap-2">
          {panel}
          <label>
            {t('agentTrialFiles')}
            <Input
              key={continuation}
              type="file"
              multiple
              onChange={(e) => setFiles(Array.from(e.target.files ?? []))}
            />
          </label>
          <label>
            {t('trialMessage')}
            <Input value={query} onChange={(e) => setQuery(e.target.value)} />
          </label>
          {!continuation && (
            <label>
              <input
                type="checkbox"
                checked={confirmed}
                onChange={(e) => setConfirmed(e.target.checked)}
              />{' '}
              {t('agentTrialWarning')}
            </label>
          )}
        </fieldset>
      )}
      <div className="flex flex-wrap gap-2">
        {turn ? (
          <Button type="button" variant="outline" disabled={stopping} onClick={stop}>
            {t('trialStop')}
          </Button>
        ) : (
          <>
            {!failed && (
              <Button type="submit" disabled={!confirmed || !query.trim() || blocked}>
                {t(continuation ? 'continueTrial' : 'trial')}
              </Button>
            )}
            <Button type="button" variant="outline" onClick={restart}>
              {t('newTrial')}
            </Button>
          </>
        )}
      </div>
    </form>
  )
}
