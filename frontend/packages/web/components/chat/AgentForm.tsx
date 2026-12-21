import {
  type Conversation,
  type UploadingFile,
  createApiClient,
  useConversationStore,
} from '@cubeplex/core'
import { useRouter } from 'next/navigation'
import { toast } from 'sonner'
import { useWorkspaceContext } from '@/hooks/useWorkspaceContext'
import { useTranslations } from 'next-intl'
import { useState } from 'react'
import { Button } from '@/components/ui/button'

export type AgentForm = NonNullable<Conversation['agent_form']>

export function supportsAgentField(type: string) {
  return [
    'select',
    'text-input',
    'paragraph',
    'number',
    'checkbox',
    'boolean',
    'file',
    'file-list',
  ].includes(type)
}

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
  staging: {
    status: UploadingFile['status']
    serverFile?: Pick<
      NonNullable<UploadingFile['serverFile']>,
      'id' | 'filename' | 'kind' | 'size_bytes' | 'mime_type'
    >
  }[],
  trial = false,
) {
  const t = useTranslations('specialists')
  const [values, setValues] = useState<Record<string, string>>({})
  const [selections, setSelections] = useState<Record<string, string[]>>({})
  if (!form || !agentId) return { blocked: false }
  const inputs: Record<string, string | string[] | number | boolean> = Object.create(null)
  const files = staging.flatMap((item) =>
    item.status === 'done' && item.serverFile ? [item.serverFile] : [],
  )
  const assigned = new Set<string>()
  type Limits = NonNullable<AgentForm['file_upload']> | AgentForm['user_input_form'][number][string]
  const size = (kind: string) =>
    form.system_parameters?.[
      ['image', 'audio', 'video'].includes(kind) ? kind + '_file_size_limit' : 'file_size_limit'
    ]
  function rules(spec: Limits, count?: number) {
    const local =
      Array.isArray(spec.allowed_file_upload_methods) &&
      spec.allowed_file_upload_methods.includes('local_file')
    const types = Array.isArray(spec.allowed_file_types)
      ? spec.allowed_file_types.filter((x) => typeof x === 'string')
      : []
    const extensions = Array.isArray(spec.allowed_file_extensions)
      ? spec.allowed_file_extensions
          .filter((x) => typeof x === 'string')
          .map((x) => x.trim().toLowerCase().replace(/^\./, ''))
      : []
    const hint =
      local && types.length
        ? [
            count != null && t('fileLimit', { count }),
            ...types.map((kind) => (size(kind) != null ? kind + ' ≤ ' + size(kind) + ' MB' : kind)),
            ...extensions.map((x) => '.' + x),
          ]
            .filter(Boolean)
            .join(' · ')
        : t('noUpload')
    function valid(group: typeof files) {
      return (
        (count == null || group.length <= count) &&
        group.every((file) => {
          const ext = file.filename.split('.').pop()?.toLowerCase() ?? ''
          const media = file.mime_type.split('/')[0]
          const kind = ['audio', 'video', 'image'].includes(media)
            ? media
            : file.kind === 'document' || ['doc', 'xls', 'ppt', 'pptx'].includes(ext)
              ? 'document'
              : 'custom'
          const max = size(kind)
          return (
            local &&
            (types.includes(kind) || types.includes('custom')) &&
            ((kind !== 'custom' &&
              types.includes(kind) &&
              (!extensions.length || types.includes('custom'))) ||
              extensions.includes(ext)) &&
            (max == null || file.size_bytes <= max * 1048576)
          )
        })
      )
    }
    return { hint, valid }
  }
  let fileError = staging.some((item) => item.status === 'error')
  let blocked = false
  const controls = []
  for (const entry of first ? form.user_input_form : []) {
    const [type, field] = Object.entries(entry)[0]
    const { variable: name, required, max_length: limit } = field
    const label = typeof field.label === 'string' && field.label ? field.label : name
    if (
      (type === 'file' || type === 'file-list') &&
      typeof required === 'boolean' &&
      (field.default == null ||
        field.default === '' ||
        (Array.isArray(field.default) && !field.default.length)) &&
      !(field.hide && required)
    ) {
      if (field.hide) continue
      const selected = files.filter(
        (file) => Object.hasOwn(selections, name) && selections[name].includes(file.id),
      )
      const rule = rules(field, type === 'file' ? 1 : limit)
      if (!rule.valid(selected)) fileError = true
      if (!selected.length && required) blocked = true
      if (selected.length)
        inputs[name] = type === 'file' ? selected[0].id : selected.map((file) => file.id)
      selected.forEach((file) => assigned.add(file.id))
      controls.push(
        <fieldset key={name} className="min-w-0 space-y-1">
          <legend>
            {label}
            {required && ' *'}
          </legend>
          <p className="text-xs text-muted-foreground">
            {t('chooseFiles')} {rule.hint}
          </p>
          {files.map((file) => {
            const ids = selected.map((x) => x.id)
            return (
              <label key={file.id} className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={ids.includes(file.id)}
                  onChange={(e) =>
                    setSelections({
                      ...selections,
                      [name]: e.target.checked
                        ? type === 'file'
                          ? [file.id]
                          : [...ids, file.id]
                        : ids.filter((id) => id !== file.id),
                    })
                  }
                />
                {file.filename}
              </label>
            )
          })}
        </fieldset>,
      )
      continue
    }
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
      !supportsAgentField(type) ||
      type === 'file' ||
      type === 'file-list' ||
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
      className: 'w-full rounded-md border bg-background px-2 py-1 text-base md:text-sm',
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
  const turn = files.filter((file) => !assigned.has(file.id))
  const policy = form.file_upload?.enabled
    ? rules(form.file_upload, form.file_upload.number_limits)
    : null
  if (turn.length && !policy?.valid(turn)) fileError = true
  const notice = (
    <>
      {policy && (
        <p className="text-xs text-muted-foreground">
          {t('turnFiles')} {policy.hint}
        </p>
      )}
      {!policy && turn.length > 0 && <p>{t('noTurnFiles')}</p>}
      {fileError && (
        <p role="alert" className="text-destructive">
          {t('badFiles')}
        </p>
      )}
    </>
  )
  if (!first)
    return {
      blocked: fileError,
      panel: (
        <>
          {!trial && <NewAgentChat agentId={agentId} />}
          {notice}
        </>
      ),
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
      {notice}
      {blocked && <p className="text-destructive">{t('checkInputs')}</p>}
    </section>
  )
  return { blocked: blocked || fileError, inputs, panel, assigned }
}
