import { OrganizationAgents } from '@/components/agents/AgentCenter'

export default async function Page({ params }: { params: Promise<{ agentId: string }> }) {
  const path = await params
  return <OrganizationAgents id={path.agentId} edit />
}
