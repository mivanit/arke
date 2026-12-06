/* Browser tests for the reusable component; fake native backend, no model calls. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.ARKE_PLAYWRIGHT_MODULE || 'playwright');

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.ARKE_CHROME || chromium.executablePath(), headless: true });
  try {
    const page = await browser.newPage();
    await page.route('http://arke.test/**', route => {
      const source = route.request().url().endsWith('chat.js')
        ? fs.readFileSync(path.join(__dirname, '../web/chat.js'), 'utf8')
        : '<!doctype html><arke-chat></arke-chat><script type="module" src="/chat.js"></script>';
      route.fulfill({ contentType: route.request().url().endsWith('chat.js') ? 'text/javascript' : 'text/html', body: source });
    });
    await page.goto('http://arke.test/');
    await page.evaluate(() => customElements.whenDefined('arke-chat'));
    const result = await page.evaluate(async () => {
      const component = document.querySelector('arke-chat'), calls = [];
      component.follow = () => { component.render({ id: component.id, name: 'Agent', harness: 'codex', cwd: '/shared', state: 'idle', active: null, paused: false, error: '', preview: '', queue: [], approvals: [], history: [] }); }; // Explicit snapshots; transport is tested on the server.
      const request = async (path, options) => { calls.push([path, JSON.parse(options.body)]); return {}; };
      await component.open({ id: 'one', request, owner: true });
      const snapshot = { id: 'one', name: '<script>bad()</script>', harness: 'codex', cwd: '/shared', state: 'running', active: 'turn-1', paused: false, error: '', preview: '<img src=x onerror=bad()>', history: [{ seq: 1, kind: 'message', data: { text: '<script>bad()</script>' } }], queue: [], approvals: [] };
      component.render(snapshot);
      const inert = !component.shadowRoot.querySelector('script,img') && component.$('history').textContent.includes('<script>');
      component.$('message').value = 'redirect'; component.$('interrupt').checked = true;
      await component.send();
      component.render({ ...snapshot, active: null, paused: true, state: 'paused', queue: [{ id: 'queued', text: 'old task', status: 'queued', origin: 'human' }] });
      const paused = !component.$('resume').hidden && component.$('queue').textContent.includes('Discard');
      component.owner = false;
      component.render({ ...snapshot, approvals: [{ id: 'approval', kind: 'permission', details: { command: 'danger' } }] });
      const guest = component.$('approvals').textContent.includes('Waiting for the owner') && !component.$('approvals').querySelector('button');
      return { calls, inert, paused, guest };
    });
    assert.ok(result.inert); assert.ok(result.paused); assert.ok(result.guest);
    assert.equal(result.calls.length, 1);
    assert.equal(result.calls[0][1].interrupt, true); assert.equal(result.calls[0][1].target, 'turn-1');
    assert.ok(result.calls[0][1].request_id);
    const files = await page.evaluate(async () => {
      const component = document.querySelector('arke-chat'), uploads = [], sends = [];
      let fail = true;
      const request = async (path, options) => {
        if (path.includes('/files/')) {
          uploads.push([path, options.headers['Content-Type'], await options.body.text()]);
          if (fail) { fail = false; throw new Error('response lost'); }
          return { id: path.split('/files/')[1].split('?')[0], name: 'note.txt', size: 5 };
        }
        sends.push(JSON.parse(options.body)); return {};
      };
      await component.open({ id: 'attachments', request, owner: true });
      await component.addFiles([new File(['hello'], 'note.txt')]);
      const blocked = component.$('send').disabled && component.failedUploads.length === 1;
      await component.addFiles([], [...component.failedUploads]);
      const ready = !component.$('send').disabled && component.attachments.length === 1;
      await component.send();
      const cleared = component.attachments.length === 0;
      let complete;
      const pending = new Promise(resolve => { complete = resolve; });
      await component.open({ id: 'old-upload', request: () => pending, owner: true });
      const upload = component.addFiles([new File(['hello'], 'note.txt')]);
      await component.open({ id: 'new-upload', request, owner: true });
      complete({ id: 'f'.repeat(32), name: 'private.txt', size: 5 }); await upload;
      return { uploads, sends, blocked, ready, cleared, isolated: component.attachments.length === 0 };
    });
    assert.ok(files.blocked && files.ready && files.cleared && files.isolated);
    assert.equal(files.uploads[0][0], files.uploads[1][0]);
    assert.equal(files.uploads[0][1], 'application/octet-stream');
    assert.equal(files.uploads[0][2], 'hello');
    assert.equal(files.sends[0].text, '');
    assert.equal(files.sends[0].attachments.length, 1);
    const attachmentNavigation = await page.evaluate(async () => {
      const component = document.querySelector('arke-chat');
      const file = { id: 'a'.repeat(32), name: 'already-sent.txt', size: 5 };
      const results = [];
      for (const mode of ['away', 'returned', 'edited', 'new-receipt']) {
        let acknowledge;
        const response = new Promise(resolve => { acknowledge = resolve; });
        const id = 'file-navigation-' + mode;
        await component.open({ id, owner: true, request: () => response });
        component.attachments = [file]; component.editDraft(); component.renderControls();
        const sending = component.send();
        await component.open({ id: 'elsewhere', owner: true, request: async () => ({}) });
        if (mode !== 'away') {
          await component.open({ id, owner: true, request: async () => ({}) });
          if (mode === 'edited') {
            component.$('message').value = 'a newer draft'; component.$('message').dispatchEvent(new Event('input'));
            await component.open({ id: 'elsewhere', owner: true, request: async () => ({}) });
          } else if (mode === 'new-receipt') {
            component.pending.request_id = 'newer-request';
            sessionStorage.setItem(component.pendingKey(id), JSON.stringify(component.pending));
          }
        }
        acknowledge({}); await sending;
        if (mode !== 'returned') await component.open({ id, owner: true, request: async () => ({}) });
        results.push({ mode, files: component.attachments.length, pending: component.pending?.request_id || null });
      }
      return results;
    });
    assert.deepEqual(attachmentNavigation, [
      { mode: 'away', files: 0, pending: null },
      { mode: 'returned', files: 0, pending: null },
      { mode: 'edited', files: 1, pending: null },
      { mode: 'new-receipt', files: 1, pending: 'newer-request' },
    ]);
    const queuedFiles = await page.evaluate(async () => {
      const component = document.querySelector('arke-chat');
      let respond, downloads = 0, connectedDownloads = 0;
      const click = HTMLAnchorElement.prototype.click;
      HTMLAnchorElement.prototype.click = function () { downloads++; if (this.isConnected) connectedDownloads++; };
      try {
        await component.open({ id: 'queue-files', owner: true, request: () => new Promise(resolve => { respond = resolve; }) });
        const file = { id: 'b'.repeat(32), name: 'picture.png', size: 5 };
        const snapshot = { ...component.snapshot, active: 'running', state: 'running', queue: [{ id: 'queued-file', text: '', status: 'queued', attachments: [file] }] };
        component.render(snapshot);
        const row = component.$('queue').querySelector('button').parentElement;
        const downloading = component.openFile(file, row);
        component.render({ ...snapshot, preview: 'more tokens' });
        const stable = row.isConnected;
        respond(new Response('hello')); await downloading;
        const previewing = component.openFile(file, row, true);
        component.render({ ...snapshot, preview: 'still more tokens' });
        respond(new Response(new Blob(['image'], { type: 'image/png' }))); await previewing;
        const image = row.querySelector('img');
        component.render({ ...snapshot, preview: 'yet more tokens' });
        const previewRetained = !!image && image.isConnected;
        const finishing = component.openFile(file, row);
        component.render({ ...snapshot, queue: [] }); // Dispatch can remove the queued row too.
        respond(new Response('hello')); await finishing;
        return { stable, previewRetained, downloads, connectedDownloads };
      } finally { HTMLAnchorElement.prototype.click = click; }
    });
    assert.deepEqual(queuedFiles, { stable: true, previewRetained: true, downloads: 2, connectedDownloads: 2 });
    const execution = await page.evaluate(async () => {
      const component = document.querySelector('arke-chat');
      const snapshot = { ...component.snapshot, runner: 'container', shell_command: 'docker exec -it --workdir /workspace arke-worker-fixture /bin/bash', abilities: { shell: true } };
      component.render(snapshot);
      const visible = component.$('cwd').textContent.includes('Container') && !component.$('copy-shell').hidden;
      const command = component.$('shell-command').value;
      // Plain HTTP may deny clipboard access: manual selection must still work.
      await component.$('copy-shell').onclick();
      const feedback = component.$('shell-feedback').textContent;
      component.render({ ...snapshot, abilities: { shell: false } });
      const revoked = component.$('copy-shell').hidden && component.$('shell-command').value === '';
      component.render({ ...snapshot, shell_command: null });
      const stopped = component.$('copy-shell').hidden && component.$('shell-hint').textContent.includes('No shell');
      component.render(snapshot);
      await component.open({ id: null, request: async () => ({}), owner: false });
      const cleared = component.$('execution').hidden && component.$('shell-command').value === '';
      // Restore the test conversation for the remaining interaction checks.
      await component.open({ id: 'one', request: async () => ({}), owner: true });
      return { visible, command, feedback, revoked, stopped, cleared };
    });
    assert.ok(execution.visible && execution.revoked && execution.stopped && execution.cleared);
    assert.match(execution.command, /^docker exec/); assert.ok(execution.feedback);
    // A lost HTTP response must retain the same ID and message on retry.
    const retry = await page.evaluate(async () => {
      const component = document.querySelector('arke-chat'), sent = [];
      component.request = async (path, options) => { sent.push(JSON.parse(options.body)); if (sent.length === 1) throw new TypeError('network lost'); return {}; };
      component.$('message').value = 'original'; await component.send();
      component.$('message').value = 'edited'; await component.send();
      return sent;
    });
    assert.equal(retry[0].request_id, retry[1].request_id); assert.equal(retry[1].text, 'original');
    const races = await page.evaluate(async () => {
      const component = document.querySelector('arke-chat');
      const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; };
      const pending = deferred();
      await component.open({ id: 'race-a', request: () => pending.promise, owner: true });
      component.$('message').value = 'first'; const sending = component.send();
      await component.open({ id: 'race-b', request: async () => ({}), owner: true });
      const newViewEnabled = !component.$('send').disabled;
      pending.resolve({}); await sending;
      const completedOldViewEnabled = !component.$('send').disabled;

      const original = deferred(), retry = deferred();
      await component.open({ id: 'round-trip', request: () => original.promise });
      component.$('message').value = 'original'; const oldSend = component.send();
      await component.open({ id: 'another', request: async () => ({}) });
      await component.open({ id: 'round-trip', request: () => retry.promise });
      component.$('message').value = 'new draft'; const retrySend = component.send();
      const requestID = component.pending.request_id;
      original.resolve({}); await oldSend;
      const roundTripSafe = component.$('send').disabled && component.pending.request_id === requestID && component.$('message').value === 'new draft';
      retry.resolve({}); await retrySend;
      const draftPreserved = component.$('message').value === 'new draft' && !component.$('send').disabled;

      const stale = deferred();
      await component.open({ id: 'stored', request: () => stale.promise });
      component.$('message').value = 'old'; const staleSend = component.send();
      await component.open({ id: 'stored-other', request: async () => ({}) });
      sessionStorage.setItem('arke.pending.stored', JSON.stringify({ request_id: 'newer', text: 'new' }));
      stale.resolve({}); await staleSend;
      const newReceiptPreserved = JSON.parse(sessionStorage.getItem('arke.pending.stored')).request_id === 'newer';

      const action = deferred();
      await component.open({ id: 'action-old', request: () => action.promise });
      const acting = component.action('/resume', {});
      await component.open({ id: 'action-new', request: async () => ({}) });
      component.$('error').textContent = 'current error';
      action.reject(new Error('old error')); await acting;
      const staleActionIgnored = component.$('error').textContent === 'current error';
      return { newViewEnabled, completedOldViewEnabled, roundTripSafe, draftPreserved, newReceiptPreserved, staleActionIgnored };
    });
    for (const [name, passed] of Object.entries(races)) assert.ok(passed, name);

    const history = await page.evaluate(async () => {
      const component = document.querySelector('arke-chat');
      const record = i => ({ seq: i * 2, kind: 'message', data: { text: 'message ' + i } }); // Another conversation occupies the odd IDs.
      const records = (start, end) => Array.from({ length: end - start + 1 }, (_, i) => record(start + i));
      const snapshot = items => ({ id: 'history', name: 'History', harness: 'codex', cwd: '/workspace', state: 'idle', active: null, paused: false, error: '', preview: '', history: items, queue: [], approvals: [] });
      const calls = [];
      await component.open({ id: 'history', owner: true, request: async path => {
        calls.push(path); const before = Number(new URL(path, 'http://arke.test').searchParams.get('before'));
        return { history: records(1, 300).filter(item => item.seq < before).slice(-100) };
      } });
      component.render(snapshot(records(1, 100)));
      component.render(snapshot(records(201, 300)));
      const disjointReset = component.history.size === 100 && !component.history.has(2);
      await component.earlier(); await component.earlier(); await component.earlier();
      const allRecovered = component.history.size === 300 && records(1, 300).every(item => component.history.has(item.seq));
      component.render(snapshot(records(201, 300)));
      const exhaustionPersisted = component.$('earlier').hidden;

      let finish;
      await component.open({ id: 'history-old', request: () => new Promise(resolve => { finish = resolve; }) });
      component.render(snapshot(records(101, 200))); const loading = component.earlier();
      await component.open({ id: 'history-new', request: async () => ({ history: [] }) });
      component.render(snapshot([record(1000)]));
      finish({ history: records(1, 100) }); await loading;
      const staleHistoryIgnored = component.history.size === 1 && component.history.has(2000);

      let finishGap;
      await component.open({ id: 'history-gap', request: () => new Promise(resolve => { finishGap = resolve; }) });
      component.render(snapshot(records(101, 200))); const gapLoading = component.earlier();
      component.render(snapshot(records(401, 500)));
      finishGap({ history: records(1, 100) }); await gapLoading;
      const readingWindowPreserved = component.history.size === 200 && component.history.has(2) && !component.history.has(1000) && !component.$('earlier').disabled;
      component.latest();
      const newTailAvailable = component.history.size === 100 && component.history.has(1000) && !component.history.has(2);

      component.owner = true;
      component.render({ ...snapshot(records(401, 500)), held: true, queue: [{ id: 'held', text: 'Earlier task', status: 'held', origin: 'human' }] });
      const heldControls = !component.$('resume').hidden && component.$('queue').textContent.includes('Discard');
      component.render({ ...snapshot(records(401, 500)), stopping: true, active: 'old-turn', paused: true });
      const stoppingControls = component.$('resume').disabled && component.$('interrupt').disabled && component.$('status').textContent.includes('Cleaning up');
      return { disjointReset, allRecovered, exhaustionPersisted, staleHistoryIgnored, readingWindowPreserved, newTailAvailable, heldControls, stoppingControls, calls };
    });
    for (const [name, passed] of Object.entries(history)) if (name !== 'calls') assert.ok(passed, name);
    assert.ok(history.calls[0].endsWith('before=402'));
    const bounded = await page.evaluate(async () => {
      const component = document.querySelector('arke-chat');
      const record = seq => ({ seq, kind: 'tool', data: { details: { output: 'tool ' + seq } } });
      const state = history => ({ id: 'bounded', name: 'Agent', harness: 'codex', cwd: '/workspace', state: 'running', active: 'one', paused: false, preview: '', error: '', history, queue: [], approvals: [] });
      await component.open({ id: 'bounded', request: async () => ({ history: [record(1)], has_earlier: false }) });
      component.render({ ...state([record(1)]), history_mode: 'replace', has_earlier: false });
      const details = component.$('history').querySelector('details'); details.open = true;
      const preview = state([]); delete preview.history; preview.preview = 'another token';
      component.render(preview);
      const snapshotPreserved = component.snapshot.history[0].seq === 1;
      component.render({ ...state([record(2)]), history_mode: 'append' });
      const detailsPreserved = details.open && details === component.$('history').querySelector('details');
      for (let seq = 3; seq <= 700; seq++) component.render({ ...state([record(seq)]), history_mode: 'append' });
      const rowBound = component.history.size === 300 && component.rows.size === 300 && component.tail.size === 300 && component.hasEarlier;
      await component.earlier();
      const oldestReachable = component.history.has(1) && !component.hasEarlier && !component.$('latest').hidden;
      component.render({ ...state([record(701)]), history_mode: 'append' });
      const readingPreserved = component.history.has(1) && !component.history.has(701);
      component.latest();
      const latestReachable = component.history.has(701) && !component.history.has(1) && component.$('latest').hidden;

      const heavy = seq => ({ seq, kind: 'message', data: { text: '\u0000'.repeat(1200) } });
      component.render({ ...state([heavy(1000)]), history_mode: 'replace', has_earlier: true });
      for (let seq = 1001; seq <= 1200; seq++) component.render({ ...state([heavy(seq)]), history_mode: 'append' });
      const bytes = [...component.history.values()].reduce((n, r) => n + new TextEncoder().encode(JSON.stringify(r)).length, 0);
      const byteBound = bytes <= 1024 * 1024 && component.history.size < 200;
      component.render({ ...state([{ seq: 2000, kind: 'completed', data: { status: 'failed', error: { message: 'rate limit exceeded' } } }]), history_mode: 'replace' });
      const readableError = component.$('history').textContent.includes('rate limit exceeded') && !component.$('history').textContent.includes('[object Object]');

      const deferred = { seq: 2001, kind: 'tool', deferred: true, data: {} };
      component.render({ ...state([deferred]), history_mode: 'append' });
      let requested;
      component.request = async path => { requested = path; return { kind: 'tool', data: { details: '<script>full output</script>' } }; };
      await component.detail(deferred);
      const fullOutput = requested.endsWith('/history/2001') && component.$('detail').open && component.$('detail-text').textContent.includes('<script>full output</script>') && !component.$('detail').querySelector('script');
      component.$('detail').close();
      await new Promise(resolve => setTimeout(resolve, 30));
      const releasedOutput = component.$('detail-text').textContent === '';
      let finish;
      component.request = () => new Promise(resolve => { finish = resolve; });
      const loading = component.detail(deferred);
      await component.open({ id: 'different', request: async () => ({}) });
      finish({ kind: 'tool', data: { details: 'stale output' } }); await loading;
      const staleDetailIgnored = !component.$('detail').open && component.$('detail-text').textContent === '';
      return { snapshotPreserved, detailsPreserved, rowBound, oldestReachable, readingPreserved, latestReachable, byteBound, readableError, fullOutput, releasedOutput, staleDetailIgnored };
    });
    for (const [name, passed] of Object.entries(bounded)) assert.ok(passed, name);
    const lifecycle = await page.evaluate(async () => {
      const component = document.querySelector('arke-chat');
      await component.open({ id: 'lifecycle', request: async () => ({}), owner: true });
      const base = { ...component.snapshot, control_token: 'epoch:1', paused: true,
        controls: Object.fromEntries(['stop', 'stop_now', 'resume', 'archive', 'restore'].map(name => [name, { allowed: true, reason: '' }])) };
      component.render(base);
      const calls = [], controlling = [];
      const listener = () => controlling.push(component.controlling);
      component.addEventListener('lifecycle-change', listener);
      component.request = async (path, options) => {
        calls.push([path, options?.body && JSON.parse(options.body)]);
        if (options) { const error = new Error('controls changed'); error.status = 409; throw error; }
        return { ...base, control_token: 'epoch:2' };
      };
      await component.lifecycle('stop', 'now');
      component.removeEventListener('lifecycle-change', listener);
      const hostControlsReleased = controlling[0] === true && controlling.at(-1) === false;
      const staleControlRefreshed = calls.length === 2 && calls[0][1].expected_control === 'epoch:1' && calls[0][1].expected_active === null && component.snapshot.control_token === 'epoch:2';
      let finish;
      component.request = () => new Promise(resolve => { finish = resolve; });
      component.$('message').value = 'accepted before archive';
      const sending = component.send();
      component.render({ ...base, archived: true });
      finish({}); await sending;
      const archivedSendStaysDisabled = component.$('send').disabled && component.$('message').disabled;
      component.render(base);
      const sent = [];
      component.request = async (path, options) => { sent.push(JSON.parse(options.body)); if (sent.length === 1) throw new TypeError('response lost'); return {}; };
      component.$('message').value = 'check my receipt';
      await component.send();
      const original = JSON.stringify(component.pending);
      component.render({ ...base, archived: true });
      const deliveryAvailable = component.$('send').textContent === 'Check delivery' && !component.$('send').disabled;
      await component.send();
      const archivedReceiptRetried = JSON.stringify(sent[1]) === original && component.$('send').disabled;
      component.render(base);
      let eligibilityEvents = 0;
      const eligibility = () => eligibilityEvents++;
      component.addEventListener('lifecycle-change', eligibility);
      component.render({ ...base, queue: [{ id: 'new', text: 'queued', status: 'queued' }], controls: { ...base.controls, archive: { allowed: false, reason: 'Discard pending messages first' } } });
      component.removeEventListener('lifecycle-change', eligibility);
      const hostEligibilityUpdated = eligibilityEvents === 1;
      component.render({ ...base, error: 'native failure' });
      component.render(base);
      const nativeErrorCleared = component.$('error').textContent === '';
      component.render({ ...base, error: 'native failure' });
      component.$('error').textContent = 'unrelated request failure';
      component.render(base);
      const localErrorPreserved = component.$('error').textContent === 'unrelated request failure';
      component.render(base);
      component.request = async () => {
        component.render({ ...base, error: 'new native failure', control_token: 'epoch:3' });
        return { conversation: base };
      };
      await component.lifecycle('resume');
      const lateSuccessKeepsNativeError = component.$('error').textContent === 'new native failure';
      return { lateSuccessKeepsNativeError, hostControlsReleased, hostEligibilityUpdated, nativeErrorCleared, localErrorPreserved, staleControlRefreshed, archivedSendStaysDisabled, deliveryAvailable, archivedReceiptRetried };
    });
    for (const [name, passed] of Object.entries(lifecycle)) assert.ok(passed, name);
    const streams = await page.evaluate(async () => {
      const component = document.querySelector('arke-chat');
      let complete, cancelled = false;
      await component.open({ id: 'stream-old', request: () => new Promise(resolve => { complete = resolve; }) });
      const following = Object.getPrototypeOf(component).follow.call(component, component.controller);
      await component.open({ id: 'stream-new', request: async () => ({}) });
      component.$('status').textContent = 'new view';
      complete(new Response(new ReadableStream({ cancel() { cancelled = true; } })));
      await following;
      const lateStreamIgnored = cancelled && component.$('status').textContent === 'new view';

      let activeCancelled = false;
      await component.open({ id: 'stream-active', request: async () => new Response(new ReadableStream({ cancel() { activeCancelled = true; } })) });
      const active = Object.getPrototypeOf(component).follow.call(component, component.controller);
      await Promise.resolve(); await Promise.resolve();
      component.disconnect(); await active;
      return { lateStreamIgnored, activeCancelled };
    });
    for (const [name, passed] of Object.entries(streams)) assert.ok(passed, name);
    // Exercise the shell with the real component, including archived deep links
    // and list refreshes that must preserve drafts, history, and selection.
    const shell = await browser.newPage();
    const state = (id, archived) => ({ id, name: id, harness: 'codex', cwd: '/shared', state: 'paused', active: null, paused: true, archived, error: '', preview: '', queue: [], approvals: [], history: [], control_token: id + ':1',
      controls: { archive: { allowed: !archived }, restore: { allowed: archived }, resume: { allowed: !archived }, stop: { allowed: !archived }, stop_now: { allowed: !archived } } });
    const conversations = { one: state('one', false), archived: state('archived', true) };
    const shellMessages = [];
    let holdDeepLink, deepLinkEntered;
    await shell.route('http://shell.test/**', async route => {
      const url = new URL(route.request().url()), parts = url.pathname.split('/');
      let value;
      if (url.pathname === '/api/conversations') value = { conversations: Object.values(conversations).filter(c => !c.archived || url.searchParams.has('include_archived')), role: 'owner', shared: null, title: 'Agents', profiles: [{ id: 'sandbox', harness: 'codex', runner: 'container', cwd: '/shared' }, { id: 'host', harness: 'codex', runner: 'local', cwd: '/elsewhere' }], dashboard: true };
      else if (url.pathname.startsWith('/api/conversations/')) {
        const row = conversations[parts[3]];
        if (parts[4] === 'events') return route.fulfill({ contentType: 'text/event-stream', body: 'event: snapshot\ndata: ' + JSON.stringify(row) + '\n\n' });
        if (parts[4] === 'messages' && route.request().method() === 'POST') {
          shellMessages.push(route.request().postDataJSON());
          return route.fulfill({ contentType: 'application/json', body: '{}' });
        }
        if (route.request().method() === 'POST') {
          conversations[row.id] = { ...state(row.id, parts[4] === 'archive'), control_token: row.id + ':2' };
          value = { conversation: conversations[row.id], synchronizing: false };
        } else {
          if (holdDeepLink && row.id === 'archived') { deepLinkEntered(); await holdDeepLink; }
          value = row;
        }
      } else {
        const file = url.pathname.endsWith('.js') ? path.basename(url.pathname) : url.pathname.endsWith('.css') ? 'chat.css' : 'chat.html';
        return route.fulfill({ contentType: file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html', body: fs.readFileSync(path.join(__dirname, '../web', file), 'utf8') });
      }
      return route.fulfill({ contentType: 'application/json', body: JSON.stringify(value) });
    });
    await shell.goto('http://shell.test/chat#archived');
    await shell.locator('#key').fill('owner-key');
    await shell.locator('#login button').click();
    await shell.waitForFunction(() => document.querySelector('arke-chat').snapshot?.id === 'archived');
    assert.equal(await shell.locator('arke-chat #send').isDisabled(), true);
    assert.match(await shell.locator('#profiles option').first().textContent(), /Container/);
    assert.match(await shell.locator('#profile-description').textContent(), /Other listed agents sharing it: one\./);
    assert.match(await shell.locator('#workspace-peers').textContent(), /one/);
    await shell.locator('#profiles').selectOption('host');
    assert.match(await shell.locator('#profile-description').textContent(), /Host.*\/elsewhere/);
    assert.doesNotMatch(await shell.locator('#profile-description').textContent(), /Other listed agents/);
    await shell.locator('#profiles').selectOption('sandbox');
    await shell.locator('#select').selectOption('one');
    await shell.waitForFunction(() => document.querySelector('arke-chat').snapshot?.id === 'one');
    await shell.locator('arke-chat #message').fill('preserve this draft');
    const generation = await shell.evaluate(() => document.querySelector('arke-chat').generation);
    await shell.locator('#show-archived').check();
    await shell.waitForFunction(() => document.querySelector('#select').options.length === 2);
    assert.equal(await shell.locator('arke-chat #message').inputValue(), 'preserve this draft');
    assert.equal(await shell.evaluate(() => document.querySelector('arke-chat').generation), generation);
    await shell.locator('#archive').click();
    await shell.waitForFunction(() => document.querySelector('arke-chat').snapshot?.archived);
    assert.equal(await shell.locator('arke-chat #message').inputValue(), 'preserve this draft');
    await shell.locator('#show-archived').uncheck();
    await shell.waitForFunction(() => document.querySelector('#select').options.length === 1);
    assert.equal(await shell.locator('#select').inputValue(), 'one');
    assert.equal(await shell.locator('arke-chat').isVisible(), true);
    await shell.locator('#restore').click();
    await shell.waitForFunction(() => !document.querySelector('arke-chat').snapshot?.archived);
    assert.equal(await shell.evaluate(() => document.querySelector('arke-chat').snapshot.paused), true);
    assert.equal(await shell.locator('arke-chat #message').inputValue(), 'preserve this draft');
    await shell.locator('#show-archived').check();
    await shell.waitForFunction(() => document.querySelector('#select').options.length === 2);
    await shell.locator('#select').selectOption('archived');
    await shell.waitForFunction(() => document.querySelector('arke-chat').snapshot?.id === 'archived');
    let releaseDeepLink;
    holdDeepLink = new Promise(resolve => { releaseDeepLink = resolve; });
    const readingDeepLink = new Promise(resolve => { deepLinkEntered = resolve; });
    await shell.locator('#show-archived').uncheck();
    await readingDeepLink;
    await shell.locator('#select').selectOption('one');
    await shell.waitForFunction(() => document.querySelector('arke-chat').snapshot?.id === 'one');
    await shell.locator('arke-chat #message').fill('draft in the new selection');
    const response = shell.waitForResponse('http://shell.test/api/conversations/archived');
    releaseDeepLink();
    await (await response).finished();
    await shell.waitForTimeout(100); // let the fulfilled read and its DOM work settle
    assert.equal(await shell.locator('#select').inputValue(), 'one');
    assert.equal(await shell.locator('arke-chat #message').inputValue(), 'draft in the new selection');
    // Mobile navigation must preserve the draft and keep the composer reachable.
    await shell.setViewportSize({ width: 390, height: 844 });
    assert.equal(await shell.locator('#agents').isVisible(), false);
    assert.equal(await shell.locator('#lock-owner').isVisible(), true);
    await shell.locator('#sidebar-toggle').click();
    assert.equal(await shell.locator('#agents').isVisible(), true);
    await shell.keyboard.press('Escape');
    assert.equal(await shell.locator('#agents').isVisible(), false);
    assert.equal(await shell.locator('#sidebar-toggle').getAttribute('aria-expanded'), 'false');
    assert.equal(await shell.locator('arke-chat #message').inputValue(), 'draft in the new selection');
    const layout = await shell.evaluate(() => ({
      fits: document.documentElement.scrollWidth <= innerWidth,
      composerVisible: document.querySelector('arke-chat').shadowRoot.querySelector('#compose').getBoundingClientRect().bottom <= innerHeight,
    }));
    assert.ok(layout.fits && layout.composerVisible, 'mobile conversation fits the viewport');
    const composer = shell.locator('arke-chat #message');
    await composer.fill('a multiline draft');
    await composer.press('End'); await composer.press('Enter');
    assert.equal(shellMessages.length, 0, 'Enter adds a line without sending');
    await composer.dispatchEvent('keydown', { key: 'Enter', ctrlKey: true, isComposing: true });
    assert.equal(shellMessages.length, 0, 'IME composition must not send');
    await composer.press('Control+Enter');
    await shell.waitForFunction(() => !document.querySelector('arke-chat').pending && !document.querySelector('arke-chat').sending);
    assert.equal(shellMessages.length, 1);
    assert.equal(shellMessages[0].text, 'a multiline draft\n');
    assert.equal(await composer.inputValue(), '');
    delete conversations.one; delete conversations.archived;
    await shell.evaluate(() => history.replaceState(null, '', '/chat'));
    await shell.reload();
    await shell.locator('#no-conversation').waitFor({ state: 'visible' });
    assert.equal(await shell.locator('arke-chat').isVisible(), false);
    await shell.close();

    // Elevation uses the real shared auth helper and shell. A bus credential
    // accepted by /agents must never be mistaken for owner authority.
    const access = await browser.newPage(), accessErrors = [], sent = [];
    access.on('pageerror', error => accessErrors.push(error.message));
    const shared = { ...state('shared', false), profile: 'shared', name: 'Shared agent', approvals: [{ id: 'ask', kind: 'permission', details: { command: 'example' } }] };
    const child = { ...state('child', false), profile: 'worker', parent_id: 'shared', history: [{ seq: 1, kind: 'message', data: { text: 'private child history' } }] };
    let loseSend = true, heldOwner, ownerEntered, heldOwnerEvents, ownerEventsEntered, chatRevoked = false;
    const roomRequests = [];
    let fallbackGate, roomReadGate, roomPostGate;
    const gate = () => {
      let release, enter;
      const wait = new Promise(resolve => { release = resolve; });
      const entered = new Promise(resolve => { enter = resolve; });
      return { release, enter, wait, entered };
    };
    await access.route('http://access.test/**', async route => {
      const url = new URL(route.request().url()), token = route.request().headers().authorization;
      if (url.pathname === '/api/conversations') {
        if (token === 'Bearer owner' && heldOwner) { ownerEntered(); await heldOwner; }
        if (token === 'Bearer chat' && fallbackGate) {
          const held = fallbackGate; held.enter(); await held.wait;
          return route.fulfill({ status: 503, json: { error: 'fallback listing unavailable' } });
        }
        if (token === 'Bearer chat' && chatRevoked) return route.fulfill({ status: 401, contentType: 'application/json', body: '{"detail":"chat key revoked"}' });
        if (!['Bearer owner', 'Bearer chat'].includes(token)) return route.fulfill({ status: 401, contentType: 'application/json', body: '{"detail":"access key required"}' });
        const owner = token === 'Bearer owner';
        return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ role: owner ? 'owner' : 'chat', shared: 'shared', title: 'Agent', dashboard: true, projects: owner,
          profiles: owner ? [{ id: 'shared', harness: 'codex', cwd: '/shared' }, { id: 'worker', harness: 'codex', cwd: '/worker' }] : [], conversations: owner ? [shared, child] : [shared] }) });
      }
      if (url.pathname === '/api/projects' || url.pathname === '/api/project-messages') {
        const post = route.request().method() === 'POST';
        roomRequests.push({ token, post });
        if (token !== 'Bearer owner') return route.fulfill({ status: 403, json: { detail: 'owner required' } });
        if (url.pathname === '/api/projects') return route.fulfill({ json: { can_send: true, projects: [{ path: '/private-room' }] } });
        const held = post ? roomPostGate : roomReadGate;
        if (held) { held.enter(); await held.wait; }
        if (post) return held?.loseReply ? route.abort() : route.fulfill({ json: { id: 2 } });
        return route.fulfill({ json: { can_send: true, cursor: 1, has_more: false, has_earlier: false, messages: [{ id: 1, ts: 1700000000, from: 'human', text: 'owner-only project history' }] } });
      }
      if (url.pathname === '/agents') return route.fulfill({ status: ['Bearer owner', 'Bearer bus'].includes(token) ? 200 : 401, contentType: 'application/json', body: '[]' });
      if (url.pathname.startsWith('/api/conversations/')) {
        const parts = url.pathname.split('/'), row = parts[3] === 'shared' ? shared : child;
        if (token !== 'Bearer owner' && !(token === 'Bearer chat' && row.id === 'shared' && !chatRevoked)) return route.fulfill({ status: 403, contentType: 'application/json', body: '{"detail":"forbidden"}' });
        if (parts[4] === 'events') {
          if (token === 'Bearer owner' && row.id === 'child' && heldOwnerEvents) { ownerEventsEntered(); await heldOwnerEvents; }
          return route.fulfill({ contentType: 'text/event-stream', body: 'event: snapshot\ndata: ' + JSON.stringify(row) + '\n\n' });
        }
        if (parts[4] === 'messages') {
          sent.push({ token, body: JSON.parse(route.request().postData()) });
          if (loseSend) { loseSend = false; return route.abort(); }
          return route.fulfill({ contentType: 'application/json', body: '{}' });
        }
        return route.fulfill({ contentType: 'application/json', body: JSON.stringify(row) });
      }
      if (url.pathname === '/legacy') return route.fulfill({ contentType: 'text/html', body: '<!doctype html><script src="/auth.js"></script><p>Existing dashboard authentication</p>' });
      const file = url.pathname.endsWith('.js') ? path.basename(url.pathname) : url.pathname.endsWith('.css') ? 'chat.css' : 'chat.html';
      return route.fulfill({ contentType: file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html', body: fs.readFileSync(path.join(__dirname, '../web', file), 'utf8') });
    });
    const chatReady = () => access.waitForFunction(() => document.querySelector('arke-chat').snapshot?.id === 'shared');
    const fixtureReady = async (promise, name) => {
      let timeout;
      try { await Promise.race([promise, new Promise((_, reject) => { timeout = setTimeout(() => reject(new Error('Timed out waiting for ' + name)), 10000); })]); }
      finally { clearTimeout(timeout); }
    };
    const enterOwner = async key => {
      await access.locator('#unlock-owner').click(); await access.locator('#owner-key').fill(key);
      await access.locator('#owner-login button:not([type=button])').click();
    };
    await access.goto('http://access.test/chat');
    await access.locator('#key').fill('chat'); await access.locator('#login button').click(); await chatReady();
    assert.equal(await access.locator('arke-chat').getByRole('button', { name: 'Allow once' }).count(), 0);
    await access.locator('arke-chat #message').fill('uncertain shared message');
    await access.locator('arke-chat #send').click();
    await access.waitForFunction(() => { const c = document.querySelector('arke-chat'); return c.pending && !c.sending; });
    const pendingID = await access.evaluate(() => document.querySelector('arke-chat').pending.request_id);
    await access.locator('arke-chat #message').fill('new shared draft');
    await enterOwner('wrong'); await access.locator('#owner-error').filter({ hasText: 'access key required' }).waitFor();
    assert.equal(await access.evaluate(() => sessionStorage.getItem('arke.key')), 'chat');
    assert.equal(await access.locator('arke-chat #message').inputValue(), 'new shared draft');
    await access.locator('#owner-key').fill('chat'); await access.locator('#owner-login button:not([type=button])').click();
    await access.locator('#owner-error').filter({ hasText: 'Owner key required' }).waitFor();
    await access.locator('#owner-key').fill('bus'); await access.locator('#owner-login button:not([type=button])').click();
    await access.locator('#owner-error').filter({ hasText: 'access key required' }).waitFor();
    await access.locator('#owner-key').fill('owner'); await access.locator('#owner-login button:not([type=button])').click();
    await access.locator('arke-chat').getByRole('button', { name: 'Allow once' }).waitFor();
    assert.equal(await access.evaluate(() => sessionStorage.getItem('arke.key')), 'owner');
    assert.equal(await access.evaluate(() => sessionStorage.getItem('arke.chat-key')), 'chat');
    assert.equal(await access.locator('arke-chat #message').inputValue(), 'new shared draft');
    assert.equal(await access.evaluate(() => document.querySelector('arke-chat').pending.request_id), pendingID);
    assert.equal(await access.locator('#select option').count(), 2);
    assert.equal(await access.locator('#profiles option').count(), 1, 'reserved shared profile is not offered for new agents');
    await access.locator('#lock-owner').click(); await chatReady();
    assert.equal(await access.locator('arke-chat').getByRole('button', { name: 'Allow once' }).count(), 0);
    assert.equal(await access.locator('arke-chat #message').inputValue(), 'new shared draft');
    assert.equal(await access.evaluate(() => document.querySelector('arke-chat').pending.request_id), pendingID);
    await access.locator('arke-chat #send').click();
    await access.waitForFunction(() => !document.querySelector('arke-chat').pending);
    assert.equal(sent.length, 2); assert.equal(sent[0].body.request_id, sent[1].body.request_id);
    assert.equal(sent[1].token, 'Bearer chat');

    // Delayed elevation cannot succeed after Cancel, or after Lock this tab.
    for (const cancel of ['#cancel-owner', '#lock']) {
      let release;
      heldOwner = new Promise(resolve => { release = resolve; });
      const entered = new Promise(resolve => { ownerEntered = resolve; });
      await enterOwner('owner'); await entered;
      await access.locator(cancel).click();
      const response = access.waitForResponse(r => r.url() === 'http://access.test/api/conversations' && r.request().headers().authorization === 'Bearer owner');
      release(); await (await response).finished(); heldOwner = null;
      await access.waitForTimeout(50);
      assert.equal(await access.evaluate(() => sessionStorage.getItem('arke.key')), cancel === '#lock' ? null : 'chat');
      assert.equal(await access.locator('#lock-owner').isHidden(), true);
    }
    assert.equal(await access.evaluate(() => sessionStorage.getItem('arke.chat-key')), null);
    await access.locator('#key').fill('chat'); await access.locator('#login button').click(); await chatReady();
    await enterOwner('owner'); await access.locator('#lock-owner').waitFor();
    await access.locator('#select').selectOption('child');
    await access.waitForFunction(() => document.querySelector('arke-chat').snapshot?.id === 'child');
    assert.match(await access.locator('arke-chat #history').textContent(), /private child history/);
    await access.locator('arke-chat #message').fill('private draft');
    await access.locator('#lock-owner').click(); await chatReady();
    assert.doesNotMatch(await access.locator('arke-chat #history').textContent(), /private child history/);
    assert.equal(await access.locator('arke-chat #message').inputValue(), '');

    // A list refresh begun with owner access cannot restore owner controls or
    // child entries after the tab has returned to chat access.
    await enterOwner('owner'); await access.locator('#lock-owner').waitFor();
    await access.locator('arke-chat #message').fill('keep this shared draft');
    let releaseOwnerList;
    heldOwner = new Promise(resolve => { releaseOwnerList = resolve; });
    const ownerListEntered = new Promise(resolve => { ownerEntered = resolve; });
    await access.locator('#refresh-agents').click(); await fixtureReady(ownerListEntered, 'owner list refresh');
    await access.locator('#lock-owner').click(); await chatReady();
    const oldOwnerList = access.waitForResponse(r => r.url() === 'http://access.test/api/conversations' && r.request().headers().authorization === 'Bearer owner');
    releaseOwnerList(); await (await oldOwnerList).finished(); heldOwner = null;
    await access.waitForTimeout(50);
    assert.equal(await access.locator('#lock-owner').isHidden(), true);
    assert.equal(await access.locator('#agents').isHidden(), true);
    assert.deepEqual(await access.locator('#select option').evaluateAll(options => options.map(option => option.value)), ['shared']);
    assert.equal(await access.locator('#profiles option').count(), 0);
    assert.equal(await access.locator('arke-chat #message').inputValue(), 'keep this shared draft');
    assert.equal(await access.evaluate(() => sessionStorage.getItem('arke.key')), 'chat');

    // Simulate a transport that delivers a privileged stream after cancellation.
    // The component's access generation must protect the view independently of
    // whether the underlying fetch honors its abort signal.
    await enterOwner('owner'); await access.locator('#lock-owner').waitFor();
    await access.evaluate(() => {
      const fetch = window.fetch;
      window.restoreAccessFetch = () => { window.fetch = fetch; };
      window.fetch = (input, options = {}) => fetch(input, String(input) === '/api/conversations/child/events'
        && new Headers(options.headers).get('Authorization') === 'Bearer owner'
        ? { ...options, signal: undefined } : options);
    });
    let releaseOwnerEvents;
    heldOwnerEvents = new Promise(resolve => { releaseOwnerEvents = resolve; });
    const ownerStreamEntered = new Promise(resolve => { ownerEventsEntered = resolve; });
    await access.locator('#select').selectOption('child'); await fixtureReady(ownerStreamEntered, 'owner child stream');
    await access.locator('#lock-owner').click(); await chatReady();
    const oldOwnerEvents = access.waitForResponse(r => r.url() === 'http://access.test/api/conversations/child/events' && r.request().headers().authorization === 'Bearer owner');
    releaseOwnerEvents(); await oldOwnerEvents; heldOwnerEvents = null;
    await access.waitForTimeout(50);
    assert.equal(await access.evaluate(() => document.querySelector('arke-chat').snapshot.id), 'shared');
    assert.equal(await access.evaluate(() => document.querySelector('arke-chat').owner), false);
    assert.equal(await access.locator('#lock-owner').isHidden(), true);
    assert.equal(await access.locator('arke-chat').getByRole('button', { name: 'Allow once' }).count(), 0);
    assert.doesNotMatch(await access.locator('arke-chat #history').textContent(), /private child history/);
    await access.evaluate(() => { window.restoreAccessFetch(); delete window.restoreAccessFetch; });

    // Locking owner must retire the room immediately, independently of fallback reads.
    for (const loseReply of [false, true]) {
      await enterOwner('owner'); await access.locator('#lock-owner').waitFor(); await chatReady();
      await access.locator('arke-chat #message').fill('keep the shared draft');
      await access.locator('#project-toggle').click();
      await access.locator('arke-projects #feed article').waitFor();
      assert.match(await access.locator('arke-projects #feed').textContent(), /owner-only project history/);
      roomPostGate = Object.assign(gate(), { loseReply });
      await access.locator('arke-projects #text').fill('owner room message');
      await access.locator('arke-projects #send').click();
      await fixtureReady(roomPostGate.entered, 'owner room post');
      const receipt = await access.evaluate(() => document.querySelector('arke-projects').pending.request_id);
      roomReadGate = gate();
      await access.evaluate(() => {
        const room = document.querySelector('arke-projects'); room.invalidateHistory();
        window.oldRoomRead = room.poll();
      });
      await fixtureReady(roomReadGate.entered, 'owner room poll');
      fallbackGate = gate();
      await access.locator('#lock-owner').click();
      await fixtureReady(fallbackGate.entered, 'fallback listing');
      const afterLock = roomRequests.length;
      const lockedRoom = () => access.evaluate(() => {
        const room = document.querySelector('arke-projects');
        return { hidden: room.hidden, enabled: room.enabled, feed: room.$('feed').textContent,
          draft: room.$('text').value, sendDisabled: room.$('send').disabled, toggleHidden: document.querySelector('#project-toggle').hidden };
      });
      const emptyRoom = { hidden: true, enabled: false, feed: '', draft: '', sendDisabled: true, toggleHidden: true };
      assert.deepEqual(await lockedRoom(), emptyRoom);
      assert.equal(await access.locator('arke-chat #message').inputValue(), 'keep the shared draft');
      assert.equal(await access.evaluate(() => ArkeAuth.key()), 'chat');
      // Even stale queued UI actions cannot reopen the retired room or send with its old key.
      await access.evaluate(async () => { document.querySelector('#project-toggle').click(); await document.querySelector('arke-projects').send(); });
      roomReadGate.release(); await access.evaluate(() => window.oldRoomRead); roomReadGate = null;
      roomPostGate.release();
      const storageKey = 'arke.project.pending.legacy./private-room';
      if (!loseReply) await access.waitForFunction(key => sessionStorage.getItem(key) === null, storageKey);
      fallbackGate.release();
      await access.locator('#error').filter({ hasText: 'fallback listing unavailable' }).waitFor();
      await access.waitForTimeout(50);
      roomPostGate = null; fallbackGate = null;
      assert.deepEqual(await lockedRoom(), emptyRoom);
      assert.equal(roomRequests.length, afterLock, 'late replies must not restart polling or send again');
      const stored = await access.evaluate(key => JSON.parse(sessionStorage.getItem(key) || 'null'), storageKey);
      assert.equal(stored?.request_id || null, loseReply ? receipt : null);
      // A lost old response remains recoverable only when owner access is explicitly restored.
      await enterOwner('owner'); await access.locator('#lock-owner').waitFor();
      await access.locator('#project-toggle').click(); await access.locator('arke-projects #feed article').waitFor();
      assert.equal(await access.evaluate(() => document.querySelector('arke-projects').pending?.request_id || null), loseReply ? receipt : null);
      if (loseReply) await access.locator('arke-projects #stop-retrying').click();
      await access.locator('#lock-owner').click(); await chatReady();
    }

    // Even a revoked fallback credential must remove the private view before
    // its validation fails. Re-entering valid chat access starts with no private draft.
    await enterOwner('owner'); await access.locator('#lock-owner').waitFor();
    await access.locator('#select').selectOption('child');
    await access.waitForFunction(() => document.querySelector('arke-chat').snapshot?.id === 'child');
    await access.locator('arke-chat #message').fill('private draft before revoked fallback');
    chatRevoked = true;
    await access.locator('#lock-owner').click();
    await access.locator('#error').filter({ hasText: 'chat key revoked' }).waitFor();
    assert.equal(await access.locator('#workspace').isHidden(), true);
    assert.equal(await access.locator('#login').isVisible(), true);
    assert.equal(await access.locator('#lock-owner').isHidden(), true);
    assert.equal(await access.locator('#select option').count(), 0);
    assert.equal(await access.locator('#profiles option').count(), 0);
    assert.equal(await access.locator('arke-chat #history').textContent(), '');
    assert.equal(await access.locator('arke-chat #message').inputValue(), '');
    assert.equal(await access.evaluate(() => document.querySelector('arke-chat').snapshot), null);
    assert.equal(await access.evaluate(() => sessionStorage.getItem('arke.key')), 'chat');
    chatRevoked = false;
    await access.locator('#key').fill('chat'); await access.locator('#login button').click(); await chatReady();
    assert.equal(await access.locator('arke-chat #message').inputValue(), '');

    // Existing dashboard pages and the managed shell share tab credentials,
    // without claiming that a legacy bus key carries the owner role.
    await enterOwner('owner'); await access.locator('#lock-owner').waitFor();
    await access.goto('http://access.test/legacy');
    assert.equal(await access.evaluate(async () => (await ArkeAuth.fetch('/agents')).status), 200);
    await access.goto('http://access.test/chat#shared'); await chatReady();
    assert.equal(await access.locator('#lock-owner').isVisible(), true);
    await access.reload(); await chatReady();
    assert.equal(await access.locator('#lock-owner').isVisible(), true);
    await access.locator('#lock-owner').click(); await chatReady();
    assert.equal(await access.evaluate(() => sessionStorage.getItem('arke.key')), 'chat');
    assert.deepEqual(accessErrors, []);
    await access.close();
    console.log('ok: owner elevation, rejected keys, retained drafts/receipts, delayed authentication and privileged reads, revoked chat fallback, child navigation, and dashboard credential continuity');
    console.log('ok: reusable chat, held queues, owner approvals, inert content, retry, navigation races, draft preservation, history recovery, stream cleanup, lifecycle controls, and archive navigation');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
