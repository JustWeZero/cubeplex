import { useWorkspaceStore } from '@cubeplex/core'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import { afterEach, it, expect, vi } from 'vitest'
import { AgentsPanel } from '@/components/workspace-settings/AgentsPanel'
import en from '@/messages/en.json'

const workspace = { id: 'ws', name: 'Workspace', org_id: 'org' }
const page = (
  <NextIntlClientProvider locale="en" messages={en}>
    <AgentsPanel wsId="ws" />
  </NextIntlClientProvider>
)
afterEach(() => {
  vi.unstubAllGlobals()
  useWorkspaceStore.setState({ workspaces: [] })
})

it('does not fetch drafts or members for a non-admin opening a direct link', () => {
  const fetch = vi.fn()
  vi.stubGlobal('fetch', fetch)
  useWorkspaceStore.setState({ workspaces: [{ ...workspace, role: 'member' }] })
  render(page)
  expect(fetch).not.toHaveBeenCalled()
})

it('tests a saved draft, publishes a named version and restores without republishing', async () => {
  useWorkspaceStore.setState({ workspaces: [{ ...workspace, role: 'admin' }] })
  const draft = {
    name: 'Expert',
    description: '',
    model_id: 'fast',
    system_prompt: 'Review',
    tools: [],
    skills: [],
    input_schema: {},
    output_schema: {},
  }
  const role = {
    id: 'a',
    name: 'Expert',
    draft,
    allowed_tools: [],
    allowed_user_ids: [],
    enabled: true,
    active_revision_id: null,
    revisions: [],
  }
  const writes: unknown[] = []
  vi.stubGlobal('confirm', () => true)
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    const path = url.replace('/api/v1/ws/ws/', '')
    if (path === 'model-presets') return Response.json({ presets: [{ key: 'fast' }] })
    if (path === 'members') return Response.json([{ user_id: 'u', email: 'u@example.com' }])
    if (!init.body) return Response.json(path === 'agents' ? [role] : role)
    writes.push([path, JSON.parse(String(init.body))])
    if (path.endsWith('/test')) return Response.json({ answer: 'Preview answer' })
    if (path.endsWith('/publish'))
      return Response.json({
        ...role,
        active_revision_id: 'r',
        revisions: [{ id: 'r', name: 'First', version: 1, notes: '' }],
      })
    return Response.json(role)
  })
  render(page)
  const t = en.specialists
  const fill = async (label: string, value: string) =>
    fireEvent.change(await screen.findByLabelText(label), { target: { value } })
  const click = async (name: string) => fireEvent.click(await screen.findByRole('button', { name }))
  await screen.findByRole('option', { name: 'Expert' })
  await fill(t.role, 'a')
  fireEvent.click(await screen.findByLabelText('u@example.com'))
  await fill(t.allowed, 'search, inspect')
  await click(t.apply)
  await waitFor(() => expect(screen.getByLabelText(t.message)).toBeEnabled())
  await fill(t.message, 'Try this')
  await click(t.test)
  await screen.findByText('Preview answer')
  await fill(t.version, 'First')
  await click(t.publish)
  await click(t.restore)
  await waitFor(() =>
    expect(writes).toEqual([
      [
        'agents/a/policy',
        { enabled: true, allowed_user_ids: ['u'], allowed_tools: ['search', 'inspect'] },
      ],
      ['agents/a/test', { message: 'Try this' }],
      ['agents/a/publish', { name: 'First', notes: '' }],
      ['agents/a/revisions/r/restore', {}],
    ]),
  )
})
