import { createApiClient, type ExecutionTask, type ExecutionSnapshot } from '@cubeplex/core'
import { fireEvent, render, screen, within, waitFor } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import { afterEach, it, expect, vi } from 'vitest'
import { ExecutionTasks } from '@/components/chat/ExecutionTasks'
import en from '@/messages/en.json'

function task(id: string): ExecutionTask {
  return {
    task_id: id,
    root_task_id: id,
    parent_task_id: null,
    follows: null,
    start_after: [],
    submit_after: [],
    agent_id: 'supervisor',
    goal: id,
    goal_revision: 2,
    attempt_id: 'attempt-' + id,
    session_id: 'session-' + id,
    instance_id: 'instance-' + id,
    run_id: 'run-' + id,
    status: 'waiting',
    result: null,
  }
}

afterEach(() => vi.unstubAllGlobals())

it('keeps replies, retry and follow-up bound to the selected task after reordering', async () => {
  const a = task('A'),
    b = task('B')
  const client = createApiClient('')
  client.setWorkspaceId('ws')
  const writes: unknown[] = []
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (init.method === 'POST') writes.push([url, JSON.parse(String(init.body))])
    return Response.json({
      messages: [],
      roots: [],
      active_runs: [],
      pending_approvals: [],
      cursor: '2',
    })
  })
  const resolve = vi.fn()
  const view = (tasks: ExecutionTask[]) => {
    const execution: ExecutionSnapshot = {
      cursor: '1',
      roots: [],
      active_runs: [],
      tasks,
      pending_approvals: [a, b].map((t) => ({
        ...t,
        approval_id: 'ask-' + t.task_id,
        question_id: 'q',
        version: 2,
      })),
    }
    return (
      <NextIntlClientProvider locale="en" messages={en}>
        <ExecutionTasks
          client={client}
          workspaceId="ws"
          conversationId="conv"
          execution={execution}
          renderApproval={(approval) => (
            <button key={approval.approval_id} onClick={() => resolve(approval.attempt_id)}>
              Answer
            </button>
          )}
        />
      </NextIntlClientProvider>
    )
  }
  const { rerender } = render(view([a, { ...b, status: 'queued', queue_wait: 'worker' }]))
  expect(screen.getByText(/Waiting for a worker/)).toBeTruthy()
  rerender(view([a, b]))
  expect(screen.queryByText(/Waiting for a worker/)).toBeNull()
  const row = (id: string) => within(screen.getByRole('article', { name: id }))
  fireEvent.click(row('B').getByText('Follow up'))
  fireEvent.change(row('B').getByRole('textbox'), { target: { value: 'More detail' } })
  rerender(view([b, { ...a, status: 'failed', attempt_id: 'latest' }]))
  fireEvent.click(row('B').getByText('Answer'))
  expect(resolve).toHaveBeenCalledWith('attempt-B')
  fireEvent.click(row('B').getByText('Send'))
  fireEvent.click(row('A').getByText('Retry'))
  await waitFor(() =>
    expect(writes).toEqual([
      [
        '/api/v1/ws/ws/conversations/conv/messages',
        {
          client_message_id: expect.any(String),
          content: 'More detail',
          task_id: 'B',
          goal_revision: 2,
          instance_policy: 'reuse',
          recipient_instance_id: 'instance-B',
        },
      ],
      ['/api/v1/ws/ws/tasks/A/retry', { goal_revision: 2, attempt_id: 'latest' }],
    ]),
  )
  const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValueOnce(true)
  vi.stubGlobal('confirm', confirm)
  rerender(view([{ ...a, status: 'reconciling' }]))
  const release = row('A').getByText('Cancel task and children')
  fireEvent.click(release)
  expect(writes).toHaveLength(2)
  fireEvent.click(release)
  await waitFor(() =>
    expect(writes[2]).toEqual([
      '/api/v1/ws/ws/tasks/A/cancel',
      { goal_revision: 2, attempt_id: 'attempt-A' },
    ]),
  )
})

it('keeps root selection across agent and result views and escapes unsupported output', async () => {
  const client = createApiClient('')
  client.setWorkspaceId('ws')
  const data = '<img src=x onerror="alert(1)">'
  vi.stubGlobal('fetch', async () =>
    Response.json({
      result_id: 'result-B',
      type: 'table',
      schema_version: '99',
      data,
      artifacts: [],
      producer: { instance_id: 'instance-B', attempt_id: 'attempt-B' },
      validation: { status: 'unknown', source: 'unknown' },
    }),
  )
  const b = { ...task('B'), status: 'completed' as const, result_ref: 'result-B' }
  const { container } = render(
    <NextIntlClientProvider locale="en" messages={en}>
      <ExecutionTasks
        client={client}
        workspaceId="ws"
        conversationId="conv"
        execution={{
          tasks: [task('A'), b],
          roots: [],
          pending_approvals: [],
          active_runs: [],
          cursor: '1',
        }}
        renderApproval={() => null}
      />
    </NextIntlClientProvider>,
  )
  fireEvent.change(screen.getByLabelText('Root task'), { target: { value: 'B' } })
  fireEvent.click(screen.getByRole('button', { name: 'Agents' }))
  expect(screen.queryByText('instance-A')).toBeNull()
  expect(screen.getByText('instance-B')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Results' }))
  expect(await screen.findByText(data)).toBeTruthy()
  expect(container.querySelector('img')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Tasks' }))
  expect(screen.queryByRole('article', { name: 'A' })).toBeNull()
})

it('navigates an explicit prerequisite and retains that node when opening files', async () => {
  const client = createApiClient('')
  client.setWorkspaceId('ws')
  const load = vi.fn(async () => Response.json([]))
  vi.stubGlobal('fetch', load)
  const report = { ...task('Report'), root_task_id: 'Source', start_after: ['Source'] }
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <ExecutionTasks
        client={client}
        workspaceId="ws"
        conversationId="conv"
        execution={{
          tasks: [task('Source'), report],
          roots: [],
          pending_approvals: [],
          active_runs: [],
          cursor: '2',
        }}
        renderApproval={() => null}
      />
    </NextIntlClientProvider>,
  )
  fireEvent.click(screen.getByRole('button', { name: 'Source' }))
  fireEvent.click(screen.getByRole('button', { name: 'Files' }))
  fireEvent.click(screen.getByText('Source', { selector: 'summary' }))
  await waitFor(() =>
    expect(load).toHaveBeenCalledWith(
      '/api/v1/ws/ws/file-operations?task_id=Source&limit=25&offset=0',
      expect.objectContaining({ cache: 'no-store' }),
    ),
  )
  expect(load).toHaveBeenCalledTimes(1)
})
