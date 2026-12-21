'use client'

import Link from 'next/link'
import { useState } from 'react'
import { useAuthStore } from '@cubeplex/core'
import useSWR from 'swr'
import { useTranslations } from 'next-intl'
import { Button } from '@/components/ui/button'
import {
  profileRequest,
  type Audience,
  type ProfileRecord,
  type SpecialistCheck,
} from '@/lib/api/agents'
import { AudienceFields, audience } from './ProfileEditor'
import { useAccess } from './AccessFields'

export interface Connection extends Audience {
  id: string
  anonymous?: boolean
  name: string
  kind: NonNullable<ProfileRecord['protocol']>
  description: string
  endpoint: string
  ca_pem: string | null
  remote_profile: string | null
  timeout_seconds: number
  field_descriptions?: Record<string, string>
  input_mapping: Record<string, string>
  last_check: SpecialistCheck | null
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
  const { inputs, settings } = useAccess(c)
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
                  agent: '/info · /parameters',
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
          run(async () => {
            try {
              const saved = await profileRequest<Connection>(url, c ? 'PATCH' : 'POST', {
                ...settings(form),
                ...audience(form),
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
        {inputs}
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
