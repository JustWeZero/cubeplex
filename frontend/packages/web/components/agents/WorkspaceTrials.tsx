'use client'

import { useEffect, useMemo, useState } from 'react'
import { useTranslations } from 'next-intl'
import {
  answerWorkerQuestion,
  useWorkspaceStore,
  createApiClient,
  type ExecutionSnapshot,
} from '@cubeplex/core'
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
type RecordView = ExecutionSnapshot &
  Trial & {
    messages: Array<{ role: string; content: Array<{ type: string; text?: string }> | string }>
    snapshot: { name: string; system_prompt: string }
  }

type TrialProps = { id: string; version: number; disabled: boolean }

export function OrganizationTrials(props: TrialProps) {
  const t = useTranslations('agentCenter')
  const spaces = useWorkspaceStore((state) => state.workspaces)
  const [ws, setWs] = useState('')
  return (
    <>
      <label>
        {t('trialWorkspace')}
        <select
          className="block w-full rounded-md border bg-background p-2 text-sm"
          aria-label={t('trialWorkspace')}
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
        if (live) fail(true)
      }
    }
    void load()
    return () => {
      live = false
      clearTimeout(timer)
    }
  }, [path, selected, refresh])
  const continuing = view?.draft_version === version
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
    <details className="rounded-lg border p-3 text-sm">
      <summary className="cursor-pointer font-medium">{t('trial')}</summary>
      <div className="mt-3 grid gap-3">
        <p>{t('trialWarning')}</p>
        <select
          disabled={busy}
          className="rounded-md border bg-background p-2"
          aria-label={t('trialHistory')}
          value={selected}
          onChange={(e) => {
            select(e.target.value)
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
            <details>
              <summary>
                {t('trialSnapshot')} · {view.snapshot.name}
              </summary>
              <pre className="max-h-48 overflow-auto whitespace-pre-wrap">
                {JSON.stringify(view.snapshot, null, 2)}
              </pre>
            </details>
            <div className="max-h-72 space-y-2 overflow-auto" role="log">
              {view.messages.map((m, i) => (
                <p key={i} className="whitespace-pre-wrap break-words">
                  <strong>{m.role} </strong>
                  {typeof m.content === 'string'
                    ? m.content
                    : m.content
                        .filter((b) => b.type === 'text')
                        .map((b) => b.text)
                        .join(' ')}
                </p>
              ))}
              {view.tasks?.map((task) => (
                <p key={task.task_id} className="text-muted-foreground">
                  {task.agent_id} · {task.status}
                </p>
              ))}
            </div>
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
        <div className="flex gap-2">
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
