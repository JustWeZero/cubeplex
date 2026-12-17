import { isInviteAcceptPath } from './invitePath'

export function safeNextPath(path: string): string {
  if (typeof path !== 'string' || !path.startsWith('/') || path.startsWith('//')) return '/'
  if (path.includes('\\') || Array.from(path).some((char) => char.charCodeAt(0) < 32)) return '/'
  const url = new URL(path, 'https://app.invalid')
  if (url.origin !== 'https://app.invalid' || url.pathname.startsWith('//')) return '/'
  return url.pathname + url.search + url.hash
}

export function loginDestination(path: string, needsOnboarding?: boolean): string {
  const next = safeNextPath(path)
  if (isInviteAcceptPath(next) || next.startsWith('/im-link')) return next
  if (needsOnboarding) return '/onboarding'
  if (next.startsWith('/w/')) return '/?next=' + encodeURIComponent(next)
  if (/^\/(login|register|verify-otp|setup)([/?#]|$)/.test(next)) return '/'
  return next
}

export function rememberExternalLoginPath() {
  const next = safeNextPath(new URLSearchParams(location.search).get('next') ?? '/')
  const path = next.startsWith('/w/') || isInviteAcceptPath(next) ? next : ''
  document.cookie =
    'cubeplex_login_next=' + encodeURIComponent(path) + '; Max-Age=300; Path=/; SameSite=Lax'
}
