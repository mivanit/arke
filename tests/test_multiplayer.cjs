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
      { seq: 2, kind: 'user', data: { text: 'Please explain event: access_revoked', origin: 'human', actor: { id: 'carol', name: '<Carol>' } } },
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
        if (url.pathname === '/api/projects') return route.fulfill({ json: { can_send: true, projects: [{ path: '/humans', members: 0, subscribed: 0, ntfy_topic: 'arke-project-humans' }] } });
        if (url.pathname === '/api/project-messages' && req.method() === 'GET') return route.fulfill({ json: { can_send: true, cursor: 1, has_more: false, has_earlier: false, messages: [{ id: 1, ts: 1700000000, from: 'human', author: { id: 'carol', name: '<Carol>' }, text: '<img src=x onerror=alert(1)>' }] } });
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
    assert.equal(await page.locator('arke-projects #notification-topic').textContent(), 'ntfy topic: arke-project-humans');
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
    // Cursor paging, navigation races, and list refreshes on the reusable room component.
    const roomChecks = await page.evaluate(async () => {
      const room = document.createElement('arke-projects'); document.body.append(room);
      const calls = [], make = (from, to) => Array.from({ length: to - from + 1 }, (_, i) => ({ id: from + i, ts: 1700000000, from: 'human', text: 'message ' + (from + i) }));
      let release, high = 100;
      const request = async path => {
        calls.push(path);
        const url = new URL(path, location.origin);
        if (url.pathname === '/api/projects') return { can_send: true, projects: [{ path: '/humans' }, { path: '/other' }] };
        if (url.searchParams.has('before')) return new Promise(resolve => { release = resolve; });
        const since = Number(url.searchParams.get('since') || 0), end = Math.min(since + 100, high);
        return { can_send: true, messages: since < end ? make(since + 1, end) : [], cursor: end, has_more: end < high, has_earlier: true };
      };
      const wait = async condition => {
        const end = Date.now() + 5000;
        while (!condition()) { if (Date.now() > end) throw Error('room test timed out'); await new Promise(r => setTimeout(r, 5)); }
      };
      const options = { request, enabled: true, user: { id: 'bob' }, canSend: true };
      await room.open(options); await wait(() => room.cursor === 100);
      high = 300; room.pollSoon(); await wait(() => room.cursor === 300);
      const contiguous = [...room.messages.keys()].every((id, i) => id === i + 1) && room.messages.size === 300;
      const firstNode = room.$('feed').firstChild; clearTimeout(room.timer); await room.poll(); clearTimeout(room.timer);
      const stable = room.$('feed').firstChild === firstNode;
      room.$('text').value = 'keep this draft'; await room.open(options);
      const preserved = room.$('text').value === 'keep this draft' && room.cursor === 300;
      const earlier = room.readEarlier(); await wait(() => !!release);
      const old = release; release = null;
      await wait(() => !room.polling); clearTimeout(room.timer);
      const count = calls.length; await room.poll(); clearTimeout(room.timer);
      const lightweight = calls.slice(count).every(path => path === '/api/projects');
      room.$('room').value = '/other'; room.switchRoom();
      const enabled = !room.$('earlier').disabled;
      old({ messages: make(900, 901), can_send: true, has_earlier: false }); await earlier;
      await wait(() => room.cursor === 300);
      const switched = !room.messages.has(900);
      const another = room.readEarlier(); await wait(() => !!release);
      room.latest(); release({ messages: make(800, 801), can_send: true, has_earlier: false }); await another;
      await wait(() => room.cursor === 300);
      const latest = !room.messages.has(800) && !room.browsing && !room.$('earlier').disabled;
      await room.open({ ...options, user: { id: 'carol' } });
      const isolated = room.$('text').value === '';
      room.remove();
      return { contiguous, stable, preserved, lightweight, enabled, switched, latest, isolated };
    });
    assert.deepEqual(roomChecks, { contiguous: true, stable: true, preserved: true, lightweight: true, enabled: true, switched: true, latest: true, isolated: true });

    // An accepted request with a lost response stays uncertain after a rejected retry.
    // Reopening the component also exercises receipts recovered from session storage.
    const retryChecks = await page.evaluate(async () => {
      const results = [];
      for (const tag of ['arke-chat', 'arke-projects']) {
        for (const status of [400, 401, 403, 409, 429]) {
          const component = document.createElement(tag); document.body.append(component);
          const chat = tag === 'arke-chat', sent = [], accepted = new Set();
          const id = 'retry-' + tag + '-' + status;
          component.follow = () => {}; component.pollSoon = () => {};
          const request = async (path, options) => {
            if (!options?.body) return { can_send: true, projects: [{ path: '/' + id }] };
            const message = JSON.parse(options.body); sent.push(message);
            if (sent.length === 2) throw Object.assign(new Error('rejected retry'), { status });
            accepted.add(message.request_id);
            if (sent.length === 1) throw new TypeError('accepted, response lost');
            return {};
          };
          const open = async () => {
            if (chat) {
              await component.open({ id, request, viewer: { id: 'retry-user' } });
              component.render({ id, name: 'Agent', state: 'idle', active: null, paused: false, archived: false, queue: [], history: [], approvals: [], abilities: { send: true }, controls: {} });
            } else {
              await component.open({ request, enabled: false });
              await component.open({ request, enabled: true, user: { id: 'retry-user' }, canSend: true });
            }
          };
          await open();
          component.$(chat ? 'message' : 'text').value = 'Do this once';
          await component.send();
          const key = chat ? component.pendingKey(id) : component.storageKey();
          const original = sessionStorage.getItem(key);
          await open(); await component.send();
          const retained = sessionStorage.getItem(key) === original;
          await open(); await component.send();
          results.push({ tag, status, retained, attempts: sent.length,
            samePayload: sent.every(message => JSON.stringify(message) === JSON.stringify(sent[0])),
            accepted: accepted.size, cleared: !component.pending && sessionStorage.getItem(key) === null });
          // A rejection of the first attempt is definite and must allow editing/resending.
          component.request = async () => { throw Object.assign(new Error('invalid message'), { status: 400 }); };
          component.$(chat ? 'message' : 'text').value = 'Invalid message';
          await component.send();
          results.at(-1).definiteRejectionCleared = !component.pending && sessionStorage.getItem(key) === null;
          component.remove();
        }
      }
      return results;
    });
    for (const { tag, status, ...result } of retryChecks) {
      assert.deepEqual(result, { retained: true, attempts: 3, samePayload: true, accepted: 1, cleared: true, definiteRejectionCleared: true }, tag + ': ' + status);
    }

    // Explicit local recovery must work even when every retry would be rejected.
    const recoveryChecks = await page.evaluate(async () => {
      const results = [];
      for (const tag of ['arke-chat', 'arke-projects']) {
        for (const acceptedInitially of [false, true]) {
          const component = document.createElement(tag); document.body.append(component);
          const chat = tag === 'arke-chat', id = 'recover-' + tag + '-' + acceptedInitially;
          const sent = [], accepted = new Set(); let originalID, active = 'old-turn';
          component.follow = () => {}; component.pollSoon = () => {};
          const request = async (path, options) => {
            if (!options?.body) return { can_send: true, projects: [{ path: '/' + id }] };
            const message = JSON.parse(options.body); sent.push(message);
            if (!originalID) {
              originalID = message.request_id;
              if (acceptedInitially) accepted.add(originalID);
              throw new TypeError('connection lost');
            }
            if (message.request_id === originalID) throw Object.assign(new Error('cannot retry this request'), { status: acceptedInitially ? 403 : 409 });
            accepted.add(message.request_id); return {};
          };
          const open = async () => {
            if (chat) {
              await component.open({ id, request, viewer: { id: 'recover-user' } });
              component.render({ id, name: 'Agent', state: active ? 'running' : 'idle', active, paused: false, archived: false, queue: [], history: [], approvals: [], abilities: { send: true, interrupt: true }, controls: {} });
            } else {
              await component.open({ request, enabled: false });
              await component.open({ request, enabled: true, user: { id: 'recover-user' }, canSend: true });
            }
          };
          await open();
          const input = component.$(chat ? 'message' : 'text');
          input.value = 'Original message'; if (chat) component.$('interrupt').checked = true;
          await component.send();
          const key = chat ? component.pendingKey(id) : component.storageKey();
          active = null; await open();
          const restored = component.pending?.request_id === originalID;
          await component.send();
          const retriedOriginal = JSON.stringify(sent[0]) === JSON.stringify(sent[1]);
          input.value = 'Edited draft';
          const visible = !component.$('retry-recovery').hidden && !component.$('stop-retrying').disabled;
          const honest = component.$('retry-recovery').textContent.includes('Stopping retries does not cancel it');
          const count = sent.length, serverCount = accepted.size;
          component.$('stop-retrying').click();
          const localOnly = sent.length === count && accepted.size === serverCount;
          const cleared = !component.pending && sessionStorage.getItem(key) === null && component.$('retry-recovery').hidden;
          const keptDraft = input.value === 'Edited draft';
          await open();
          const forgotten = !component.pending && input.value === '';
          input.value = 'Edited draft'; await component.send();
          const last = sent.at(-1);
          results.push({ tag, acceptedInitially, restored, retriedOriginal, visible, honest, localOnly, cleared, keptDraft, forgotten,
            recovered: last.request_id !== originalID && last.text === 'Edited draft' && (!chat || !last.interrupt) && !component.pending,
            accepted: accepted.size });
          component.remove();
        }
      }
      return results;
    });
    for (const { tag, acceptedInitially, ...result } of recoveryChecks) {
      assert.deepEqual(result, { restored: true, retriedOriginal: true, visible: true, honest: true, localOnly: true, cleared: true, keptDraft: true, forgotten: true, recovered: true, accepted: acceptedInitially ? 2 : 1 }, tag + ': accepted=' + acceptedInitially);
    }

    // An older request can finish after reopening, stopping retries and submitting anew.
    const recoveryRaces = await page.evaluate(async () => {
      const results = [];
      for (const tag of ['arke-chat', 'arke-projects']) {
        for (const fails of [false, true]) {
          const component = document.createElement(tag); document.body.append(component);
          component.follow = () => {}; component.pollSoon = () => {};
          const chat = tag === 'arke-chat', id = 'race-' + tag + '-' + fails;
          const replies = [], sent = [];
          const request = async (path, options) => {
            if (!options?.body) return { can_send: true, projects: [{ path: '/' + id }] };
            sent.push(JSON.parse(options.body));
            return new Promise((resolve, reject) => replies.push({ resolve, reject }));
          };
          const open = async (user = 'original-user') => {
            if (chat) {
              await component.open({ id, request, viewer: { id: user } });
              component.render({ id, name: 'Agent', state: 'idle', active: null, queue: [], history: [], approvals: [], abilities: { send: true }, controls: {} });
            } else {
              await component.open({ request, enabled: false });
              await component.open({ request, enabled: true, user: { id: user }, canSend: true });
            }
          };
          await open();
          const input = component.$(chat ? 'message' : 'text'); input.value = 'Original';
          const original = component.send(), oldID = component.pending.request_id;
          const key = chat ? component.pendingKey(id) : component.storageKey();
          component.$('stop-retrying').click(); component.stopRetrying();
          const blocked = component.$('stop-retrying').disabled && component.pending.request_id === oldID;
          await open('different-user'); component.stopRetrying();
          const isolated = JSON.parse(sessionStorage.getItem(key)).request_id === oldID;
          await open(); component.$('stop-retrying').click();
          input.value = 'New draft'; const replacement = component.send(), newID = component.pending.request_id;
          if (fails) replies[0].reject(Object.assign(new Error('old rejection'), { status: 400 }));
          else replies[0].resolve({});
          await original;
          const safe = component.pending.request_id === newID && JSON.parse(sessionStorage.getItem(key)).request_id === newID && input.value === 'New draft' && component.sending;
          replies[1].resolve({}); await replacement;
          results.push({ tag, fails, blocked, isolated, safe, twoRequests: sent.length === 2 && oldID !== newID, cleared: !component.pending && sessionStorage.getItem(key) === null });
          component.remove();
        }
      }
      return results;
    });
    for (const { tag, fails, ...result } of recoveryRaces) {
      assert.deepEqual(result, { blocked: true, isolated: true, safe: true, twoRequests: true, cleared: true }, tag + ': fails=' + fails);
    }

    // A successful old submission must not erase a new draft with identical text.
    for (const tag of ['arke-chat', 'arke-projects']) {
      const scenarios = ['unchanged', 'in-flight', 'retry', 'refresh-retry', 'unchanged-retry'];
      if (tag === 'arke-chat') scenarios.push('interrupt');
      for (const scenario of scenarios) {
        await page.evaluate(async tag => {
          const component = document.createElement(tag); component.id = 'draft-test'; document.body.append(component);
          const sent = [], chat = tag === 'arke-chat';
          component.pollSoon = () => {};
          component.follow = () => component.render({ id: 'draft-test', name: 'Agent', state: 'running', active: 'turn-one', queue: [], history: [], approvals: [], abilities: { send: true, interrupt: true }, controls: {} });
          const request = async (path, options) => {
            if (!options?.body) return { can_send: true, projects: [{ path: '/draft-test' }] };
            sent.push(JSON.parse(options.body));
            return new Promise((resolve, reject) => { window.draftTest.resolve = resolve; window.draftTest.reject = reject; });
          };
          const options = chat ? { id: 'draft-test', request, viewer: { id: 'draft-user' }, preserveDraft: true }
            : { request, enabled: true, user: { id: 'draft-user' }, canSend: true };
          window.draftTest = { component, sent, options };
          await component.open(options);
        }, tag);
        const input = page.locator('#draft-test #' + (tag === 'arke-chat' ? 'message' : 'text'));
        await input.fill('yes'); await page.locator('#draft-test #send').click();
        await page.waitForFunction(() => window.draftTest.component.sending);
        if (scenario.endsWith('retry')) {
          await page.evaluate(() => window.draftTest.reject(new TypeError('lost response')));
          await page.waitForFunction(() => !window.draftTest.component.sending);
        }
        const edited = ['in-flight', 'retry', 'refresh-retry'].includes(scenario);
        if (edited) { await input.fill(''); await input.fill('yes'); }
        if (scenario === 'interrupt') await page.locator('#draft-test #interrupt').check();
        if (scenario === 'refresh-retry') await page.evaluate(() => window.draftTest.component.open(window.draftTest.options));
        if (scenario.endsWith('retry')) {
          await page.locator('#draft-test #send').click();
          await page.waitForFunction(() => window.draftTest.component.sending);
        }
        await page.evaluate(() => window.draftTest.resolve({}));
        await page.waitForFunction(() => !window.draftTest.component.sending && !window.draftTest.component.pending);
        assert.equal(await input.inputValue(), edited || scenario === 'interrupt' ? 'yes' : '', tag + ': ' + scenario);
        const sent = await page.evaluate(() => window.draftTest.sent);
        if (scenario.endsWith('retry')) { assert.equal(sent.length, 2); assert.deepEqual(sent[0], sent[1]); }
        if (scenario === 'interrupt') assert.equal(await page.locator('#draft-test #interrupt').isChecked(), true);
        await page.evaluate(() => { window.draftTest.component.remove(); delete window.draftTest; });
      }
    }

    // Optional inaccessible/deleted links must not turn a valid login into a failure.
    for (const [status, hasShared] of [[403, true], [404, true], [403, false], [401, true], [503, true], [200, true]]) {
      const linked = await browser.newPage();
      linked.on('pageerror', error => errors.push(error.message));
      await linked.route('http://links.test/**', async route => {
        const url = new URL(route.request().url());
        const row = id => ({ ...base, id, controls: {}, abilities: { send: true } });
        if (url.pathname === '/api/conversations') return route.fulfill({ json: {
          role: 'user', user: { id: 'operator', name: 'Operator' }, permissions: { 'arke.agent.archive': true },
          conversations: hasShared ? [row('shared')] : [], profiles: [], shared: null, title: 'Team', dashboard: false, projects: false,
        } });
        if (url.pathname === '/api/conversations/private') return route.fulfill({ status, json: status === 200 ? row('private') : { detail: 'lookup failed: ' + status } });
        if (url.pathname.endsWith('/events')) return route.fulfill({ contentType: 'text/event-stream', body: 'event: snapshot\ndata: ' + JSON.stringify(row(url.pathname.split('/')[3])) + '\n\n' });
        const file = /\.(js|css)$/.test(url.pathname) ? path.basename(url.pathname) : 'chat.html';
        return route.fulfill({ contentType: file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html', body: fs.readFileSync(path.join(__dirname, '../web', file), 'utf8') });
      });
      await linked.goto('http://links.test/chat#private');
      await linked.locator('#key').fill('operator'); await linked.locator('#login button').click();
      if (status === 401 || status === 503) {
        await linked.locator('#error').filter({ hasText: 'lookup failed: ' + status }).waitFor();
        assert.equal(await linked.locator('#login').isVisible(), true);
        assert.equal(await linked.locator('#workspace').isVisible(), false);
      } else {
        await linked.locator('#workspace').waitFor();
        assert.equal(await linked.locator('#login').isVisible(), false);
        const selected = status === 200 ? 'private' : hasShared ? 'shared' : '';
        assert.equal(await linked.locator('#select').inputValue(), selected);
        assert.equal(await linked.evaluate(() => location.hash), selected ? '#' + selected : '');
        assert.equal(await linked.evaluate(() => document.getElementById('error').textContent), status === 200 ? '' : 'Conversation unavailable.');
        if (selected) await linked.waitForFunction(id => document.querySelector('arke-chat').snapshot?.id === id, selected);
        else assert.equal(await linked.locator('#no-conversation').isVisible(), true);
      }
      await linked.close();
    }

    const eventChecks = await page.evaluate(async () => {
      const chat = document.createElement('arke-chat'); document.body.append(chat);
      let stream, revoked = false;
      const request = async () => new Response(new ReadableStream({ start(controller) { stream = controller; } }));
      await chat.open({ id: null, request }); chat.id = 'fixture';
      chat.revoked = () => { revoked = true; chat.disconnect(); };
      const controller = new AbortController();
      const running = chat.follow(controller);
      const row = { id: 'fixture', name: 'Agent', harness: 'codex', cwd: '/workspace', active: null, state: 'idle', paused: false, archived: false, queue: [], history_mode: 'replace', history: [{ seq: 1, kind: 'message', data: { text: 'event: access_revoked' } }], approvals: [], controls: {}, abilities: {} };
      const encoder = new TextEncoder();
      stream.enqueue(encoder.encode('event: snapshot\ndata: ' + JSON.stringify(row) + '\n\n'));
      await new Promise(r => setTimeout(r, 20));
      const textSafe = !revoked && chat.snapshot?.id === 'fixture';
      stream.enqueue(encoder.encode('event: access_revoked\ndata: {}\n\n'));
      await running; controller.abort(); chat.remove();
      return { textSafe, revoked };
    });
    assert.deepEqual(eventChecks, { textSafe: true, revoked: true });
    assert.deepEqual(errors, []);
    console.log('ok: named authors, permissions, identity-scoped drafts and retries, human rooms, and revoked access');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
