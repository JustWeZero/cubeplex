import { proxyStream } from '../../../proxyStream'

export async function GET(
  request: Request,
  { params }: { params: Promise<{ wsId: string; id: string; runId: string }> },
) {
  const { wsId, id, runId } = await params
  const conversation = `${encodeURIComponent(wsId)}/conversations/${encodeURIComponent(id)}`
  return proxyStream(request, `${conversation}/runs/${encodeURIComponent(runId)}`)
}
