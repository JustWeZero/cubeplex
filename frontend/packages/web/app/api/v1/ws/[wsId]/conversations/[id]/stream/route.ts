import { proxyStream } from '../proxyStream'

export async function GET(
  request: Request,
  { params }: { params: Promise<{ wsId: string; id: string }> },
) {
  const { wsId, id } = await params
  return proxyStream(request, `${encodeURIComponent(wsId)}/conversations/${encodeURIComponent(id)}`)
}
