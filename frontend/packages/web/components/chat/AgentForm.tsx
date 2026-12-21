import { type Conversation, createApiClient, useConversationStore } from '@cubeplex/core'
import { useRouter } from 'next/navigation'
import { toast } from 'sonner'
import { useWorkspaceContext } from '@/hooks/useWorkspaceContext'
import { useTranslations } from 'next-intl'
import { useState } from 'react'
import { Button } from '@/components/ui/button'

export type AgentForm = NonNullable<Conversation['agent_form']>

function NewAgentChat({ agentId }: { agentId: string }) {
  const { workspaceId } = useWorkspaceContext()
  const router = useRouter()
  const t = useTranslations('specialists')
  const [busy, setBusy] = useState(false)

  async function restart() {
    if (!workspaceId || busy) return
    setBusy(true)
    try {
      const client = createApiClient('')
      client.setWorkspaceId(workspaceId)
      const chat = await useConversationStore.getState().create(client, undefined, {
        directAgentId: agentId,
      })
      router.push('/w/' + workspaceId + '/conversations/' + chat.id)
    } catch {
      toast.error(t('failed'))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="flex flex-wrap items-center gap-2 pb-2 text-sm text-muted-foreground">
      <span>{t('savedInputs')}</span>
      <Button type="button" size="sm" variant="outline" disabled={busy} onClick={restart}>
        {t('restartChat')}
      </Button>
    </div>
  )
}

export function useAgentForm(
  agentId: string | null | undefined,
  form: AgentForm | null | undefined,
  first: boolean,
  suggest: (message: string) => void,
) {
  const t = useTranslations('specialists')
  const [values, setValues] = useState<Record<string, string>>({})
  if (!form || !agentId) return { blocked: false }
  if (!first) return { blocked: false, panel: <NewAgentChat agentId={agentId} /> }
  const inputs: Record<string, string | number | boolean> = Object.create(null)
  let blocked = false
  const controls = []
  for (const entry of form.user_input_form) {
    const [type, field] = Object.entries(entry)[0]
    const { variable: name, required, max_length: limit } = field
    const label = typeof field.label === 'string' && field.label ? field.label : name
    const bool = type === 'checkbox' || type === 'boolean'
    const choices = bool ? ['true', 'false'] : type === 'select' ? field.options : undefined
    const value = Object.hasOwn(values, name) ? values[name] : String(field.default ?? '')
    const missing = !value.trim()
    const invalid = missing
      ? required
      : (type === 'number' && !Number.isFinite(Number(value))) ||
        (limit != null && Array.from(value).length > limit) ||
        (Array.isArray(choices) && !choices.includes(value))
    if (
      (!bool && !['number', 'text-input', 'paragraph', 'select'].includes(type)) ||
      (type === 'select' &&
        (!Array.isArray(choices) ||
          !choices.length ||
          !choices.every((option) => typeof option === 'string'))) ||
      (field.hide && invalid) ||
      typeof required !== 'boolean'
    ) {
      blocked = true
      controls.push(
        <p role="alert" key={name} className="text-destructive">
          {t('unsupportedField', { name: label, type })}
        </p>,
      )
      continue
    }
    if (invalid) blocked = true
    if (!missing) inputs[name] = bool ? value === 'true' : type === 'number' ? Number(value) : value
    if (field.hide) continue
    const props = {
      value,
      required,
      'aria-invalid': invalid,
      className: 'w-full rounded-md border bg-background px-2 py-1 text-sm',
      onChange: (
        e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>,
      ) => setValues({ ...values, [name]: e.target.value }),
    }
    controls.push(
      <label key={name} className="grid gap-1">
        <span>
          {label}
          {required && ' *'}
        </span>
        {choices ? (
          <select {...props}>
            <option value="">—</option>
            {choices.map((choice) => (
              <option key={choice} value={choice}>
                {bool ? t(choice === 'true' ? 'yesValue' : 'noValue') : choice}
              </option>
            ))}
          </select>
        ) : type === 'paragraph' ? (
          <textarea {...props} rows={3} />
        ) : (
          <input {...props} type={type === 'number' ? 'number' : 'text'} step="any" />
        )}
      </label>,
    )
  }
  const panel = (
    <section className="max-h-[35dvh] space-y-2 overflow-y-auto pb-2 text-sm wrap-anywhere">
      <>
        <strong>
          {form.avatar} {form.name}
        </strong>
        {form.description && <p className="text-muted-foreground">{form.description}</p>}
        {typeof form.opening_statement === 'string' && <p>{form.opening_statement}</p>}
        {Array.isArray(form.suggested_questions) && (
          <div className="flex flex-wrap gap-2">
            {form.suggested_questions.map(
              (q, index) =>
                typeof q === 'string' && (
                  <Button
                    key={index}
                    type="button"
                    size="sm"
                    variant="outline"
                    className="h-auto whitespace-normal"
                    onClick={() => suggest(q)}
                  >
                    {q}
                  </Button>
                ),
            )}
          </div>
        )}
      </>
      {controls.length > 0 && (
        <details open>
          <summary className="cursor-pointer">{t('agentInputs')}</summary>
          <div className="grid gap-2 py-2 sm:grid-cols-2">{controls}</div>
        </details>
      )}
      {blocked && <p className="text-destructive">{t('checkInputs')}</p>}
    </section>
  )
  return { blocked, inputs, panel }
}
