import { useState } from 'react'
import useSWR from 'swr'
import { useAuthStore, type AgentTarget } from '@cubeplex/core'
import type { Assistant, WorkerChoice } from './useSuperagents'
import { agentApi, profileRequest } from '@/lib/api/agents'

export function useAgentTarget(
  wsId?: string | null,
  cid?: string,
  last?: { agent_id?: string; instance_id: string | null },
  assistant?: Assistant,
) {
  const user = useAuthStore((s) => s.user?.id)
  const scope = JSON.stringify([wsId, user, cid, assistant?.id])
  const [choice, setChoice] = useState<{ scope: string; value?: AgentTarget }>()
  const { data, error, mutate } = useSWR(
    wsId && user && assistant
      ? ['agentTargets', scope, assistant.active_revision_id, last?.instance_id]
      : null,
    async () => {
      const api = agentApi(wsId!)
      const [agents, instances] = await Promise.all([
        profileRequest<WorkerChoice[]>(
          '/api/v1/ws/' +
            encodeURIComponent(wsId!) +
            '/superagents/' +
            encodeURIComponent(assistant!.id) +
            '/workers',
        ),
        cid ? api.instances(cid) : [],
      ])
      return { agents, instances }
    },
    { refreshInterval: 30000, shouldRetryOnError: false },
  )
  const target: AgentTarget | undefined =
    choice?.scope === scope
      ? choice.value
      : wsId && last?.agent_id && last.agent_id !== 'supervisor' && last.instance_id
        ? {
            agent_id: last.agent_id,
            instance_policy: 'reuse',
            recipient_instance_id: last.instance_id,
          }
        : undefined
  const agents = error ? [] : (data?.agents ?? [])
  const instances = error
    ? []
    : (data?.instances.filter((i) => i.agent_id === target?.agent_id && i.reusable) ?? [])
  const blocked =
    !!target &&
    (!agents.some((a) => a.id === target.agent_id) ||
      (target.instance_policy === 'reuse' &&
        !instances.some((i) => i.id === target.recipient_instance_id)))
  return {
    agents,
    instances,
    target,
    blocked,
    error,
    refresh: mutate,
    select: (value?: AgentTarget) => setChoice({ scope, value }),
    reset: () => setChoice(undefined),
  }
}
