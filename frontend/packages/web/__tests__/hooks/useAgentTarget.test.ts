import { useAuthStore } from '@cubeplex/core'
import { renderHook, waitFor, act } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { useAgentTarget } from '@/hooks/useAgentTarget'

afterEach(() => {
  vi.unstubAllGlobals()
  useAuthStore.setState({ user: null })
})

it('restores the bound specialist and blocks stale reuse after access changes', async () => {
  let reusable = true
  let allowed = true
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      if (url === '/api/v1/ws/ws/superagents/writer/workers')
        return Response.json(allowed ? [{ id: 'expert', kind: 'native', name: 'Expert' }] : [])
      if (url === '/api/v1/ws/ws/conversations/c/instances')
        return Response.json([{ id: 'i', agent_id: 'expert', reusable }])
      throw new Error(url)
    }),
  )
  const { result } = renderHook(() =>
    useAgentTarget(
      'ws',
      'c',
      { agent_id: 'expert', instance_id: 'i' },
      {
        id: 'writer',
        active_revision_id: 'v1',
        available: true,
        name: 'Writer',
        is_default: false,
        model: { provider_id: 'p', model_id: 'm' },
      },
    ),
  )
  // Never offer a transient choice that will be reset on auth hydration.
  expect(globalThis.fetch).not.toHaveBeenCalled()
  act(() =>
    useAuthStore.setState({
      user: {
        id: 'member',
        email: 'test@example.org',
        display_name: null,
        avatar_url: null,
        avatar_seed: null,
        avatar_kind: null,
        avatar_style: null,
        language: 'en',
        is_verified: true,
      },
    }),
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
  allowed = false
  await act(async () => {
    await result.current.refresh()
  })
  expect(result.current.blocked).toBe(true)
})
