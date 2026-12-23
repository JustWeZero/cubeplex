import { ExecutionCard, executionHistory } from '@/components/chat/ExecutionCard'
import { createApiClient, type ExecutionTask, type ExecutionSnapshot } from '@cubeplex/core'
import { act, fireEvent, render, screen, within, waitFor } from '@testing-library/react'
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

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('advances an open approval until the deadline and freezes the final snapshot', () => {
  vi.useFakeTimers()
  const client = createApiClient('')
  client.setWorkspaceId('ws')
  vi.stubGlobal('fetch', async () => Response.json([]))
  const receivedAt = Date.now()
  const timing = { queue: 0, execution: 3, waiting: 10, remaining: 1797 }
  const view = (a: ExecutionTask) => (
    <NextIntlClientProvider locale="en" messages={en}>
      <ExecutionTasks
        client={client}
        workspaceId="ws"
        conversationId="conv"
        execution={{
          receivedAt,
          tasks: [a],
          roots: [],
          active_runs: [],
          pending_approvals: [],
          cursor: '1',
        }}
        renderApproval={() => null}
      />
    </NextIntlClientProvider>
  )
  const { rerender } = render(view({ ...task('A'), timing, timing_live_seconds: 7 }))
  act(() => vi.advanceTimersByTime(5000))
  expect(screen.getByText(/Waiting for you 15s · Goal budget left 1797s/)).toBeTruthy()
  act(() => vi.advanceTimersByTime(5000))
  expect(screen.getByText(/Waiting for you 17s/)).toBeTruthy()
  rerender(view({ ...task('A'), status: 'completed', timing }))
  act(() => vi.advanceTimersByTime(5000))
  expect(screen.getByText(/Waiting for you 10s/)).toBeTruthy()
  rerender(view({ ...task('A'), status: 'completed', timing: null }))
  expect(screen.getByText(/Timing unavailable/)).toBeTruthy()
})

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
  rerender(
    view([
      {
        ...a,
        status: 'failed',
        pause_reason: 'execution_timeout',
        timing: { queue: 6, execution: 900, waiting: 75, remaining: 0 },
      },
    ]),
  )
  expect(row('A').queryByRole('button', { name: 'Retry' })).toBeNull()
  expect(row('A').getByText(/Execution time ran out/)).toBeTruthy()
  expect(row('A').getByText(/Queued 6s · Executing 900s · Waiting for you 75s/)).toBeTruthy()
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
  vi.stubGlobal('fetch', async (url: string) =>
    url.includes('/replay?')
      ? Response.json({ nodes: [], history_complete: true })
      : Response.json({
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
  fireEvent.click(screen.getByRole('button', { name: 'Tasks' }))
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

it('keeps collapsed work and its approval attached to the root on refresh', () => {
  const root = task('R')
  const child = { ...task('C'), parent_task_id: 'R', root_task_id: 'R' }
  const view = (current: ExecutionTask) => (
    <NextIntlClientProvider locale="en" messages={en}>
      <ExecutionCard
        conversationId="conv"
        tasks={[root, current]}
        receipts={new Set(['attempt-C'])}
        onDetails={vi.fn()}
      >
        <button>Approve C</button>
      </ExecutionCard>
    </NextIntlClientProvider>
  )
  const first = render(view(child))
  expect(screen.getByText('Result delivered')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { expanded: true }))
  first.unmount()
  render(view({ ...child, status: 'completed', result: 'actual result' }))
  expect(screen.queryByText('actual result')).toBeNull()
  expect(screen.getByText('Approve C')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { expanded: false }))
  expect(screen.getByText('actual result')).toBeTruthy()
})

it('returns an inbox answer to its own turn without repeating worker output or instructions', () => {
  const root = task('R')
  const child = { ...task('C'), parent_task_id: 'R', root_task_id: 'R', result: '17' }
  const summary = {
    ...task('S'),
    inbox_summary: true,
    status: 'completed' as const,
    goal: 'read_task_inbox',
    root_task_id: 'R',
    follows: 'R',
  }
  const user = (id: string) => ({ id, run_id: 'run-' + id, role: 'user' as const, content: [] })
  const answer = (id: string) => ({
    ...user(id),
    role: 'assistant' as const,
    content: [{ type: 'text' as const, text: '17' }],
  })
  const { messages, cards, receipts, replayRoots } = executionHistory(
    [user('R'), user('C'), answer('C'), user('B'), user('S'), answer('S')],
    {
      cursor: '8',
      roots: [],
      active_runs: [],
      pending_approvals: [],
      tasks: [root, child, summary, task('B')],
      links: [
        {
          id: 'old',
          kind: 'publish',
          topic: 'result',
          source_task_id: 'C',
          recipient_task_id: 'R',
          created_at: '',
          result_attempt_id: 'old-C',
        },
      ],
    },
  )
  expect([...replayRoots]).toEqual([['S', 'R']])
  expect(messages).toEqual([user('R'), answer('S'), user('B')])
  expect(cards.get('R')).toEqual([root, child, summary])
  expect(receipts.has(child.attempt_id)).toBe(false)
})

it('keeps completed cards out of later pages until the original turn is loaded', () => {
  const old = { ...task('old'), status: 'completed' as const }
  const current = task('waiting')
  const snapshot = {
    cursor: '2',
    tasks: [old, current],
    roots: [],
    active_runs: [],
    pending_approvals: [],
  }
  expect(executionHistory([], snapshot, true).detached).toEqual([[current]])
  const earlier = { id: 'earlier', role: 'user' as const, run_id: old.run_id, content: [] }
  const page = executionHistory([earlier], snapshot, false)
  expect(page.cards.get('earlier')).toEqual([old])
  expect(page.detached).toEqual([[current]])
})

it('collapses the tool timeline when the attempt ends and allows reopening it', () => {
  const view = (status: 'running' | 'completed') => (
    <NextIntlClientProvider locale="en" messages={en}>
      <ExecutionCard
        conversationId="direct"
        tasks={[
          {
            ...task('tools'),
            external: true,
            status,
            tool_calls: [
              { position: 1, name: 'search', status: 'failed', reason: 'no_result' },
              { position: 2, name: 'search', status: status === 'running' ? 'running' : 'unknown' },
            ],
          },
        ]}
        receipts={new Set()}
        onDetails={vi.fn()}
      />
    </NextIntlClientProvider>
  )
  const card = render(view('running'))
  const timeline = () => screen.getByText('Tool calls').closest('details')!
  expect(timeline().open).toBe(true)
  card.rerender(view('completed'))
  expect(timeline().open).toBe(false)
  fireEvent.click(screen.getByText('Tool calls'))
  expect(timeline().open).toBe(true)
  expect(timeline().textContent).toMatch(/search.*No result returned.*search.*Outcome unknown/)
})

it('keeps the live answer on the current external root until the committed result arrives', () => {
  const root = { ...task('calc'), external: true }
  const view = (status: 'running' | 'completed') => (
    <NextIntlClientProvider locale="en" messages={en}>
      <ExecutionCard
        conversationId="direct"
        tasks={[{ ...root, status, result: status === 'completed' ? 'final' : null }]}
        activeRuns={[
          { ...root, attempt_id: 'prior', text: 'stale' },
          { ...task('child'), text: 'child answer' },
          { ...root, text: 'draft' },
        ]}
        receipts={new Set()}
        onDetails={vi.fn()}
      />
    </NextIntlClientProvider>
  )
  const card = render(view('running'))
  expect(screen.getByText('draft')).toBeTruthy()
  card.rerender(view('completed'))
  expect(screen.getByText('final')).toBeTruthy()
  expect(screen.queryByText('draft')).toBeNull()
})

it('restores the referenced answer after a long external response', async () => {
  const root = { ...task('calc'), external: true, status: 'completed' as const, result_ref: 'r' }
  const data = 'long answer'.repeat(400)
  vi.stubGlobal('fetch', async () => Response.json({ result_id: 'r', producer: root, data }))
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <ExecutionCard
        workspaceId="ws"
        conversationId="direct"
        tasks={[root]}
        receipts={new Set()}
        onDetails={vi.fn()}
      />
    </NextIntlClientProvider>,
  )
  expect(await screen.findByText(data)).toBeTruthy()
})

it('shows external root results when collapsed and leaves native replies to chat', () => {
  const view = (external: boolean) => (
    <NextIntlClientProvider locale="en" messages={en}>
      <ExecutionCard
        conversationId="direct"
        tasks={[{ ...task('calc'), external, status: 'completed', result: '5549' }]}
        receipts={new Set()}
        onDetails={vi.fn()}
      />
    </NextIntlClientProvider>
  )
  const card = render(view(true))
  expect(screen.getByText('5549')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { expanded: false }))
  expect(screen.getByText('5549')).toBeTruthy()
  card.rerender(view(false))
  expect(screen.queryByText('5549')).toBeNull()
})

it('targets the selected revision while another goal has unsent input', async () => {
  const writes: unknown[] = []
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (init.method === 'POST') writes.push([url, JSON.parse(String(init.body))])
    return Response.json({ messages: [], roots: [], active_runs: [], pending_approvals: [] })
  })
  const tasks = ['A', 'B'].map((id) => ({ ...task(id), autonomous: true }))
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      {tasks.map((root) => (
        <ExecutionCard
          key={root.task_id}
          workspaceId="ws"
          conversationId="conv"
          tasks={[root]}
          receipts={new Set()}
          onDetails={() => {}}
        />
      ))}
    </NextIntlClientProvider>,
  )
  const a = within(screen.getByRole('region', { name: 'A' }))
  const b = within(screen.getByRole('region', { name: 'B' }))
  fireEvent.click(a.getByText('Add details'))
  fireEvent.change(a.getByRole('textbox'), { target: { value: 'Paris' } })
  fireEvent.click(b.getByText('Change goal'))
  fireEvent.change(b.getByRole('textbox'), { target: { value: 'Report' } })
  fireEvent.click(b.getByText('Send'))
  await waitFor(() =>
    expect(writes).toEqual([
      [
        '/api/v1/ws/ws/tasks/B/inputs',
        {
          client_message_id: expect.any(String),
          kind: 'change_goal',
          content: 'Report',
          goal_revision: 2,
          attempt_id: 'attempt-B',
        },
      ],
    ]),
  )
  expect(a.getByDisplayValue('Paris')).toBeTruthy()
})

it('groups delegations, keeps candidates scoped and preserves the selected draft across files', async () => {
  const client = createApiClient('')
  client.setWorkspaceId('ws')
  const child = {
    ...task('Check'),
    parent_task_id: 'Plan',
    root_task_id: 'Plan',
    agent_id: 'audit',
  }
  const tasks = [
    task('Plan'),
    child,
    { ...child, task_id: 'Again', goal: 'Again', attempt_id: 'second', status: 'running' as const },
    { ...child, task_id: 'Parallel', goal: 'Parallel', agent_id: 'tax' },
  ]
  vi.stubGlobal('fetch', async (url: string) =>
    Response.json(
      url.includes('/replay?')
        ? {
            history_complete: true,
            steps: [
              {
                task_id: 'Again',
                attempt_id: 'prior-attempt',
                first_seen: '2026-12-17T00:00:00Z',
                last_seen: '2026-12-17T00:00:03Z',
                status: 'failed',
              },
            ],
            nodes: [{ candidate: true, agent_id: 'unused', name: 'Archive' }],
          }
        : [],
    ),
  )
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <ExecutionTasks
        initialRoot="Plan"
        client={client}
        workspaceId="ws"
        conversationId="conv"
        execution={{ tasks, roots: [], pending_approvals: [], active_runs: [], cursor: '5' }}
        renderApproval={() => null}
      />
    </NextIntlClientProvider>,
  )
  const button = (name: string | RegExp) => screen.getByRole('button', { name })
  expect(button('Agents').getAttribute('aria-pressed')).toBe('true')
  expect(await screen.findByText('Archive')).toBeTruthy()
  fireEvent.click(button(/audit.*2 delegations/))
  expect(screen.queryByRole('article', { name: 'Parallel' })).toBeNull()
  const row = within(screen.getByRole('article', { name: 'Again' }))
  expect(row.getByText(/prior-attempt/)).toBeTruthy()
  fireEvent.click(row.getByText('Follow up'))
  fireEvent.change(row.getByRole('textbox'), { target: { value: 'retain this' } })
  fireEvent.click(button('Files'))
  fireEvent.click(button('Tasks'))
  expect(screen.getByDisplayValue('retain this')).toBeTruthy()
  expect(screen.queryByText('Wait before starting')).toBeNull()
})

it('retries a completed task and translates recovered workflow evidence', async () => {
  const client = createApiClient('')
  client.setWorkspaceId('ws')
  const receivedAt = Date.now()
  let calls = 0
  vi.stubGlobal('fetch', async (url: string) => {
    if (!url.includes('/external')) return Response.json([])
    if (!calls++) return new Response(null, { status: 503 })
    return Response.json({
      state: 'success',
      workflow_events: [
        { event: 'node_finished', status: 'succeeded', at: new Date().toISOString() },
      ],
    })
  })
  const view = (a: ExecutionTask) => (
    <NextIntlClientProvider locale="en" messages={en}>
      <ExecutionTasks
        client={client}
        workspaceId="ws"
        conversationId="conv"
        execution={{
          receivedAt,
          tasks: [a],
          roots: [],
          active_runs: [],
          pending_approvals: [],
          cursor: '1',
        }}
        renderApproval={() => null}
      />
    </NextIntlClientProvider>
  )

  render(view({ ...task('A'), external: true, status: 'completed' }))
  fireEvent.click(await screen.findByText(en.executionTasks.delivery.refresh))
  await screen.findByText(/Node finished · Succeeded/)
  expect(calls).toBe(2)
})

it('resumes only the waiting specialist with typed answers and a multiline query field', async () => {
  const client = createApiClient('')
  client.setWorkspaceId('ws')
  const writes: unknown[] = []
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (init.method === 'POST') writes.push([url, JSON.parse(String(init.body))])
    return Response.json({
      state: 'needs_input',
      target_revision: 'revision',
      files: [{ name: 'memo.txt', file_id: 'memo', version: 2 }],
      missing: {
        notes: { type: 'file-list' },
        query: { type: 'paragraph' },
        count: { type: 'number' },
        include: { type: 'checkbox' },
      },
      messages: [],
      roots: [],
      active_runs: [],
      pending_approvals: [],
      cursor: '2',
    })
  })
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <ExecutionTasks
        client={client}
        workspaceId="ws"
        conversationId="conv"
        execution={{
          tasks: [task('A'), { ...task('B'), external: true }],
          roots: [],
          active_runs: [],
          pending_approvals: [],
          cursor: '1',
        }}
        renderApproval={() => null}
      />
    </NextIntlClientProvider>,
  )
  const row = within(screen.getByRole('article', { name: 'B' }))
  const query = 'first\nsecond'
  fireEvent.change(await row.findByLabelText('query'), { target: { value: query } })
  fireEvent.change(row.getByLabelText('notes'), { target: { value: '0' } })
  fireEvent.change(row.getByLabelText('count'), { target: { value: '0' } })
  fireEvent.change(row.getByRole('combobox'), { target: { value: 'false' } })
  fireEvent.click(row.getByText(en.executionTasks.delivery.confirm))
  await waitFor(() =>
    expect(writes).toEqual([
      [
        '/api/v1/ws/ws/tasks/B/confirm-target',
        {
          target_revision: 'revision',
          client_message_id: 'revision',
          inputs: { query, count: 0, include: false, notes: [{ file_id: 'memo', version: 2 }] },
        },
      ],
    ]),
  )
})

it('stops the active external attempt and distinguishes local cancellation from outcome', async () => {
  const writes: unknown[] = []
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (init.method === 'POST') writes.push([url, JSON.parse(String(init.body))])
    if (url.endsWith('/external')) return Response.json({ state: 'unknown' })
    return Response.json({
      messages: [],
      roots: [],
      active_runs: [],
      pending_approvals: [],
      cursor: '2',
    })
  })
  const view = (status: ExecutionTask['status']) => (
    <NextIntlClientProvider locale="en" messages={en}>
      <ExecutionCard
        workspaceId="ws"
        conversationId="conv"
        tasks={[{ ...task('job'), external: true, protocol: 'agent', status }]}
        receipts={new Set()}
        onDetails={vi.fn()}
      />
    </NextIntlClientProvider>
  )
  const { rerender } = render(view('running'))
  fireEvent.click(screen.getByRole('button', { name: 'Stop generation' }))
  await waitFor(() =>
    expect(writes).toEqual([
      ['/api/v1/ws/ws/tasks/job/cancel', { attempt_id: 'attempt-job', goal_revision: 2 }],
    ]),
  )
  rerender(view('cancelled'))
  expect(await screen.findByText(en.executionTasks.delivery.unknown)).toBeTruthy()
  expect(screen.queryByText(en.executionTasks.delivery.cancelled)).toBeNull()
  expect(writes).toHaveLength(1)
})

it('keeps parallel Agent answers, tools and stop actions inside their own task', async () => {
  const writes: unknown[] = []
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (init.method === 'POST') writes.push([url, JSON.parse(String(init.body))])
    if (url.endsWith('/external')) return Response.json({ state: 'unknown' })
    return Response.json({
      messages: [],
      roots: [],
      active_runs: [],
      pending_approvals: [],
      cursor: '2',
    })
  })
  const root = task('root')
  const children: ExecutionTask[] = ['alpha', 'beta'].map((id) => ({
    ...task(id),
    root_task_id: root.task_id,
    parent_task_id: root.task_id,
    external: true,
    protocol: 'agent',
    status: 'running',
    tool_calls: [{ position: 1, name: id + ' lookup', status: 'running' }],
  }))
  const view = (first: ExecutionTask) => (
    <NextIntlClientProvider locale="en" messages={en}>
      <ExecutionCard
        workspaceId="ws"
        conversationId="conv"
        tasks={[root, first, children[1]]}
        activeRuns={[
          { ...children[0], attempt_id: 'old', text: 'stale' },
          { ...children[1], text: 'second' },
          { ...children[0], text: 'first' },
        ]}
        receipts={new Set()}
        onDetails={vi.fn()}
      />
    </NextIntlClientProvider>
  )
  const card = render(view(children[0]))
  const row = (name: string) => within(screen.getByRole('group', { name }))
  expect(row('alpha').getByText('first')).toBeTruthy()
  expect(row('alpha').getByText('alpha lookup')).toBeTruthy()
  expect(row('beta').getByText('second')).toBeTruthy()
  expect(row('beta').getByText('beta lookup')).toBeTruthy()
  expect(screen.queryByText('stale')).toBeNull()
  fireEvent.click(row('alpha').getByRole('button', { name: 'Stop generation' }))
  await waitFor(() =>
    expect(writes).toEqual([
      ['/api/v1/ws/ws/tasks/alpha/cancel', { attempt_id: 'attempt-alpha', goal_revision: 2 }],
    ]),
  )
  card.rerender(view({ ...children[0], status: 'cancelled' }))
  expect(await row('alpha').findByText(en.executionTasks.delivery.unknown)).toBeTruthy()
  expect(screen.queryByText('first')).toBeNull()
  expect(row('beta').getByText('second')).toBeTruthy()
})

it('stops only the selected job locally when declining a remote cancellation', async () => {
  const client = createApiClient('')
  client.setWorkspaceId('ws')
  const writes: unknown[] = []
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (init.method !== 'POST') return Response.json([])
    writes.push([url, JSON.parse(String(init.body))])
    return Response.json(
      writes.length === 1
        ? {
            remote_cancel: 'approval_required',
            approval: { key: 'key', action: 'ops__stop', details: { job_id: 'two' } },
          }
        : { state: 'cancelled', remote_cancel: 'not_requested' },
    )
  })
  const current: ExecutionTask = {
    ...task('A'),
    wait_kind: 'tool_jobs',
    active_job_count: 2,
    ready_job_count: 0,
    jobs: ['one', 'two'].map((job_id) => ({
      job_id,
      state: 'tracking',
      revision: 1,
      accepted_at: null,
      remote_cancel: null,
    })),
  }
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <ExecutionTasks
        client={client}
        workspaceId="ws"
        conversationId="conv"
        execution={{
          tasks: [current],
          roots: [],
          active_runs: [],
          pending_approvals: [],
          cursor: '1',
        }}
        renderApproval={() => null}
      />
    </NextIntlClientProvider>,
  )
  const row = within(screen.getByRole('article', { name: 'A' }))
  expect(row.getByText(/Waiting for external results/)).toBeTruthy()
  fireEvent.click(row.getByRole('button', { name: 'Cancel job two' }))
  expect(await row.findByText(/ops__stop.*change external data/)).toBeTruthy()
  fireEvent.click(await row.findByText('Stop tracking only'))
  const path = '/api/v1/ws/ws/tasks/A/jobs/two/cancel'
  const body = { attempt_id: 'attempt-A', goal_revision: 2 }
  await waitFor(() =>
    expect(writes).toEqual([
      [path, body],
      [path, { ...body, local_only: true }],
    ]),
  )
})
