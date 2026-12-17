'use client'

import { useState } from 'react'
import { useTranslations } from 'next-intl'
import { Button } from '@/components/ui/button'
import { profileRequest, type ProfileRecord } from '@/lib/api/agents'
import type { Option } from './ProfileEditor'

interface Dependency {
  id: string
  kind: string
  status: 'grantable' | 'satisfied' | 'unavailable' | 'personal'
  needs_grant?: boolean
}
interface Preview {
  token: string
  workspaces: Record<string, Dependency[]>
}
export function Distribution({
  row,
  url,
  spaces,
  run,
}: {
  row: ProfileRecord
  url: string
  spaces: Option[]
  run: (action: () => Promise<void | false>, refresh?: boolean) => void
}) {
  const t = useTranslations('agentCenter')
  const [all, setAll] = useState(row.scope === 'all')
  const [ids, setIds] = useState(row.workspace_ids ?? [])
  const [plan, setPlan] = useState<Preview>()
  const [expired, setExpired] = useState(false)
  const target = {
    scope: all ? 'all' : 'selected',
    workspace_ids: all ? [] : ids,
    revision_id: row.active_revision_id,
  }
  async function preview(stale = false) {
    setExpired(stale)
    setPlan(undefined)
    setPlan(await profileRequest<Preview>(url + '/preview', 'POST', target))
  }
  const deps = Object.values(plan?.workspaces ?? {}).flat()
  const required = new Set(
    deps.filter((d) => d.needs_grant || d.status === 'grantable').map((d) => d.id),
  )
  const name = (id: string) =>
    id === 'future' ? t('future') : (spaces.find((w) => w.id === id)?.name ?? id)
  return (
    <section className="grid gap-3 border-t pt-4">
      <h3 className="font-medium">{t('distribution')}</h3>
      <label>
        <input
          type="checkbox"
          checked={all}
          onChange={(e) => {
            setAll(e.target.checked)
            setPlan(undefined)
          }}
        />{' '}
        {t('every')}
      </label>
      {!all &&
        spaces.map((w) => (
          <label key={w.id}>
            <input
              type="checkbox"
              checked={ids.includes(w.id)}
              onChange={(e) => {
                setPlan(undefined)
                setIds(e.target.checked ? [...ids, w.id] : ids.filter((id) => id !== w.id))
              }}
            />{' '}
            {w.name} · {w.id}
          </label>
        ))}
      <Button variant="outline" onClick={() => run(() => preview(), false)}>
        {t('preview')}
      </Button>
      {expired && <p role="alert">{t('expired')}</p>}
      {plan && (
        <form
          key={plan.token}
          className="grid gap-3"
          onSubmit={(e) => {
            e.preventDefault()
            run(async () => {
              try {
                await profileRequest(url, 'PUT', {
                  ...target,
                  token: plan.token,
                  confirmed_ids: [...required],
                })
              } catch (error) {
                if (error instanceof Error && 'status' in error && error.status === 409) {
                  await preview(true)
                  return false as const
                }
                throw error
              }
              setPlan(undefined)
              setExpired(false)
            })
          }}
        >
          {Object.entries(plan.workspaces).map(([ws, items]) => (
            <div key={ws}>
              <strong>{name(ws)}</strong>
              {items.map((item, i) => (
                <p key={i}>
                  {item.kind} · {item.id} · {t(item.status)}
                </p>
              ))}
            </div>
          ))}
          {spaces
            .filter(
              (w) =>
                !(w.id in plan.workspaces) &&
                (row.scope === 'all' || row.workspace_ids?.includes(w.id)),
            )
            .map((w) => (
              <p key={w.id}>
                {t('remove')} · {w.name}
              </p>
            ))}
          {[...required].map((id) => (
            <label key={id}>
              <input type="checkbox" required /> {t('grant')} · {id}
            </label>
          ))}
          <Button disabled={deps.some((d) => d.status === 'unavailable')}>{t('confirm')}</Button>
        </form>
      )}
    </section>
  )
}
