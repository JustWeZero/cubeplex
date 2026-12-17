'use client'

import Link from 'next/link'
import { useState } from 'react'
import { useTranslations } from 'next-intl'
import { completeSetup, createApiClient, resendOtp, validatePassword } from '@cubeplex/core'
import { useDeploymentMode } from '@cubeplex/core/hooks/useDeploymentMode'
import { SLUG_MAX, SLUG_MIN, slugErrorMessage, validateSlug } from '@/lib/slugRules'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'

export default function SetupPage() {
  const t = useTranslations('setup')
  const auth = useTranslations('auth')
  const org = useTranslations('onboarding')
  const { setupState, setupKeyRequired, setupEmailRequired, passwordPolicy, loading } =
    useDeploymentMode()
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [email, setEmail] = useState('')

  async function sendCode() {
    setBusy(true)
    try {
      await resendOtp(createApiClient(''), email)
      setMessage(auth('verifyOtpSubtitle', { email }))
    } catch (error) {
      setMessage((error as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    const field = (key: string) => String(data.get(key) ?? '')
    const slug = field('org_slug')
    const slugError = validateSlug(slug)
    if (slugError) return setMessage(slugErrorMessage(slugError))
    const password = field('password')
    if (!validatePassword(password, passwordPolicy).ok) return setMessage(auth('passwordTooWeak'))
    if (field('confirm') !== password) return setMessage(auth('passwordMismatch'))
    setBusy(true)
    try {
      const result = await completeSetup(createApiClient(''), {
        org_name: field('org_name').trim(),
        org_slug: slug,
        workspace_name: field('workspace_name').trim(),
        display_name: field('display_name').trim(),
        email,
        password,
        setup_key: field('setup_key'),
        otp: field('otp'),
      })
      window.location.replace('/w/' + result.workspace_id)
    } catch (error) {
      setMessage((error as Error).message)
      setBusy(false)
    }
  }

  if (loading) return <p>{auth('loading')}</p>
  if (setupState !== 'required') return <Link href="/">{auth('back')}</Link>
  return (
    <form onSubmit={submit} className="space-y-4 text-sm">
      <h1 className="text-xl font-semibold">{t('title')}</h1>
      <label className="block">
        {org('orgName')}
        <Input name="org_name" minLength={2} maxLength={64} required />
      </label>
      <label className="block">
        {org('orgSlug')}
        <Input name="org_slug" minLength={SLUG_MIN} maxLength={SLUG_MAX} required />
      </label>
      <label className="block">
        {t('publicName')}
        <Input name="workspace_name" maxLength={64} required />
      </label>
      <label className="block">
        {t('owner')}
        <Input name="display_name" autoComplete="name" maxLength={100} required />
      </label>
      <label className="block">
        {auth('email')}
        <Input
          type="email"
          autoComplete="email"
          required
          value={email}
          onChange={(event) => setEmail(event.target.value)}
        />
      </label>
      <label className="block">
        {auth('password')}
        <Input name="password" type="password" autoComplete="new-password" required />
      </label>
      <label className="block">
        {auth('confirmPassword')}
        <Input name="confirm" type="password" autoComplete="new-password" required />
      </label>
      {setupKeyRequired && (
        <label className="block">
          {t('key')}
          <Input name="setup_key" type="password" autoComplete="off" required />
        </label>
      )}
      {setupEmailRequired && (
        <div className="flex items-end gap-2">
          <label>
            {auth('verifyOtpTitle')}
            <Input name="otp" inputMode="numeric" autoComplete="one-time-code" required />
          </label>
          <Button type="button" variant="outline" disabled={busy || !email} onClick={sendCode}>
            {t('send')}
          </Button>
        </div>
      )}
      {message && <p role="status">{message}</p>}
      <Button className="w-full" type="submit" disabled={busy}>
        {busy ? org('creating') : org('createOrgAndWorkspace')}
      </Button>
      <Link href="/login?resume=1&next=/setup" className="block underline">
        {t('resume')}
      </Link>
    </form>
  )
}
