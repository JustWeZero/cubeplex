'use client'

import { useState } from 'react'
import { useTranslations } from 'next-intl'
import type { SuperagentModel } from '@cubeplex/core'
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
  kind,
  draft,
  models,
  connections,
  workers,
  save,
}: {
  kind: ProfileKind
  draft?: ProfileDraft
  models: SuperagentModel[]
  connections: Option[]
  workers: ProfileRecord[]
  save: (body: ProfileDraft) => void
}) {
  const t = useTranslations('agentCenter')
  const selected = models.findIndex(
    (m) => m.model_id === draft?.model?.model_id && m.provider_id === draft.model.provider_id,
  )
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
          description: value('description'),
          policy: audience(form),
        }
        if (kind === 'external') body.connection_id = value('connection')
        else {
          const index = Number(value('model'))
          const model = models[index]
          body.system_prompt = value('prompt')
          body.model =
            index === selected
              ? draft?.model
              : { provider_id: model.provider_id, model_id: model.model_id }
          if (kind === 'supervisor') body.worker_ids = form.getAll('workers').map(String)
        }
        save(body)
      }}
    >
      <label>
        {t('name')}
        <Input name="name" required maxLength={128} defaultValue={draft?.name} />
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
          {kind === 'supervisor' && (
            <fieldset className="grid gap-2">
              <legend>Worker Agents</legend>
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
