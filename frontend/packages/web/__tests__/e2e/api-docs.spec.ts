import { test, expect } from '@playwright/test'
import { PASSWORD, uniqueEmail } from './_helpers/auth'

test('read and try the local API without public network access', async ({ page, baseURL }) => {
  const base = new URL(baseURL!)
  const prefix = base.pathname.replace(/\/$/, '')
  const unexpected: string[] = []
  // Routing disables the HTTP cache. Reject requests that escape the proxy as well as public URLs.
  await page.route('**/*', async (route) => {
    const url = new URL(route.request().url())
    if (url.origin !== base.origin || !url.pathname.startsWith(prefix + '/')) {
      unexpected.push(url.href)
      return route.abort()
    }
    return route.continue()
  })

  await page.goto(prefix + '/docs/guide')
  await page.getByRole('searchbox').fill('/api/v1/auth/me')
  await page.locator('a[href="#api/GET/api/v1/auth/me"]').click()
  await expect(page.locator('main .path')).toContainText('/api/v1/auth/me')
  await page.goBack()
  await page.getByRole('link', { name: 'ReDoc' }).click()
  await expect(page.locator('redoc')).toContainText('/api/v1/auth/me', { timeout: 30000 })
  await page.goBack()
  await page.getByRole('link', { name: /Swagger UI/ }).click()
  await expect(page.locator('nav')).toContainText('sends real requests')

  await page.getByPlaceholder('Filter by tag').fill('auth')
  const endpoint = prefix + '/api/v1/auth/me'
  const operation = (method: string) =>
    page.locator('.opblock-' + method).filter({
      has: page.locator('[data-path="/api/v1/auth/me"]'),
    })
  const read = operation('get')
  await read.locator('.opblock-summary-control').click()
  await read.getByRole('button', { name: 'Try it out' }).click()
  await read.getByRole('button', { name: 'Execute' }).click()
  await expect(read.locator('.live-responses-table')).toContainText('401')

  const email = uniqueEmail('docs')
  const register = await page.request.post(prefix + '/api/v1/auth/register', {
    data: { email, password: PASSWORD },
  })
  expect(register.ok()).toBeTruthy()
  const login = await page.request.post(prefix + '/api/v1/auth/login', {
    form: { username: email, password: PASSWORD },
  })
  expect(login.ok()).toBeTruthy()
  const data = { display_name: 'Local developer' }
  expect((await page.request.patch(endpoint, { data })).status()).toBe(403)
  const write = operation('patch')
  await write.locator('.opblock-summary-control').click()
  await write.getByRole('button', { name: 'Try it out' }).click()
  await write.locator('textarea').fill(JSON.stringify(data))
  await write.getByRole('button', { name: 'Execute' }).click()
  await expect(write.locator('.live-responses-table')).toContainText(data.display_name)
  expect(await (await page.request.get(endpoint)).json()).toMatchObject({ email, ...data })
  expect(unexpected).toEqual([])
})
