import { request as httpRequest, type IncomingMessage } from 'node:http'
import { request as httpsRequest } from 'node:https'
import { Writable } from 'node:stream'
import { text } from 'node:stream/consumers'

export const runtime = 'nodejs'
export const maxDuration = 3660

function previewTimeoutMs(): number {
  const seconds = Number(process.env.CUBEPLEX_AGENT_PREVIEW_TIMEOUT_SECONDS)
  return Number.isInteger(seconds) && seconds > 0 && seconds <= 3600 ? seconds * 1000 : 1_260_000
}

export async function POST(
  request: Request,
  { params }: { params: Promise<{ wsId: string; id: string }> },
): Promise<Response> {
  const { wsId, id } = await params
  if (![wsId, id].every((segment) => /^[\w-]+$/.test(segment))) {
    return Response.json({ detail: 'Invalid workspace or agent ID' }, { status: 400 })
  }

  const headers: Record<string, string> = { accept: 'application/json' }
  for (const name of ['content-type', 'cookie', 'x-csrf-token', 'authorization', 'x-user-id']) {
    const value = request.headers.get(name)
    if (value) headers[name] = value
  }

  const timeout = AbortSignal.timeout(previewTimeoutMs())
  const signal = AbortSignal.any([request.signal, timeout])
  try {
    const url = new URL(process.env.CUBEPLEX_API_URL ?? 'http://localhost:8000')
    url.pathname = url.pathname.replace(/\/$/, '') + `/api/v1/ws/${wsId}/agents/${id}/test`
    // A draft returns one JSON answer. Both the rewrite and fetch can time out before headers.
    const send = url.protocol === 'https:' ? httpsRequest : httpRequest
    const upstream = await new Promise<IncomingMessage>((resolve, reject) => {
      const client = send(url, { method: 'POST', headers, signal }, resolve)
      client.on('error', reject)
      if (request.body) request.body.pipeTo(Writable.toWeb(client), { signal }).catch(reject)
      else client.end()
    })
    const status = upstream.statusCode ?? 502
    if (status >= 300 && status < 400) {
      upstream.destroy()
      return Response.json({ detail: 'Unexpected preview redirect' }, { status: 502 })
    }
    const responseHeaders = new Headers({
      'content-type': upstream.headers['content-type'] ?? 'application/json',
      'cache-control': 'no-store',
    })
    const retryAfter = upstream.headers['retry-after']
    if (retryAfter) responseHeaders.set('retry-after', retryAfter)
    for (const cookie of upstream.headers['set-cookie'] ?? []) {
      responseHeaders.append('set-cookie', cookie)
    }
    return new Response((await text(upstream)) || null, { status, headers: responseHeaders })
  } catch {
    if (request.signal.aborted) {
      return Response.json({ detail: 'Preview client disconnected' }, { status: 499 })
    }
    if (timeout.aborted) {
      return Response.json({ detail: 'Agent preview timed out' }, { status: 504 })
    }
    return Response.json({ detail: 'Agent preview proxy failed' }, { status: 502 })
  }
}
