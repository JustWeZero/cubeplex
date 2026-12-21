'use client'

import Link from 'next/link'
import { useRouter } from 'next/navigation'
import { useTranslations } from 'next-intl'
import { useState } from 'react'
import useSWR from 'swr'
import { toast } from 'sonner'
import { useAuthStore, useWorkspaceStore, type SuperagentModel } from '@cubeplex/core'
import {
  DraftConflict,
  profileRequest,
  type ProfileRecord,
  type ProfileKind,
} from '@/lib/api/agents'
import { fetchWorkspaceModelPresets } from '@/lib/api/presets'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ListDetailLayout } from '@/components/shared/ListDetailLayout'
import { RailCard } from '@/components/shared/RailCard'
import { SectionHeader } from '@/components/shared/SectionHeader'
import { ConnectionEditor, type Connection, checkLabel } from './ConnectionEditor'
import { Distribution } from './Distribution'
import { CandidateBoard, PublishedCandidates } from './CandidateBoard'
import { SpecialistEditor, SpecialistStatus } from './SpecialistEditor'
import { AudienceFields, audience, ProfileEditor, selectClass, type Option } from './ProfileEditor'

type Selection = { id?: string; edit?: boolean }
type CatalogData = {
  rows: ProfileRecord[]
  models: SuperagentModel[]
  connections: Connection[]
  spaces: Option[]
  orgAdmin: boolean
}
type Actions = {
  row: ProfileRecord
  path: string
  run: (action: () => Promise<void | false>, refresh?: boolean) => void
  open: (id: string) => void
}
type CatalogProps = Selection & {
  manage: boolean
  root: string
  base: string
  settings?: string
  endpoint: (kind?: ProfileKind) => string
  catalog: import('swr').SWRResponse<CatalogData>
  actions: (props: Actions) => React.ReactNode
}

export function WorkspaceAgents({ wsId, ...selection }: Selection & { wsId: string }) {
  const admin = useWorkspaceStore((s) => s.workspaces.find((w) => w.id === wsId)?.role === 'admin')
  const user = useAuthStore((s) => s.user?.id)
  const root = '/api/v1/ws/' + encodeURIComponent(wsId)
  const settings = '/w/' + wsId + '/settings?tab=agents'
  const catalog = useSWR<CatalogData>(
    ['agentCenter', root, user, admin],
    async () => {
      const get = (path: string) => profileRequest<ProfileRecord[]>(root + path)
      const suffix = admin ? '/manage' : ''
      const [supervisors, native, external, sources, models, connections, access] =
        await Promise.all([
          get('/superagents' + suffix),
          get('/agents'),
          get('/external-workers' + suffix),
          admin ? get('/distributed-workers') : [],
          profileRequest<SuperagentModel[]>(root + '/superagent-models'),
          admin ? profileRequest<Connection[]>(root + '/external-agents') : [],
          profileRequest<{ is_admin: boolean }>('/api/v1/admin/me'),
        ])
      const local = native
        .filter((r) => !admin || r.draft)
        .map((r) => ({ ...r, kind: 'native' as const }))
      return {
        rows: [...supervisors, ...local, ...external, ...sources],
        models,
        spaces: [],
        connections,
        orgAdmin: access.is_admin,
      }
    },
    {
      dedupingInterval: 0,
      revalidateOnFocus: !selection.id,
      revalidateOnReconnect: !selection.id,
    },
  )
  return (
    <CatalogView
      key={[wsId, user, admin].join('/')}
      manage={admin}
      base={'/w/' + wsId + '/agents'}
      root={root}
      settings={settings}
      catalog={catalog}
      endpoint={(kind) =>
        kind === 'supervisor'
          ? '/superagents'
          : kind === 'external'
            ? '/external-workers'
            : '/agents'
      }
      actions={(props) => (
        <WorkspaceActions
          {...props}
          wsId={wsId}
          settings={settings}
          connections={catalog.data?.connections ?? []}
        />
      )}
      {...selection}
    />
  )
}

export function OrganizationAgents(selection: Selection) {
  const user = useAuthStore((s) => s.user?.id)
  const root = '/api/v1/admin'
  const catalog = useSWR<CatalogData>(
    ['agentCenter', root, user],
    async () => {
      const [supervisors, workers, models, spaces, connections] = await Promise.all([
        profileRequest<ProfileRecord[]>(root + '/superagents'),
        profileRequest<ProfileRecord[]>(root + '/agents'),
        profileRequest<SuperagentModel[]>(root + '/superagent-models'),
        profileRequest<Option[]>(root + '/agent-workspaces'),
        profileRequest<Connection[]>(root + '/external-agents'),
      ])
      return { rows: [...supervisors, ...workers], models, spaces, connections, orgAdmin: true }
    },
    {
      dedupingInterval: 0,
      revalidateOnFocus: !selection.id,
      revalidateOnReconnect: !selection.id,
    },
  )
  return (
    <CatalogView
      key={user}
      manage
      base="/admin/agents"
      root={root}
      catalog={catalog}
      endpoint={(kind) => (kind === 'supervisor' ? '/superagents' : '/agents')}
      actions={({ row, path, run }) =>
        row.active_revision_id &&
        row.draft && (
          <Distribution
            row={row}
            url={path + '/distribution'}
            spaces={catalog.data?.spaces ?? []}
            run={run}
          />
        )
      }
      {...selection}
    />
  )
}

function WorkspaceActions({
  row,
  path,
  run,
  open,
  wsId,
  settings,
  connections,
}: Actions & {
  wsId: string
  settings: string
  connections: Connection[]
}) {
  const t = useTranslations('agentCenter')
  const router = useRouter()
  const kind = row.kind
  const native = kind === 'native'
  return (
    <>
      {row.available && kind === 'supervisor' && !row.is_default && (
        <Button
          variant="outline"
          onClick={() =>
            void run(async () => {
              await profileRequest(path + '/default', 'PUT')
            })
          }
        >
          {t('makeDefault')}
        </Button>
      )}
      {row.source_agent_id && (
        <>
          <p>{t('readonly')}</p>
          <form
            className="grid gap-3"
            onSubmit={(e) => {
              e.preventDefault()
              const body = audience(new FormData(e.currentTarget))
              void run(async () => {
                await profileRequest(path + (native ? '/restriction' : '/policy'), 'PUT', body)
              })
            }}
          >
            <AudienceFields policy={row.policy} />
            <Button variant="outline">{t('restrict')}</Button>
          </form>
          <CopyWorker
            wsId={wsId}
            key={row.active_revision_id}
            row={row}
            connections={connections}
            copy={(query, body) =>
              void run(async () => {
                const saved = await profileRequest<ProfileRecord>(
                  path + '/copy' + query,
                  'POST',
                  body,
                )
                if (native && settings) router.push(settings + '&agent=' + saved.id)
                else open(saved.id + '/edit')
              })
            }
          />
        </>
      )}
    </>
  )
}

function CatalogView(props: CatalogProps) {
  const { id, edit, manage, base, root, settings } = props
  const t = useTranslations('agentCenter')
  const router = useRouter()
  const { data, error, mutate } = props.catalog
  const [busy, setBusy] = useState(false)
  const [generation, setGeneration] = useState(0)
  const [failure, setFailure] = useState('')
  if (error)
    return (
      <div className="p-6" role="alert">
        {t('failed')} <Button onClick={() => void mutate()}>{t('retry')}</Button>
      </div>
    )
  if (!data) return <p className="p-6">{t('loading')}</p>
  const { rows, models, connections, spaces } = data
  const connection = connections.find((c) => c.id === id)
  const row = rows.find((r) => r.id === id)
  const create =
    edit &&
    manage &&
    (['supervisor', 'external', 'native'] as const).find(
      (k) => id === 'new-' + k && (!settings || k !== 'native'),
    )
  const kind = create || row?.kind
  const path = root + props.endpoint(kind) + (row ? '/' + row.id : '')
  const native = settings && kind === 'native'
  const workers = rows.filter((r) => r.kind !== 'supervisor' && r.active_revision_id)
  const open = (id: string) => router.push(base + '/' + id)
  async function run(action: () => Promise<void | false>, refresh = true) {
    setBusy(true)
    setFailure('')
    try {
      if ((await action()) === false) return
      if (refresh) {
        await mutate()
        setGeneration((n) => n + 1)
        toast.success(t('saved'))
      }
    } catch (e) {
      setFailure(
        e instanceof DraftConflict ? t('conflict') : e instanceof Error ? e.message : t('failed'),
      )
    } finally {
      setBusy(false)
    }
  }
  const status = (r: ProfileRecord) =>
    [
      r.source_agent_id ? t('organization') : settings && manage ? t('private') : null,
      !r.active_revision_id
        ? t('draft')
        : settings && r.available !== undefined
          ? t(r.available ? 'available' : 'unavailable')
          : t('published'),
      r.is_default ? t('default') : null,
    ]
      .filter(Boolean)
      .join(' · ')
  const list = (
    <div className="grid gap-4 text-sm">
      {(['supervisor', 'native', 'external'] as const).map((k) => {
        const entries = rows.filter((r) => r.kind === k)
        if (!entries.length && !manage) return null
        return (
          <section key={k} className="grid gap-2">
            <div className="flex items-center justify-between">
              <h3 className="font-medium">{t(k)}</h3>
              {manage && (
                <Link
                  className="text-primary hover:underline"
                  href={k === 'native' && settings ? settings : base + '/new-' + k + '/edit'}
                >
                  {t('new')}
                </Link>
              )}
            </div>
            {entries.map((r) => (
              <RailCard
                key={r.id}
                title={r.name}
                secondary={status(r)}
                selected={id === r.id}
                onSelect={() =>
                  r.kind === 'native' && settings && manage && !r.source_agent_id
                    ? router.push(settings + '&agent=' + r.id)
                    : open(r.id)
                }
              />
            ))}
          </section>
        )
      })}
      {manage && (
        <section className="grid gap-2">
          <div className="flex items-center justify-between">
            <h3 className="font-medium">{t('connections')}</h3>
            <Link className="text-primary hover:underline" href={base + '/new-connection/edit'}>
              {t('newConnection')}
            </Link>
          </div>
          {connections.map((c) => (
            <RailCard
              key={c.id}
              title={c.name}
              secondary={[c.kind, t(c.enabled ? 'enabled' : 'disabled'), t(checkLabel(c))].join(
                ' · ',
              )}
              selected={c.id === id}
              onSelect={() => open(c.id)}
            />
          ))}
        </section>
      )}
      {!rows.length && !connections.length && <p>{t('empty')}</p>}
      {data.orgAdmin ? (
        <Link className="hover:underline" href="/admin/models">
          {t('models')}
        </Link>
      ) : (
        <details>
          <summary>{t('models')}</summary>
          {models.map((m) => (
            <p key={m.model_id}>
              {m.provider_name} · {m.display_name}
            </p>
          ))}
        </details>
      )}
      <a className="hover:underline" href="/docs/guide">
        {t('docs')}
      </a>
    </div>
  )
  const detail = (
    <fieldset
      key={[id, generation].join('/')}
      disabled={busy}
      className="grid h-fit w-full min-w-0 max-w-7xl gap-4 break-words p-6 text-sm"
    >
      {failure && (
        <p role="alert" className="text-destructive">
          {failure}
        </p>
      )}
      {manage && (connection || id === 'new-connection') ? (
        <ConnectionEditor
          connection={connection}
          root={root}
          base={base}
          rows={rows}
          run={run}
          open={(key) => (key ? open(key) : router.push(base))}
        />
      ) : kind === 'external' && edit && manage && (create || row?.draft?.protocol) ? (
        <SpecialistEditor
          path={root + props.endpoint(kind)}
          record={row}
          run={run}
          refresh={() => void mutate()}
          open={open}
        />
      ) : kind && edit && manage && !native && (create || row?.draft) ? (
        <ProfileEditor
          root={root}
          id={row?.id}
          kind={kind}
          record={row}
          models={models}
          workers={workers}
          connections={connections}
          onSaved={(saved) =>
            void mutate(
              (current) =>
                current && {
                  ...current,
                  rows: current.rows.map((item) =>
                    item.id === saved.id ? { ...item, ...saved } : item,
                  ),
                },
              { revalidate: false },
            )
          }
          done={() => open(row!.id)}
          save={(body, version) =>
            void run(async () => {
              const saved = await profileRequest<ProfileRecord>(
                path + (row ? '/draft' : ''),
                row ? 'PUT' : 'POST',
                body,
                version,
              )
              open(saved.id)
            })
          }
        />
      ) : row ? (
        <>
          <h2 className="text-lg font-semibold">{row.name}</h2>
          <p className="text-muted-foreground">{status(row)}</p>
          <p>{row.draft?.description ?? row.description}</p>
          {row.draft?.protocol && <SpecialistStatus record={row} />}
          {kind === 'supervisor' &&
            (row.draft ? (
              <CandidateBoard workers={workers} ids={row.draft.worker_ids ?? []} name={row.name} />
            ) : (
              <PublishedCandidates path={path} name={row.name} />
            ))}
          {manage && row.draft && !native && (
            <>
              {row.draft.protocol === 'agent' && (
                <Button
                  variant="outline"
                  onClick={() =>
                    void run(async () => {
                      await profileRequest(path + '/check', 'POST', {}, row.draft_version)
                    })
                  }
                >
                  {t('refreshAgent')}
                </Button>
              )}
              <Link className="text-primary" href={base + '/' + row.id + '/edit'}>
                {t('edit')}
              </Link>
              {row.scope && (
                <p>
                  {t('impact')} ·{' '}
                  {row.scope === 'all'
                    ? t('every')
                    : spaces
                        .filter((s) => row.workspace_ids?.includes(s.id))
                        .map((s) => s.name)
                        .join(', ') || t('none')}
                </p>
              )}
              <form
                className="grid gap-3"
                onSubmit={(e) => {
                  e.preventDefault()
                  const fields = new FormData(e.currentTarget)
                  void run(async () => {
                    await profileRequest(
                      path + '/publish',
                      'POST',
                      Object.fromEntries(fields),
                      row.draft_version,
                    )
                  })
                }}
              >
                {kind === 'supervisor' && (
                  <>
                    <p>
                      {t('draftNumber', { version: row.draft_version ?? 1 })} ·{' '}
                      {t(row.draft.dispatch_mode ?? 'summary_only')}
                    </p>
                    <label>
                      {t('versionName')}
                      <Input name="version_name" maxLength={128} />
                    </label>
                  </>
                )}
                <label>
                  {t('notes')}
                  <Input name="notes" maxLength={2000} />
                </label>
                <Button
                  disabled={!!row.draft.protocol && (!row.last_check || !!row.last_check.error)}
                >
                  {t('publish')}
                </Button>
              </form>
              {row.revisions?.map((r) => (
                <div className="grid gap-2 border-t pt-3" key={r.id}>
                  <strong>
                    v{r.version} · {r.version_name || r.name}{' '}
                    {r.dispatch_mode && t(r.dispatch_mode)}{' '}
                    {r.id === row.active_revision_id && t('live')}
                  </strong>
                  <p>{r.notes}</p>
                  <Button
                    variant="outline"
                    onClick={() =>
                      void run(async () => {
                        await profileRequest(
                          path + '/revisions/' + r.id + '/restore',
                          'POST',
                          {},
                          row.draft_version,
                        )
                        open(row.id)
                      })
                    }
                  >
                    {t('restore')}
                  </Button>
                </div>
              ))}
            </>
          )}
          {manage && props.actions({ row, path, run, open })}
        </>
      ) : (
        <p>{t('unavailable')}</p>
      )}
    </fieldset>
  )
  return (
    <div className="flex h-full min-h-0 flex-1 flex-col">
      <SectionHeader title={t('title')} />
      <ListDetailLayout
        list={list}
        selected={!!id}
        detail={id ? detail : null}
        placeholder={t('choose')}
        backLabel={t('title')}
        onBack={() => router.push(base)}
      />
    </div>
  )
}

function CopyWorker({
  wsId,
  row,
  connections,
  copy,
}: {
  wsId: string
  row: ProfileRecord
  connections: Option[]
  copy: (query: string, body?: { revision_id: string; api_key?: string }) => void
}) {
  const t = useTranslations('agentCenter')
  const { kind, protocol, active_revision_id: revision } = row
  const { data } = useSWR(kind === 'native' ? ['copyPresets', wsId] : null, () =>
    fetchWorkspaceModelPresets(wsId),
  )
  if (protocol && revision) {
    return (
      <form
        className="grid gap-3"
        method="post"
        onSubmit={(event) => {
          event.preventDefault()
          const key = String(new FormData(event.currentTarget).get('api_key') || '')
          copy('', { revision_id: revision, api_key: key || undefined })
          event.currentTarget.reset()
        }}
      >
        <p className="break-all text-sm">
          {t('copyDestination', { protocol, endpoint: row.endpoint ?? '' })}
        </p>
        <label>
          {protocol === 'a2a' ? t('optionalPrivateKey') : t('privateKey')}
          <Input
            name="api_key"
            type="password"
            autoComplete="new-password"
            required={protocol !== 'a2a'}
          />
        </label>
        <Button>{t('copy')}</Button>
      </form>
    )
  }
  const options =
    kind === 'external' ? connections : data?.map((m) => ({ id: m.key, name: m.primary }))
  return (
    <form
      className="grid gap-3"
      onSubmit={(e) => {
        e.preventDefault()
        const query = new URLSearchParams()
        new FormData(e.currentTarget).forEach((v, k) => query.set(k, String(v)))
        copy(query.size ? '?' + query.toString() : '')
      }}
    >
      {kind !== 'supervisor' && (
        <label>
          {kind === 'external' ? t('connection') : t('model')}
          <select
            className={selectClass}
            required
            name={kind === 'external' ? 'connection_id' : 'model_id'}
          >
            <option value="">{t('choose')}</option>
            {options?.map((o) => (
              <option key={o.id} value={o.id}>
                {o.name}
              </option>
            ))}
          </select>
        </label>
      )}
      <Button>{t('copy')}</Button>
    </form>
  )
}
