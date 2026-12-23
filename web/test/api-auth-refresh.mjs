// Dev-only JWT recovery tests: token expiry, backend restart, direct fetches, and production no-retry behavior.
import assert from 'node:assert/strict';
import { build } from '../../tools/webprover/node_modules/esbuild/lib/main.js';
import puppeteer from '../../tools/webprover/node_modules/puppeteer-core/lib/esm/puppeteer/puppeteer-core.js';
import { fileURLToPath } from 'node:url';

const entry = fileURLToPath(new URL('../src/services/api.ts', import.meta.url));
const bundle = async (name, dev) => {
  const env = {
    DEV: dev,
    VITE_API_BASE_URL: 'https://api.test.invalid',
    VITE_FORCE_MOCK: 'false',
    VITE_USE_MOCK_FALLBACK: 'false',
    VITE_STAFF_TOKEN: '',
    VITE_DEV_AUTO_LOGIN: 'true',
  };
  const result = await build({
    entryPoints: [entry],
    bundle: true,
    write: false,
    platform: 'browser',
    format: 'iife',
    globalName: name,
    define: { 'import.meta.env': JSON.stringify(env) },
  });
  return result.outputFiles[0].text;
};

const browserPath = process.env.CHROME_PATH ??
  (process.platform === 'darwin'
    ? '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
    : '');
if (!browserPath) throw new Error('Set CHROME_PATH to a local Chrome/Chromium executable');

const browser = await puppeteer.launch({ executablePath: browserPath, headless: true });
try {
  const page = await browser.newPage();
  await page.setContent('<!doctype html><title>auth refresh test</title>');
  await page.addScriptTag({ content: await bundle('IncognitoDev', true) });
  await page.evaluate(() => {
    window.__auth = { epoch: 0, tokenNumber: 0, minted: [], requests: [], expire: new Set() };
    window.fetch = async (input, init = {}) => {
      const path = new URL(typeof input === 'string' ? input : input.url).pathname;
      const headers = new Headers(init.headers);
      const token = (headers.get('Authorization') || '').replace(/^Bearer\s+/, '');
      if (path === '/_stub/dev-token') {
        const value = `dev-${window.__auth.epoch}-${++window.__auth.tokenNumber}`;
        window.__auth.minted.push(value);
        return Response.json({ access_token: value, token_type: 'bearer', expires_in: 300 });
      }
      if (path.startsWith('/hr/')) {
        window.__auth.requests.push({ path, token });
        if (!token.startsWith(`dev-${window.__auth.epoch}-`) || window.__auth.expire.has(token)) {
          return Response.json({ detail: { reason: 'staff_auth_required' } }, { status: 401 });
        }
        if (path.endsWith('/file')) {
          return new Response(new Blob(['ZZTEST evidence bytes'], { type: 'text/plain' }), {
            status: 200, headers: { 'X-Content-SHA256': 'test-hash' },
          });
        }
        return Response.json([]);
      }
      throw new Error(`unexpected fetch ${path}`);
    };
  });

  await page.evaluate(async () => {
    await IncognitoDev.ApiService.ensureDevToken();
    window.__auth.expire.add(window.__auth.minted.at(-1));
  });
  const first = await page.evaluate(() => IncognitoDev.ApiService.getReports());
  assert.equal(first.success, true, 'expired initial token should refresh and retry');
  let stats = await page.evaluate(() => window.__auth);
  assert.equal(stats.minted.length, 2);
  assert.deepEqual(stats.requests.slice(0, 2).map((r) => r.token), stats.minted.slice(0, 2));

  // Model an API process restart: every previously minted JWT is now rejected.
  await page.evaluate(() => { window.__auth.epoch += 1; });
  const afterRestart = await page.evaluate(() => IncognitoDev.ApiService.getReports());
  assert.equal(afterRestart.success, true, 'backend restart should refresh and retry once');
  stats = await page.evaluate(() => window.__auth);
  assert.equal(stats.minted.length, 3);
  assert.deepEqual(stats.requests.slice(2, 4).map((r) => r.token), [stats.minted[1], stats.minted[2]]);

  // Direct evidence fetches bypass live(); they must use the same one-retry auth path.
  await page.evaluate(() => { window.__auth.epoch += 1; });
  const direct = await page.evaluate(() => IncognitoDev.ApiService.openEvidenceFile('INC-AUTH-TEST', 'EVD-TEST'));
  assert.equal(direct.success, true, 'direct evidence fetch should refresh and retry');
  stats = await page.evaluate(() => window.__auth);
  assert.equal(stats.minted.length, 4);
  assert.deepEqual(stats.requests.slice(4, 6).map((r) => r.token), [stats.minted[2], stats.minted[3]]);
  await page.evaluate((url) => IncognitoDev.ApiService.releaseVaultObjectUrl(url), direct.data.url);

  // A production bundle must not mint a dev token or retry an unauthorized response.
  await page.addScriptTag({ content: await bundle('IncognitoProduction', false) });
  const prod = await page.evaluate(async () => {
    const before = window.__auth.requests.length;
    const mintedBefore = window.__auth.minted.length;
    const result = await IncognitoProduction.ApiService.getReports();
    return { result, requestDelta: window.__auth.requests.length - before,
      mintedDelta: window.__auth.minted.length - mintedBefore };
  });
  assert.equal(prod.result.success, false);
  assert.equal(prod.result.status, 401);
  assert.equal(prod.requestDelta, 1, 'production must not retry a 401');
  assert.equal(prod.mintedDelta, 0, 'production must never mint a development token');

  console.log(JSON.stringify({
    expiredTokenRetriedOnce: true,
    backendRestartRetriedOnce: true,
    directEvidenceFetchRetriedOnce: true,
    production401NotRetried: true,
  }));
} finally {
  await browser.close();
}
