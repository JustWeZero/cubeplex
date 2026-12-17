import type { ApiClient } from './client'
import { toApiError } from './client'

type ReasoningMode = 'on' | 'off' | 'auto'

export interface SuperagentModel {
  provider_id: string
  model_id: string
  provider_name: string
  display_name: string
  max_tokens: number
  temperature_min: number | null
  temperature_max: number | null
  reasoning_modes: ReasoningMode[]
  input_modalities: string[]
  streaming: true
  tools: true
}

export interface GenerationParameters {
  temperature?: number
  max_tokens?: number
  reasoning_mode?: ReasoningMode
}

export type DirectModel = Pick<SuperagentModel, 'provider_id' | 'model_id'> & GenerationParameters

export function selectDirectModel(
  choice: SuperagentModel,
  params: GenerationParameters = {},
): DirectModel {
  const { temperature, max_tokens, reasoning_mode } = params
  if (
    temperature !== undefined &&
    (!Number.isFinite(temperature) ||
      choice.temperature_min === null ||
      choice.temperature_max === null ||
      temperature < choice.temperature_min ||
      temperature > choice.temperature_max)
  ) {
    throw new RangeError('temperature')
  }
  if (
    max_tokens !== undefined &&
    (!Number.isInteger(max_tokens) || max_tokens < 1 || max_tokens > choice.max_tokens)
  ) {
    throw new RangeError('max_tokens')
  }
  if (reasoning_mode !== undefined && !choice.reasoning_modes.includes(reasoning_mode)) {
    throw new RangeError('reasoning_mode')
  }
  return {
    provider_id: choice.provider_id,
    model_id: choice.model_id,
    temperature,
    max_tokens,
    reasoning_mode,
  }
}

export async function fetchSuperagentModels(
  client: ApiClient,
  workspaceId: string,
): Promise<SuperagentModel[]> {
  const res = await client.get(`/api/v1/ws/${encodeURIComponent(workspaceId)}/superagent-models`)
  if (!res.ok) throw await toApiError(res)
  return res.json() as Promise<SuperagentModel[]>
}

export async function fetchOrgSuperagentModels(client: ApiClient): Promise<SuperagentModel[]> {
  const res = await client.get('/api/v1/admin/superagent-models')
  if (!res.ok) throw await toApiError(res)
  return res.json() as Promise<SuperagentModel[]>
}
