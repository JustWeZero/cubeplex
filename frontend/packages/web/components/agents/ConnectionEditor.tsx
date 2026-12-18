'use client'

import Link from 'next/link'
import { useState } from 'react'
import { useAuthStore } from '@cubeplex/core'
import useSWR from 'swr'
import { useTranslations } from 'next-intl'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { Button } from '@/components/ui/button'
import { profileRequest, type Audience, type ProfileRecord } from '@/lib/api/agents'
import { AudienceFields, audience, selectClass } from './ProfileEditor'

const protocols = {
  workflow: 'Dify Workflow',
  chatflow: 'Dify Chatflow',
  agent: 'Dify Agent',
  hermes: 'Hermes',
  a2a: 'A2A',
}
interface Field {
  variable: string
  label?: string
  required?: boolean
  max_length?: number
  options?: string[]
}
interface Check {
  checked_at: string
  error:
    | 'authentication_failed'
    | 'forbidden_address'
    | 'redirect_refused'
    | 'http_error'
    | 'connection_failed'
    | 'incompatible'
    | null
  capabilities: {
    form_changes?: Record<string, 'added' | 'removed' | 'changed'>
    profile_verified?: boolean
    user_input_form?: Record<string, Field>[]
  }
}
export interface Connection extends Audience {
  id: string
  anonymous?: boolean
  name: string
  kind: keyof typeof protocols
  description: string
  endpoint: string
  ca_pem: string | null
  remote_profile: string | null
  timeout_seconds: number
  field_descriptions?: Record<string, string>
  input_mapping: Record<string, string>
  last_check: Check | null
  revision: number
}
export function checkLabel(c: Connection) {
  return c.last_check ? c.last_check.error || 'checked' : 'unchecked'
}
interface References {
  agents: string[]
  tasks: string[]
}

export function ConnectionEditor({
  connection: c,
  root,
  base,
  rows,
  run,
  open,
}: {
  connection?: Connection
  root: string
  base: string
  rows: ProfileRecord[]
  run: (action: () => Promise<void | false>, refresh?: boolean) => void
  open: (key?: string) => void
}) {
  const t = useTranslations('agentCenter')
  const user = useAuthStore((s) => s.user?.id)
  const [kind, setKind] = useState(c?.kind ?? 'workflow')
  const [endpoint, setEndpoint] = useState(c?.endpoint ?? '')
  const [ca, setCa] = useState(c?.ca_pem ?? '')
  const [blocked, setBlocked] = useState(false)
  const url = root + '/external-agents' + (c ? '/' + c.id : '')
  const {
    data: refs,
    error,
    mutate,
  } = useSWR(
    c ? [url, c.revision, user] : null,
    () => profileRequest<References>(url + '/references'),
    {
      dedupingInterval: 0,
    },
  )
  if (c && error) return <Button onClick={() => void mutate()}>{t('retry')}</Button>
  if (c && !refs) return <p>{t('loading')}</p>
  const fields =
    c?.last_check?.capabilities.user_input_form?.flatMap((f) => Object.entries(f)) ?? []
  const same = c && endpoint === c.endpoint && ca === (c.ca_pem ?? '')
  const hasForm = kind === 'workflow' || kind === 'chatflow'
  const checked = hasForm && c?.kind === kind && same
  return (
    <>
      <h2 className="text-lg font-semibold">{c?.name ?? t('newConnection')}</h2>
      {c && refs && (
        <>
          <section className="grid gap-2">
            <h3 className="font-medium">{t('connectionImpact')}</h3>
            {!refs.agents.length && !refs.tasks.length && <p>{t('noRefs')}</p>}
            {refs.agents.map((id) => (
              <Link key={id} className="text-primary hover:underline" href={base + '/' + id}>
                {rows.find((row) => row.id === id)?.name} · {id}
              </Link>
            ))}
            {refs.tasks.map((id) => (
              <p key={id}>{id}</p>
            ))}
            {blocked && <p role="alert">{t('connectionConflict')}</p>}
          </section>
          <p role="status">
            {t(checkLabel(c))} · {c.last_check?.checked_at}
            {c.last_check &&
              !c.last_check.error &&
              ' · ' +
                {
                  workflow: '/info · /parameters',
                  chatflow: '/info · /parameters',
                  agent: '/info',
                  hermes: '/v1/capabilities',
                  a2a: '/.well-known/agent-card.json',
                }[c.kind]}
          </p>
          <Button
            variant="outline"
            onClick={() =>
              run(async () => {
                await profileRequest(url + '/check', 'POST')
              })
            }
          >
            {t('testConnection')}
          </Button>
        </>
      )}
      <form
        className="grid gap-4"
        onSubmit={(e) => {
          e.preventDefault()
          const form = new FormData(e.currentTarget)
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
          run(async () => {
            try {
              const saved = await profileRequest<Connection>(url, c ? 'PATCH' : 'POST', {
                name: value('name'),
                description: value('description'),
                kind,
                endpoint: endpoint.trim(),
                timeout_seconds: Number(value('timeout')),
                ca_pem: ca.trim() || null,
                remote_profile: value('remote') || null,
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
                ...audience(form),
                ...(key || (!same && kind === 'a2a') ? { api_key: key } : {}),
              })
              open(saved.id)
            } catch (error) {
              if (error instanceof Error && 'status' in error && error.status === 422)
                throw new Error(t('invalidConnection'))
              throw error
            }
          })
        }}
      >
        <label>
          {t('protocol')}
          <select
            className={selectClass}
            value={kind}
            onChange={(e) => setKind(e.target.value as Connection['kind'])}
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
          <Textarea name="description" maxLength={4000} defaultValue={c?.description} />
        </label>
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
          <Textarea maxLength={65536} value={ca} onChange={(e) => setCa(e.target.value)} />
        </label>
        <label>
          {t(kind === 'a2a' && (!same || c?.anonymous) ? 'optionalSecret' : 'secret')}
          <Input
            name="secret"
            type="password"
            autoComplete="new-password"
            maxLength={8192}
            required={kind !== 'a2a' && (!same || c?.anonymous)}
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
              Object.entries(c.last_check?.capabilities.form_changes ?? {}).map(
                ([name, change]) => (
                  <p key={name}>
                    {name} · {t(change)}
                  </p>
                ),
              )}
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
                    <Input name={'field' + i} defaultValue={c.input_mapping[f.variable] ?? ''} />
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
        <AudienceFields
          policy={c ?? { enabled: false, member_access: 'none', allowed_user_ids: [] }}
        />
        <Button>{t('saveConnection')}</Button>
      </form>
      {c && (
        <details>
          <summary>{t('removeConnection')}</summary>
          <Button
            variant="destructive"
            onClick={() =>
              run(async () => {
                try {
                  await profileRequest(url, 'DELETE')
                  open()
                } catch (error) {
                  if (error instanceof Error && 'status' in error && error.status === 409) {
                    setBlocked(true)
                    await mutate()
                    return false as const
                  }
                  throw error
                }
              })
            }
          >
            {t('confirmDelete')}
          </Button>
        </details>
      )}
    </>
  )
}
