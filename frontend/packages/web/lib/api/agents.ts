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
export const protocols = {
  workflow: 'Dify Workflow',
  chatflow: 'Dify Chatflow',
  agent: 'Dify Agent',
  hermes: 'Hermes',
  a2a: 'A2A',
}
interface Field {
  variable: string
  default?: unknown
  label?: string
  required?: boolean
  max_length?: number
  options?: string[]
}
export interface SpecialistCheck {
  checked_at: string
  error:
    | 'authentication_failed'
    | 'forbidden_address'
    | 'redirect_refused'
    | 'http_error'
    | 'connection_failed'
    | 'legacyAgent'
    | 'agentModeMismatch'
    | 'agentUnavailable'
    | 'incompatible'
    | null
  capabilities: {
    mode?: string
    form_changes?: Record<string, 'added' | 'removed' | 'changed'>
    profile_verified?: boolean
    user_input_form?: Record<string, Field>[]
  }
}
export interface ProfileDraft {
  protocol?: keyof typeof protocols
  endpoint?: string
  api_key?: string
  ca_pem?: string | null
  remote_profile?: string | null
  timeout_seconds?: number
  input_mapping?: Record<string, string>
  field_descriptions?: Record<string, string>
  dispatch_mode?: 'autonomous' | 'summary_only'
  name: string
  description: string
  system_prompt?: string
  model?: import('@cubeplex/core').DirectModel | null
  worker_ids?: string[]
  tools?: string[]
  input_schema?: { properties?: Record<string, unknown> }
  output_schema?: { properties?: Record<string, unknown> }
  avatar?: string
  env_ids?: string[]
  skill_version_ids?: string[]
  mcp_tools?: { connector_id: string; name: string }[]
  policy: Audience
}
export interface ProfileRecord {
  single_run_available?: boolean
  protocol?: ProfileDraft['protocol']
  endpoint?: string
  last_check?: SpecialistCheck | null
  duplicate?: boolean
  id: string
  kind: ProfileKind
  name: string
  description?: string
  active_revision_id: string | null
  input_fields?: string[]
  a2a?: { skills: string[]; inputs: string[]; outputs: string[] }
  draft_version?: number
  revisions?: (ManagedAgent['revisions'][number] & {
    version_name?: string
    dispatch_mode?: ProfileDraft['dispatch_mode']
  })[]
  available?: boolean
  is_default?: boolean
  source_agent_id?: string
  policy?: Audience
  draft?: ProfileDraft
  scope?: 'selected' | 'all'
  workspace_ids?: string[]
}

export class DraftConflict extends Error {}

export async function profileRequest<T>(
  url: string,
  method: 'GET' | 'POST' | 'PUT' | 'DELETE' | 'PATCH' = 'GET',
  body: unknown = {},
  version?: number,
): Promise<T> {
  const client = createApiClient('')
  const response = await (version !== undefined
    ? client.fetchRaw(url, {
        method,
        headers: { 'Content-Type': 'application/json', 'If-Match': String(version) },
        body: JSON.stringify(body),
      })
    : method === 'DELETE'
      ? client.del(url)
      : method === 'PATCH'
        ? client.patch(url, body)
        : method === 'GET'
          ? client.get(url)
          : method === 'PUT'
            ? client.put(url, body)
            : client.post(url, body))
  if (response.status === 412) throw new DraftConflict()
  if (!response.ok) throw await toApiError(response)
  if (response.status === 204) return undefined as T
  return response.json() as Promise<T>
}
