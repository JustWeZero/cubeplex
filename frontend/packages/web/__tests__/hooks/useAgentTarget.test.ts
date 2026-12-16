import { renderHook, waitFor, act } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { useAgentTarget } from '@/hooks/useAgentTarget'

afterEach(() => vi.unstubAllGlobals())

it('restores the bound specialist and blocks stale reuse after access changes', async () => {
  let reusable = true
  let members: string[] = []
  vi.stubGlobal('fetch', async (url: string) => {
    if (url === '/api/v1/ws/ws/agents')
      return Response.json([
        { id: 'expert', enabled: true, allowed_user_ids: members, active_revision_id: 'v1' },
      ])
    if (url === '/api/v1/ws/ws/conversations/c/instances')
      return Response.json([{ id: 'i', agent_id: 'expert', reusable }])
    throw new Error(url)
  })
  const { result } = renderHook(() =>
    useAgentTarget('ws', 'c', { agent_id: 'expert', instance_id: 'i' }),
  )
  await waitFor(() => expect(result.current.blocked).toBe(false))
  expect(result.current.target).toEqual({
    agent_id: 'expert',
    instance_policy: 'reuse',
    recipient_instance_id: 'i',
  })
  reusable = false
  await act(async () => {
    await result.current.refresh()
  })
  expect(result.current.blocked).toBe(true)
  act(() => result.current.select({ agent_id: 'expert', instance_policy: 'new' }))
  expect(result.current.blocked).toBe(false)
  members = ['another-user']
  await act(async () => {
    await result.current.refresh()
  })
  expect(result.current.blocked).toBe(true)
})
