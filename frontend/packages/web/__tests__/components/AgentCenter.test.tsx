import { afterEach, it, expect, vi } from 'vitest'
import { cleanup, render as renderUI, screen, fireEvent, waitFor } from '@testing-library/react'
import type { ReactElement, ReactNode } from 'react'
import { SWRConfig } from 'swr'
import { NextIntlClientProvider } from 'next-intl'
import { useWorkspaceStore } from '@cubeplex/core'
import { AgentTrial } from '@/components/agents/AgentTrial'
import { SingleRun } from '@/components/agents/SingleRun'
import { WorkspaceAgents } from '@/components/agents/AgentCenter'
import en from '@/messages/en.json'
import zh from '@/messages/zh.json'

function render(ui: ReactElement) {
  return renderUI(ui, {
    wrapper: ({ children }: { children: ReactNode }) => (
      <SWRConfig value={{ provider: () => new Map() }}>{children}</SWRConfig>
    ),
  })
}

const push = vi.fn()
vi.mock('next/navigation', () => ({ useRouter: () => ({ push }) }))
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  useWorkspaceStore.setState({ workspaces: [] })
})

it('copies an organization assistant in the admin workspace and drops authority on switch', async () => {
  vi.stubGlobal('matchMedia', () => ({
    matches: true,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }))
  const workspace = { name: 'Team', org_id: 'org' }
  useWorkspaceStore.setState({
    workspaces: [
      { ...workspace, id: 'a', role: 'admin' },
      { ...workspace, id: 'b', role: 'member' },
    ],
  })
  const calls: string[] = []
  vi.stubGlobal('fetch', async (url: string) => {
    calls.push(url)
    if (url.endsWith('/copy')) return Response.json({ id: 'local' })
    if (url.endsWith('/admin/me')) return Response.json({ is_admin: false })
    if (url.endsWith('/a/superagents/manage'))
      return Response.json([
        {
          id: 'x',
          name: 'Private to A',
          kind: 'supervisor',
          active_revision_id: 'r',
          available: true,
          source_agent_id: 'source',
          policy: { enabled: true, member_access: 'all', allowed_user_ids: [] },
        },
      ])
    return Response.json([])
  })
  const page = (wsId: string) => (
    <NextIntlClientProvider locale="en" messages={en}>
      <WorkspaceAgents wsId={wsId} id="x" />
    </NextIntlClientProvider>
  )
  const view = render(page('a'))
  fireEvent.click(await screen.findByRole('button', { name: 'Copy to private draft' }))
  await waitFor(() => expect(push).toHaveBeenCalledWith('/w/a/agents/local/edit'))
  expect(calls).toContain('/api/v1/ws/a/superagents/x/copy')
  view.rerender(page('b'))
  await waitFor(() => expect(calls).toContain('/api/v1/ws/b/superagents'))
  expect(calls).not.toContain('/api/v1/ws/b/superagents/manage')
  expect(screen.queryByText('Private to A')).toBeNull()
})

it.each([
  ['zh', zh],
  ['en', en],
] as const)(
  'requires fresh consent after a distribution conflict (%s)',
  async (locale, messages) => {
    const { Distribution } = await import('@/components/agents/Distribution')
    let preview = 0
    const grants: unknown[] = []
    vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
      if (url.endsWith('/preview'))
        return Response.json({
          token: String(++preview),
          workspaces: { a: [{ kind: 'worker', id: 'editor', status: 'grantable' }] },
        })
      grants.push(JSON.parse(String(init.body)))
      return Response.json({ detail: 'Dependencies changed' }, { status: 409 })
    })
    render(
      <NextIntlClientProvider locale={locale} messages={messages}>
        <Distribution
          row={{
            id: 's',
            name: 'S',
            kind: 'supervisor',
            active_revision_id: 'r',
            workspace_ids: ['a'],
          }}
          url="/api/v1/admin/superagents/s/distribution"
          spaces={[{ id: 'a', name: 'Public' }]}
          run={(action) => {
            void action().catch(() => {})
          }}
        />
      </NextIntlClientProvider>,
    )
    fireEvent.click(screen.getByText(messages.agentCenter.preview))
    const consent = await screen.findByLabelText(/editor/)
    fireEvent.click(screen.getByText(messages.agentCenter.confirm))
    expect(grants).toEqual([])
    fireEvent.click(consent)
    fireEvent.click(screen.getByText(messages.agentCenter.confirm))
    await waitFor(() =>
      expect(grants).toEqual([expect.objectContaining({ token: '1', confirmed_ids: ['editor'] })]),
    )
    await waitFor(() => expect(preview).toBe(2))
    expect(screen.getByRole('alert').textContent).toBe(messages.agentCenter.expired)
    expect((screen.getByLabelText(/editor/) as HTMLInputElement).checked).toBe(false)
  },
)

it.each(['workflow', 'chatflow'])('maps %s fields without sending saved keys', async (kind) => {
  const { OrganizationAgents } = await import('@/components/agents/AgentCenter')
  const writes: [string, string, unknown][] = []
  vi.stubGlobal('matchMedia', () => ({
    matches: true,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }))
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (init.method !== 'GET')
      writes.push([url, String(init.method), JSON.parse(String(init.body))])
    if (url.endsWith('/admin/agents'))
      return Response.json([
        {
          id: 'conn',
          name: 'Planner',
          kind: 'external',
          draft: {
            name: 'Planner',
            protocol: kind,
            endpoint: 'https://private/v1',
            timeout_seconds: 20,
            description: 'Plan',
            input_mapping: {},
          },
          draft_version: 1,
          last_check: {
            checked_at: '2026-12-17',
            capabilities: {
              user_input_form: [
                {
                  select: {
                    variable: 'department',
                    required: true,
                    options: ['Sales', 'Research'],
                  },
                },
              ],
            },
          },
        },
      ])
    return Response.json([])
  })
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <OrganizationAgents id="conn" edit />
    </NextIntlClientProvider>,
  )
  fireEvent.change(await screen.findByLabelText(/department.*Sales.*Research/), {
    target: { value: 'team' },
  })
  fireEvent.change(screen.getByLabelText('Field description · department'), {
    target: { value: 'Employee team' },
  })
  fireEvent.click(screen.getByText(en.agentCenter.save))
  await waitFor(() =>
    expect(writes).toEqual([
      [
        '/api/v1/admin/agents/conn/draft',
        'PUT',
        expect.objectContaining({
          input_mapping: { department: 'team' },
          field_descriptions: { department: 'Employee team' },
        }),
      ],
    ]),
  )
  expect(writes[0][2]).not.toHaveProperty('api_key')
})

it('pins an installed Skill version and distinguishes same-named MCP tools', async () => {
  const { ProfileEditor } = await import('@/components/agents/ProfileEditor')
  const save = vi.fn()
  vi.stubGlobal('fetch', async (url: string) => {
    if (url.endsWith('/mcp/catalog'))
      return Response.json({
        items: ['a', 'b'].map((id) => ({
          template: { name: 'Server ' + id },
          connector: { connector_id: id, tools: [{ name: 'search' }] },
        })),
      })
    if (url.endsWith('/skills'))
      return Response.json([{ id: 'sku', name: 'Writing', installed_version: 'v1' }])
    if (url.endsWith('/skills/sku'))
      return Response.json({
        versions: [
          { id: 'next', version: 'v2' },
          { id: 'old', version: 'v1' },
        ],
      })
    return Response.json([])
  })
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <ProfileEditor
        root="/api/v1/admin"
        kind="supervisor"
        models={[
          {
            provider_id: 'server',
            model_id: 'same',
            display_name: 'Same',
            provider_name: 'Server',
            max_tokens: 50,
            temperature_min: null,
            temperature_max: null,
            reasoning_modes: [],
            input_modalities: [],
            streaming: true,
            tools: true,
          },
        ]}
        workers={[]}
        save={save}
      />
    </NextIntlClientProvider>,
  )
  fireEvent.click(await screen.findByLabelText(/Server b.*search/))
  fireEvent.click(await screen.findByLabelText(/Writing.*v1/))
  fireEvent.change(screen.getByLabelText(/Verified model/), { target: { value: '0' } })
  fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Demo' } })
  fireEvent.change(screen.getByLabelText('Instructions'), { target: { value: 'Help' } })
  fireEvent.click(screen.getByText('Save draft'))
  expect(save).toHaveBeenCalledWith(
    expect.objectContaining({
      mcp_tools: [{ connector_id: 'b', name: 'search' }],
      skill_version_ids: ['old'],
    }),
  )
})

it('requires an explicit grant before delegating task files to a Dify Agent', async () => {
  const { SpecialistEditor } = await import('@/components/agents/SpecialistEditor')
  const writes: unknown[] = []
  vi.stubGlobal('fetch', async (_: string, init: RequestInit) => {
    writes.push(JSON.parse(String(init.body)))
    return Response.json({ id: 'saved' })
  })
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <SpecialistEditor
        path="/api/v1/admin/agents"
        refresh={vi.fn()}
        run={(f) => void f()}
        open={vi.fn()}
      />
    </NextIntlClientProvider>,
  )
  fireEvent.change(screen.getByLabelText(en.agentCenter.name), { target: { value: 'Assistant' } })
  fireEvent.change(screen.getByLabelText(en.agentCenter.endpoint), {
    target: { value: 'http://127.0.0.1:9999' },
  })
  fireEvent.change(screen.getByLabelText(en.agentCenter.protocol), { target: { value: 'agent' } })
  fireEvent.change(screen.getByLabelText(en.agentCenter.secret), { target: { value: 'test' } })
  const grant = screen.getByLabelText(en.agentCenter.allowTaskFiles) as HTMLInputElement
  expect(grant.checked).toBe(false)
  fireEvent.click(grant)
  fireEvent.click(screen.getByText(en.agentCenter.save))
  await waitFor(() =>
    expect(writes).toEqual([
      expect.objectContaining({ protocol: 'agent', allow_attachment: true }),
    ]),
  )
})

it('only submits a new specialist without a key for A2A', async () => {
  const { SpecialistEditor } = await import('@/components/agents/SpecialistEditor')
  const writes: unknown[] = []
  vi.stubGlobal('fetch', async (_: string, init: RequestInit) => {
    writes.push(JSON.parse(String(init.body)))
    return Response.json({ id: 'saved' })
  })
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <SpecialistEditor
        path="/api/v1/admin/agents"
        refresh={vi.fn()}
        run={(f) => void f()}
        open={vi.fn()}
      />
    </NextIntlClientProvider>,
  )
  fireEvent.change(screen.getByLabelText(en.agentCenter.name), { target: { value: 'Assistant' } })
  fireEvent.change(screen.getByLabelText(en.agentCenter.endpoint), {
    target: { value: 'http://127.0.0.1:9999' },
  })
  fireEvent.click(screen.getByText(en.agentCenter.save))
  expect(writes).toEqual([])
  fireEvent.change(screen.getByLabelText(en.agentCenter.protocol), { target: { value: 'a2a' } })
  fireEvent.click(screen.getByText(en.agentCenter.save))
  await waitFor(() =>
    expect(writes).toEqual([expect.objectContaining({ protocol: 'a2a', api_key: '' })]),
  )
})
it('autosaves the same candidates across canvas and list', async () => {
  vi.stubGlobal('matchMedia', () => ({
    matches: true,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }))
  const { OrganizationAgents } = await import('@/components/agents/AgentCenter')
  const model = { model_id: 'm', provider_id: 'p' }
  const record = {
    id: 'main',
    kind: 'supervisor',
    name: 'Lead',
    draft_version: 3,
    draft: { name: 'Lead', system_prompt: 'Plan', model, worker_ids: ['missing'] },
  }
  const writes: unknown[] = []
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (url.endsWith('/admin/superagents/main/draft')) {
      const draft = JSON.parse(String(init.body))
      writes.push([new Headers(init.headers).get('If-Match'), draft.worker_ids])
      return Response.json({ ...record, draft, draft_version: 3 + writes.length })
    }
    if (url.endsWith('/superagents')) return Response.json([record])
    if (url.endsWith('/agents'))
      return Response.json([
        { id: 'writer', kind: 'native', name: 'Writer', active_revision_id: 'r' },
      ])
    if (url.endsWith('/superagent-models'))
      return Response.json([{ ...model, reasoning_modes: [] }])
    if (url.endsWith('/catalog')) return Response.json({ items: [] })
    return Response.json([])
  })
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <OrganizationAgents id="main" edit />
    </NextIntlClientProvider>,
  )
  await screen.findByRole('button', { name: 'Add Writer' })
  fireEvent.change(screen.getByLabelText(en.agentCenter.workerSearch), {
    target: { value: 'unmatched' },
  })
  expect(screen.getByText(en.agentCenter.noMatches)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: en.agentCenter.clearSearch }))
  expect(writes).toEqual([])
  fireEvent.click(screen.getByRole('button', { name: 'Add Writer' }))
  expect(screen.getByText(en.agentCenter.allSelected)).toBeTruthy()
  await waitFor(() => expect(writes).toEqual([['3', ['missing', 'writer']]]))
  fireEvent.click(screen.getByRole('button', { name: 'List' }))
  fireEvent.click(screen.getByRole('button', { name: 'Remove Writer' }))
  await waitFor(() => expect(writes[1]).toEqual(['4', ['missing']]))
})

it('keeps workspace edits after a conflict until explicit replacement, even on Enter', async () => {
  vi.stubGlobal('matchMedia', () => ({
    matches: true,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }))
  useWorkspaceStore.setState({
    workspaces: [{ name: 'Test', org_id: 'org', id: 'conflict', role: 'admin' }],
  })
  const writes: unknown[] = []
  const model = { model_id: 'm', provider_id: 'p' }
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (url.endsWith('/conflict/superagents/main/draft')) {
      const draft = JSON.parse(String(init.body))
      writes.push([new Headers(init.headers).get('If-Match'), draft.name])
      if (writes.length === 1)
        return Response.json({ detail: { draft_version: 8 } }, { status: 412 })
      return Response.json({ id: 'main', draft, draft_version: 9 })
    }
    if (url.endsWith('/superagents/manage'))
      return Response.json([
        {
          id: 'main',
          kind: 'supervisor',
          name: 'Lead',
          draft_version: writes.length ? 8 : 3,
          draft: { name: writes.length ? 'Other' : 'Lead', system_prompt: 'Plan', model },
        },
      ])
    if (url.endsWith('/superagent-models'))
      return Response.json([{ ...model, reasoning_modes: [] }])
    if (url.endsWith('/catalog')) return Response.json({ items: [] })
    if (url.endsWith('/workspace')) return Response.json({ entries: [] })
    return Response.json([])
  })
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <WorkspaceAgents id="main" wsId="conflict" edit />
    </NextIntlClientProvider>,
  )
  const name = (await screen.findByLabelText('Name')) as HTMLInputElement
  fireEvent.change(name, { target: { value: 'Local' } })
  const retry = await screen.findByRole('button', { name: 'Replace server draft' })
  expect(name.value).toBe('Local')
  expect(screen.getByText(/"Other"/)).toBeTruthy()
  fireEvent.submit(name.form!)
  expect(writes).toEqual([['3', 'Local']])
  fireEvent.click(retry)
  await waitFor(() => expect(writes[1]).toEqual(['8', 'Local']))
})
it('opens published candidates for members without loading or mutating a draft', async () => {
  vi.stubGlobal('matchMedia', () => ({
    matches: true,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }))
  useWorkspaceStore.setState({
    workspaces: [{ name: 'Test', org_id: 'org', id: 'reader', role: 'member' }],
  })
  const calls: string[] = []
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    calls.push(init.method + ' ' + url)
    if (url.endsWith('/superagents'))
      return Response.json([
        {
          id: 'published',
          kind: 'supervisor',
          active_revision_id: 'live',
          name: 'Lead',
          available: true,
        },
      ])
    if (url.endsWith('/published/workers'))
      return Response.json([
        {
          id: 'w',
          kind: 'external',
          name: 'Worker',
          description: 'Write articles',
          input_fields: ['topic'],
          a2a: { skills: ['calculate'], inputs: ['text/plain'], outputs: ['application/json'] },
        },
      ])
    return Response.json([])
  })
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <WorkspaceAgents wsId="reader" id="published" edit />
    </NextIntlClientProvider>,
  )
  fireEvent.click(await screen.findByRole('button', { name: 'List' }))
  fireEvent.click(screen.getByRole('button', { name: 'Worker' }))
  expect(screen.getByText(/topic.*text\/plain/)).toBeTruthy()
  expect(screen.getByText(/application\/json/)).toBeTruthy()
  expect(screen.getByText(/calculate/)).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Remove Worker' })).toBeNull()
  expect(calls.filter((url) => url.includes('/superagents'))).toEqual([
    'GET /api/v1/ws/reader/superagents',
    'GET /api/v1/ws/reader/superagents/published/workers',
  ])
  expect(calls.every((url) => url.startsWith('GET '))).toBe(true)
})

it('continues only the same saved version and keeps old trials after reset', async () => {
  const { WorkspaceTrials } = await import('@/components/agents/WorkspaceTrials')
  const path = '/api/v1/ws/test/superagents/main/trials'
  const requests: unknown[] = []
  const history = {
    trial_id: 'old',
    conversation_id: 'conv',
    draft_version: 3,
    created_at: '2026-01-01T00:00:00Z',
  }
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (init.method === 'POST') {
      requests.push([url, JSON.parse(String(init.body)).draft_version])
      return Response.json(history)
    }
    return Response.json(
      url === path
        ? [history]
        : {
            ...history,
            messages: [],
            active_runs: [],
            pending_approvals: [],
            snapshot: { name: 'old' },
          },
    )
  })
  const renderVersion = (version: number) => (
    <NextIntlClientProvider locale="en" messages={en}>
      <WorkspaceTrials root="/api/v1/ws/test" id="main" version={version} disabled={false} />
    </NextIntlClientProvider>
  )
  const ui = render(renderVersion(3))
  fireEvent.click(screen.getByText('Run draft'))
  await screen.findByText(/2026/)
  const choose = () =>
    fireEvent.change(screen.getByLabelText('Trial history'), { target: { value: 'old' } })
  choose()
  await screen.findByText('Continue trial')
  const send = async (name: string) => {
    fireEvent.change(screen.getByLabelText('Enter a trial message'), { target: { value: 'test' } })
    fireEvent.click(screen.getByRole('button', { name }))
    await screen.findByText('Continue trial')
  }
  await send('Continue trial')
  expect(requests).toEqual([[path + '/old/messages', 3]])
  fireEvent.click(screen.getByText('Clear context'))
  choose()
  await screen.findByText('Continue trial')
  ui.rerender(renderVersion(4))
  fireEvent.change(screen.getByLabelText('Enter a trial message'), { target: { value: 'test2' } })
  fireEvent.click(screen.getByRole('button', { name: 'Start new trial' }))
  await waitFor(() =>
    expect(requests).toEqual([
      [path + '/old/messages', 3],
      [path, 4],
    ]),
  )
})

it('drops trial input and switches endpoints when an organization tester changes workspace', async () => {
  const { OrganizationTrials } = await import('@/components/agents/WorkspaceTrials')
  const team = { org_id: 'org', role: 'member' as const }
  const spaces = [
    { ...team, id: 'a', name: 'First' },
    { ...team, id: 'b', name: 'Second' },
  ]
  const calls: string[] = []
  vi.stubGlobal('fetch', async (url: string) => {
    if (url === '/api/v1/workspaces') return Response.json(spaces)
    calls.push(url)
    return Response.json([])
  })
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <OrganizationTrials id="main" version={1} disabled={false} />
    </NextIntlClientProvider>,
  )
  await screen.findByText('First')
  const select = screen.getByLabelText('Trial workspace')
  fireEvent.change(select, { target: { value: 'a' } })
  fireEvent.change(screen.getByLabelText('Enter a trial message'), { target: { value: 'private' } })
  fireEvent.change(select, { target: { value: 'b' } })
  expect((screen.getByLabelText('Enter a trial message') as HTMLTextAreaElement).value).toBe('')
  await waitFor(() =>
    expect(calls).toEqual([
      '/api/v1/admin/superagents/main/workspaces/a/trials',
      '/api/v1/admin/superagents/main/workspaces/b/trials',
    ]),
  )
})
it('links each trial log to its worker and stops only the inspected generation', async () => {
  const { WorkspaceTrials } = await import('@/components/agents/WorkspaceTrials')
  const history = {
    trial_id: 'old',
    conversation_id: 'conv',
    draft_version: 3,
    created_at: '2026-01-01T00:00:00Z',
  }
  const writes: unknown[] = []
  const task = {
    task_id: 'a',
    agent_id: 'w',
    goal: 'Review draft',
    status: 'failed',
    parent_task_id: 'root',
    elapsed_ms: 311,
    pause_reason: 'queue_timeout',
  }
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (init.method === 'POST') {
      writes.push([String(url), JSON.parse(String(init.body))])
      return Response.json({ accepted: true })
    }
    return Response.json(
      String(url).endsWith('/trials')
        ? [history]
        : {
            ...history,
            messages: [],
            active_runs: [{}],
            pending_approvals: [],
            execution_generation: 7,
            snapshot: { name: 'Old workflow' },
            workers: [
              { agent_id: 'w', name: 'Reader' },
              { agent_id: 'idle', name: 'Writer' },
            ],
            tasks: [
              {
                task_id: 'root',
                agent_id: 'supervisor',
                goal: 'Prepare report',
                status: 'running',
              },
              task,
              {
                ...task,
                task_id: 'b',
                goal: 'Review again',
                status: 'completed',
                result: 'Accepted',
                pause_reason: null,
              },
            ],
          },
    )
  })
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <WorkspaceTrials root="/api/v1/ws/test" id="main" version={4} disabled={false} />
    </NextIntlClientProvider>,
  )
  fireEvent.click(screen.getByText('Run draft'))
  await screen.findByText(/2026/)
  fireEvent.change(screen.getByLabelText('Trial history'), { target: { value: 'old' } })
  fireEvent.click(await screen.findByText('Review draft'))
  const node = screen.getByRole('button', { name: /Reader.*delegations/ })
  expect(node.getAttribute('aria-pressed')).toBe('true')
  expect(screen.queryByText('Prepare report')).toBeNull()
  expect(screen.getByText('Accepted')).toBeTruthy()
  expect(screen.getByText(/The queue timed out/)).toBeTruthy()
  expect(screen.getByText('Writer')).toBeTruthy()
  fireEvent.click(node)
  expect(screen.getByText('Prepare report')).toBeTruthy()
  expect(writes).toEqual([])
  fireEvent.click(screen.getByRole('button', { name: 'Stop trial' }))
  await waitFor(() =>
    expect(writes).toEqual([
      ['/api/v1/ws/test/conversations/conv/stop-all', { execution_generation: 7 }],
    ]),
  )
})

it('refreshes published Agent inputs against the current draft without a manual mapping', async () => {
  const { OrganizationAgents } = await import('@/components/agents/AgentCenter')
  vi.stubGlobal('matchMedia', () => ({
    matches: true,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }))
  const checks: unknown[] = []
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (url.endsWith('/admin/agents/bot/check')) {
      checks.push([
        init.method,
        new Headers(init.headers).get('If-Match'),
        JSON.parse(String(init.body)),
      ])
      return Response.json({})
    }
    if (url.endsWith('/agents'))
      return Response.json([
        {
          id: 'bot',
          kind: 'external',
          name: 'Helper',
          draft_version: 3,
          draft: { name: 'Helper', protocol: 'agent' },
          last_check: {
            checked_at: '2026-12-17',
            error: null,
            capabilities: {
              mode: 'agent',
              user_input_form: checks.length
                ? [
                    { checkbox: { variable: 'query', default: false, required: true } },
                    { boolean: { variable: 'enabled', required: true } },
                    { json_object: { variable: 'unknown' } },
                  ]
                : [],
              form_changes: checks.length ? { query: 'added' } : {},
            },
          },
        },
      ])
    return Response.json([])
  })
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <OrganizationAgents id="bot" />
    </NextIntlClientProvider>,
  )
  await screen.findByText(en.agentCenter.noAgentInputs)
  fireEvent.click(screen.getByRole('button', { name: en.agentCenter.refreshAgent }))
  await screen.findByText(/query · checkbox · Required · Default false/)
  expect(checks).toEqual([['POST', '3', {}]])
  expect(screen.getByText('query · Field added')).toBeTruthy()
  expect(screen.getByText(en.agentCenter.unsupportedInput).parentElement?.textContent).toContain(
    'unknown · json_object',
  )
})

it.each(['chatflow', 'workflow', 'hermes', 'a2a', 'agent'])(
  'opens a member %s without a supervisor in the selected workspace',
  async (protocol) => {
    vi.stubGlobal('matchMedia', () => ({
      matches: true,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }))
    const create = vi.fn()
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      if (url.endsWith('/external-workers'))
        return Response.json([
          {
            id: 'ask',
            kind: 'external',
            name: 'Ask',
            protocol,
            single_run_available: ['workflow', 'hermes', 'a2a'].includes(protocol),
            active_revision_id: 'r',
            available: true,
          },
        ])
      if (url.includes('/conversations')) {
        create(url, init?.method)
        return Response.json({ id: 'chat', direct_agent_id: 'ask', multi_agent: true })
      }
      if (url.endsWith('/admin/me')) return Response.json({ is_admin: false })
      return Response.json([])
    })
    render(
      <NextIntlClientProvider locale="en" messages={en}>
        <WorkspaceAgents wsId="b" id="ask" />
      </NextIntlClientProvider>,
    )
    fireEvent.click(await screen.findByRole('button', { name: 'Start using' }))
    await waitFor(() => expect(push).toHaveBeenCalledWith('/w/b/conversations/chat'))
    expect(create).toHaveBeenCalledWith('/api/v1/ws/b/conversations?direct_agent_id=ask', 'POST')
  },
)

it('submits typed workflow values once and retains them on failed admission', async () => {
  const submit = vi.fn().mockRejectedValueOnce(new Error()).mockResolvedValue(undefined)
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <SingleRun
        form={{
          protocol: 'workflow',
          fields: {
            cost: { type: 'number', required: true },
            paid: { type: 'boolean', required: true },
          },
        }}
        hasTask={false}
        submit={submit}
      />
    </NextIntlClientProvider>,
  )
  const run = screen.getByRole('button', { name: 'Run once' })
  fireEvent.click(run)
  expect(submit).not.toHaveBeenCalled()
  fireEvent.change(screen.getByRole('spinbutton'), { target: { value: '0' } })
  fireEvent.change(screen.getByRole('combobox'), { target: { value: 'false' } })
  fireEvent.click(run)
  await screen.findByRole('alert')
  fireEvent.click(run)
  await waitFor(() => expect(screen.queryByRole('button')).toBeNull())
  expect(submit).toHaveBeenLastCalledWith('Run once', { cost: 0, paid: false })
})

it('requires acknowledgement before sending draft inputs and reuses only the trial continuation', async () => {
  const requests: FormData[] = []
  vi.stubGlobal('fetch', async (_url: string, init: RequestInit) => {
    requests.push(init.body as FormData)
    return new Response('{"answer":"received","continuation":"session"}\n')
  })
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <AgentTrial
        path="/api/v1/admin/agents/demo/agent-trial"
        record={{
          id: 'demo',
          name: 'Demo',
          kind: 'external',
          active_revision_id: null,
          draft_version: 3,
          last_check: {
            checked_at: '',
            error: null,
            capabilities: {
              user_input_form: [
                { 'text-input': { variable: 'region', required: true, default: 'EU' } },
              ],
            },
          },
        }}
      />
    </NextIntlClientProvider>,
  )
  const t = en.agentCenter
  fireEvent.click(screen.getByText(t.trial, { selector: 'summary' }))
  const input = screen.getByLabelText(t.trialMessage)
  fireEvent.change(input, { target: { value: 'hello' } })
  const send = screen.getByRole('button', { name: t.trial })
  fireEvent.click(send)
  expect(requests).toHaveLength(0)
  fireEvent.click(screen.getByLabelText(t.agentTrialWarning))
  fireEvent.click(send)
  await screen.findByText('received')
  expect(JSON.parse(String(requests[0].get('payload')))).toMatchObject({
    version: 3,
    inputs: { region: 'EU' },
    confirmed: true,
  })
  fireEvent.change(input, { target: { value: 'more' } })
  fireEvent.click(screen.getByRole('button', { name: t.continueTrial }))
  await waitFor(() => expect(requests).toHaveLength(2))
  expect(JSON.parse(String(requests[1].get('payload')))).toMatchObject({
    continuation: 'session',
    query: 'more',
  })
})
