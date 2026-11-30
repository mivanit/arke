/* Multiplayer browser behavior, served entirely by Playwright fixtures. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.ARKE_PLAYWRIGHT_MODULE || 'playwright');

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.ARKE_CHROME || chromium.executablePath(), headless: true });
  try {
    const page = await browser.newPage(), errors = [], posts = [];
    page.on('pageerror', error => errors.push(error.message));
    let revoked = false, loseProjectReply = true;
    const base = { id: 'shared', name: 'Shared agent', profile: 'shared', shared: true, harness: 'codex', cwd: '/workspace', state: 'idle', active: null, paused: false, archived: false, error: '', preview: '', control_token: 'one', revision: 'one', queue: [], approvals: [], history_mode: 'replace', history: [
      { seq: 1, kind: 'user', data: { text: 'My message', origin: 'human', actor: { id: 'bob', name: 'Bob' } } },
      { seq: 2, kind: 'user', data: { text: 'Another message', origin: 'human', actor: { id: 'carol', name: '<Carol>' } } },
      { seq: 3, kind: 'user', data: { text: 'Old message', origin: 'human' } },
    ] };
    await page.route('http://multiplayer.test/**', async route => {
      const req = route.request(), url = new URL(req.url()), user = (req.headers().authorization || '').slice(7);
      if (url.pathname.startsWith('/api/')) {
        if (!['bob', 'carol'].includes(user) || revoked) return route.fulfill({ status: 401, json: { detail: 'Token revoked' } });
        const operator = user === 'carol';
        const row = { ...base, controls: Object.fromEntries(['stop', 'stop_now', 'resume', 'archive', 'restore'].map(a => [a, { allowed: operator, reason: operator ? '' : 'Permission required' }])), abilities: { send: true, interrupt: operator, approve: operator, queue: operator } };
        if (url.pathname === '/api/conversations') return route.fulfill({ json: { conversations: [row], role: 'user', user: { id: user, name: user }, permissions: { 'arke.chat.send': true, 'arke.project.send': true, 'arke.agent.archive': operator }, shared: null, title: 'Team', dashboard: false, projects: true, profiles: [] } });
        if (url.pathname.endsWith('/events')) return route.fulfill({ contentType: 'text/event-stream', body: 'event: snapshot\ndata: ' + JSON.stringify(row) + '\n\n' });
        if (url.pathname === '/api/projects') return route.fulfill({ json: { projects: [{ path: '/humans', members: 0, subscribed: 0 }] } });
        if (url.pathname === '/api/project-messages' && req.method() === 'GET') return route.fulfill({ json: { messages: [{ id: 1, ts: 1700000000, from: 'human', author: { id: 'carol', name: '<Carol>' }, text: '<img src=x onerror=alert(1)>' }] } });
        if (url.pathname === '/api/project-messages' && req.method() === 'POST') {
          posts.push(req.postDataJSON());
          if (loseProjectReply) { loseProjectReply = false; return route.abort(); }
          return route.fulfill({ json: { id: 2 } });
        }
        return route.fulfill({ json: row });
      }
      const file = /\.(js|css)$/.test(url.pathname) ? path.basename(url.pathname) : 'chat.html';
      return route.fulfill({ contentType: file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html', body: fs.readFileSync(path.join(__dirname, '../web', file), 'utf8') });
    });
    await page.goto('http://multiplayer.test/chat');
    await page.locator('#key').fill('bob'); await page.locator('#login button').click();
    await page.waitForFunction(() => document.querySelector('arke-chat').snapshot?.id === 'shared');
    assert.equal(await page.locator('#unlock-owner').isVisible(), false);
    assert.equal(await page.locator('#lock-owner').isVisible(), false);
    assert.equal(await page.locator('#identity').textContent(), 'Signed in as bob');
    const history = await page.locator('arke-chat #history').textContent();
    assert.ok(history.includes('You') && history.includes('<Carol>') && history.includes('Legacy human'));
    assert.equal(await page.locator('arke-chat #stop').isVisible(), false);
    assert.equal(await page.locator('arke-chat').locator('script,img').count(), 0);

    // Retry receipts and drafts are scoped to stable identity, even in the same chat.
    const isolation = await page.evaluate(async () => {
      const chat = document.querySelector('arke-chat'); chat.disconnect(); chat.follow = () => {};
      const request = async () => { throw new TypeError('lost response'); };
      await chat.open({ id: 'shared', request, viewer: { id: 'bob', name: 'Bob' } });
      const row = { id: 'shared', name: 'Agent', harness: 'codex', cwd: '/workspace', active: null, state: 'idle', paused: false, archived: false, queue: [], history: [], approvals: [], preview: '', abilities: { send: true, queue: false, approve: false, interrupt: false }, controls: {} };
      chat.render(row); chat.$('message').value = 'Bob draft'; await chat.send();
      const rid = chat.pending.request_id;
      await chat.open({ id: 'shared', request, viewer: { id: 'carol', name: 'Carol' }, preserveDraft: true });
      const isolated = !chat.pending && chat.$('message').value === '';
      await chat.open({ id: 'shared', request, viewer: { id: 'bob', name: 'Bob' } });
      return isolated && chat.pending.request_id === rid && chat.$('message').value === 'Bob draft';
    });
    assert.ok(isolation);
    await page.locator('#project-toggle').click();
    await page.locator('arke-projects #feed article').waitFor();
    assert.ok((await page.locator('arke-projects #feed').textContent()).includes('<Carol>'));
    assert.equal(await page.locator('arke-projects').locator('img,script').count(), 0);
    await page.locator('arke-projects #text').fill('Room message'); await page.locator('arke-projects #send').click();
    await page.getByRole('button', { name: 'Retry same message', exact: true }).waitFor();
    await page.locator('arke-projects #text').fill('Edited draft'); await page.locator('arke-projects #send').click();
    await page.waitForFunction(() => document.querySelector('arke-projects').pending === null);
    assert.equal(posts.length, 2); assert.deepEqual(posts[0], posts[1]);
    await page.setViewportSize({ width: 390, height: 844 });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1), false);
    assert.equal(await page.locator('arke-projects #text').inputValue(), 'Edited draft');
    revoked = true;
    await page.locator('#login').waitFor({ state: 'visible' });
    assert.equal(await page.locator('arke-projects #feed').textContent(), '');
    assert.equal(await page.evaluate(() => ArkeAuth.key()), '');
    assert.deepEqual(errors, []);
    console.log('ok: named authors, permissions, identity-scoped drafts and retries, human rooms, and revoked access');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
