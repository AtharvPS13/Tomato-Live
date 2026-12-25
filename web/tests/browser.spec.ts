import { test, expect, type Page } from '@playwright/test'
import { apiOrigin } from '../config'
const api = apiOrigin(process.env.VITE_API_BASE_URL)
const id = '11111111-1111-4111-8111-111111111111'
const shop = '22222222-2222-4222-8222-222222222222'
const order = { id, status: 'PLACED', payment_status: 'PENDING', total: 12900, version: 1 }
const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
test.beforeEach(async ({ page }) => {
  await page.route('**/api/auth/demo', (r) => r.fulfill({ json: {} }))
})
const ticket = { ...order, placed_at: '2026-01-02T02:30:00Z', basket: null, demo: false }
const feed = { orders: [ticket], next_before: null, restaurant: 'Tawa House' }
async function auth(page: Page, role: string) {
  await page.route('**/api/auth/login', (r) =>
    r.fulfill({ json: { access_token: 'opaque', token_type: 'bearer' } }),
  )
  await page.route('**/api/auth/me', (r) => r.fulfill({ json: { role, id: shop } }))
  await page.goto('/#sign-in')
  await page.getByLabel('Username').fill('demo')
  await page.locator('input[type=password]').fill('only-for-this-test')
  await button(page, 'Sign in').click()
  await expect(button(page, 'Sign out')).toBeVisible()
}
test('sample is local, labels remain readable, signal loss hides the scooter', async ({ page }) => {
  const requests: string[] = [],
    errors: string[] = []
  page.on('request', (r) => {
    if (r.url().includes('/api/')) requests.push(r.method())
  })
  page.on('pageerror', (e) => errors.push(e.name))
  page.on('console', (m) => {
    if (m.type() === 'error') errors.push(m.type())
  })
  const response = await page.goto('/')
  const headers = response!.headers()
  expect(headers['content-security-policy']).toContain("connect-src 'self' " + api + ';')
  expect(headers['permissions-policy']).toContain('geolocation=()')
  expect(headers['referrer-policy']).toBe('no-referrer')
  await expect(page.getByText('Sample replay')).toBeVisible()
  await expect(page.getByRole('heading', { name: 'On the way' })).toBeVisible()
  await expect(page.locator('.arrival strong')).toContainText('8 min')
  for (const width of [320, 360, 390, 768, 1440]) {
    await page.setViewportSize({ width, height: 844 })
    expect(await page.evaluate(() => document.body.scrollWidth <= innerWidth)).toBeTruthy()
    await expect(button(page, 'Play')).toBeInViewport()
  }
  await page.setViewportSize({ width: 390, height: 844 })
  await button(page, 'Jump to On the way').focus()
  await page.keyboard.press('ArrowRight')
  await expect(button(page, 'Jump to Signal lost')).toBeFocused()
  await page.keyboard.press('ArrowLeft')
  await expect(button(page, 'Jump to On the way')).toBeFocused()
  await page.keyboard.press('Tab')
  await expect(button(page, 'Play')).toBeFocused()
  await button(page, 'Play').click()
  await button(page, 'Pause').click()
  await button(page, 'Show signal loss').click()
  await expect(page.getByText('Waiting for a fresh location')).toBeVisible()
  await expect(page.locator('.scooter,.arrival')).toHaveCount(0)
  await button(page, 'Restore signal').click()
  await expect(page.locator('.scooter')).toHaveCount(1)
  await button(page, 'Why is it late?').click()
  await expect(page.locator('.answer')).toBeVisible()
  await button(page, 'Restart').click()
  await expect(page.locator('time')).toHaveCount(1)
  await button(page, 'Next step').click()
  await expect(page.getByText('Waiting for restaurant')).toBeVisible()
  await button(page, 'Previous step').click()
  await button(page, 'Jump to Delivered').click()
  await expect(page.locator('figure,.arrival')).toHaveCount(0)
  await page.reload()
  await expect(page.getByText('Location updated 6 seconds ago')).toBeVisible()
  expect(requests).toHaveLength(0)
  expect(errors).toHaveLength(0)
})
test('keyboard sign in, rejected credentials, no persisted password', async ({ page }) => {
  let loginUrl = ''
  await page.route('**/api/auth/login', (r) => {
    loginUrl = r.request().url()
    return r.fulfill({ status: 401, json: { error: { message: 'no' } } })
  })
  await page.goto('/#sign-in')
  await page.reload()
  await page.getByLabel('Username').focus()
  await page.keyboard.type('demo')
  await page.keyboard.press('Tab')
  await page.keyboard.type('failed')
  await page.keyboard.press('Enter')
  await expect(page.getByRole('alert')).toContainText('Check your username')
  expect(loginUrl).toBe(api + '/api/auth/login')
  await expect(page.locator('input[type=password]')).toHaveValue('')
  await expect(page.getByLabel('Username')).toHaveValue('demo')
  expect(
    await page.evaluate(() => localStorage.length + sessionStorage.length + document.cookie.length),
  ).toBe(0)
})
test('ambiguous checkout keeps one key and one body. A replay is refreshed before display', async ({
  page,
}) => {
  const sends: { body: string | null; key: string }[] = []
  let reads = 0
  await page.route('**/api/orders', async (r) => {
    const req = r.request()
    sends.push({ body: req.postData(), key: req.headers()['idempotency-key'] })
    await new Promise((resolve) => setTimeout(resolve, 180))
    await r.fulfill({
      status: sends.length === 1 ? 503 : 201,
      json: sends.length === 1 ? {} : order,
    })
  })
  await page.route('**/api/orders/' + id, (r) => {
    reads++
    return r.fulfill({
      json: { ...order, version: 4, status: 'DELIVERED', payment_status: 'PAID' },
    })
  })
  await page.route('**/api/restaurants', (r) => r.fulfill({ json: [] }))
  await auth(page, 'customer')
  await button(page, 'Create test order').click()
  await page.getByLabel('Restaurant ID').fill(shop)
  await page.getByLabel('Total in paise').fill('9007199254740993')
  await button(page, 'Place test order').click()
  await expect(page.getByRole('alert')).toBeVisible()
  expect(sends).toHaveLength(0)
  await page.getByLabel('Total in paise').fill('12900')
  await button(page, 'Place test order').evaluate((el) => {
    ;(el as HTMLButtonElement).click()
    ;(el as HTMLButtonElement).click()
  })
  await button(page, 'Retry same order').click()
  await expect(page.getByRole('heading', { name: 'Delivered' })).toBeVisible()
  expect(reads).toBe(1)
  expect(sends).toHaveLength(2)
  expect(sends[0]).toEqual(sends[1])
  expect(sends[0].key).toMatch(/^[0-9a-f-]{36}$/)
  expect(page.url()).not.toContain(id)
})
test('unpaid kitchen, payment, stale mutation reconciles and cancelling returns focus', async ({
  page,
}) => {
  let row = order
  await page.route('**/api/orders/' + id, (r) => r.fulfill({ json: row }))
  await page.route('**/status', (r) => {
    row = { ...row, status: 'ACCEPTED' }
    return r.fulfill({ status: 409, json: {} })
  })
  await page.route('**/api/orders', (r) => r.fulfill({ json: feed }))
  await auth(page, 'restaurant')
  await page.getByRole('button', { name: /Awaiting payment/ }).click()
  await expect(button(page, 'Accept order')).toBeDisabled()
  await button(page, 'Cancel order').click()
  await expect(button(page, 'Confirm cancellation')).toBeDisabled()
  await page.keyboard.press('Escape')
  await expect(button(page, 'Cancel order')).toBeFocused()
  row = { ...order, payment_status: 'PAID' }
  await button(page, 'Refresh ticket').click()
  await button(page, 'Accept order').click()
  await expect(button(page, 'Mark ready')).toBeVisible()
  await expect(page.getByText('TL-1111-1111-1111')).toBeVisible()
  await expect(page.getByText(/Write only this label/)).toBeVisible()
})
test('rider 202 hold, stale offer, assignment recovery, route disabled and delivery cleanup', async ({
  page,
}) => {
  let offers = 0,
    locations = 0,
    plans = 0
  let assigned = [id, shop]
  await page.route('**/assignments', (r) =>
    r.fulfill({
      json: assigned.map((id) => ({ id, status: 'PICKED_UP', restaurant: 'Tawa House' })),
    }),
  )
  await page.route('**/location', async (r) => {
    locations++
    expect(Object.keys(r.request().postDataJSON()).sort()).toEqual(['lat', 'lng'])
    await r.fulfill({
      status: locations === 2 ? 202 : 200,
      json: { received_at: new Date().toISOString(), revision: locations },
    })
  })
  await page.route('**/offers', (r) =>
    r.fulfill({ json: { offers: offers++ ? [] : [{ offer_id: id, order_id: id }] } }),
  )
  await page.route('**/accept', (r) => r.fulfill({ status: 409, json: {} }))
  await page.route('**/route', (r) => {
    plans++
    return r.fulfill({ status: 404, json: {} })
  })
  await page.route('**/status', (r) => {
    const delivered = r.request().url().split('/').at(-2)
    assigned = assigned.filter((id) => id !== delivered)
    return r.fulfill({ json: { ...order, status: 'DELIVERED', id: delivered } })
  })
  await auth(page, 'rider')
  await button(page, 'Go online').click()
  await expect(page.getByText(/Last trusted fix/)).toBeVisible()
  await button(page, 'Accept offer').click()
  await expect(page.getByText(/no longer available/)).toBeVisible()
  await expect(page.getByText('Confirming location')).toBeVisible({ timeout: 7500 })
  await button(page, 'Go offline').click()
  await expect(page.getByText(/no longer available/)).toHaveCount(0)
  await expect(page.getByLabel('Order ID', { exact: true })).toHaveCount(0)
  await expect(button(page, 'Mark delivered')).toHaveCount(2)
  await expect.poll(() => plans).toBe(1)
  await expect(page.getByText('Follow each order independently.')).toBeVisible()
  await page.route('**/route', (r) => r.fulfill({ json: { stops: [], pickup: null } }))
  await button(page, 'Refresh route').click()
  await expect(page.getByText('Follow each order independently.')).toBeVisible()
  await button(page, 'Mark delivered').first().click()
  await expect(button(page, 'Mark delivered')).toHaveCount(1)
  await expect(page.getByText(/Delivered #/)).toBeVisible()
  // Revoke on the second mutation. A background refresh before it must still see the job.
  await page.route('**/status', (r) => {
    assigned = []
    return r.fulfill({ status: 403, json: {} })
  })
  await button(page, 'Mark delivered').click()
  await expect(page.getByRole('alert')).toContainText('cannot access')
  await expect(button(page, 'Mark delivered')).toHaveCount(0)
  await button(page, 'Sign out').click()
  const before = [offers, locations]
  await page.waitForTimeout(5200)
  expect([offers, locations]).toEqual(before)
})
test('expiry drops private data and offers sign in again', async ({ page }) => {
  await page.route('**/api/orders/*', (r) => r.fulfill({ status: 401, json: {} }))
  await page.route('**/api/restaurants', (r) => r.fulfill({ json: [] }))
  await page.route('**/api/orders', (r) => r.fulfill({ json: feed }))
  await auth(page, 'customer')
  await button(page, 'My orders').click()
  await page.getByRole('button', { name: /Awaiting payment/ }).click()
  await expect(page.getByText(/Your session expired/)).toBeVisible()
  await expect(page.getByText('Sample replay')).toHaveCount(0)
})
test('expired or hidden GPS cannot continue sharing and never asks for device location', async ({
  page,
}) => {
  await page.route('**/assignments', (r) => r.fulfill({ json: [] }))
  await page.route('**/offers', (r) => r.fulfill({ json: { offers: [] } }))
  let writes = 0
  await page.route('**/location', (r) => {
    writes++
    return r.fulfill({
      status: 200,
      json: { revision: writes, received_at: new Date(Date.now() - 62000).toISOString() },
    })
  })
  await auth(page, 'rider')
  await button(page, 'Go online').click()
  await expect(page.getByText(/Location expired/)).toBeVisible()
  await page.evaluate(() => {
    Object.defineProperty(document, 'hidden', { value: true, configurable: true })
    document.dispatchEvent(new Event('visibilitychange'))
    Object.defineProperty(document, 'hidden', { value: false, configurable: true })
    document.dispatchEvent(new Event('visibilitychange'))
  })
  await expect(button(page, 'Go online')).toBeVisible()
  await expect(page.getByText(/Sharing paused/)).toBeVisible()
  expect(writes).toBe(1)
})
test('slow login stays bounded, password clears on submit and errors are inline', async ({
  page,
}) => {
  await page.route('**/api/auth/login', async (r) => {
    await new Promise((resolve) => setTimeout(resolve, 4100))
    await r.fulfill({ status: 503, json: { error: { code: 'SERVICE_UNAVAILABLE' } } })
  })
  await page.goto('/#sign-in')
  await page.getByLabel('Username').fill('review')
  await page.locator('input[type=password]').fill('disposable')
  await button(page, 'Sign in').click()
  await expect(page.locator('input[type=password]')).toHaveValue('')
  await expect(page.getByText('Still connecting…')).toBeVisible()
  await expect(page.getByRole('alert')).toContainText('temporarily unavailable')
})
test('menu quantities, checkout retry, demo payment recovery and history without IDs', async ({
  page,
}) => {
  const dishes = [
    { id: 'paneer', name: 'Paneer roll', price: 12900 },
    { id: 'naan', name: 'Naan', price: 4900 },
  ]
  const restaurant = { id: shop, key: 'tawa', name: 'Tawa House', cuisine: 'Indian', dishes }
  let row = {
    ...ticket,
    total: 30700,
    demo: true,
    basket: {
      restaurant: restaurant.name,
      items: dishes.map((d, i) => ({ ...d, quantity: 2 - i })),
    },
  }
  let payments = 0
  const sends: { body: unknown; key: string }[] = []
  await page.route('**/api/restaurants', (r) => r.fulfill({ json: [restaurant] }))
  await page.route('**/api/orders', (r) => {
    if (r.request().method() === 'GET') return r.fulfill({ json: { ...feed, orders: [row] } })
    sends.push({ body: r.request().postDataJSON(), key: r.request().headers()['idempotency-key'] })
    return r.fulfill({ status: sends.length === 1 ? 503 : 201, json: row })
  })
  await page.route('**/api/orders/' + id, (r) => r.fulfill({ json: row }))
  await page.route('**/track', (r) => r.fulfill({ status: 503, json: {} }))
  await page.route('**/demo-payment', (r) => {
    payments++
    row = { ...row, payment_status: 'PAID', version: 2 }
    return r.fulfill({ status: 409, json: {} })
  })
  await auth(page, 'customer')
  await page.getByRole('button', { name: /Tawa House/ }).click()
  await expect(button(page, 'Place order')).toBeDisabled()
  await button(page, 'Add Paneer roll').click()
  await button(page, 'Remove one Paneer roll').click()
  await expect(button(page, 'Place order')).toBeDisabled()
  await button(page, 'Add Paneer roll').click()
  await button(page, 'Add one Paneer roll').click()
  await button(page, 'Add Naan').click()
  await expect(page.locator('.cart-total')).toContainText('3 items')
  await expect(page.locator('.cart-total')).toContainText('₹307.00')
  await button(page, 'Place order').click()
  await expect(button(page, 'Add one Paneer roll')).toBeDisabled()
  await button(page, 'Retry same order').click()
  await page.getByRole('button', { name: /Payment done/ }).click()
  await expect(page.getByRole('heading', { name: 'Waiting for restaurant' })).toBeVisible()
  await expect(page.getByText('2 × Paneer roll')).toBeVisible()
  expect(sends[0]).toEqual(sends[1])
  expect(sends[0].body).toEqual({
    restaurant_id: shop,
    menu_key: 'tawa',
    delivery: { lat: 18.538, lng: 73.86 },
    quoted_total: 30700,
    items: [
      { dish_id: 'paneer', quantity: 2 },
      { dish_id: 'naan', quantity: 1 },
    ],
  })
  await button(page, 'My orders').click()
  await expect(page.locator('.order-row')).toContainText('Paid')
  expect(payments).toBe(1)
})

test('the private pin is fetched on demand and removed on delivery', async ({ page }) => {
  let status = 'READY'
  let reads = 0
  await page.route('**/assignments', (r) => r.fulfill({
    json: status === 'DELIVERED' ? [] : [{ id, status, restaurant: 'Tawa House' }],
  }))
  await page.route('**/assignments/' + id + '/pin', (r) => {
    reads++
    return r.fulfill({ json: { lat: 18.5362, lng: 73.8777 } })
  })
  await page.route('**/status', (r) => {
    status = r.request().postDataJSON().status
    return r.fulfill({ json: { ...order, status } })
  })
  await auth(page, 'rider')
  await expect(page.getByText('TL-1111-1111-1111')).toBeVisible()
  await expect(button(page, 'Show delivery pin')).toHaveCount(0)
  await button(page, 'Confirm pickup').click()
  await expect(button(page, 'Show delivery pin')).toBeVisible()
  expect(reads).toBe(0)
  const coords = page.getByText('18.53620, 73.87770')
  await button(page, 'Show delivery pin').click()
  await expect(coords).toBeVisible()
  await button(page, 'Hide delivery pin').click()
  await expect(coords).toHaveCount(0)
  await button(page, 'Show delivery pin').click()
  await expect(coords).toBeVisible()
  expect(reads).toBe(2)
  await button(page, 'Mark delivered').click()
  await expect(coords).toHaveCount(0)
  await expect(page.getByText('TL-1111-1111-1111')).toHaveCount(0)
})
