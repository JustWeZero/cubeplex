import { createApiClient, toApiError } from '@cubeplex/core'

export interface AgentDraft {
  name: string
  description: string
  model_id: string
  system_prompt: string
  tools: string[]
  skills: string[]
  input_schema: Record<string, unknown>
  output_schema: Record<string, unknown>
}
export interface AgentPolicy {
  enabled: boolean
  allowed_user_ids: string[]
  allowed_tools: string[]
}
export interface Specialist {
  id: string
  name: string
  description: string
  enabled: boolean
  active_revision_id: string | null
}
export interface ManagedAgent extends Specialist, AgentPolicy {
  draft: AgentDraft
  revisions: { id: string; version: number; name: string; notes: string; created_at: string }[]
}
export interface AgentInstance {
  id: string
  agent_id: string
  revision_id: string | null
  reusable: boolean
}
export function agentApi(wsId: string) {
  const client = createApiClient('')
  client.setWorkspaceId(wsId)
  const base = '/api/v1/agents'
  async function read<T>(response: Promise<Response>): Promise<T> {
    const res = await response
    if (!res.ok) throw await toApiError(res)
    return res.json() as Promise<T>
  }
  return {
    list: () => read<(Specialist & Partial<AgentPolicy>)[]>(client.get(base)),
    instances: (cid: string) =>
      read<AgentInstance[]>(client.get(`/api/v1/conversations/${cid}/instances`)),
    detail: (id: string) => read<ManagedAgent>(client.get(`${base}/${id}`)),
    save: (id: string, draft: AgentDraft) =>
      read<ManagedAgent>(id ? client.put(`${base}/${id}/draft`, draft) : client.post(base, draft)),
    policy: (id: string, policy: AgentPolicy) =>
      read<ManagedAgent>(client.put(`${base}/${id}/policy`, policy)),
    test: (id: string, message: string) =>
      read<{ answer: string }>(client.post(`${base}/${id}/test`, { message })),
    publish: (id: string, name: string, notes: string) =>
      read<ManagedAgent>(client.post(`${base}/${id}/publish`, { name, notes })),
    restore: (id: string, revision: string) =>
      read<ManagedAgent>(client.post(`${base}/${id}/revisions/${revision}/restore`, {})),
  }
}

export interface Audience {
  enabled: boolean
  member_access: 'all' | 'selected' | 'none'
  allowed_user_ids: string[]
}
export type ProfileKind = 'supervisor' | 'native' | 'external'
export interface ProfileDraft {
  name: string
  description: string
  system_prompt?: string
  model?: import('@cubeplex/core').DirectModel | null
  connection_id?: string
  worker_ids?: string[]
  avatar?: string
  env_ids?: string[]
  skill_version_ids?: string[]
  mcp_tools?: { connector_id: string; name: string }[]
  policy: Audience
}
export interface ProfileRecord {
  id: string
  kind: ProfileKind
  name: string
  description?: string
  active_revision_id: string | null
  revisions?: ManagedAgent['revisions']
  available?: boolean
  is_default?: boolean
  source_agent_id?: string
  policy?: Audience
  draft?: ProfileDraft
  scope?: 'selected' | 'all'
  workspace_ids?: string[]
}

export async function profileRequest<T>(
  url: string,
  method: 'GET' | 'POST' | 'PUT' | 'DELETE' | 'PATCH' = 'GET',
  body: unknown = {},
): Promise<T> {
  const client = createApiClient('')
  const response = await (method === 'DELETE'
    ? client.del(url)
    : method === 'PATCH'
      ? client.patch(url, body)
      : method === 'GET'
        ? client.get(url)
        : method === 'PUT'
          ? client.put(url, body)
          : client.post(url, body))
  if (!response.ok) throw await toApiError(response)
  if (response.status === 204) return undefined as T
  return response.json() as Promise<T>
}
