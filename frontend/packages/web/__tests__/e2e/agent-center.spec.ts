import { test, expect } from '@playwright/test'
import { PASSWORD, uniqueEmail } from './_helpers/auth'

test('organization publication, workspace copy and member access', async ({ page, context }) => {
  const url = process.env.AGENT_TEST_MODEL
  test.skip(
    process.env.CUBEPLEX_EMPTY_TEST_INSTALL !== '1' || !url,
    'Fresh isolated installation and test model required',
  )
  test.setTimeout(240000)
  const button = (name: string) => page.getByRole('button', { name, exact: true })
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
  await expect(page).toHaveURL(/\/w\/[^/]+$/, { timeout: 60000 })
  const shared = page.url()
  const csrf = async () => ({
    'X-CSRF-Token': (await context.cookies()).find((c) => c.name.includes('csrf'))?.value ?? '',
  })
  const headers = await csrf()
  const provider = await page.request.post('/api/v1/admin/providers', {
    headers,
    data: {
      name: 'Server',
      provider_type: 'openai-completions',
      base_url: url,
      api_key: 'sk-test',
      auth_type: 'api_key',
    },
  })
  expect(provider.status()).toBe(201)
  const path = '/api/v1/admin/providers/' + (await provider.json()).id + '/models'
  const model = await page.request.post(path, {
    headers,
    data: { model_id: 'same', display_name: 'same', context_window: 8192, max_tokens: 2048 },
  })
  expect(model.status()).toBe(201)
  const check = await page.request.post(path + '/' + (await model.json()).id + '/test', { headers })
  expect((await check.json()).blocking_failed).toBe(false)
  await page.goto('/admin/agents/new-supervisor/edit')
  await page.getByLabel('Name', { exact: true }).fill('Writer')
  await page.getByLabel('Instructions').fill('Edit copy')
  await page.getByLabel('Verified model').selectOption({ index: 1 })
  await button('Save draft').click()
  await page.getByLabel('Revision notes').fill('Initial version')
  await button('Publish saved draft').click()
  await expect(page.getByText('Initial version')).toBeVisible()
  await page.getByLabel('All current and future workspaces').check()
  await button('Preview changes').click()
  await button('Confirm distribution').click()
  await expect(page.getByText(/Current distribution.*All current/)).toBeVisible()
  await page.goto(shared + '/agents')
  const writer = page.getByRole('button', { name: /Writer/ })
  await writer.click()
  await expect(button('Copy to private draft')).toBeVisible()
  const original = page.url()
  await button('Copy to private draft').click()
  await page.getByLabel('Name', { exact: true }).fill('Private writer')
  await button('Save draft').click()
  await button('Publish saved draft').click()
  await expect(button('Restore to draft')).toBeVisible()
  const privateUrl = page.url()
  await context.clearCookies()
  await page.goto('/register')
  await page.getByLabel('Email').fill(uniqueEmail())
  await page.getByLabel('Password').fill(PASSWORD)
  await page.getByRole('button', { name: /create account/i }).click()
  await expect(page).toHaveURL(shared)
  await page.goto(original)
  await expect(page.getByRole('heading', { name: 'Writer' })).toBeVisible()
  for (const [target, operation] of [
    [original, 'copy'],
    [privateUrl, 'publish'],
  ]) {
    const api = new URL(target).pathname
      .replace('/w/', '/api/v1/ws/')
      .replace('/agents/', '/superagents/')
    const res = await page.request.post(api + '/' + operation, { headers: await csrf(), data: {} })
    expect(res.status()).toBe(403)
  }
})
