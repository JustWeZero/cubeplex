'use client'

import { WorkspaceTrials, OrganizationTrials } from './WorkspaceTrials'
import { CandidateBoard } from './CandidateBoard'
import { DraftConflict, profileRequest } from '@/lib/api/agents'
import { useState, useRef, useEffect } from 'react'
import { useTranslations } from 'next-intl'
import { ProfileResources } from './ProfileResources'
import { selectDirectModel, type GenerationParameters, type SuperagentModel } from '@cubeplex/core'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { Button } from '@/components/ui/button'
import type { Audience, ProfileRecord, ProfileKind, ProfileDraft } from '@/lib/api/agents'

export type Option = { id: string; name: string }
export const selectClass = 'block w-full rounded-md border bg-background p-2 text-sm'

export function AudienceFields({ policy }: { policy?: Audience }) {
  const t = useTranslations('agentCenter')
  const [access, setAccess] = useState(policy?.member_access ?? 'all')
  return (
    <>
      <label>
        <input name="enabled" type="checkbox" defaultChecked={policy?.enabled ?? true} />{' '}
        {t('enabled')}
      </label>
      <label>
        {t('access')}
        <select
          className={selectClass}
          name="access"
          defaultValue={access}
          onChange={(e) => setAccess(e.target.value as Audience['member_access'])}
        >
          {(['all', 'selected', 'none'] as const).map((k) => (
            <option key={k} value={k}>
              {t(k)}
            </option>
          ))}
        </select>
      </label>
      {access === 'selected' && (
        <label>
          {t('users')}
          <Input name="users" required defaultValue={policy?.allowed_user_ids.join(', ')} />
        </label>
      )}
    </>
  )
}
export function audience(form: FormData): Audience {
  const ids = String(form.get('users') ?? '')
    .split(/[,，\s]+/)
    .filter(Boolean)
  return {
    enabled: form.has('enabled'),
    member_access: form.get('access') as Audience['member_access'],
    allowed_user_ids: [...new Set(ids)],
  }
}

export function ProfileEditor({
  root,
  id,
  kind,
  record,
  models,
  connections,
  workers,
  save,
  onSaved,
  done,
}: {
  root: string
  id?: string
  kind: ProfileKind
  record?: ProfileRecord
  models: SuperagentModel[]
  connections: Option[]
  workers: ProfileRecord[]
  onSaved?: (saved: ProfileRecord) => void
  done?: () => void
  save: (body: ProfileDraft, version?: number) => void
}) {
  const t = useTranslations('agentCenter')
  // A background catalog refresh must never advance an open form's precondition.
  const [source] = useState(record)
  const draft = source?.draft
  const selected = models.findIndex(
    (m) => m.model_id === draft?.model?.model_id && m.provider_id === draft.model.provider_id,
  )
  const [current, setCurrent] = useState(selected)
  const model = models[current]
  const params = selected === current ? draft?.model : null
  const [ids, setIds] = useState(draft?.worker_ids ?? [])
  const [name, setName] = useState(draft?.name ?? '')
  const [version, setVersion] = useState(source?.draft_version)
  const [changes, mark] = useState(0)
  const [saved, ack] = useState(0)
  const [saving, setSaving] = useState<'manual' | 'auto' | null>(null)
  const [failure, fail] = useState('')
  const [remote, compare] = useState<ProfileRecord>()
  const auto = kind === 'supervisor' && !!source && version !== undefined
  const pending = auto && changes !== saved
  const formRef = useRef<HTMLFormElement>(null)
  const focusDraft = () =>
    formRef.current?.querySelector<HTMLInputElement>('input[name=name]')?.focus()
  const submitRef = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    if (!pending || saving || failure) return
    const timer = setTimeout(() => {
      const form = formRef.current
      if (form?.checkValidity() && submitRef.current) form.requestSubmit(submitRef.current)
    }, 450)
    return () => clearTimeout(timer)
  }, [pending, changes, saving, failure])
  useEffect(() => {
    if (!pending && !saving) return
    function warn(e: BeforeUnloadEvent) {
      e.preventDefault()
    }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [pending, saving])
  const fields = (
    <>
      {kind === 'supervisor' && (
        <label>
          {t('dispatch')}
          {source && ' · ' + t('draftNumber', { version: version ?? 1 })}
          <select
            className={selectClass}
            name="dispatch"
            defaultValue={draft ? (draft.dispatch_mode ?? 'summary_only') : 'autonomous'}
          >
            <option value="autonomous">{t('autonomous')}</option>
            <option value="summary_only">{t('summary_only')}</option>
          </select>
          <span className="text-muted-foreground">{t('dispatchHint')}</span>
        </label>
      )}
      <label>
        {t('name')}
        <Input name="name" required maxLength={128} defaultValue={draft?.name} />
      </label>
      <label>
        {t('avatar')}
        <Input name="avatar" maxLength={2048} defaultValue={draft?.avatar} />
      </label>
      <label>
        {t('description')}
        <Textarea name="description" maxLength={2000} defaultValue={draft?.description} />
      </label>
      {kind === 'external' ? (
        <label>
          {t('connection')}
          <select
            className={selectClass}
            name="connection"
            required
            defaultValue={draft?.connection_id ?? ''}
          >
            <option value="">{t('choose')}</option>
            {connections.map((c) => (
              <option key={c.id} value={c.id}>
                {c.name}
              </option>
            ))}
          </select>
        </label>
      ) : (
        <>
          <label>
            {t('prompt')}
            <Textarea
              name="prompt"
              required
              maxLength={64000}
              defaultValue={draft?.system_prompt}
            />
          </label>
          <label>
            {t('model')}
            <select
              className={selectClass}
              name="model"
              onChange={(e) => setCurrent(e.target.value === '' ? -1 : Number(e.target.value))}
              required
              defaultValue={selected < 0 ? '' : selected}
            >
              <option value="">{t('choose')}</option>
              {models.map((m, i) => (
                <option key={i} value={i}>
                  {m.provider_name} · {m.display_name}
                </option>
              ))}
            </select>
          </label>
          {model && (
            <div key={current} className="grid gap-3 sm:grid-cols-3">
              {model.temperature_min != null && model.temperature_max != null && (
                <label>
                  {t('temperature')}
                  <Input
                    type="number"
                    step="any"
                    min={model.temperature_min}
                    max={model.temperature_max}
                    name="temperature"
                    defaultValue={params?.temperature ?? ''}
                  />
                </label>
              )}
              <label>
                {t('tokens')}
                <Input
                  type="number"
                  min={1}
                  max={model.max_tokens}
                  name="tokens"
                  defaultValue={params?.max_tokens ?? ''}
                />
              </label>
              {!!model.reasoning_modes.length && (
                <label>
                  {t('reasoning')}
                  <select
                    name="reasoning"
                    className={selectClass}
                    defaultValue={params?.reasoning_mode ?? ''}
                  >
                    <option value="">{t('choose')}</option>
                    {model.reasoning_modes.map((m) => (
                      <option key={m}>{m}</option>
                    ))}
                  </select>
                </label>
              )}
            </div>
          )}
          <ProfileResources root={root} id={id} draft={draft} />
        </>
      )}
      <AudienceFields policy={draft?.policy} />
    </>
  )
  const editor = (
    <form
      ref={formRef}
      className="grid min-w-0 gap-4"
      onChange={(e) => {
        if (e.target instanceof HTMLInputElement && e.target.name === 'name')
          setName(e.target.value)
        if (auto && e.target.getAttribute('name')) mark((n) => n + 1)
      }}
      onSubmit={async (e) => {
        e.preventDefault()
        if (saving) return
        const submitter = (e.nativeEvent as SubmitEvent).submitter
        if (remote && !submitter?.hasAttribute('data-replace')) return
        const manual = submitter !== submitRef.current
        const form = new FormData(e.currentTarget)
        const value = (key: string) => String(form.get(key) ?? '').trim()
        const body: ProfileDraft = {
          ...draft,
          name: value('name'),
          avatar: value('avatar'),
          description: value('description'),
          policy: audience(form),
        }
        if (kind === 'external') body.connection_id = value('connection')
        else {
          body.system_prompt = value('prompt')
          body.model = selectDirectModel(model, {
            temperature: value('temperature') ? Number(value('temperature')) : undefined,
            max_tokens: value('tokens') ? Number(value('tokens')) : undefined,
            reasoning_mode: (value('reasoning') ||
              undefined) as GenerationParameters['reasoning_mode'],
          })
          body.mcp_tools = form.getAll('mcp').map((v) => JSON.parse(String(v)))
          body.skill_version_ids = form.getAll('skills').map(String)
          body.env_ids = form.getAll('env').map(String)
          if (kind === 'supervisor') {
            body.worker_ids = ids
            body.dispatch_mode = value('dispatch') as ProfileDraft['dispatch_mode']
          }
        }

        if (!auto) {
          if (source) save(body, version)
          else save(body)
          return
        }
        const path = root + '/superagents'
        setSaving(manual ? 'manual' : 'auto')
        fail('')
        try {
          const result = await profileRequest<ProfileRecord>(
            path + '/' + source.id + '/draft',
            'PUT',
            body,
            remote?.draft_version ?? version,
          )
          setVersion(result.draft_version)
          compare(undefined)
          ack(changes)
          onSaved?.(result)
          if (manual) done?.()
        } catch (err) {
          if (err instanceof DraftConflict) {
            fail(t('draftChanged'))
            compare(undefined)
            const rows = await profileRequest<ProfileRecord[]>(
              path + (root === '/api/v1/admin' ? '' : '/manage'),
            ).catch(() => [])
            compare(rows.find((r) => r.id === source.id))
          } else fail(t('saveFailed'))
        } finally {
          setSaving(null)
        }
      }}
    >
      <fieldset disabled={saving === 'manual'} className="grid min-w-0 gap-4">
        {kind === 'supervisor' ? (
          <CandidateBoard
            workers={workers}
            name={name}
            ids={ids}
            onChange={(next) => {
              setIds(next)
              mark((n) => n + 1)
            }}
          >
            {fields}
          </CandidateBoard>
        ) : (
          fields
        )}
      </fieldset>
      {auto && (
        <p role="status">
          {saving ? t('saving') : pending ? t('pending') : t('draftNumber', { version: version! })}
        </p>
      )}
      {failure && (
        <p role="alert" className="text-destructive">
          {failure}
        </p>
      )}
      {remote && (
        <details open>
          <summary>
            {t('serverCopy')} · {t('draftNumber', { version: remote.draft_version! })}
          </summary>
          <pre className="max-h-64 overflow-auto text-xs">
            {JSON.stringify(remote.draft, null, 2)}
          </pre>
        </details>
      )}
      {remote && <button hidden type="submit" disabled />}
      <Button disabled={!!saving} data-replace={remote ? 'true' : undefined}>
        {t(remote ? 'replaceDraft' : 'save')}
      </Button>
      <button ref={submitRef} hidden type="submit" disabled={!!failure} />
    </form>
  )
  return (
    <>
      {editor}
      {auto && root === '/api/v1/admin' && (
        <OrganizationTrials
          key={source.id}
          id={source.id}
          onEdit={focusDraft}
          version={version}
          disabled={pending || !!saving || !!failure}
        />
      )}
      {auto && root.startsWith('/api/v1/ws/') && (
        <WorkspaceTrials
          key={source.id}
          root={root}
          id={source.id}
          onEdit={focusDraft}
          version={version}
          disabled={pending || !!saving || !!failure}
        />
      )}
    </>
  )
}
