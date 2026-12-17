import useSWR from 'swr'
import { useAuthStore, type DirectModel } from '@cubeplex/core'
import { profileRequest } from '@/lib/api/agents'

export interface WorkerChoice {
  id: string
  name: string
  kind: 'native' | 'external'
}

export interface Assistant {
  id: string
  name: string
  active_revision_id: string
  available: boolean
  is_default: boolean
  model: DirectModel
}

export function useSuperagents(wsId?: string) {
  const user = useAuthStore((s) => s.user?.id)
  const { data, error, mutate } = useSWR(
    wsId && user ? ['chatAssistants', wsId, user] : null,
    () => profileRequest<Assistant[]>('/api/v1/ws/' + encodeURIComponent(wsId!) + '/superagents'),
    { refreshInterval: 30000, shouldRetryOnError: false },
  )
  return {
    assistants: error ? [] : (data?.filter((a) => a.available) ?? []),
    ready: !!data,
    error,
    refresh: mutate,
  }
}
