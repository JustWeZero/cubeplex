import { toApiError, type ApiClient } from './client'
import type { WorkspaceSandboxMode } from './workspaces'

export interface OnboardingRequest {
  org_name?: string
  org_slug?: string
  workspace_name: string
  sandbox_mode?: WorkspaceSandboxMode
}

export interface OnboardingResponse {
  workspace_id: string
}

export async function completeOnboarding(
  client: ApiClient,
  body: OnboardingRequest,
): Promise<OnboardingResponse> {
  const res = await client.post('/api/v1/onboarding', body)
  if (!res.ok) throw await toApiError(res)
  return (await res.json()) as OnboardingResponse
}

export interface SetupRequest extends OnboardingRequest {
  org_name: string
  org_slug: string
  email: string
  password: string
  display_name: string
  setup_key?: string
  otp?: string
}

export async function completeSetup(
  client: ApiClient,
  body: SetupRequest,
): Promise<OnboardingResponse> {
  const res = await client.post('/api/v1/system/setup', body)
  if (!res.ok) throw await toApiError(res)
  return (await res.json()) as OnboardingResponse
}
