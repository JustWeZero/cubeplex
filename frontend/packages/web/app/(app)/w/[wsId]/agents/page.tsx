import { WorkspaceAgents } from '@/components/agents/AgentCenter'

export default async function Page({ params }: { params: Promise<{ wsId: string }> }) {
  const path = await params
  return <WorkspaceAgents wsId={path.wsId} />
}
