import { WorkspaceAgents } from '@/components/agents/AgentCenter'

export default async function Page({
  params,
}: {
  params: Promise<{ wsId: string; agentId: string }>
}) {
  const path = await params
  return <WorkspaceAgents wsId={path.wsId} id={path.agentId} edit />
}
