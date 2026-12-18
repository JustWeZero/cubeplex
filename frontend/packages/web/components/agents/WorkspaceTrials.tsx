'use client'

import { useEffect, useMemo, useState } from 'react'
import { useTranslations } from 'next-intl'
import {
  answerWorkerQuestion,
  stopAllConversationWork,
  useAuthStore,
  createApiClient,
  type Workspace,
} from '@cubeplex/core'
import useSWR from 'swr'
import { TrialLog, type TrialExecution } from './TrialLog'
import { AskUserCard } from '@/components/chat/AskUserCard'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import { profileRequest } from '@/lib/api/agents'

type Trial = {
  trial_id: string
  conversation_id: string
  draft_version: number
  created_at: string
}
type RecordView = TrialExecution &
  Trial & {
    messages: Array<{ role: string; content: Array<{ type: string; text?: string }> | string }>
    snapshot: { name: string; system_prompt: string }
  }

type TrialProps = { id: string; version: number; disabled: boolean; onEdit?: () => void }

export function OrganizationTrials(props: TrialProps) {
  const t = useTranslations('agentCenter')
  const user = useAuthStore((s) => s.user?.id)
  const {
    data: spaces = [],
    error,
    isLoading,
  } = useSWR(['trialWorkspaces', user], () => profileRequest<Workspace[]>('/api/v1/workspaces'))
  const [ws, setWs] = useState('')
  return (
    <>
      <label>
        {t('trialWorkspace')}
        <select
          className="block w-full rounded-md border border-border bg-background p-2 text-sm"
          aria-label={t('trialWorkspace')}
          disabled={isLoading}
          value={ws}
          onChange={(e) => setWs(e.target.value)}
        >
          <option value="">—</option>
          {spaces.map((space) => (
            <option key={space.id} value={space.id}>
              {space.name}
            </option>
          ))}
        </select>
      </label>
      {error && (
        <p role="alert" className="text-danger-fg">
          {t('trialFailure')}
        </p>
      )}
      {!error && !isLoading && !spaces.length && <p>{t('trialNoWorkspace')}</p>}
      {spaces.some((space) => space.id === ws) && (
        <WorkspaceTrials
          key={ws}
          {...props}
          root={'/api/v1/ws/' + encodeURIComponent(ws)}
          path={
            '/api/v1/admin/superagents/' +
            props.id +
            '/workspaces/' +
            encodeURIComponent(ws) +
            '/trials'
          }
        />
      )}
    </>
  )
}

export function WorkspaceTrials({
  root,
  id,
  version,
  disabled,
  onEdit,
  path = root + '/superagents/' + id + '/trials',
}: TrialProps & { root: string; path?: string }) {
  const t = useTranslations('agentCenter')

  const client = useMemo(() => {
    const c = createApiClient('')
    c.setWorkspaceId(decodeURIComponent(root.split('/').at(-1)!))
    return c
  }, [root])
  const [items, setItems] = useState<Trial[]>([])
  const [selected, select] = useState('')
  const [current, setCurrent] = useState<RecordView>()
  const [input, setInput] = useState('')
  const [busy, setBusy] = useState(false)
  const [failure, fail] = useState(false)
  const [refresh, update] = useState(0)
  const view = current?.trial_id === selected ? current : undefined
  useEffect(() => {
    let live = true
    profileRequest<Trial[]>(path)
      .then((rows) => {
        if (live) setItems(rows)
      })
      .catch(() => {
        if (live) fail(true)
      })
    return () => {
      live = false
    }
  }, [path, refresh])
  useEffect(() => {
    if (!selected) return
    let live = true
    let timer: ReturnType<typeof setTimeout>
    async function load() {
      try {
        const value = await profileRequest<RecordView>(path + '/' + selected)
        if (!live) return
        setCurrent(value)
        if (value.active_runs.length) timer = setTimeout(load, 2000)
      } catch {
        if (live) {
          setCurrent(undefined)
          fail(true)
        }
      }
    }
    void load()
    return () => {
      live = false
      clearTimeout(timer)
    }
  }, [path, selected, refresh])
  const continuing = view?.draft_version === version
  async function stop() {
    if (!view) return
    setBusy(true)
    fail(false)
    try {
      await stopAllConversationWork(client, view.conversation_id, view.execution_generation)
      setCurrent(undefined)
      update((n) => n + 1)
    } catch {
      fail(true)
    } finally {
      setBusy(false)
    }
  }
  async function send() {
    setBusy(true)
    fail(false)
    try {
      const trial = await profileRequest<Trial>(
        continuing ? path + '/' + selected + '/messages' : path,
        'POST',
        {
          content: input.trim(),
          client_message_id: crypto.randomUUID(),
          draft_version: version,
        },
      )
      select(trial.trial_id)
      setCurrent(undefined)
      setInput('')
      update((n) => n + 1)
    } catch {
      fail(true)
    } finally {
      setBusy(false)
    }
  }
  return (
    <details className="mt-3 rounded-lg border border-border p-3 text-sm">
      <summary className="cursor-pointer font-medium">{t('trial')}</summary>
      <div className="mt-3 grid gap-3">
        <p>{t('trialWarning')}</p>
        <select
          disabled={busy}
          className="rounded-md border border-border bg-background p-2"
          aria-label={t('trialHistory')}
          value={selected}
          onChange={(e) => {
            select(e.target.value)
            setInput('')
            fail(false)
            setCurrent(undefined)
          }}
        >
          <option value="">{t('newTrial')}</option>
          {items.map((row) => (
            <option key={row.trial_id} value={row.trial_id}>
              {t('draftNumber', { version: row.draft_version })} ·{' '}
              {new Date(row.created_at).toLocaleString()}
            </option>
          ))}
        </select>
        {view && (
          <>
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <span className="rounded bg-muted px-2 py-1">{t('trialCurrent', { version })}</span>
              {!continuing && <span className="text-warning-fg">{t('trialOlder')}</span>}
              {onEdit && (
                <Button
                  type="button"
                  className="ml-auto"
                  size="sm"
                  variant="outline"
                  onClick={onEdit}
                >
                  {t('trialEdit')}
                </Button>
              )}
            </div>
            <details className="min-w-0 rounded-lg border border-border bg-sunken p-2">
              <summary className="cursor-pointer break-words">
                {t('trialSnapshot')} · {t('draftNumber', { version: view.draft_version })} ·{' '}
                {view.snapshot.name}
              </summary>
              <pre className="max-h-48 overflow-auto whitespace-pre-wrap">
                {JSON.stringify(view.snapshot, null, 2)}
              </pre>
            </details>
            <TrialLog
              key={view.trial_id}
              client={client}
              view={view}
              supervisor={view.snapshot.name}
            >
              <div className="max-h-56 space-y-2 overflow-auto" role="log">
                {view.messages.map((m, i) => (
                  <p key={i} className="rounded-md bg-sunken p-2 whitespace-pre-wrap break-words">
                    <span className="mb-1 block text-xs font-medium text-muted-foreground">
                      {m.role === 'user'
                        ? t('trialYou')
                        : m.role === 'assistant'
                          ? view.snapshot.name
                          : m.role}
                    </span>
                    {typeof m.content === 'string'
                      ? m.content
                      : m.content
                          .filter((b) => b.type === 'text')
                          .map((b) => b.text)
                          .join(' ')}
                  </p>
                ))}
              </div>
            </TrialLog>
            {view.pending_approvals.map(
              (a) =>
                a.payload?.kind === 'ask' && (
                  <AskUserCard
                    key={a.approval_id}
                    pending={{
                      question_id: a.question_id,
                      questions: a.payload.questions,
                      run_id: a.run_id,
                      timeout_seconds: null,
                      requestedAt: 0,
                    }}
                    onSubmit={async (answers) => {
                      await answerWorkerQuestion(
                        client,
                        view.conversation_id,
                        a,
                        answers,
                        'trial:' + a.approval_id,
                      )
                      update((n) => n + 1)
                    }}
                  />
                ),
            )}
          </>
        )}
        <Textarea
          aria-label={t('trialMessage')}
          placeholder={t('trialMessage')}
          value={input}
          disabled={busy}
          onChange={(e) => setInput(e.target.value)}
        />
        {failure && (
          <p role="alert" className="text-destructive">
            {t('trialFailure')}
          </p>
        )}
        <div className="flex flex-wrap gap-2">
          {!!view?.active_runs.length && (
            <Button type="button" disabled={busy} variant="outline" onClick={stop}>
              {t('trialStop')}
            </Button>
          )}
          <Button
            type="button"
            disabled={
              disabled ||
              busy ||
              !input.trim() ||
              (!!selected && !view) ||
              (continuing && !!view?.active_runs.length)
            }
            onClick={send}
          >
            {t(continuing ? 'continueTrial' : 'newTrial')}
          </Button>
          {selected && (
            <Button
              type="button"
              disabled={busy}
              variant="outline"
              onClick={() => {
                setCurrent(undefined)
                select('')
                setInput('')
                fail(false)
              }}
            >
              {t('resetTrial')}
            </Button>
          )}
        </div>
      </div>
    </details>
  )
}
