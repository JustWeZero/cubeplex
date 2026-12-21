'use client'

import { useState } from 'react'
import { useTranslations } from 'next-intl'
import { Input } from '@/components/ui/input'
import { Button } from '@/components/ui/button'
import { profileRequest, type ProfileRecord } from '@/lib/api/agents'
import { useAccess } from './AccessFields'
import { audience, AudienceFields } from './ProfileEditor'

export function SpecialistStatus({ record }: { record: ProfileRecord }) {
  const t = useTranslations('agentCenter')
  const check = record.last_check
  return (
    <section className="grid min-w-0 gap-2">
      <p role="status">
        {t(check ? (check.error ?? 'checked') : 'unchecked')}
        {check && ' · ' + new Date(check.checked_at).toLocaleString()}
      </p>
      {check && !check.error && (
        <details>
          <summary>{t('workerAbilities')}</summary>
          <pre className="overflow-auto text-xs">{JSON.stringify(check.capabilities, null, 2)}</pre>
        </details>
      )}
    </section>
  )
}

export function SpecialistEditor({
  path,
  record,
  run,
  refresh,
  open,
}: {
  path: string
  record?: ProfileRecord
  run: (action: () => Promise<void | false>, refresh?: boolean) => void
  refresh: () => void
  open: (id: string) => void
}) {
  const t = useTranslations('agentCenter')
  const [saved, setSaved] = useState(record)
  const [changed, setChanged] = useState(false)
  const draft = saved?.draft
  const { inputs, settings } = useAccess(
    draft ? { ...draft, kind: draft.protocol, last_check: saved?.last_check } : undefined,
    true,
  )
  const verified = !changed && saved?.last_check && !saved.last_check.error
  return (
    <form
      className="grid min-w-0 gap-4"
      onChange={(e) => {
        if (
          ['secret', 'endpoint', 'timeout', 'remote', 'ca'].includes(
            e.target.getAttribute('name') ?? '',
          )
        )
          setChanged(true)
      }}
      onSubmit={(e) => {
        e.preventDefault()
        const form = new FormData(e.currentTarget)
        const secret = e.currentTarget.querySelector<HTMLInputElement>('input[name=secret]')
        const action = (e.nativeEvent as SubmitEvent).submitter?.getAttribute('value')
        const { kind, ...access } = settings(form)
        const body = {
          ...draft,
          ...access,
          protocol: kind,
          policy: audience(form),
          avatar: form.get('avatar'),
        }
        run(async () => {
          let result: ProfileRecord
          try {
            result = await profileRequest<ProfileRecord>(
              saved ? path + '/' + saved.id + '/draft' : path,
              saved ? 'PUT' : 'POST',
              body,
              saved?.draft_version,
            )
          } catch (error) {
            if (error instanceof Error && 'status' in error && error.status === 422)
              throw new Error(t('invalidConnection'))
            throw error
          }
          if (secret) secret.value = ''
          setSaved(result)
          setChanged(false)
          refresh()
          const item = path + '/' + result.id
          if (action === 'check') {
            result = await profileRequest<ProfileRecord>(
              item + '/check',
              'POST',
              {},
              result.draft_version,
            )
            setSaved(result)
            refresh()
          }
          if (action === 'publish' && result.last_check && !result.last_check.error) {
            await profileRequest(
              item + '/publish',
              'POST',
              { notes: form.get('notes') },
              result.draft_version,
            )
            open(result.id)
            return
          }
          return false
        })
      }}
    >
      {inputs}
      <label>
        {t('avatar')}
        <Input name="avatar" maxLength={2048} defaultValue={draft?.avatar} />
      </label>
      <AudienceFields policy={draft?.policy} />
      {saved && (
        <>
          <p>{t('draftNumber', { version: saved.draft_version ?? 1 })}</p>
          {saved.duplicate && <p role="alert">{t('duplicateSpecialist')}</p>}
          {changed ? <p role="status">{t('unchecked')}</p> : <SpecialistStatus record={saved} />}
        </>
      )}
      <label>
        {t('notes')}
        <Input name="notes" maxLength={2000} />
      </label>
      <div className="flex flex-wrap gap-2">
        <Button variant="outline" type="submit" value="save">
          {t('save')}
        </Button>
        <Button variant="outline" type="submit" value="check">
          {t('saveAndCheck')}
        </Button>
        <Button type="submit" value="publish" disabled={!verified}>
          {t('publish')}
        </Button>
      </div>
    </form>
  )
}
