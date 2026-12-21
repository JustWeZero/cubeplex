import { useState } from 'react'
import type { Conversation } from '@cubeplex/core'
import { useTranslations } from 'next-intl'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'

import { selectClass } from './ProfileEditor'

type Inputs = Record<string, string | number | boolean>

export function SingleRun({
  form,
  hasTask,
  submit,
}: {
  form: NonNullable<Conversation['single_run']>
  hasTask: boolean
  submit: (content: string, inputs: Inputs) => Promise<void>
}) {
  const t = useTranslations('agentCenter')
  const [state, setState] = useState<'ready' | 'sending' | 'done' | 'error'>('ready')
  if (form.submitted || hasTask || state === 'done') {
    return <p className="text-center text-sm text-muted-foreground">{t('runReadOnly')}</p>
  }
  const entries = Object.entries(form.fields)
  return (
    <form
      className="mx-auto grid max-h-[50dvh] max-w-2xl gap-3 overflow-y-auto p-1 text-sm"
      onSubmit={async (event) => {
        event.preventDefault()
        if (state === 'sending') return
        const data = new FormData(event.currentTarget)
        const inputs: Inputs = Object.create(null)
        for (const [name, field] of entries) {
          const value = String(data.get(name) ?? '')
          if (value !== '')
            inputs[name] =
              field.type === 'number'
                ? Number(value)
                : field.type === 'boolean'
                  ? value === 'true'
                  : value
        }
        const content =
          form.protocol === 'workflow'
            ? String(inputs.query ?? t('runOnce'))
            : String(data.get('task')).trim()
        setState('sending')
        try {
          await submit(content, inputs)
          setState('done')
        } catch {
          setState('error')
        }
      }}
    >
      {form.protocol !== 'workflow' && (
        <label>
          {t('runTask')}
          <Textarea name="task" required />
        </label>
      )}
      {entries.map(([name, field]) => (
        <label key={name} className="grid gap-1 break-words">
          {field.description || name}
          {field.required && ' *'}
          {field.type === 'boolean' || field.enum ? (
            <select name={name} required={field.required} className={selectClass}>
              <option value="">—</option>
              {field.type === 'boolean' ? (
                <>
                  <option value="true">{t('runYes')}</option>
                  <option value="false">{t('runNo')}</option>
                </>
              ) : (
                field.enum?.map((value) => <option key={value}>{value}</option>)
              )}
            </select>
          ) : field.type === 'number' ? (
            <Input name={name} type="number" step="any" required={field.required} />
          ) : (
            <Textarea name={name} required={field.required} maxLength={field.max_length} />
          )}
        </label>
      ))}
      {state === 'error' && (
        <p role="alert" className="text-destructive">
          {t('runError')}
        </p>
      )}
      <Button type="submit" disabled={state === 'sending'}>
        {t('runOnce')}
      </Button>
    </form>
  )
}
