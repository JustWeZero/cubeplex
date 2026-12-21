'use client'

import { useState } from 'react'
import { useTranslations } from 'next-intl'
import { Input } from '@/components/ui/input'
import { Button } from '@/components/ui/button'
import { profileRequest, type ProfileRecord } from '@/lib/api/agents'
import { AgentTrial } from './AgentTrial'
import { useAccess } from './AccessFields'
import { audience, AudienceFields } from './ProfileEditor'

export function SpecialistStatus({ record }: { record: ProfileRecord }) {
  const t = useTranslations('agentCenter')
  const check = record.last_check
  const capabilities = check?.capabilities
  const fields = capabilities?.user_input_form
  return (
    <section className="grid min-w-0 gap-2">
      <p role="status">
        {t(check ? (check.error ?? 'checked') : 'unchecked')}
        {check && ' · ' + new Date(check.checked_at).toLocaleString()}
      </p>
      {capabilities?.mode === 'agent' && fields && (
        <section className="grid min-w-0 gap-2 [overflow-wrap:anywhere]">
          <h3 className="font-medium">{t('publishedInputs')}</h3>
          {!fields.length && <p>{t('noAgentInputs')}</p>}
          {Object.entries(capabilities.form_changes ?? {}).map(([name, change]) => (
            <p key={name}>
              {name} · {t(change)}
            </p>
          ))}
          {fields.flatMap((entry) =>
            Object.entries(entry).map(([type, field]) => (
              <div key={field.variable} className="grid gap-1 border-b pb-2">
                <p>
                  {[
                    field.variable,
                    typeof field.label === 'string' && field.label,
                    type,
                    t(field.required ? 'required' : 'optional'),
                    field.default !== undefined &&
                      t('agentDefault') + ' ' + JSON.stringify(field.default),
                    field.options && JSON.stringify(field.options),
                  ]
                    .filter(Boolean)
                    .join(' · ')}
                </p>
                {![
                  'select',
                  'text-input',
                  'paragraph',
                  'number',
                  'checkbox',
                  'file',
                  'file-list',
                  'json_object',
                ].includes(type) && (
                  <p className="text-muted-foreground">{t('unsupportedInput')}</p>
                )}
              </div>
            )),
          )}
        </section>
      )}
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
  )
  const verified = !changed && saved?.last_check && !saved.last_check.error
  const editor = (
    <form
      className="grid min-w-0 gap-4"
      onChange={(e) => {
        if (
          ['secret', 'endpoint', 'timeout', 'remote', 'ca', 'allowAttachment'].includes(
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

  return (
    <>
      {editor}
      {verified &&
        saved?.draft?.protocol === 'agent' &&
        saved.last_check?.capabilities.user_input_form && (
          <AgentTrial
            key={saved.draft_version}
            path={path + '/' + saved.id + '/agent-trial'}
            record={saved}
          />
        )}
    </>
  )
}
