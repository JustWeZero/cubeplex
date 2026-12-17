'use client'

import { useState, type FormEvent } from 'react'
import { useTranslations } from 'next-intl'
import useSWR from 'swr'
import { toast } from 'sonner'
import { createApiClient, listWsMembers, useAuthStore, useWorkspaceStore } from '@cubeplex/core'
import { agentApi, type ManagedAgent } from '@/lib/api/agents'
import { fetchWorkspaceModelPresets } from '@/lib/api/presets'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { SectionHeader, SETTINGS_CONTENT_WIDTH } from '@/components/shared/SectionHeader'

const selectStyle = 'block w-full rounded border bg-background p-2 text-sm'
const section = 'grid gap-3 border-t pt-4'
const names = (value: string) =>
  Array.from(
    new Set(
      value
        .split(/[,，]/)
        .map((v) => v.trim())
        .filter(Boolean),
    ),
  )

type PanelProps = { wsId: string; initialId?: string }

export function AgentsPanel({ wsId, initialId }: PanelProps) {
  const admin = useWorkspaceStore((s) => s.workspaces.find((w) => w.id === wsId)?.role === 'admin')
  const user = useAuthStore((s) => s.user?.id)
  const t = useTranslations('specialists')
  if (!admin) return <p className="p-6 text-sm">{t('admin')}</p>
  return <Manager key={[wsId, user, initialId].join('/')} wsId={wsId} initialId={initialId} />
}

function Manager({ wsId, initialId }: PanelProps) {
  const t = useTranslations('specialists')
  const user = useAuthStore((s) => s.user?.id)
  const api = agentApi(wsId)
  const { data, error, mutate } = useSWR(
    ['manageAgents', wsId, user],
    async () => {
      const [agents, members, models] = await Promise.all([
        api.list(),
        listWsMembers(createApiClient(''), wsId),
        fetchWorkspaceModelPresets(wsId),
      ])
      return { agents, members, models }
    },
    { revalidateOnFocus: false },
  )
  const [selection, setAgent] = useState<ManagedAgent | null>()
  const initial = data?.agents.find((a): a is ManagedAgent => a.id === initialId && 'draft' in a)
  const agent = selection === undefined ? initial : selection
  const [dirty, setDirty] = useState<'draft' | 'policy'>()
  const [busy, setBusy] = useState(false)
  const [answer, setAnswer] = useState('')
  const [generation, setGeneration] = useState(0)
  const id = agent?.id ?? ''
  const draft = agent?.draft
  async function run(action: () => Promise<ManagedAgent | undefined>, save = true) {
    setBusy(true)
    try {
      const result = await action()
      setAgent(result ?? null)
      setDirty(undefined)
      setAnswer('')
      setGeneration((n) => n + 1)
      if (save && result) {
        toast.success(t('saved'))
        await mutate(
          (current) =>
            current && {
              ...current,
              agents: [result, ...current.agents.filter((a) => a.id !== result.id)],
            },
          false,
        )
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : t('failed'))
    } finally {
      setBusy(false)
    }
  }
  function submit(
    e: FormEvent<HTMLFormElement>,
    action: (get: (key: string) => string, form: FormData) => Promise<ManagedAgent>,
  ) {
    e.preventDefault()
    const form = new FormData(e.currentTarget)
    void run(() => action((key) => String(form.get(key) ?? '').trim(), form))
  }
  function schema(value: string): Record<string, unknown> {
    try {
      const parsed: unknown = JSON.parse(value || '{}')
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed))
        return parsed as Record<string, unknown>
    } catch {
      throw new Error(t('invalid'))
    }
    throw new Error(t('invalid'))
  }
  async function preview(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const message = String(new FormData(e.currentTarget).get('message'))
    setBusy(true)
    setAnswer('')
    try {
      setAnswer((await api.test(id, message)).answer)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : t('failed'))
    } finally {
      setBusy(false)
    }
  }
  if (error)
    return (
      <div role="alert" className="p-6 text-sm">
        {t('failed')} <Button onClick={() => void mutate()}>{t('retry')}</Button>
      </div>
    )
  if (!data) return <p className="p-6 text-sm">{t('loading')}</p>
  return (
    <>
      <SectionHeader title={t('title')} description={t('subtitle')} />
      <div className="flex-1 overflow-y-auto p-6">
        <fieldset
          disabled={busy}
          className={SETTINGS_CONTENT_WIDTH + ' grid min-w-0 gap-5 text-sm'}
        >
          <label>
            {t('role')}
            <select
              className={selectStyle}
              disabled={!!dirty}
              value={id}
              onChange={(e) => {
                const value = e.target.value
                void run(async () => (value ? api.detail(value) : undefined), false)
              }}
            >
              <option value="">{t('create')}</option>
              {data.agents
                .filter((a) => 'draft' in a)
                .map((a) => (
                  <option value={a.id} key={a.id}>
                    {a.name}
                  </option>
                ))}
            </select>
          </label>
          {dirty && (
            <p role="status" className="text-muted-foreground">
              {t('dirty')}
              <Button
                type="button"
                variant="ghost"
                onClick={() => {
                  setDirty(undefined)
                  setGeneration((n) => n + 1)
                }}
              >
                {t('discard')}
              </Button>
            </p>
          )}
          <form
            key={generation}
            onChange={() => {
              setDirty('draft')
              setAnswer('')
            }}
            onSubmit={(e) =>
              submit(e, (get) =>
                api.save(id, {
                  name: get('name'),
                  description: get('description'),
                  model_id: get('model_id'),
                  system_prompt: get('prompt'),
                  tools: names(get('tools')),
                  skills: names(get('skills')),
                  input_schema: schema(get('input')),
                  output_schema: schema(get('output')),
                }),
              )
            }
          >
            <fieldset disabled={dirty === 'policy'} className="grid min-w-0 gap-3">
              <div className="grid gap-3 sm:grid-cols-2">
                <label>
                  {t('name')}
                  <Input required maxLength={128} name="name" defaultValue={draft?.name} />
                </label>
                <label>
                  {t('model')}
                  <select
                    className={selectStyle}
                    name="model_id"
                    required
                    defaultValue={draft?.model_id ?? ''}
                  >
                    <option value="">{t('choose')}</option>
                    {data.models.map((m) => (
                      <option key={m.key} value={m.key}>
                        {m.key} · {m.primary}
                      </option>
                    ))}
                  </select>
                </label>
              </div>
              <label>
                {t('description')}
                <Input name="description" maxLength={2000} defaultValue={draft?.description} />
              </label>
              <label>
                {t('prompt')}
                <Textarea
                  name="prompt"
                  rows={5}
                  required
                  maxLength={64000}
                  defaultValue={draft?.system_prompt}
                />
              </label>
              <details>
                <summary className="cursor-pointer">{t('advanced')}</summary>
                <div className="mt-3 grid gap-3 sm:grid-cols-2">
                  <label>
                    {t('tools')}
                    <Input name="tools" defaultValue={draft?.tools.join(', ')} />
                  </label>
                  <label>
                    {t('skills')}
                    <Input name="skills" defaultValue={draft?.skills.join(', ')} />
                  </label>
                  <label>
                    {t('input')}
                    <Textarea
                      name="input"
                      defaultValue={JSON.stringify(draft?.input_schema ?? {}, null, 2)}
                    />
                  </label>
                  <label>
                    {t('output')}
                    <Textarea
                      name="output"
                      defaultValue={JSON.stringify(draft?.output_schema ?? {}, null, 2)}
                    />
                  </label>
                </div>
              </details>
              <Button className="justify-self-start" type="submit">
                {t('save')}
              </Button>
            </fieldset>
          </form>
          {agent && (
            <div key={'saved' + generation} className="grid gap-5">
              <form
                onChange={() => setDirty('policy')}
                onSubmit={(e) =>
                  submit(e, (get, form) =>
                    api.policy(id, {
                      enabled: form.has('enabled'),
                      allowed_user_ids: form.getAll('users').map(String),
                      allowed_tools: names(get('allowed')),
                    }),
                  )
                }
              >
                <fieldset className={section} disabled={dirty === 'draft'}>
                  <h3 className="font-medium">{t('policy')}</h3>
                  <label>
                    <input type="checkbox" name="enabled" defaultChecked={agent.enabled} />{' '}
                    {t('enabled')}
                  </label>
                  <fieldset>
                    <legend>{t('members')}</legend>
                    <div className="mt-2 grid max-h-48 gap-2 overflow-y-auto sm:grid-cols-2">
                      {Array.from(
                        new Set([...data.members.map((m) => m.user_id), ...agent.allowed_user_ids]),
                      ).map((uid) => {
                        const m = data.members.find((member) => member.user_id === uid)
                        return (
                          <label key={uid} className="break-all">
                            <input
                              type="checkbox"
                              name="users"
                              value={uid}
                              defaultChecked={agent.allowed_user_ids.includes(uid)}
                            />{' '}
                            {m?.display_name || uid}
                          </label>
                        )
                      })}
                    </div>
                  </fieldset>
                  <label>
                    {t('allowed')}
                    <Input name="allowed" defaultValue={agent.allowed_tools.join(', ')} />
                  </label>
                  <Button variant="outline" type="submit" className="justify-self-start">
                    {t('apply')}
                  </Button>
                </fieldset>
              </form>
              <fieldset disabled={!!dirty} className="grid min-w-0 gap-5">
                <form className={section} onSubmit={preview}>
                  <p className="text-muted-foreground">{t('isolation')}</p>
                  <label>
                    {t('message')}
                    <Textarea required maxLength={32000} name="message" />
                  </label>
                  <Button className="justify-self-start" variant="outline" type="submit">
                    {t('test')}
                  </Button>
                  {answer && (
                    <output className="whitespace-pre-wrap break-words rounded bg-muted p-3">
                      {answer}
                    </output>
                  )}
                </form>
                <form
                  className={section}
                  onSubmit={(e) =>
                    submit(e, (get) => api.publish(id, get('version'), get('notes')))
                  }
                >
                  <label>
                    {t('version')}
                    <Input required name="version" maxLength={128} />
                  </label>
                  <label>
                    {t('notes')}
                    <Textarea name="notes" maxLength={4000} />
                  </label>
                  <Button type="submit" className="justify-self-start">
                    {t('publish')}
                  </Button>
                </form>
                {agent.revisions.length > 0 && (
                  <section className={section}>
                    <h3 className="font-medium">{t('history')}</h3>
                    {agent.revisions.map((r) => (
                      <div key={r.id} className="flex flex-wrap items-center justify-between gap-2">
                        <div className="min-w-0 break-words">
                          v{r.version} · {r.name} {agent.active_revision_id === r.id && t('active')}
                          <p className="text-muted-foreground">{r.notes}</p>
                        </div>
                        <Button
                          type="button"
                          variant="outline"
                          onClick={() => {
                            if (window.confirm(t('confirm'))) void run(() => api.restore(id, r.id))
                          }}
                        >
                          {t('restore')}
                        </Button>
                      </div>
                    ))}
                  </section>
                )}
              </fieldset>
            </div>
          )}
        </fieldset>
      </div>
    </>
  )
}
