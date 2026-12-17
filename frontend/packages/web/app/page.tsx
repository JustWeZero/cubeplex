import { cookies } from 'next/headers'
import { redirect } from 'next/navigation'
import { AUTH_COOKIE_NAME } from '@cubeplex/core'

import { safeNextPath } from '@/lib/loginDestination'

export default async function RootRedirectPage({
  searchParams,
}: {
  searchParams: Promise<{ next?: string }>
}) {
  const next = safeNextPath((await searchParams).next ?? '/')
  const preferred = next.match(/^\/w\/([a-zA-Z0-9-]+)(?:[/?#]|$)/)?.[1]
  const cookieStore = await cookies()
  const authed = !!cookieStore.get(AUTH_COOKIE_NAME)
  if (!authed) redirect('/login?next=' + encodeURIComponent(next))

  const cookieHeader = cookieStore.toString()
  const apiUrl = process.env.CUBEPLEX_API_URL ?? 'http://localhost:8000'
  const url = new URL('/api/v1/auth/landing', apiUrl)
  if (preferred) url.searchParams.set('workspace_id', preferred)
  const res = await fetch(url, {
    headers: { cookie: cookieHeader },
    cache: 'no-store',
  })
  // 401 = stale cookie (user deleted, DB reset, etc.). Bounce to /login with
  // a ?next= so proxy.ts knows not to redirect back to / (see proxy.ts for
  // the cookie-vs-?next disambiguation).
  if (!res.ok) redirect('/login?next=' + encodeURIComponent(next))
  const { workspace_id: id } = (await res.json()) as { workspace_id: string | null }
  if (!id) redirect('/workspaces')
  if (preferred === id) redirect(next)
  redirect('/w/' + id)
}
