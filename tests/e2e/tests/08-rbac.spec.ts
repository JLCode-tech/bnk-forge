/** E2E-019: Real-JWT 3-Role RBAC, RolePill, Estate Protection & Zero-403 UI */
import { test, expect, type Page } from '@playwright/test';
import { TEST_CONFIG } from '../config/test-config';
import { LoginPage } from '../pages/login.page';
import { CommonPage } from '../pages/common.page';

const E2E_OP_USER = 'e2e-rbac-sase';
const E2E_VW_USER = 'e2e-rbac-viewer';
const E2E_SYNTH_CRED = 'SYNTH_E2E_Role_Check_9!';

async function ensureRoleAccount(page: Page, adminToken: string, username: string, role: 'operator' | 'viewer') {
  const headers = { Authorization: `Bearer ${adminToken}` };
  const listResp = await page.request.get(`${TEST_CONFIG.apiUrl}/api/auth/users`, { headers });
  expect(listResp.ok()).toBeTruthy();
  const existing = ((await listResp.json()).users ?? []).find((u: { username: string }) => u.username === username);
  const url = existing ? `${TEST_CONFIG.apiUrl}/api/auth/users/${existing.id}` : `${TEST_CONFIG.apiUrl}/api/auth/users`;
  const resp = existing
    ? await page.request.put(url, { headers, data: { role, is_active: true, password: E2E_SYNTH_CRED } })
    : await page.request.post(url, { headers, data: { username, email: `${username}@example.com`, role, password: E2E_SYNTH_CRED } });
  expect(resp.ok()).toBeTruthy();
}

function trackForbiddenResponses(page: Page): string[] {
  const forbidden: string[] = [];
  page.on('response', (r) => {
    if (r.status() === 403 && r.url().includes('/api/')) forbidden.push(`${r.request().method()} ${r.url()}`);
  });
  return forbidden;
}

test.describe('RBAC — Real-JWT 3-Role Estate & Zero-403 UI', () => {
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

  test('admin sees Admin RolePill, Settings & Access, and zero 403s', async ({ page }) => {
    const forbidden = trackForbiddenResponses(page);
    const commonPage = new CommonPage(page);
    await new LoginPage(page).loginViaApi(TEST_CONFIG.credentials.admin.username, TEST_CONFIG.credentials.admin.password);
    await expect(page.getByTestId('role-pill')).toContainText('Admin');
    for (const label of ['System', 'Users', 'MCP Server']) expect(await commonPage.isSidebarLinkVisible(label)).toBeTruthy();
    for (const route of ['/projects', '/infrastructure', '/kubernetes', '/system']) {
      await page.goto(route);
      await page.waitForLoadState('networkidle');
      expect(page.url()).not.toContain('/login');
    }
    expect(forbidden).toEqual([]);
  });

  test('operator sees SA-SE RolePill, redirected from admin routes, and zero 403s', async ({ page }) => {
    const forbidden = trackForbiddenResponses(page);
    const commonPage = new CommonPage(page);
    await new LoginPage(page).loginViaApi(E2E_OP_USER, E2E_SYNTH_CRED);
    await expect(page.getByTestId('role-pill')).toContainText('SA-SE');
    expect(await commonPage.isSidebarLinkVisible('MCP Server')).toBeTruthy();
    expect(await commonPage.isSidebarLinkVisible('Credentials & Registries')).toBeTruthy();
    expect(await commonPage.isSidebarLinkVisible('System')).toBeFalsy();
    for (const adminRoute of ['/system', '/users']) {
      await page.goto(adminRoute);
      await page.waitForURL((u) => !u.pathname.startsWith(adminRoute), { timeout: 10_000 });
    }
    for (const route of ['/projects', '/infrastructure', '/kubernetes', '/catalog']) {
      await page.goto(route);
      await page.waitForLoadState('networkidle');
    }
    expect(forbidden).toEqual([]);
  });

  test('viewer sees Read-Only RolePill, hides write CTAs & Settings, and zero 403s', async ({ page }) => {
    const forbidden = trackForbiddenResponses(page);
    const commonPage = new CommonPage(page);
    await new LoginPage(page).loginViaApi(E2E_VW_USER, E2E_SYNTH_CRED);
    await expect(page.getByTestId('role-pill')).toContainText('Viewer · Read-Only');
    for (const label of ['System', 'MCP Server', 'Credentials & Registries']) expect(await commonPage.isSidebarLinkVisible(label)).toBeFalsy();
    for (const restricted of ['/system', '/mcp-server', '/access-methods', '/users']) {
      await page.goto(restricted);
      await page.waitForURL((u) => !u.pathname.startsWith(restricted), { timeout: 10_000 });
    }
    for (const [route, cta] of [['/projects', 'New Workspace'], ['/infrastructure', 'Register Cluster']] as const) {
      await page.goto(route);
      await page.waitForLoadState('networkidle');
      await expect(page.locator(`button:has-text("${cta}")`)).toHaveCount(0);
    }
    expect(forbidden).toEqual([]);
  });

  test('unauthenticated navigation redirects to /login and /mcp rejects missing bearer', async ({ page }) => {
    await page.goto('/login');
    await page.evaluate(() => localStorage.clear());
    await page.goto('/projects');
    await page.waitForURL('**/login', { timeout: 15_000 });
    const mcpResp = await page.request.post(`${TEST_CONFIG.baseUrl}/mcp`, { ignoreHTTPSErrors: true, data: { jsonrpc: '2.0', id: 1, method: 'ping' } });
    expect([401, 502]).toContain(mcpResp.status());
  });
});
