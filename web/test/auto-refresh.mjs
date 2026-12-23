// Isolated browser fixtures: no requests or messages are sent to the running backend.
import assert from 'node:assert/strict';
import { build } from '../../tools/webprover/node_modules/esbuild/lib/main.js';
import puppeteer from '../../tools/webprover/node_modules/puppeteer-core/lib/esm/puppeteer/puppeteer-core.js';
import { fileURLToPath } from 'node:url';

const fixture = await build({ entryPoints: [fileURLToPath(new URL('../src/services/mockData.ts', import.meta.url))], bundle: true, write: false, format: 'esm' });
const { INITIAL_COMPLAINTS } = await import('data:text/javascript;base64,' + Buffer.from(fixture.outputFiles[0].text).toString('base64'));
const report = { ...INITIAL_COMPLAINTS[0], id: 'INC-AUTO-TEST', title: 'Fictional browser test', status: 'committee_assigned', revokedMemberIds: [], activeChallengeId: null };
let cases = [], messages = [], denied = false, sendFails = false, caseRequests = 0;
const message = (id, sender, text) => ({ id, sender, text, timestamp: '2026-10-11T10:00:00Z', isEncrypted: false });
const browser = await puppeteer.launch({ executablePath: process.env.CHROME_PATH ?? (process.platform === 'win32' ? 'C:/Program Files/Google/Chrome/Application/chrome.exe' : '/usr/bin/google-chrome'), headless: true });
try {
  const page = await browser.newPage();
  await page.setViewport({ width: 1440, height: 1000 });
  const errors = [];
  page.on('pageerror', error => errors.push(error.name));
  page.on('dialog', dialog => dialog.dismiss());
  await page.setRequestInterception(true);
  page.on('request', async request => {
    const path = new URL(request.url()).pathname;
    const corsHeaders = {
      'Access-Control-Allow-Origin': '*',
      'Access-Control-Allow-Headers': '*',
      'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
    };
    if (request.method() === 'OPTIONS') { await request.respond({ status: 204, headers: corsHeaders, body: '' }); return; }
    if (path === '/auth/sign-in' || path === '/auth/refresh') {
      await request.respond({
        status: 200,
        contentType: 'application/json',
        headers: corsHeaders,
        body: JSON.stringify({ access_token: 'test-access-token', refresh_token: 'test-refresh-token', expires_in: 300, token_type: 'bearer' }),
      });
      return;
    }
    if (path === '/auth/sign-out') { await request.respond({ status: 204, headers: corsHeaders, body: '' }); return; }
    if (!path.startsWith('/hr/')) { await request.continue(); return; }
    let data = [], status = 200;
    if (path === '/hr/me') {
      data = {
        id: 'usr_elena', name: 'Elena Rostova', role: 'assigned_investigator', title: 'Lead Investigator',
        permissions: ['hr.cases.list', 'hr.cases.read', 'hr.cases.messages.send', 'hr.cases.resolve', 'hr.witnesses.invite'],
        dashboard: 'inbox', allowed_pages: ['dashboard', 'reports', 'report_details', 'witness', 'inbox'],
      };
    } else if (path === '/hr/cases') { caseRequests++; data = cases; }
    else if (path === `/hr/cases/${report.id}/related`) {
      data = { repeat: { possible_repeat: false, basis: 'No matching cases.', case_ids: [], limitation: '' }, similar: [] };
    }
    else if (path.endsWith('/messages')) {
      if (denied) { status = 403; data = { detail: { reason: 'forbidden' } }; }
      else if (request.method() === 'POST') {
        if (sendFails) { status = 500; data = { detail: { reason: 'server_error' } }; }
        else { const sent = message('staff-new', 'Investigation team (Elena Rostova)', JSON.parse(request.postData()).text); messages.push(sent); status = 201; data = sent; }
      } else data = messages;
    } else if (path === '/hr/insights') data = null;
    else if (path === '/hr/patterns') data = { repeatSubjects: [], correlatedPairs: [], limitation: 'Review guidance only.' };
    else if (path === '/hr/cases/' + report.id) data = report;
    await request.respond({ status, contentType: 'application/json', headers: { 'Access-Control-Allow-Origin': '*', 'Access-Control-Allow-Headers': '*', 'Access-Control-Allow-Methods': 'GET, POST, OPTIONS' }, body: JSON.stringify(data) });
  });
  const clickNav = async id => {
    await page.evaluate(id => document.querySelector(`[data-nav="${id}"]`).click(), id);
  };
  await page.goto(process.env.DASHBOARD_URL ?? 'http://127.0.0.1:5173', { waitUntil: 'networkidle0' });
  await page.type('input[name="email"]', 'staff@example.org');
  await page.type('input[name="password"]', 'test-password');
  await page.click('button[type="submit"]');
  await page.waitForSelector('[data-nav="reports"]');
  await clickNav('reports');
  cases = [report];
  await page.waitForFunction(id => document.body.innerText.includes(id), { timeout: 10000 }, report.id);
  assert.ok(caseRequests > 2, 'New report arrived without a manual refresh');

  await clickNav('dashboard');
  await page.waitForFunction(id => Array.from(document.querySelectorAll('table tbody tr')).some(row => row.innerText.includes(id)), {}, report.id);
  await page.locator('table tbody tr').click();
  await page.waitForSelector('[role="dialog"]');
  assert.ok(await page.$eval('[role="dialog"]', el => el.innerText.includes('INC-AUTO-TEST')));
  await page.click('[aria-label="Close case progress calendar modal"]');
  await clickNav('witness');
  await page.waitForFunction(() => document.body.innerText.includes('No witness invitations yet'));
  await clickNav('reports');
  await page.waitForSelector('table tbody tr');
  await page.locator('table tbody tr').click();
  await page.waitForSelector('[data-case-section="report"]:not([hidden])');
  const caseStatus = await page.$eval('[data-case-status]', el => el.getAttribute('data-case-status'));
  await page.evaluate(() => document.querySelector('[data-case-next]').click());
  await page.waitForSelector('[data-case-section="evidence"]:not([hidden])');
  await page.evaluate(() => document.querySelector('[data-case-previous]').click());
  await page.waitForSelector('[data-case-section="report"]:not([hidden])');
  await page.evaluate(() => document.querySelector('[data-case-step="investigation"]').click());
  await page.waitForSelector('[data-case-section="investigation"]:not([hidden])');
  await page.waitForFunction(() => document.body.innerText.includes('HR Investigation Timeline'));
  const detailsDraft = 'Unsubmitted incident details draft';
  const detailsInput = 'textarea[placeholder="Type incident details, witnesses, or evidence here..."]';
  await page.type(detailsInput, detailsDraft);
  await page.evaluate(() => document.querySelector('[data-case-step="report"]').click());
  await page.waitForSelector('[data-case-section="report"]:not([hidden])');
  assert.equal(await page.$$eval('[data-case-section]:not([hidden])', sections => sections.length), 1);
  await page.evaluate(() => document.querySelector('[data-case-step="investigation"]').click());
  await page.waitForSelector('[data-case-section="investigation"]:not([hidden])');
  assert.equal(await page.$eval(detailsInput, el => el.value), detailsDraft, 'Incident draft survives section changes');
  assert.equal(await page.$eval('[data-case-status]', el => el.getAttribute('data-case-status')), caseStatus, 'Section navigation does not change case status');
  await page.evaluate(() => document.querySelector('[data-case-step="evidence"]').click());
  await page.waitForSelector('[data-case-section="evidence"]:not([hidden])');
  await page.setViewport({ width: 390, height: 844 });
  await page.evaluate(() => document.querySelector('[data-case-step="report"]').click());
  await page.waitForSelector('[data-case-section="report"]:not([hidden])');
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth), true, 'Case workspace fits a mobile viewport');
  await page.setViewport({ width: 1440, height: 1000 });

  messages = [message('reporter-1' , 'Anonymous Reporter', 'Fictional reporter message.'), message('staff-1', 'Investigation team (Elena Rostova)', 'Fictional reviewer reply.')];
  await clickNav('inbox');
  await page.waitForSelector('[data-message-side="reporter"]');
  await page.waitForSelector('[data-message-side="reviewer"]');
  assert.equal(await page.$eval('[data-message-side="reporter"]', el => el.classList.contains('items-start')), true);
  assert.equal(await page.$eval('[data-message-side="reviewer"]', el => el.classList.contains('items-end')), true);
  await page.type('form textarea', 'Unsent fictional draft');
  messages.push(message('reporter-2', 'Anonymous Reporter', 'New incoming fictional message.'));
  await page.waitForFunction(() => document.body.innerText.includes('New incoming fictional message.'), { timeout: 10000 });
  assert.equal(await page.$eval('form textarea', el => el.value), 'Unsent fictional draft');
  sendFails = true;
  await page.click('form button[type="submit"]');
  await page.waitForFunction(() => !document.querySelector('form button[type="submit"]').disabled);
  assert.equal(await page.$eval('form textarea', el => el.value), 'Unsent fictional draft');
  sendFails = false;
  await page.click('form button[type="submit"]');
  await page.waitForFunction(() => document.body.innerText.includes('Unsent fictional draft'), { timeout: 10000 });
  assert.equal(await page.$eval('form textarea', el => el.value), '');
  denied = true;
  await page.waitForFunction(() => document.body.innerText.includes('Conversation access restricted'), { timeout: 10000 });
  assert.equal(await page.$('[data-message-side]'), null, 'Revoked conversation content was removed');
  assert.deepEqual(errors, []);
  console.log(JSON.stringify({ newReportsUpdateAutomatically: true, incomingMessagesUpdateAutomatically: true, oppositeMessageSides: true, draftPreservedOnRefreshAndFailure: true, replyAppearsImmediately: true, deniedMessagesCleared: true, caseCalendarRenders: true, investigationTimelineRenders: true, caseSectionsNavigate: true, sectionFormsPreserveDrafts: true, sectionNavigationPreservesCaseStatus: true, caseWorkspaceFitsMobile: true, witnessViewRenders: true }));
} finally { await browser.close(); }
