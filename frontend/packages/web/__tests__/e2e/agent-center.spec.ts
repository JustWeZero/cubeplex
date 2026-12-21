import { test, expect } from '@playwright/test'
import { PASSWORD, uniqueEmail } from './_helpers/auth'

test('organization publication, workspace copy and member access', async ({ page, context }) => {
  const url = process.env.AGENT_TEST_MODEL
  const gateway = process.env.AGENT_TEST_HERMES
  test.skip(
    process.env.CUBEPLEX_EMPTY_TEST_INSTALL !== '1' || !url || !gateway,
    'Fresh installation, test model and a test Hermes gateway for the planner profile required',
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
  await page.goto('/admin/agents/new-external/edit')
  await page.locator('select[name="protocol"]').selectOption('hermes')
  await page.locator('input[name="remote"]').fill('planner')
  await page.locator('input[name="name"]').fill('Planner')
  await page.locator('input[name="endpoint"]').fill(gateway!)
  await page.locator('input[name="secret"]').fill('isolated-secret')
  await button('Save and test').click()
  await expect(page.getByText(/Check passed/).first()).toBeVisible()
  await expect(page.locator('input[name="secret"]')).toHaveValue('')
  const publication = page.waitForResponse((r) => r.url().endsWith('/publish'))
  await button('Publish saved draft').click()
  const sourceId = (await (await publication).json()).id
  expect(sourceId).toBeTruthy()
  for (const name of ['Reviewer', 'Writer']) {
    await page.goto('/admin/agents/new-supervisor/edit')
    await page.getByLabel('Name', { exact: true }).fill(name)
    const dispatch = page.locator('select[name="dispatch"]')
    await expect(dispatch).toHaveValue('autonomous')
    await dispatch.selectOption('summary_only')
    await page.getByLabel('Planner', { exact: true }).press('Space')
    await page.getByLabel('Instructions').fill('Edit copy')
    await page.getByLabel('Verified model').selectOption({ index: 1 })
    await button('Save draft').click()
    await page.getByLabel('Revision notes').fill('Initial version')
    const stale = await context.newPage()
    await stale.goto(page.url())
    await stale.getByLabel('Revision notes').fill('Older edit')
    await button('Publish saved draft').click()
    await expect(page.getByText('Initial version')).toBeVisible()
    await stale.getByRole('button', { name: 'Publish saved draft' }).click()
    await expect(stale.getByText(/Another editor changed the draft/)).toBeVisible()
    await expect(stale.getByLabel('Revision notes')).toHaveValue('Older edit')
    await stale.close()
  }
  await page.getByLabel('All current and future workspaces').check()
  await button('Preview changes').click()
  const grant = page.getByLabel(/Grant access/)
  await button('Confirm distribution').click()
  await expect(grant).not.toBeChecked()
  await grant.press('Space')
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
  // Two providers may publish the same remote model name. The picker uses stable IDs.
  const alternate = await page.request.post('/api/v1/admin/providers', {
    headers,
    data: {
      name: 'Alternate',
      provider_type: 'openai-completions',
      base_url: url,
      api_key: 'sk-test',
      auth_type: 'api_key',
    },
  })
  expect(alternate.status()).toBe(201)
  const alternatePath = '/api/v1/admin/providers/' + (await alternate.json()).id + '/models'
  const second = await page.request.post(alternatePath, {
    headers,
    data: { model_id: 'same', display_name: 'Second', context_window: 8192, max_tokens: 2048 },
  })
  expect(second.status()).toBe(201)
  const secondId = (await second.json()).id
  const verified = await page.request.post(alternatePath + '/' + secondId + '/test', { headers })
  expect((await verified.json()).blocking_failed).toBe(false)
  const ownerCookies = await context.cookies()
  await context.clearCookies()
  await page.goto('/register')
  await page.getByLabel('Email').fill(uniqueEmail())
  await page.getByLabel('Password').fill(PASSWORD)
  await page.getByRole('button', { name: /create account/i }).click()
  await expect(page).toHaveURL(shared)
  await page.getByLabel('SuperAgent', { exact: true }).selectOption({ label: 'Writer' })
  const supervisor = page.getByLabel('Supervisor model')
  await expect(supervisor).toContainText('same')
  await supervisor.selectOption(secondId)
  const upload = page.waitForResponse(
    (r) => r.url().endsWith('/attachments') && r.request().method() === 'POST',
  )
  await page
    .locator('input[type=file]')
    .first()
    .setInputFiles({
      name: 'review.txt',
      mimeType: 'text/plain',
      buffer: Buffer.from('Review this document.'),
    })
  const uploaded = await upload
  expect(uploaded.status(), await uploaded.text()).toBe(201)
  const input = page.getByTestId('chat-input')
  await input.fill('Review document')
  const accepted = page.waitForResponse(
    (r) => r.url().endsWith('/messages') && r.request().method() === 'POST',
  )
  await page.getByTestId('send-button').click()
  const admission = await accepted
  expect(admission.status(), await admission.text()).toBe(200)
  expect(admission.request().postDataJSON()).toMatchObject({
    model: { model_id: secondId },
    attachments: [(await uploaded.json()).id],
  })
  const conversation = (await admission.json()).conversation_id
  await expect(page).toHaveURL(shared + '/conversations/' + conversation)
  expect(uploaded.url()).toContain('/conversations/' + conversation + '/attachments')
  await page.reload()
  await expect(supervisor).toHaveValue(secondId)
  await page
    .getByLabel('Specialist', { exact: true })
    .selectOption({ label: '@Planner · External' })
  await input.fill('Plan review')
  const direct = page.waitForResponse(
    (r) => r.url().endsWith('/messages') && r.request().method() === 'POST',
  )
  await page.getByTestId('send-button').click()
  const dispatched = await direct
  expect(dispatched.status(), await dispatched.text()).toBe(200)
  expect(dispatched.request().postDataJSON()).not.toHaveProperty('model')
  const detail = dispatched.url().replace(/\/messages$/, '')
  expect((await (await page.request.get(detail)).json()).member_model.model_id).toBe(secondId)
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

  const spaces: { id: string; role: string }[] = await (
    await page.request.get('/api/v1/workspaces')
  ).json()
  const personal = spaces.find((w) => w.role === 'admin')!
  const root = '/api/v1/ws/' + personal.id
  expect((await page.request.get(root + '/external-workers/' + sourceId)).status()).toBe(404)
  await page.goto('/w/' + personal.id)
  await page.getByLabel('SuperAgent', { exact: true }).selectOption({ label: 'Writer' })
  await expect(supervisor).toContainText('same')
  await expect(supervisor).not.toHaveValue(secondId)
  await page.goto('/w/' + personal.id + '/agents')
  await page.getByRole('button', { name: /Planner/ }).click()
  const secret = page.getByLabel('Private API key')
  await expect(secret).toHaveValue('')
  await secret.fill('local-key')
  const copied = page.waitForResponse((r) => r.url().endsWith('/copy'))
  await button('Copy to private draft').click()
  const result = await copied
  expect(result.status()).toBe(200)
  expect(result.request().postDataJSON().api_key).toBe('local-key')
  expect(await result.text()).not.toContain('isolated-secret')
  expect(await result.text()).not.toContain('local-key')
  expect(await result.text()).not.toContain(String(sourceId))
  await expect(page.locator('input[name="endpoint"]')).toHaveValue(gateway!)
  await expect(page.locator('input[name="secret"]')).toHaveValue('')
  const memberCookies = await context.cookies()
  await page.goto('about:blank')
  await context.clearCookies()
  await context.addCookies(ownerCookies)
  const policy =
    new URL(original).pathname.replace('/w/', '/api/v1/ws/').replace('/agents/', '/superagents/') +
    '/policy'
  const revoked = await page.request.put(policy, { headers, data: { enabled: false } })
  expect(revoked.status()).toBe(200)
  await context.clearCookies()
  await context.addCookies(memberCookies)
  await page.goto(shared + '/conversations/' + conversation)
  await expect(page.getByText(/Could not start a multi-agent/)).toBeVisible()
  await input.fill('Do not route to another assistant')
  await expect(page.getByTestId('send-button')).toBeDisabled()
})
