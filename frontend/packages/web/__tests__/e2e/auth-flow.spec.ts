import { test, expect } from '@playwright/test'
import { completeOnboarding, PASSWORD, uniqueEmail } from './_helpers/auth'

// The Playwright backend runs the dev config (password_policy=high, email
// verification OFF since email.backend=log). So register auto-verifies and the
// user lands on the onboarding wizard (multi_tenant no longer auto-bootstraps
// an org/workspace). The password must satisfy the high-strength rules.
test('register → onboarding wizard → land in personal workspace', async ({ page }) => {
  const email = uniqueEmail()
  await page.goto('/register')
  await page.getByLabel('Email').fill(email)
  await page.getByLabel('Password').fill(PASSWORD)
  await page.getByRole('button', { name: /create account/i }).click()
  await completeOnboarding(page)
  await expect(page.getByPlaceholder('Tell CubePlex what you want to get done…')).toBeVisible()
})

test('login → redirect to workspace; logout → redirect to login', async ({ page, context }) => {
  const email = uniqueEmail()
  await page.goto('/register')
  await page.getByLabel('Email').fill(email)
  await page.getByLabel('Password').fill(PASSWORD)
  await page.getByRole('button', { name: /create account/i }).click()
  await completeOnboarding(page)

  await context.clearCookies()
  await page.goto('/login')
  await page.getByLabel('Email').fill(email)
  await page.getByLabel('Password').fill(PASSWORD)
  await page.getByRole('button', { name: /sign in/i }).click()
  await expect(page).toHaveURL(/\/w\//, { timeout: 10_000 })

  await page.getByRole('button', { name: 'Account' }).click()
  await page.getByRole('button', { name: /sign out/i }).click()
  await expect(page).toHaveURL(/\/login$/)
})

test('unauthenticated visit to /workspaces redirects to /login with next param', async ({
  context,
  page,
}) => {
  await context.clearCookies()
  await page.goto('/workspaces')
  await expect(page).toHaveURL(/\/login\?next=%2Fworkspaces/)
})

test('single-tenant setup and employee sign-in retain only accessible workspaces', async ({
  page,
  context,
}) => {
  test.skip(
    process.env.CUBEPLEX_EMPTY_TEST_INSTALL !== '1',
    'Requires an isolated, fresh migration',
  )
  test.setTimeout(180_000)
  await page.goto('/')
  await expect(page).toHaveURL(/\/setup$/)
  await page.getByLabel('Organization name').fill('Example Company')
  await page.getByLabel('Organization identifier').fill('example')
  await page.getByLabel('Public workspace name').fill('Everyone')
  await page.getByLabel('Owner name').fill('Owner')
  await page.getByLabel('Email').fill(uniqueEmail())
  await page.getByLabel('Password', { exact: true }).fill(PASSWORD)
  await page.getByLabel('Confirm password').fill(PASSWORD)
  await page.getByRole('button', { name: /create organization and workspace/i }).click()
  await expect(page).toHaveURL(/\/w\/[^/]+$/, { timeout: 60_000 })
  const shared = page.url()
  await context.clearCookies()
  await page.goto('/setup')
  await expect(page).toHaveURL(/\/login/)
  const email = uniqueEmail()
  await page.goto('/register')
  await page.getByLabel('Email').fill(email)
  await page.getByLabel('Password').fill(PASSWORD)
  await page.getByRole('button', { name: /create account/i }).click()
  await expect(page).toHaveURL(shared, { timeout: 20_000 })
  await page.goto('/workspaces')
  const saved = page.waitForResponse(
    (res) => res.url().endsWith('/auth/landing') && res.request().method() === 'POST' && res.ok(),
  )
  await page
    .getByRole('listitem')
    .filter({ hasText: 'Personal' })
    .getByRole('link', { name: 'Open' })
    .click()
  await saved
  const personal = page.url()
  expect(personal).not.toBe(shared)
  await context.clearCookies()
  await page.goto('/login?next=//outside.invalid')
  await page.getByLabel('Email').fill(email)
  await page.getByLabel('Password').fill(PASSWORD)
  await page.getByRole('button', { name: 'Sign in', exact: true }).click()
  await expect(page).toHaveURL(personal, { timeout: 20_000 })
  await page.goto('/w/no-longer-available')
  await expect(page).toHaveURL(personal, { timeout: 20_000 })
  await page.goto('/?next=' + encodeURIComponent(new URL(shared).pathname))
  await expect(page).toHaveURL(shared, { timeout: 20_000 })
})
