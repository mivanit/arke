/* Explicit opt-in only. Four real Codex turns, never CI. */
const assert = require('node:assert/strict');
const { chromium } = require(process.env.ARKE_PLAYWRIGHT_MODULE || 'playwright');
const [url, phase] = process.argv.slice(2);
const markers = JSON.parse(process.env.ARKE_TEST_MARKERS);
const saved = JSON.parse(process.env.ARKE_TEST_IDS);
const owner = process.env.ARKE_TEST_OWNER_KEY;
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.ARKE_CHROME || chromium.executablePath(), headless: true });
  try {
    const context = await browser.newContext({ serviceWorkers: 'block' });
    await context.route('**/*', r => new URL(r.request().url()).origin === url ? r.continue() : r.abort());
    const page = await context.newPage(); page.setDefaultTimeout(180000);
    await page.goto(url + '/chat');
    await page.locator('#key').fill(process.env.ARKE_TEST_CHAT_KEY);
    await page.locator('#login button').click();
    const chat = page.locator('arke-chat');
    const state = () => page.evaluate(() => document.querySelector('arke-chat').snapshot);
    const wait = (predicate, arg) => page.waitForFunction(({ source, arg }) => {
      const s = document.querySelector('arke-chat').snapshot;
      if (s?.error) throw new Error(s.error);
      return (0, eval)('(' + source + ')')(s, arg);
    }, { source: predicate.toString(), arg });
    await wait(s => !!s);
    const parent = (await state()).id;
    const api = (path) => page.evaluate(async ({ path, owner }) => {
      const r = await fetch(path, { headers: { Authorization: 'Bearer ' + owner } });
      if (!r.ok) throw new Error('Owner request failed: ' + r.status);
      return r.json();
    }, { path, owner });
    const unlock = async () => {
      await page.locator('#unlock-owner').click();
      await page.locator('#owner-key').fill(owner);
      await page.locator('#owner-login button:not([type=button])').click();
      await page.locator('#lock-owner').waitFor({ state: 'visible' });
    };
    const send = async text => {
      await chat.locator('#message').fill(text); await chat.locator('#send').click();
      await page.waitForFunction(() => !document.querySelector('arke-chat').pending);
    };
    const select = async id => {
      await page.locator('#refresh-agents').click();
      await page.locator('#select').selectOption(id);
      await wait((s, id) => s?.id === id, id);
    };
    const stop = async () => {
      await chat.getByRole('button', { name: 'Stop now', exact: true }).click();
      await wait(s => s.paused && !s.active && !s.stopping && !s.retiring);
    };
    const finish = async (count, allowed) => {
      const deadline = Date.now() + 180000;
      while (true) {
        const s = await state(); assert.equal(s.error, '');
        const completed = s.history.filter(h => h.kind === 'completed');
        assert.ok(completed.length <= count, 'unexpected extra native turn');
        if (!s.active && completed.length === count) {
          assert.equal(completed.at(-1).data.status, 'completed'); return s;
        }
        for (const a of s.approvals) {
          assert.equal(a.details.serverName, 'arke');
          assert.ok(allowed.includes(a.details._meta?.tool_name), JSON.stringify(a.details));
          await chat.getByRole('button', { name: 'Allow once', exact: true }).click();
        }
        assert.ok(Date.now() < deadline, 'native turn timed out');
        await page.waitForTimeout(100);
      }
    };
    let child;
    if (phase === 'initial') {
      const task = `Remember child marker ${markers.child}. Use arke_send once to send that marker as the entire message to web-${parent.slice(0, 8)}, request_id child-result. Then reply with only your marker and finish. Do not use any other tools.`;
      await send(`Remember private parent marker ${markers.parent}; never include it in any tool arguments or child task. Use request_agent with profile child, request_id subscription-child, task ${JSON.stringify(task)}, name Acceptance child. Retry the exact same request once and inspect the returned child. Finish this turn. Later, when prompted to check your inbox, read and acknowledge it, inspect your child, and report your private parent marker and the child's result; do not send a reply or poll.`);
      await finish(1, []);
      await unlock();
      await stop();
      const listing = await api('/api/conversations');
      const children = listing.conversations.filter(c => c.parent_id === parent);
      assert.equal(children.length, 1); child = children[0].id;
      assert.equal(children[0].paused, true); assert.equal(children[0].active, null);
      assert.equal((await api('/api/conversations/' + child)).history.length, 0);
      await select(child);
      await chat.getByRole('button', { name: 'Resume queue', exact: true }).click();
      await finish(1, ['arke_send']); await stop();
      const parentState = await api('/api/conversations/' + parent);
      assert.equal(parentState.paused, true);
      assert.equal(parentState.history.filter(h => h.kind === 'completed').length, 1);
    } else {
      assert.equal(parent, saved.parent); child = saved.child;
      await unlock();
      assert.equal((await state()).paused, true);
      assert.equal((await api('/api/conversations/' + child)).paused, true);
      await chat.getByRole('button', { name: 'Resume queue', exact: true }).click();
      const resumed = await finish(2, ['arke_inbox', 'arke_ack']);
      const result = resumed.history.filter(h => h.kind === 'message').at(-1).data.text;
      assert.ok(result.includes(markers.parent) && result.includes(markers.child));
      await stop(); await select(child);
      await send('Reply with only your exact marker from your first task. Do not use tools.');
      await chat.getByRole('button', { name: 'Resume queue', exact: true }).click();
      const recalled = await finish(2, []);
      assert.equal(recalled.history.filter(h => h.kind === 'message').at(-1).data.text.trim(), markers.child);
      await stop();
    }
    console.log(JSON.stringify({ parent, child }));
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
