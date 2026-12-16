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
  const { rerender } = render(view([a, b]))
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
})
