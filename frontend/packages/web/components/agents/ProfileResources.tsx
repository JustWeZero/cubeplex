'use client'

import { useState } from 'react'
import { useAuthStore } from '@cubeplex/core'
import useSWR from 'swr'
import { useTranslations } from 'next-intl'
import { Input } from '@/components/ui/input'
import { Button } from '@/components/ui/button'
import { profileRequest, type ProfileDraft } from '@/lib/api/agents'

interface Option {
  id: string
  name: string
}
interface Catalog {
  items: {
    disabled?: boolean
    enabled?: boolean
    template: { name: string }
    connector: { connector_id: string; tools: { name: string }[] } | null
  }[]
}
type Skill = Option & { installed_version: string | null }
type Version = { id: string; version: string }
type Entry = { id: string; env_name: string; workspace_env_id?: string; status?: string }

function toolValue({ connector_id, name }: { connector_id: string; name: string }) {
  return JSON.stringify({ connector_id, name })
}
async function resources(root: string) {
  const [catalog, skills] = await Promise.all([
    profileRequest<Catalog>(root + '/mcp/catalog'),
    profileRequest<Skill[]>(root + '/skills'),
  ])
  const tools = catalog.items.flatMap(({ template, connector, disabled, enabled }) =>
    !connector || disabled || enabled === false
      ? []
      : connector.tools.map(({ name }) => ({
          id: toolValue({ connector_id: connector.connector_id, name }),
          name: [template.name, name, connector.connector_id].join(' · '),
        })),
  )
  const versions = await Promise.all(
    skills
      .filter((s) => s.installed_version)
      .map(async (s) => {
        const path = root + '/skills/' + s.id
        const available =
          root === '/api/v1/admin'
            ? (await profileRequest<{ versions: Version[] }>(path)).versions
            : await profileRequest<Version[]>(path + '/versions')
        return available
          .filter((v) => v.version === s.installed_version)
          .map((v) => ({ id: v.id, name: s.name + ' · ' + v.version }))
      }),
  )
  return { tools, skills: versions.flat() }
}

function Choices({
  label,
  name,
  options,
  selected = [],
}: {
  label: string
  name: string
  options: Option[]
  selected?: string[]
}) {
  const t = useTranslations('agentCenter')
  const missing = selected.filter((id) => !options.some((o) => o.id === id))
  return (
    <fieldset className="grid gap-2">
      <legend>{label}</legend>
      {[...options, ...missing.map((id) => ({ id, name: t('unavailable') + ' · ' + id }))].map(
        (o) => (
          <label key={o.id}>
            <input
              name={name}
              type="checkbox"
              value={o.id}
              defaultChecked={selected.includes(o.id)}
            />{' '}
            {o.name}
          </label>
        ),
      )}
      {!options.length && !missing.length && <p className="text-muted-foreground">{t('none')}</p>}
    </fieldset>
  )
}

export function ProfileResources({
  root,
  id,
  draft,
}: {
  root: string
  id?: string
  draft?: ProfileDraft
}) {
  const t = useTranslations('agentCenter')
  const user = useAuthStore((s) => s.user?.id)
  const { data, error, mutate } = useSWR(['profileResources', root, user], () => resources(root))
  return (
    <>
      {error && (
        <p role="alert">
          {t('resourceError')}{' '}
          <Button type="button" variant="outline" onClick={() => void mutate()}>
            {t('retry')}
          </Button>
        </p>
      )}
      {!data && !error && <p>{t('loading')}</p>}
      <Choices
        label="MCP"
        name="mcp"
        options={data?.tools ?? []}
        selected={draft?.mcp_tools?.map(toolValue)}
      />
      <Choices
        label="Skills"
        name="skills"
        options={data?.skills ?? []}
        selected={draft?.skill_version_ids}
      />
      {id ? <Environment root={root} id={id} selected={draft?.env_ids} /> : <p>{t('afterSave')}</p>}
    </>
  )
}

function Environment({ root, id, selected }: { root: string; id: string; selected?: string[] }) {
  const t = useTranslations('agentCenter')
  const url = root + '/agents/' + id + '/environment'
  const user = useAuthStore((s) => s.user?.id)
  const { data, error, mutate } = useSWR([url, user], async () => {
    const entries = await profileRequest<Entry[]>(url)
    const shared =
      root === '/api/v1/admin'
        ? []
        : (await profileRequest<{ entries: Entry[] }>(root + '/sandbox-env/workspace')).entries
    return {
      entries,
      shared: shared.filter(
        (e) => e.status === 'valid' && !entries.some((item) => item.workspace_env_id === e.id),
      ),
    }
  })
  const [source, setSource] = useState('')
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  const [added, setAdded] = useState<string[]>([])
  return (
    <>
      <Choices
        label={t('environment')}
        name="env"
        options={data?.entries.map((e) => ({ id: e.id, name: e.env_name + ' · ' + e.id })) ?? []}
        selected={[...(selected ?? []), ...added]}
      />
      {error && <p role="alert">{t('resourceError')}</p>}
      {data && (
        <details>
          <summary>{t('addVariable')}</summary>
          <div className="grid gap-2">
            {!!data.shared.length && (
              <label>
                {t('workspaceVar')}
                <select
                  className="block w-full rounded-md border bg-background p-2"
                  value={source}
                  onChange={(e) => setSource(e.target.value)}
                >
                  <option value="">{t('localVar')}</option>
                  {data.shared.map((e) => (
                    <option key={e.id} value={e.id}>
                      {e.env_name}
                    </option>
                  ))}
                </select>
              </label>
            )}
            {!source && (
              <>
                <label>
                  {t('variable')}
                  <Input name="envName" />
                </label>
                <label>
                  {t('variableValue')}
                  <Input type="password" autoComplete="new-password" name="envValue" />
                </label>
                <label>
                  {t('hosts')}
                  <Input name="hosts" />
                </label>
              </>
            )}
            {failed && <p role="alert">{t('variableError')}</p>}
            <Button
              type="button"
              variant="outline"
              disabled={busy}
              onClick={async (e) => {
                const form = e.currentTarget.form!
                const values = new FormData(form)
                setBusy(true)
                setFailed(false)
                try {
                  const entry = await profileRequest<Entry>(
                    url,
                    'POST',
                    source
                      ? { workspace_env_id: source }
                      : {
                          env_name: values.get('envName'),
                          secret_value: values.get('envValue'),
                          hosts: String(values.get('hosts'))
                            .split(/[,，\s]+/)
                            .filter(Boolean),
                        },
                  )
                  setAdded((items) => [...items, entry.id])
                  setSource('')
                  for (const key of ['envName', 'envValue', 'hosts']) {
                    const input = form.elements.namedItem(key)
                    if (input instanceof HTMLInputElement) input.value = ''
                  }
                  await mutate()
                } catch {
                  setFailed(true)
                } finally {
                  setBusy(false)
                }
              }}
            >
              {t('addVariable')}
            </Button>
          </div>
        </details>
      )}
    </>
  )
}
