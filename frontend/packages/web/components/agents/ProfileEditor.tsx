'use client'

import { useState } from 'react'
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
}: {
  root: string
  id?: string
  kind: ProfileKind
  record?: ProfileRecord
  models: SuperagentModel[]
  connections: Option[]
  workers: ProfileRecord[]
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
  return (
    <form
      className="grid gap-4"
      onSubmit={(e) => {
        e.preventDefault()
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
            body.worker_ids = form.getAll('workers').map(String)
            body.dispatch_mode = value('dispatch') as ProfileDraft['dispatch_mode']
          }
        }
        save(body, source?.draft_version)
      }}
    >
      {kind === 'supervisor' && (
        <label>
          {t('dispatch')}
          {source && ' · ' + t('draftNumber', { version: source.draft_version ?? 1 })}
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
          {kind === 'supervisor' && (
            <fieldset className="grid gap-2">
              <legend>{t('workerAgents')}</legend>
              {workers.map((w) => (
                <label key={w.id}>
                  <input
                    type="checkbox"
                    name="workers"
                    value={w.id}
                    defaultChecked={draft?.worker_ids?.includes(w.id)}
                  />{' '}
                  {w.name}
                </label>
              ))}
              {draft?.worker_ids
                ?.filter((id) => !workers.some((w) => w.id === id))
                .map((id) => (
                  <label key={id}>
                    <input type="checkbox" name="workers" value={id} defaultChecked />{' '}
                    {t('unavailable')} · {id}
                  </label>
                ))}
            </fieldset>
          )}
        </>
      )}
      <AudienceFields policy={draft?.policy} />
      <Button>{t('save')}</Button>
    </form>
  )
}
