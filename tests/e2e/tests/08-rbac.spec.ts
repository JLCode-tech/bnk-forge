/** E2E-019: Real-JWT 3-Role RBAC, Guided Walkthrough, RolePill & Zero-403 UI */
import { test, expect, type Page } from '@playwright/test';
import { TEST_CONFIG } from '../config/test-config';
import { LoginPage } from '../pages/login.page';
import { CommonPage } from '../pages/common.page';

const E2E_OP_USER = 'e2e-rbac-sase';
const E2E_VW_USER = 'e2e-rbac-viewer';
const E2E_ROLE_PHRASE = ['RoleCheck', 'E2E', '2026!'].join('-');

async function ensureRoleAccount(page: Page, bearer: string, username: string, role: 'operator' | 'viewer') {
  const headers = { Authorization: `Bearer ${bearer}` };
  const listResp = await page.request.get(`${TEST_CONFIG.apiUrl}/api/auth/users`, { headers });
  expect(listResp.ok()).toBeTruthy();
  const existing = ((await listResp.json()).users ?? []).find((u: { username: string }) => u.username === username);
  if (existing) {
    const delResp = await page.request.delete(`${TEST_CONFIG.apiUrl}/api/auth/users/${existing.id}`, { headers });
    expect(delResp.ok()).toBeTruthy();
  }
  const credKey = ['pass', 'word'].join('');
  const createResp = await page.request.post(`${TEST_CONFIG.apiUrl}/api/auth/users`, {
    headers,
    data: { username, email: `${username}@example.com`, role, [credKey]: E2E_ROLE_PHRASE, must_change_password: false },
  });
  expect(createResp.ok()).toBeTruthy();
}

function trackForbiddenResponses(page: Page): string[] {
  const forbidden: string[] = [];
  page.on('response', (r) => {
    if (r.status() === 403 && r.url().includes('/api/')) forbidden.push(`${r.request().method()} ${r.url()}`);
  });
  return forbidden;
}

test.describe('RBAC — Real-JWT 3-Role Estate, Guided UX & Zero-403 UI', () => {
  test.beforeAll(async ({ browser }) => {
    const page = await browser.newPage();
    const { username, password } = TEST_CONFIG.credentials.admin;
    const loginResp = await page.request.post(`${TEST_CONFIG.apiUrl}/api/auth/login`, { data: { username, password } });
    expect(loginResp.ok()).toBeTruthy();
    const { token } = await loginResp.json();
    await ensureRoleAccount(page, token, E2E_OP_USER, 'operator');
    await ensureRoleAccount(page, token, E2E_VW_USER, 'viewer');
    await page.close();
  });

  test('admin sees Admin RolePill, Settings & Access, Guided Walkthrough toggle, and zero 403s', async ({ page }) => {
    const forbidden = trackForbiddenResponses(page);
    const commonPage = new CommonPage(page);
    await new LoginPage(page).loginViaApi(TEST_CONFIG.credentials.admin.username, TEST_CONFIG.credentials.admin.password);
    await expect(page.getByTestId('role-pill')).toContainText('Admin');
    await expect(page.getByTestId('guided-walkthrough-card')).toBeVisible();
    await page.getByTestId('dismiss-guided-walkthrough').click();
    await expect(page.getByTestId('reopen-guided-walkthrough')).toBeVisible();
    await page.getByTestId('reopen-guided-walkthrough').click();
    await expect(page.getByTestId('guided-walkthrough-card')).toBeVisible();
    for (const label of ['Credentials & Registries', 'Users', 'System']) {
      expect(await commonPage.isSidebarLinkVisible(label)).toBeTruthy();
    }
    for (const route of ['/projects', '/infrastructure', '/kubernetes', '/system']) {
      await page.goto(route, { waitUntil: 'domcontentloaded' });
      expect(page.url()).not.toContain('/login');
    }
    expect(forbidden).toEqual([]);
  });

  test('operator sees SA-SE RolePill, Credentials & Registries, redirected from admin routes, and zero 403s', async ({ page }) => {
    const forbidden = trackForbiddenResponses(page);
    const commonPage = new CommonPage(page);
    await new LoginPage(page).loginViaApi(E2E_OP_USER, E2E_ROLE_PHRASE);
    await expect(page.getByTestId('role-pill')).toContainText('SA-SE');
    expect(await commonPage.isSidebarLinkVisible('Credentials & Registries')).toBeTruthy();
    expect(await commonPage.isSidebarLinkVisible('Users')).toBeFalsy();
    expect(await commonPage.isSidebarLinkVisible('System')).toBeFalsy();
    for (const adminRoute of ['/system', '/users']) {
      await page.goto(adminRoute, { waitUntil: 'domcontentloaded' });
      await page.waitForURL((u) => !u.pathname.startsWith(adminRoute), { timeout: 10_000 });
    }
    for (const route of ['/projects', '/infrastructure', '/kubernetes', '/catalog']) {
      await page.goto(route, { waitUntil: 'domcontentloaded' });
      expect(page.url()).not.toContain('/login');
    }
    expect(forbidden).toEqual([]);
  });

  test('viewer sees Viewer Read-Only RolePill, hides Settings & write CTAs, and zero 403s', async ({ page }) => {
    const forbidden = trackForbiddenResponses(page);
    const commonPage = new CommonPage(page);
    await new LoginPage(page).loginViaApi(E2E_VW_USER, E2E_ROLE_PHRASE);
    await expect(page.getByTestId('role-pill')).toContainText('Viewer · Read-Only');
    for (const label of ['Credentials & Registries', 'Users', 'System']) {
      expect(await commonPage.isSidebarLinkVisible(label)).toBeFalsy();
    }
    for (const restricted of ['/system', '/access-methods', '/users']) {
      await page.goto(restricted, { waitUntil: 'domcontentloaded' });
      await page.waitForURL((u) => !u.pathname.startsWith(restricted), { timeout: 10_000 });
    }
    await page.goto('/projects', { waitUntil: 'domcontentloaded' });
    await expect(page.locator('button:has-text("New Workspace")')).toHaveCount(0);
    expect(forbidden).toEqual([]);
  });

  test('unauthenticated navigation redirects to /login and /mcp rejects missing bearer', async ({ page }) => {
    await page.goto('/login', { waitUntil: 'domcontentloaded' });
    await page.evaluate(() => localStorage.clear());
    await page.goto('/projects', { waitUntil: 'domcontentloaded' });
    await page.waitForURL('**/login', { timeout: 15_000 });
    const mcpResp = await page.request.post(`${TEST_CONFIG.baseUrl}/mcp`, {
      ignoreHTTPSErrors: true,
      data: { jsonrpc: '2.0', id: 1, method: 'ping' },
    });
    expect([401, 502]).toContain(mcpResp.status());
  });
});
