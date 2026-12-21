'use client'

import { useState } from 'react'
import { useTranslations } from 'next-intl'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { protocols, type ProfileDraft, type SpecialistCheck } from '@/lib/api/agents'
import { selectClass } from './ProfileEditor'

type Access = Partial<ProfileDraft> & {
  kind?: keyof typeof protocols
  last_check?: SpecialistCheck | null
}

export function useAccess(c?: Access) {
  const t = useTranslations('agentCenter')
  const fixed = !!c
  const [kind, setKind] = useState(c?.kind ?? 'workflow')
  const [endpoint, setEndpoint] = useState(c?.endpoint ?? '')
  const [ca, setCa] = useState(c?.ca_pem ?? '')
  const fields =
    c?.last_check?.capabilities.user_input_form?.flatMap((f) => Object.entries(f)) ?? []
  const same = c && endpoint === c.endpoint && ca === (c.ca_pem ?? '')
  const hasForm = kind === 'workflow' || kind === 'chatflow'
  const checked = hasForm && c?.kind === kind && same

  function settings(form: FormData) {
    const value = (key: string) => String(form.get(key) ?? '').trim()
    const key = value('secret')
    const mapping =
      checked && fields.length
        ? Object.fromEntries(
            fields.flatMap(([, field], i) => {
              const local = value('field' + i)
              return local ? [[field.variable, local]] : []
            }),
          )
        : checked
          ? c.input_mapping
          : {}

    return {
      name: value('name'),
      description: value('description'),
      kind,
      endpoint: endpoint.trim(),
      timeout_seconds: Number(value('timeout')),
      ca_pem: ca.trim() || null,
      remote_profile: value('remote') || null,
      ...(kind === 'agent' ? { allow_attachment: form.has('allowAttachment') } : {}),
      input_mapping: mapping,
      field_descriptions: checked
        ? fields.length
          ? Object.fromEntries(
              fields.flatMap(([, field], i) => {
                const hint = value('hint' + i)
                return hint ? [[field.variable, hint]] : []
              }),
            )
          : (c.field_descriptions ?? {})
        : {},
      ...(key || (!same && kind === 'a2a') ? { api_key: key } : {}),
    }
  }
  const inputs = (
    <>
      <label>
        {t('protocol')}
        <select
          className={selectClass}
          name="protocol"
          disabled={fixed}
          value={kind}
          onChange={(e) => setKind(e.target.value as typeof kind)}
        >
          {Object.entries(protocols).map(([key, label]) => (
            <option key={key} value={key}>
              {label}
            </option>
          ))}
        </select>
      </label>
      <label>
        {t('name')}
        <Input name="name" required maxLength={128} defaultValue={c?.name} />
      </label>
      <label>
        {t('description')}
        <Textarea name="description" maxLength={2000} defaultValue={c?.description} />
      </label>
      {kind === 'agent' && (
        <label className="flex items-center gap-2">
          <input type="checkbox" name="allowAttachment" defaultChecked={c?.allow_attachment} />
          {t('allowTaskFiles')}
        </label>
      )}
      {kind === 'hermes' && (
        <>
          <label>
            {t('remote')}
            <Input required name="remote" defaultValue={c?.remote_profile ?? ''} />
          </label>
          <p className="text-muted-foreground">{t('remoteHint')}</p>
          {c?.last_check?.capabilities.profile_verified === false && (
            <p role="status">{t('unverifiedProfile')}</p>
          )}
        </>
      )}
      <label>
        {t('endpoint')}
        <Input
          name="endpoint"
          type="url"
          required
          maxLength={2048}
          value={endpoint}
          onChange={(e) => setEndpoint(e.target.value)}
        />
      </label>
      {/^http:/i.test(endpoint) && <p role="alert">{t('plaintext')}</p>}
      <label>
        {t('ca')}
        <Textarea name="ca" maxLength={65536} value={ca} onChange={(e) => setCa(e.target.value)} />
      </label>
      <label>
        {t(kind === 'a2a' && !same ? 'optionalSecret' : 'secret')}
        <Input
          name="secret"
          type="password"
          autoComplete="new-password"
          maxLength={8192}
          required={kind !== 'a2a' && !same}
        />
      </label>
      {c && <p className="text-muted-foreground">{t('keepSecret')}</p>}
      <label>
        {t('timeout')}
        <Input
          name="timeout"
          type="number"
          min={1}
          max={900}
          required
          defaultValue={c?.timeout_seconds ?? 20}
        />
      </label>
      {hasForm && (
        <fieldset className="grid gap-2">
          <legend>{t('mapping')}</legend>
          <p className="text-muted-foreground">{t('workflowHint')}</p>
          {checked &&
            Object.entries(c.last_check?.capabilities.form_changes ?? {}).map(([name, change]) => (
              <p key={name}>
                {name} · {t(change)}
              </p>
            ))}
          {checked &&
            fields.map(([type, f], i) => (
              <div key={f.variable}>
                <label>
                  {[
                    f.variable,
                    f.label,
                    type,
                    t(f.required ? 'required' : 'optional'),
                    f.max_length && t('maxLength') + ' ' + f.max_length,
                    Array.isArray(f.options) && f.options.join(', '),
                  ]
                    .filter(Boolean)
                    .join(' · ')}
                  <Input name={'field' + i} defaultValue={c.input_mapping?.[f.variable] ?? ''} />
                </label>
                <label>
                  {t('fieldHint')} · {f.variable}
                  <Input
                    name={'hint' + i}
                    maxLength={512}
                    defaultValue={c.field_descriptions?.[f.variable] ?? ''}
                  />
                </label>
              </div>
            ))}
        </fieldset>
      )}
    </>
  )
  return { inputs, settings }
}
