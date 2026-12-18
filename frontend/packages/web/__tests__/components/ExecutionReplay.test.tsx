import { fireEvent, render, screen } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import { afterEach, it, expect, vi } from 'vitest'
import { ExecutionReplay } from '@/components/chat/ExecutionReplay'
import en from '@/messages/en.json'

afterEach(() => {
  vi.unstubAllGlobals()
})

it('rewinds before a receipt and clears revoked history with reads only', async () => {
  const items = ['1', '3'].map((sequence, index) => ({
    sequence,
    event_id: sequence,
    task_id: 'root',
    root_task_id: 'root',
    conversation_id: 'conv',
    type: index ? 'inbox_updated' : 'run_queued',
    data: {},
    occurred_at: '2025-11-10T09:0' + index + ':00Z',
  }))
  const reads: string[] = []
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    reads.push((init.method ?? 'GET') + ' ' + path)
    if (path.includes('timeline'))
      return Response.json({ items, through: '3', next_cursor: '3', history_complete: true })
    if (path.includes('include_candidates')) return new Response(null, { status: 403 })
    const end = path.endsWith('at=3')
    return Response.json({
      as_of: end ? '3' : '1',
      selected_event: items[Number(end)],
      history_complete: true,
      edges: [],
      nodes: [
        {
          task_id: 'root',
          agent_id: 'supervisor',
          input: 'Check stock',
          output: end ? '17 units' : undefined,
        },
      ],
    })
  })
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <ExecutionReplay root="root" workspaceId="ws" />
    </NextIntlClientProvider>,
  )
  const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
  click('Replay execution')
  await screen.findByText('Check stock')
  click('Next')
  await screen.findByText('17 units')
  click('Previous')
  expect(screen.queryByText('17 units')).toBeNull()
  await screen.findByText('Check stock')
  fireEvent.click(screen.getByLabelText('Include unused candidates'))
  await screen.findByText(en.executionTasks.unavailable)
  expect(screen.queryByText('Check stock')).toBeNull()
  expect(screen.queryByRole('slider')).toBeNull()
  expect(
    reads.every((r) => /^GET \/api\/v1\/ws\/ws\/tasks\/root\/(timeline|replay)\?/.test(r)),
  ).toBe(true)
})
