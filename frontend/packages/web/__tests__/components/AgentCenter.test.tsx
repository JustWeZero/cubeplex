import { afterEach, it, expect, vi } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import { useWorkspaceStore } from '@cubeplex/core'
import { WorkspaceAgents } from '@/components/agents/AgentCenter'
import en from '@/messages/en.json'

const push = vi.fn()
vi.mock('next/navigation', () => ({ useRouter: () => ({ push }) }))
afterEach(() => {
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
