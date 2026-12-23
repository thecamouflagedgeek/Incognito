// Isolated browser checks for sign-in, backend session refresh, expiry, and logout-on-401.
import assert from 'node:assert/strict';
import { build } from '../../tools/webprover/node_modules/esbuild/lib/main.js';
import puppeteer from '../../tools/webprover/node_modules/puppeteer-core/lib/esm/puppeteer/puppeteer-core.js';
import { fileURLToPath } from 'node:url';

const entry = fileURLToPath(new URL('../src/services/api.ts', import.meta.url));
const result = await build({
  entryPoints: [entry],
  bundle: true,
  write: false,
  platform: 'browser',
  format: 'iife',
  globalName: 'IncognitoApi',
  define: {
    'import.meta.env': JSON.stringify({
      DEV: false,
      VITE_API_BASE_URL: 'https://api.test.invalid',
      VITE_FORCE_MOCK: 'false',
      VITE_USE_MOCK_FALLBACK: 'false',
    }),
  },
});

const browserPath = process.env.CHROME_PATH ??
  (process.platform === 'win32' ? 'C:/Program Files/Google/Chrome/Application/chrome.exe' : '');
if (!browserPath) throw new Error('Set CHROME_PATH to a local Chrome/Chromium executable');

const browser = await puppeteer.launch({ executablePath: browserPath, headless: true });
try {
  const page = await browser.newPage();
  await page.setContent('<!doctype html><title>staff auth test</title>');
  await page.evaluate(() => {
    const storage = new Map();
    Object.defineProperty(window, 'sessionStorage', {
      value: {
        getItem: (key) => storage.get(key) ?? null,
        setItem: (key, value) => storage.set(key, String(value)),
        removeItem: (key) => storage.delete(key),
      },
    });
  });
  await page.addScriptTag({ content: result.outputFiles[0].text });
  await page.evaluate(() => {
    window.__auth = { requests: [], expire: false, rejectLogin: false, refreshRejected: false,
      refreshUnavailable: false, expiredEvents: 0 };
    window.addEventListener('incognito:auth-expired', () => { window.__auth.expiredEvents += 1; });
    window.fetch = async (input, init = {}) => {
      const url = new URL(typeof input === 'string' ? input : input.url);
      const path = url.pathname;
      const headers = new Headers(init.headers);
      const token = (headers.get('Authorization') || '').replace(/^Bearer\s+/, '');
      window.__auth.requests.push({ path, token, body: init.body ? JSON.parse(init.body) : null });

      if (path === '/auth/sign-in') {
        if (window.__auth.rejectLogin) return Response.json({ detail: { reason: 'invalid_credentials' } }, { status: 401 });
        return Response.json({ access_token: 'access-1', refresh_token: 'refresh-1', expires_in: 300, token_type: 'bearer' });
      }
      if (path === '/auth/refresh') {
        if (window.__auth.refreshUnavailable) {
          return Response.json({ detail: { reason: 'auth_unavailable' } }, { status: 503 });
        }
        if (window.__auth.refreshRejected) return Response.json({ detail: { reason: 'invalid_token' } }, { status: 401 });
        return Response.json({ access_token: 'access-2', refresh_token: 'refresh-2', expires_in: 300, token_type: 'bearer' });
      }
      if (path === '/auth/sign-out') return new Response(null, { status: 204 });
      if (path === '/hr/me' && token === 'access-2') {
        return Response.json({
          id: 'staff-1', name: 'Staff User', role: 'assigned_investigator', title: 'Investigator',
          permissions: ['hr.witnesses.invite'], dashboard: 'inbox', allowed_pages: ['dashboard', 'inbox', 'witness'],
        });
      }
      if (path.startsWith('/hr/')) {
        if (window.__auth.expire || token !== 'access-2') {
          return Response.json({ detail: { reason: 'staff_auth_required' } }, { status: 401 });
        }
        return Response.json([]);
      }
      throw new Error(`unexpected fetch ${path}`);
    };
  });

  const signedIn = await page.evaluate(() => IncognitoApi.ApiService.signIn('staff@example.org', 'correct-password'));
  assert.equal(signedIn.success, true);
  await page.evaluate(() => { IncognitoApi.ApiService.accessTokenExpiresAt = 0; });
  const reports = await page.evaluate(() => IncognitoApi.ApiService.getReports());
  assert.equal(reports.success, true, 'expired access token should refresh before the protected request');
  const profile = await page.evaluate(async () => {
    const response = await IncognitoApi.ApiService.getStaffProfile();
    IncognitoApi.ApiService.setUser(response.data);
    return response.data;
  });
  assert.equal(profile.role, 'assigned_investigator');
  assert.equal(profile.permissions[0], 'hr.witnesses.invite');

  let state = await page.evaluate(() => ({
    requests: window.__auth.requests,
    refreshToken: sessionStorage.getItem('incognito_staff_refresh_token'),
    accessStored: sessionStorage.getItem('access_token'),
  }));
  assert.equal(state.refreshToken, 'refresh-2', 'rotated refresh token should be kept for this tab');
  assert.equal(state.accessStored, null, 'access token must remain in memory');
  assert.deepEqual(state.requests.find((item) => item.path === '/auth/sign-in').body,
    { email: 'staff@example.org', password: 'correct-password' });
  assert.equal(state.requests.some((item) => item.path === '/_stub/dev-token'), false);

  const signedOut = await page.evaluate(() => IncognitoApi.ApiService.signOut());
  assert.equal(signedOut, true);
  assert.equal(await page.evaluate(() => sessionStorage.getItem('incognito_staff_refresh_token')), null);

  await page.evaluate(async () => {
    await IncognitoApi.ApiService.signIn('staff@example.org', 'correct-password');
    IncognitoApi.ApiService.accessTokenExpiresAt = 0;
    await IncognitoApi.ApiService.getReports();
  });
  await page.evaluate(() => {
    IncognitoApi.ApiService.accessTokenExpiresAt = 0;
    window.__auth.refreshUnavailable = true;
  });
  const unavailable = await page.evaluate(() => IncognitoApi.ApiService.getReports());
  assert.equal(unavailable.status, 503);
  state = await page.evaluate(() => ({
    refreshToken: sessionStorage.getItem('incognito_staff_refresh_token'),
    expiredEvents: window.__auth.expiredEvents,
  }));
  assert.equal(state.refreshToken, 'refresh-2', 'temporary auth outages must preserve the refresh token');
  assert.equal(state.expiredEvents, 0);

  await page.evaluate(() => {
    window.__auth.expire = true;
    window.__auth.refreshUnavailable = false;
    window.__auth.refreshRejected = true;
  });
  const expired = await page.evaluate(() => IncognitoApi.ApiService.getReports());
  assert.equal(expired.success, false);
  assert.equal(expired.status, 401);
  state = await page.evaluate(() => ({
    refreshToken: sessionStorage.getItem('incognito_staff_refresh_token'),
    expiredEvents: window.__auth.expiredEvents,
  }));
  assert.equal(state.refreshToken, null, 'failed refresh clears the local session');
  assert.equal(state.expiredEvents, 1, 'unauthorized response notifies the auth provider');

  await page.evaluate(() => { window.__auth.rejectLogin = true; });
  const rejected = await page.evaluate(() => IncognitoApi.ApiService.signIn('staff@example.org', 'wrong-password'));
  assert.equal(rejected.success, false);
  assert.equal(rejected.status, 401);

  console.log(JSON.stringify({ signIn: true, sessionRefresh: true, backendProfile: true, logout: true,
    transientOutage: true, expiryLogout: true, invalidCredentials: true }));
} finally {
  await browser.close();
}
