import { useWorkspaceSettingsStore, useWorkspaceStore } from '@cubeplex/core'
import { act, render, screen, fireEvent, waitFor } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import { afterEach, it, expect, vi } from 'vitest'
import { WorkspaceMemberPicker } from '@/components/dialogs/WorkspaceMemberPicker'
import { PersonaEditor } from '@/components/workspace-settings/PersonaEditor'
import en from '@/messages/en.json'

afterEach(() => {
  vi.unstubAllGlobals()
  useWorkspaceStore.setState({ workspaces: [] })
  useWorkspaceSettingsStore.setState({ agentConfig: null })
})

it('uses the target workspace role, including after a demotion', async () => {
  const ws = { id: 'public', name: 'Team', org_id: 'org', is_public: true }
  const personal = { ...ws, id: 'personal', role: 'admin' as const, is_public: false }
  const role = (role: 'admin' | 'member') =>
    useWorkspaceStore.setState({ workspaces: [personal, { ...ws, role }] })
  const writes: string[] = []
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    writes.push(url)
    return Response.json(JSON.parse(String(init.body)))
  })
  role('admin')
  useWorkspaceSettingsStore.setState({
    agentConfig: { system_prompt: 'Before', memory_enabled: true },
  })
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <PersonaEditor wsId="public" />
    </NextIntlClientProvider>,
  )
  const prompt = screen.getByDisplayValue('Before')
  fireEvent.change(prompt, { target: { value: 'Updated' } })
  const save = screen.getByRole('button', {
    name: en.wsSettings.persona.save + ' ' + en.wsSettings.persona.title,
  })
  fireEvent.click(save)
  await waitFor(() => expect(save).toBeEnabled())
  expect(writes).toEqual(['/api/v1/ws/public/settings/agent'])
  act(() => role('member'))
  expect(prompt).toHaveAttribute('readonly')
  fireEvent.click(save)
  expect(writes).toHaveLength(1)
})

it('can find and invite a colleague without a name or email', () => {
  const onToggle = vi.fn()
  const invitable = Array.from({ length: 5 }, (_, i) => ({
    user_id: 'employee-' + i,
    display_name: null,
    role: 'member' as const,
    created_at: '2026-01-01',
  }))
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <WorkspaceMemberPicker
        invitable={invitable}
        selected={new Set()}
        onToggle={onToggle}
        emptyText=""
      />
    </NextIntlClientProvider>,
  )
  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'employee-3' } })
  fireEvent.click(screen.getByRole('checkbox'))
  expect(onToggle).toHaveBeenCalledWith('employee-3')
})
