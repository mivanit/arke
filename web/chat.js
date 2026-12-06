// Reusable conversation component. No bus, dashboard, or framework dependency.
// Host supplies request(path, options), conversation ID, and whether controls are owner-only.
const uuid = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), x => x.toString(16).padStart(2, '0')).join('');
const element = (tag, text, parent) => { const el = document.createElement(tag); if (text !== undefined) el.textContent = text; if (parent) parent.append(el); return el; };
const HISTORY_ROWS = 300;
const HISTORY_BYTES = 1024 * 1024;
const errorText = error => typeof error === 'string' ? error : error?.message || (error ? JSON.stringify(error) : '');
const originLabel = (origin, actor, viewer) => origin === 'bus' ? 'Bus notification' : origin?.startsWith('agent:') ? 'Parent agent' : actor ? (actor.id === viewer?.id ? 'You' : actor.name) : viewer ? 'Legacy human' : 'You';

export class ArkeChat extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this.shadowRoot.innerHTML = `<style>
      :host { display:block; min-width:0; height:100%; font:14px/1.6 system-ui,-apple-system,sans-serif; color:var(--ink,#202633);
        --chat-surface:var(--surface,#fff); --chat-soft:var(--soft,#f0f2f6); --chat-line:var(--line,#e1e5ec); --chat-muted:var(--muted,#667085); --chat-accent:var(--accent,#365acb); }
      * { box-sizing:border-box; } [hidden] { display:none!important; }
      h2,p { margin:0; } h2 { font-size:17px; line-height:1.4; letter-spacing:-.02em; overflow-wrap:anywhere; }
      button,textarea,input { font:inherit; color:inherit; }
      button { cursor:pointer; border:1px solid var(--chat-line); border-radius:8px; padding:6px 11px; background:var(--chat-surface); font-size:12px; font-weight:550; }
      button:hover { background:var(--chat-soft); border-color:var(--chat-muted); } button:disabled { opacity:.45; cursor:default; }
      :focus-visible { outline:2px solid var(--chat-accent); outline-offset:3px; }
      .conversation { height:100%; min-height:420px; display:flex; flex-direction:column; background:var(--chat-surface); border:1px solid var(--chat-line); border-radius:14px; overflow:hidden; box-shadow:0 2px 8px #10182803; }
      .conversation-header { padding:20px 26px 16px; border-bottom:1px solid var(--chat-line); flex:none; }
      .title-row { display:flex; align-items:flex-start; justify-content:space-between; gap:16px; } .identity { min-width:0; }
      #cwd { display:block; margin-top:4px; font-size:11px; color:var(--chat-muted); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; max-width:55vw; }
      .execution-controls { display:flex; gap:6px; flex-wrap:wrap; justify-content:flex-end; }
      #execution { padding:10px 26px; border-bottom:1px solid var(--chat-line); font-size:12px; color:var(--chat-muted); flex:none; max-height:35vh; overflow:auto; }
      #execution summary { cursor:pointer; } #execution p { margin:8px 0; }
      #shell-command { display:block; width:100%; margin:6px 0; padding:8px; font-family:monospace; background:var(--chat-soft); border:1px solid var(--chat-line); border-radius:6px; }
      #shell-feedback { margin-left:8px; }
      #resume { background:var(--chat-accent); border-color:var(--chat-accent); color:var(--chat-surface); }
      #stop-now { color:light-dark(#9f3b32,#ffb4ab); }
      #status { display:flex; align-items:center; gap:7px; font-size:12px; color:var(--chat-muted); margin-top:12px; }
      #status::before { content:''; width:6px; height:6px; flex:none; border-radius:50%; background:#8793a6; }
      #status[data-state=running]::before { background:#3a9c79; } #status[data-state=paused]::before { background:#ce9740; }
      #status[data-state=approval]::before { background:#ce9740; }
      #error:empty { display:none; } #error { color:light-dark(#b42318,#ffb4ab); background:light-dark(#fff5f3,#362423); border-bottom:1px solid var(--chat-line); padding:12px 26px; white-space:pre-wrap; overflow-wrap:anywhere; font-size:13px; }
      .thread { display:flex; flex-direction:column; flex:1; min-height:100px; position:relative; }
      .history-navigation { display:flex; gap:8px; padding:0 26px; } .history-navigation:has(button:not([hidden])) { padding-top:12px; }
      #history { flex:1; overflow:auto; min-height:0; padding:20px max(26px, calc((100% - 780px) / 2)); scrollbar-width:thin; overscroll-behavior:contain; }
      article { margin:0 0 22px; overflow-wrap:anywhere; }
      article small { display:block; margin-bottom:6px; font-size:11px; color:var(--chat-muted); font-weight:600; }
      article p, pre { white-space:pre-wrap; overflow-wrap:anywhere; margin:0; }
      article[data-kind=user] { width:fit-content; max-width:88%; margin-left:auto; padding:12px 16px; border:1px solid var(--chat-line); background:var(--chat-soft); border-radius:14px 14px 3px 14px; }
      article[data-kind=message] { padding:4px 0; }
      article[data-kind=completed], article[data-kind=approval], article[data-kind=started], article[data-kind=session] { margin:8px 0 20px; font-size:11px; color:var(--chat-muted); }
      article[data-kind=completed] small { font-weight:400; margin:0; }
      article[data-kind=tool] { padding:10px 14px; background:var(--chat-soft); border-radius:8px; font-size:12px; }
      article[data-kind=tool] > small { display:none; } summary { cursor:pointer; color:var(--chat-muted); }
      pre { font:12px/1.6 ui-monospace,SFMono-Regular,monospace; max-height:220px; overflow:auto; }
      details pre { margin-top:10px; }
      #empty { padding:38px 26px; text-align:center; color:var(--chat-muted); margin:auto; }
      #empty strong { display:block; color:inherit; font-size:18px; margin-bottom:8px; font-weight:500; }
      #empty p { font-size:13px; max-width:320px; margin:auto; }
      #preview:empty { display:none; } #preview { white-space:pre-wrap; overflow-wrap:anywhere; overflow:auto; max-height:22vh; padding:14px max(26px, calc((100% - 780px) / 2)); color:var(--chat-muted); }
      #preview::before { content:'Agent is responding'; display:block; font-size:11px; margin-bottom:8px; color:var(--chat-accent); }
      .attention { max-height:32vh; overflow:auto; padding:0 26px; flex:none; }
      .pending { padding:14px 16px; border:1px solid var(--chat-line); border-radius:10px; margin-bottom:12px; font-size:13px; }
      .pending b { font-size:12px; } .pending p { margin:6px 0 10px; white-space:pre-wrap; overflow-wrap:anywhere; }
      #approvals .pending { border-color:light-dark(#e4c992,#7a653b); background:light-dark(#fffbf2,#302b20); }
      .pending pre { margin:10px 0; } .actions { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
      .pending .actions button:first-child { background:var(--chat-accent); color:var(--chat-surface); border-color:var(--chat-accent); }
      label { display:block; font-size:12px; color:var(--chat-muted); } .pending label { margin:10px 0; }
      label input:not([type=checkbox]) { display:block; width:100%; padding:8px; border:1px solid var(--chat-line); border-radius:6px; background:var(--chat-surface); }
      #compose { flex:none; padding:12px 26px 18px; }
      .composer { border:1px solid var(--chat-line); border-radius:12px; padding:12px 14px 10px; background:var(--chat-surface); box-shadow:0 2px 8px #10182805; }
      .composer:focus-within { border-color:var(--chat-accent); box-shadow:0 0 0 2px color-mix(in srgb,var(--chat-accent) 10%,transparent); }
      textarea { display:block; width:100%; resize:none; height:68px; max-height:180px; border:0; padding:0; background:transparent; outline:none; line-height:1.6; }
      textarea:focus-visible { outline:none; } textarea::placeholder { color:var(--chat-muted); }
      .compose-actions { display:flex; justify-content:space-between; align-items:center; gap:12px; padding-top:8px; }
      #interrupt-label { display:flex; gap:7px; align-items:center; font-size:11px; }
      input[type=checkbox] { width:14px; height:14px; margin:0; accent-color:var(--chat-accent); }
      #send { margin-left:auto; background:var(--chat-accent); border-color:var(--chat-accent); color:var(--chat-surface); padding:7px 16px; }
      .compose-footnote { display:flex; justify-content:space-between; flex-wrap:wrap; gap:4px 12px; margin-top:8px; font-size:10px; color:var(--chat-muted); }
      #retry-recovery { display:flex; align-items:center; flex-wrap:wrap; gap:8px 12px; margin-top:10px; font-size:12px; color:var(--chat-muted); }
      #retry-recovery span { flex:1 1 240px; }
      .sr-only { position:absolute; width:1px; height:1px; padding:0; margin:-1px; overflow:hidden; clip-path:inset(50%); white-space:nowrap; }
      dialog { width:min(800px,90vw); max-height:85vh; padding:24px; color:inherit; background:var(--chat-surface); border:1px solid var(--chat-line); border-radius:12px; box-shadow:0 20px 80px #0004; }
      dialog::backdrop { background:#10182866; } dialog pre { max-height:65vh; margin-top:16px; }
      @media (prefers-color-scheme:dark) { :host { --chat-surface:var(--surface,#1c2028); --chat-soft:var(--soft,#272d38); --chat-line:var(--line,#323a48); --chat-muted:var(--muted,#a1abbd); --chat-accent:var(--accent,#9bb0ff); color:var(--ink,#e8ebf2); } }
      @media(max-width:760px) { .conversation-header { padding:16px; } #history { padding:18px 16px; } #compose { padding:10px 12px 12px; } .attention { padding:0 12px; } .title-row { flex-wrap:wrap; gap:10px; } #cwd { max-width:75vw; } .execution-controls { justify-content:flex-start; } #preview { padding:12px 16px; } .keyboard-hint { display:none; } h2 { font-size:16px; } }
    </style>
    <section class="conversation" aria-label="Agent conversation">
      <div class="conversation-header"><div class="title-row"><div class="identity"><h2 id="name"></h2><small id="cwd"></small></div><div class="execution-controls"><button type="button" id="stop" hidden>Stop after this turn</button><button type="button" id="stop-now" hidden>Stop now</button><button type="button" id="resume" hidden>Resume queue</button></div></div><p id="status" aria-live="polite"></p></div>
      <details id="execution" hidden><summary>Execution details</summary><p id="execution-description"></p><p id="shell-hint"></p><label id="shell-label" hidden>Run on the Arke server <input id="shell-command" readonly></label><button id="copy-shell" type="button" hidden>Copy shell command</button><span id="shell-feedback" role="status"></span></details>
      <p id="error" role="alert"></p>
      <div class="thread"><div class="history-navigation"><button id="earlier" hidden>Earlier messages</button><button id="latest" hidden>Latest messages</button></div>
        <div id="empty" hidden><strong>What would you like to work on?</strong><p>Give your agent a task, ask a question, or pick up where you left off.</p></div>
        <div id="history" role="log" aria-label="Conversation"></div><div id="preview"></div>
      </div>
      <div class="attention"><div id="approvals"></div><div id="queue"></div></div>
      <form id="compose"><div class="composer"><label for="message" class="sr-only">Message</label><textarea id="message" maxlength="100000" placeholder="Message your agent…" rows="2"></textarea>
        <div id="files"></div><div class="compose-actions"><button id="attach" type="button">Attach file</button><input id="file-input" type="file" multiple hidden><label id="interrupt-label" hidden><input type="checkbox" id="interrupt"> Interrupt and redirect</label><button id="send" type="submit">Send</button></div></div>
        <div id="retry-recovery" hidden><span>This message may already have been accepted. Stopping retries does not cancel it. Check the conversation before sending it again.</span><button id="stop-retrying" type="button">Stop retrying</button></div>
        <div class="compose-footnote"><span id="send-hint">Messages run in order.</span><span class="keyboard-hint">Ctrl / ⌘ + Enter to send</span></div>
      </form>
    </section><dialog id="detail" aria-label="Full output"><button id="close-detail">Close</button><pre id="detail-text"></pre></dialog>`;
    this.attachments = []; this.failedUploads = []; this.uploading = 0; this.objectURLs = [];
    this.generation = 0; this.historyGeneration = 0; this.draftRevision = 0;
    this.$ = id => this.shadowRoot.getElementById(id);
    this.$('attach').onclick = () => this.$('file-input').click();
    this.$('file-input').onchange = () => { this.addFiles(Array.from(this.$('file-input').files)); this.$('file-input').value = ''; };
    this.$('message').addEventListener('paste', e => {
      const files = Array.from(e.clipboardData?.files || []);
      if (files.length) { e.preventDefault(); this.addFiles(files); }
    });
    this.$('compose').onsubmit = e => { e.preventDefault(); this.send(); };
    this.$('message').onkeydown = e => {
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && !e.isComposing) { e.preventDefault(); this.send(); }
    };
    this.$('message').oninput = () => { this.editDraft(); this.resizeComposer(); };
    this.$('interrupt').onchange = () => { this.editDraft(); };
    this.$('stop-retrying').onclick = () => this.stopRetrying();
    this.$('copy-shell').onclick = async () => {
      const command = this.$('shell-command').value, generation = this.generation;
      if (!command) return;
      try {
        await navigator.clipboard.writeText(command);
        if (generation === this.generation && command === this.$('shell-command').value) this.$('shell-feedback').textContent = 'Copied';
      } catch {
        if (generation === this.generation && command === this.$('shell-command').value) {
          this.$('shell-command').focus(); this.$('shell-command').select();
          this.$('shell-feedback').textContent = 'Select and copy the command. Clipboard access is unavailable.';
        }
      }
    };
    this.$('resume').onclick = () => this.lifecycle('resume');
    this.$('stop').onclick = () => this.lifecycle('stop', 'after_turn');
    this.$('stop-now').onclick = () => this.lifecycle('stop', 'now');
    this.$('earlier').onclick = () => this.earlier();
    this.$('latest').onclick = () => this.latest();
    this.$('close-detail').onclick = () => this.$('detail').close();
    this.$('detail').onclose = () => { if (!this.$('detail').open) { this.detailGeneration++; this.$('detail-text').textContent = ''; } };
  }

  async open({ id, request, owner = false, viewer = null, preserveDraft = false }) {
    const draft = preserveDraft && id === this.id && viewer?.id === this.viewer?.id ? { text: this.$('message').value, interrupt: this.$('interrupt').checked, pending: this.pending, pendingDraftRevision: this.pendingDraftRevision, attachments: this.attachments } : null;
    this.disconnect();
    this.sending = false; this.controlling = false; this.uploading = 0; this.failedUploads = [];
    this.id = id; this.request = request; this.owner = owner; this.viewer = viewer; this.snapshot = null; this.snapshotHistorySeen = false; this.history = new Map();
    this.tail = new Map(); this.rows = new Map(); this.browsing = false; this.tailHasEarlier = false;
    this.detailGeneration = (this.detailGeneration || 0) + 1; this.$('detail').close(); this.$('detail-text').textContent = '';
    this.historyGeneration++; this.hasEarlier = false; this.loadingEarlier = false;
    for (const name of ['history', 'queue', 'approvals']) this.$(name).replaceChildren();
    for (const name of ['name', 'cwd', 'status', 'preview']) this.$(name).textContent = '';
    this.$('execution').hidden = true; this.$('execution').open = false;
    this.$('shell-command').value = ''; this.$('shell-feedback').textContent = '';
    this.$('execution-description').textContent = ''; this.$('shell-hint').textContent = '';
    this.$('shell-label').hidden = true; this.$('copy-shell').hidden = true;
    this.$('message').disabled = false; this.$('stop').hidden = true; this.$('stop-now').hidden = true;
    this.$('send').disabled = true; this.$('earlier').hidden = true; this.$('earlier').disabled = false; this.$('latest').hidden = true; this.$('resume').hidden = true;
    this.queueRows = new Map(); this.approvalsSignature = ''; this.$('error').textContent = ''; this.$('message').value = '';
    this.$('interrupt').checked = false; this.$('interrupt').disabled = true;
    try { this.pending = id ? JSON.parse(sessionStorage.getItem(this.pendingKey(id)) || 'null') : null; } catch { this.pending = null; }
    try { this.attachments = draft ? draft.attachments : JSON.parse(sessionStorage.getItem(this.pendingKey(id) + '.files') || '[]'); } catch { this.attachments = []; }
    this.renderFiles();
    if (draft) this.pending = draft.pending;
    this.pendingDraftRevision = draft ? draft.pendingDraftRevision : this.draftRevision;
    if (this.pending) { this.$('message').value = this.pending.text; this.$('send').textContent = 'Retry same message'; }
    else this.$('send').textContent = 'Send';
    this.renderRetryRecovery();
    if (draft) { this.$('message').value = draft.text; this.$('interrupt').checked = draft.interrupt; }
    this.resizeComposer(); this.$('empty').hidden = true; this.$('history').hidden = false; this.$('interrupt-label').hidden = true;
    this.controller = new AbortController();
    if (id) this.follow(this.controller);
  }

  disconnectedCallback() { this.disconnect(); }
  resizeComposer() { const input = this.$('message'); input.style.height = '68px'; input.style.height = Math.min(180, Math.max(68, input.scrollHeight)) + 'px'; }
  disconnect() {
    for (const url of this.objectURLs) URL.revokeObjectURL(url);
    this.objectURLs = []; this.generation++; if (this.controller) this.controller.abort(); }
  path(suffix = '') { return '/api/conversations/' + encodeURIComponent(this.id) + suffix; }

  async action(suffix, body) {
    const generation = this.generation, request = this.request, path = this.path(suffix);
    try {
      await request(path, { method: 'POST', body: JSON.stringify(body) });
      if (generation === this.generation) this.$('error').textContent = this.snapshot?.error || '';
    } catch (error) { if (generation === this.generation) this.$('error').textContent = error.message; }
  }

  async lifecycle(action, mode) {
    if (!this.snapshot || this.controlling) return;
    const generation = this.generation, observed = this.snapshot;
    const body = { expected_control: observed.control_token };
    if (action === 'stop') Object.assign(body, { mode, expected_active: this.snapshot.active });
    this.controlling = true; this.renderControls(); this.lifecycleChanged();
    try {
      const result = await this.request(this.path('/' + action), { method: 'POST', body: JSON.stringify(body) });
      if (generation !== this.generation) return;
      // A response must not replace state received through SSE while it was
      // in flight. The stream will also publish this accepted action.
      if (!result.conversation) { this.revoked(); return; }
      if (this.snapshot === observed) this.render(result.conversation);
      this.$('error').textContent = this.snapshot?.error || ''; // Keep native failures received while this request was in flight.
    } catch (error) {
      if (generation !== this.generation) return;
      this.$('error').textContent = error.message;
      if (error.status === 409) {
        const beforeRefresh = this.snapshot;
        try { const snapshot = await this.request(this.path()); if (generation === this.generation && this.snapshot === beforeRefresh) this.render(snapshot); } catch { /* SSE reconnect will refresh */ }
      }
    } finally {
      if (generation === this.generation) { this.controlling = false; this.renderControls(); this.lifecycleChanged(); }
    }
  }

  lifecycleChanged() {
    this.dispatchEvent(new CustomEvent('lifecycle-change', { bubbles: true, composed: true, detail: { id: this.id, snapshot: this.snapshot } }));
  }

  renderControls() {
    const s = this.snapshot;
    this.renderRetryRecovery();
    this.renderFiles();
    this.$('send').disabled = this.sending || this.uploading > 0 || this.failedUploads.length > 0 || !this.can('send') || !s || (!!s.archived && !this.pending);
    this.$('attach').disabled = !this.can('send') || !s || !!s.archived || !!this.pending || this.sending;
    this.$('send').textContent = this.uploading ? 'Uploading…' : this.pending ? (s?.archived ? 'Check delivery' : 'Retry same message') : s?.paused || s?.held ? 'Queue message' : 'Send';
    this.$('message').disabled = !this.can('send') || !!s?.archived;
    this.$('interrupt').disabled = !this.can('interrupt') || !s?.active || !!s.paused || !!s.stopping || !!s.retiring || !!s.interrupting || !!s.archived;
    this.$('interrupt-label').hidden = this.$('interrupt').disabled;
    this.$('send-hint').textContent = s?.archived ? 'Archived. Restore this conversation to send messages.' :
      s?.paused || s?.held ? 'Messages will wait here until the queue is resumed.' :
      s?.active ? 'Your message will run after the current turn.' : 'Messages run in order.';
    if (this.$('interrupt').disabled) this.$('interrupt').checked = false;
    for (const [id, action] of [['stop', 'stop'], ['stop-now', 'stop_now'], ['resume', 'resume']]) {
      const control = s?.controls?.[action];
      this.$(id).hidden = (!this.owner && !control?.allowed) || !!s?.archived || (id === 'resume' ? !(s?.paused || s?.held) : (!!s?.paused && !s?.active) || (id === 'stop' && !s?.active));
      this.$(id).disabled = this.controlling || !control?.allowed;
      this.$(id).title = control?.reason || '';
    }
  }

  pendingKey(cid) { return 'arke.pending.' + (this.viewer ? this.viewer.id + '.' : '') + cid; }
  editDraft() {
    this.draftRevision++;
    try { sessionStorage.setItem(this.pendingKey(this.id) + '.revision', uuid()); } catch { /* memory-only */ }
  }
  can(action) { return this.snapshot?.abilities ? !!this.snapshot.abilities[action] : (action === 'send' || action === 'interrupt' || this.owner); }
  revoked() { this.open({ id: null, request: this.request }); this.dispatchEvent(new CustomEvent('access-revoked', { bubbles: true, composed: true })); }
  clearStoredPending(key, pending) {
    try {
      const stored = JSON.parse(sessionStorage.getItem(key) || 'null');
      if (stored?.request_id === pending.request_id) sessionStorage.removeItem(key);
    } catch { /* memory-only */ }
  }

  renderRetryRecovery() {
    this.$('retry-recovery').hidden = !this.pending || !!this.sending;
    this.$('stop-retrying').disabled = !this.pending || !!this.sending;
  }
  stopRetrying() {
    if (!this.pending || this.sending) return;
    // Only forget the browser's retry receipt; accepted work is unaffected.
    this.clearStoredPending(this.pendingKey(this.id), this.pending);
    this.pending = null;
    this.$('error').textContent = this.snapshot?.error || '';
    this.renderControls();
  }

  renderFiles() {
    this.$('files').replaceChildren();
    for (const file of this.attachments) {
      const row = element('div', file.name + ' · ' + Math.ceil(file.size / 1000) + ' kB ', this.$('files'));
      const remove = element('button', 'Remove', row); remove.type = 'button';
      remove.disabled = !!this.pending || this.sending;
      remove.onclick = () => { this.attachments = this.attachments.filter(item => item.id !== file.id); this.editDraft(); this.renderFiles(); };
    }
    for (const pending of this.failedUploads) {
      const row = element('div', pending.file.name + ' · Upload not confirmed ', this.$('files'));
      const retry = element('button', 'Retry upload', row); retry.type = 'button'; retry.disabled = !!this.uploading;
      retry.onclick = () => this.addFiles([], [pending]);
      const remove = element('button', 'Remove from draft', row); remove.type = 'button'; remove.disabled = !!this.uploading;
      remove.onclick = () => { this.failedUploads = this.failedUploads.filter(item => item !== pending); this.renderControls(); };
    }
    try { sessionStorage.setItem(this.pendingKey(this.id) + '.files' , JSON.stringify(this.attachments)); } catch { /* memory-only */ }
  }

  async addFiles(files, retries = []) {
    if (!this.id || !this.can('send') || this.sending || this.pending || this.uploading) return;
    if (this.attachments.length + files.length + this.failedUploads.length > 10 || files.some(file => file.size > 10000000)) {
      this.$('error').textContent = 'Attach up to 10 files, at most 10 MB each.'; return;
    }
    const generation = this.generation, request = this.request, path = this.path('/files/');
    const batch = retries.length ? retries : files.map(file => ({ file, id: uuid() }));
    this.failedUploads = [...this.failedUploads.filter(item => !retries.includes(item)), ...batch];
    this.uploading++; this.renderControls();
    try {
      for (const pending of batch) {
        const {file, id} = pending;
        const uploaded = await request(path + id + '?name=' + encodeURIComponent(file.name), { method: 'POST', body: file, headers: { 'Content-Type': 'application/octet-stream' } });
        if (generation !== this.generation) return;
        this.failedUploads = this.failedUploads.filter(item => item !== pending);
        this.attachments.push(uploaded); this.editDraft(); this.renderFiles();
      }
      this.$('error').textContent = '';
    } catch (error) {
      if (generation === this.generation) this.$('error').textContent = 'Upload failed: ' + error.message + '. Retry the upload before sending. No message was sent.';
    } finally {
      if (generation === this.generation) { this.uploading--; this.renderControls(); }
    }
  }

  async openFile(file, row, preview = false) {
    const generation = this.generation, request = this.request, path = this.path('/files/' + file.id);
    try {
      const response = await request(path + (preview ? '?preview=1' : ''), { stream: true });
      const blob = await response.blob();
      if (generation !== this.generation || (preview && !row.isConnected)) return;
      const url = URL.createObjectURL(blob); this.objectURLs.push(url);
      if (preview && ['image/png', 'image/jpeg', 'image/webp'].includes(blob.type)) {
        const image = element('img', undefined, row); image.src = url; image.alt = file.name; image.style.cssText = 'display:block;max-width:100%;max-height:360px';
      } else {
        const link = element('a', undefined, this.shadowRoot); link.href = url; link.download = file.name; link.click(); link.remove();
        URL.revokeObjectURL(url); this.objectURLs = this.objectURLs.filter(item => item !== url);
      }
    } catch (error) { if (generation === this.generation) this.$('error').textContent = error.message; }
  }

  renderAttachments(files, row) {
    for (const file of files || []) {
      const line = element('div', undefined, row);
      element('button', file.name + ' · Download', line).onclick = () => this.openFile(file, line);
      if (/\.(png|jpe?g|webp)$/i.test(file.name)) element('button', 'Preview', line).onclick = () => this.openFile(file, line, true);
    }
  }

  async send() {
    if (this.$('send').disabled) return;
    const retrying = !!this.pending;
    if (!this.pending) {
      const text = this.$('message').value;
      if (!text.trim() && !this.attachments.length) return;
      this.pending = { request_id: uuid(), text, interrupt: this.$('interrupt').checked, target: this.snapshot?.active || null, attachments: this.attachments.map(file => file.id) };
      this.pendingDraftRevision = this.draftRevision;
      try { sessionStorage.setItem(this.pendingKey(this.id), JSON.stringify(this.pending)); } catch { /* memory-only */ }
    }
    this.sending = true; this.renderControls();
    const pendingKey = this.pendingKey(this.id), pending = this.pending, generation = this.generation, request = this.request, path = this.path('/messages');
    const draftRevision = this.pendingDraftRevision;
    let storedRevision;
    try { if (this.draftRevision === draftRevision) storedRevision = sessionStorage.getItem(pendingKey + '.revision'); } catch { /* memory-only */ }
    let reconciled = false;
    try {
      await request(path, { method: 'POST', body: JSON.stringify(pending) });
      // Reconcile the captured conversation even after navigation. A newer draft
      // or retry receipt must survive an older send's acknowledgement.
      let unchangedStoredDraft = false;
      try {
        const stored = JSON.parse(sessionStorage.getItem(pendingKey) || 'null');
        unchangedStoredDraft = stored?.request_id === pending.request_id && storedRevision !== undefined && sessionStorage.getItem(pendingKey + '.revision') === storedRevision;
        if (unchangedStoredDraft) sessionStorage.removeItem(pendingKey + '.files');
      } catch { /* memory-only */ }
      this.clearStoredPending(pendingKey, pending);
      if (generation !== this.generation && (this.sending || this.pendingKey(this.id) !== pendingKey || this.pending?.request_id !== pending.request_id)) return;
      reconciled = true;
      this.pending = null;
      if ((generation === this.generation ? this.draftRevision === draftRevision : unchangedStoredDraft) && this.$('message').value === pending.text) { this.$('message').value = ''; this.$('interrupt').checked = false; this.attachments = []; this.renderFiles(); }
      this.resizeComposer();
      this.$('send').textContent = 'Send'; this.$('error').textContent = this.snapshot?.error || '';
    } catch (error) {
      if (generation !== this.generation) return;
      // Rejecting a retry says nothing about whether an earlier attempt committed.
      if (!retrying && error.status && error.status < 500) {
        this.pending = null;
        this.clearStoredPending(pendingKey, pending);
        this.$('send').textContent = 'Send';
      } else this.$('send').textContent = 'Retry same message';
      this.$('error').textContent = error.message + (this.pending ? '\nDelivery is uncertain. Retry sends the same message with the same ID.' : '');
    } finally { if (generation === this.generation || reconciled) { this.sending = false; this.renderControls(); } }
  }

  async follow(controller) {
    const generation = this.generation, request = this.request, path = this.path('/events');
    while (!controller.signal.aborted && generation === this.generation) {
      try {
        const response = await request(path, { signal: controller.signal, stream: true });
        if (controller.signal.aborted || generation !== this.generation) { await response.body.cancel(); return; }
        const reader = response.body.getReader(), decoder = new TextDecoder();
        const stop = () => { reader.cancel().catch(() => {}); };
        controller.signal.addEventListener('abort', stop, { once: true });
        try {
          let buffer = '';
          while (!controller.signal.aborted) {
            const { value, done } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true });
            let end;
            while ((end = buffer.indexOf('\n\n')) >= 0) {
              const frame = buffer.slice(0, end); buffer = buffer.slice(end + 2);
              const data = frame.split('\n').filter(line => line.startsWith('data: ')).map(line => line.slice(6)).join('\n');
              if (!controller.signal.aborted && generation === this.generation) {
                if (frame.split('\n').filter(line => line.startsWith('event:')).at(-1)?.slice(6).trim() === 'access_revoked') { this.revoked(); return; }
                if (data) this.render(JSON.parse(data));
              }
            }
          }
        } finally { controller.signal.removeEventListener('abort', stop); await reader.cancel().catch(() => {}); reader.releaseLock(); }
      } catch (error) {
        if (controller.signal.aborted || generation !== this.generation) return;
        this.$('status').textContent = 'Disconnected. Reconnecting does not restart work.';
        if (error.status === 401 || error.status === 403) { if (this.viewer) this.revoked(); else this.$('error').textContent = error.message; return; }
      }
      if (!controller.signal.aborted) await new Promise(resolve => {
        const finish = () => { clearTimeout(timer); controller.signal.removeEventListener('abort', finish); resolve(); };
        const timer = setTimeout(finish, 2000);
        controller.signal.addEventListener('abort', finish, { once: true });
      });
    }
  }

  render(snapshot) {
    const previous = this.snapshot;
    this.snapshot = { ...snapshot, history: this.snapshot?.history || [] };
    this.$('name').textContent = snapshot.name;
    const execution = snapshot.runner === 'container' ? 'Container' : snapshot.runner === 'local' ? 'Host' : '';
    this.$('cwd').textContent = [snapshot.harness, execution, snapshot.cwd].filter(Boolean).join(' · ');
    this.$('cwd').title = `Workspace: ${snapshot.cwd}. Agents in this workspace share files.`;
    this.$('execution').hidden = !execution;
    this.$('execution-description').textContent = snapshot.runner === 'container' ? 'Edits and commits affect the real checkout. This container also has a dedicated agent home and network access. Host Git credentials are not provided; credentials already in the mounted directories remain accessible. Push is not blocked.' : 'This agent runs on the Arke host, with the native agent’s permissions. Edits and commits affect the real checkout.';
    const shellAllowed = snapshot.abilities?.shell ?? this.owner;
    const shell = shellAllowed ? snapshot.shell_command || '' : '';
    if (shell !== this.$('shell-command').value) this.$('shell-feedback').textContent = '';
    this.$('shell-command').value = shell;
    this.$('shell-label').hidden = !shell; this.$('copy-shell').hidden = !shell;
    this.$('shell-hint').textContent = snapshot.runner === 'container' && shellAllowed ? (shell ? 'Run this command on the Arke server with Docker access. The shell shares files with the agent. Stopping the agent removes its container and ends the shell.' : 'No shell is currently available. The container starts with the first turn, stays available while idle, and is removed when execution stops.') : '';
    this.$('status').textContent = snapshot.archived ? 'Archived · history is read-only' :
      snapshot.stopping ? 'Cleaning up execution; queue paused' :
      snapshot.state === 'interrupting' ? 'Interrupting current turn; queue paused' :
      snapshot.retiring ? 'Finishing current turn; queue paused' :
      snapshot.paused ? 'Paused · resume when you’re ready' :
      snapshot.state === 'idle' ? 'Ready for your next message' : snapshot.state === 'running' ? 'Working on your request' : snapshot.state;
    if (snapshot.synchronizing) this.$('status').textContent += ' · bus synchronization pending';
    if (snapshot.approvals.length && !snapshot.stopping && snapshot.state !== 'interrupting') this.$('status').textContent += ' · awaiting approval';
    this.$('status').dataset.state = snapshot.approvals.length ? 'approval' : snapshot.paused ? 'paused' : snapshot.state;
    if (snapshot.error) this.$('error').textContent = snapshot.error;
    else if (previous?.error && this.$('error').textContent === previous.error) this.$('error').textContent = '';
    this.renderControls();
    if (!previous || previous.control_token !== snapshot.control_token || previous.archived !== snapshot.archived || previous.stopping !== snapshot.stopping || previous.active !== snapshot.active || JSON.stringify(previous.controls) !== JSON.stringify(snapshot.controls) || JSON.stringify(previous.permissions) !== JSON.stringify(snapshot.permissions)) {
      this.lifecycleChanged();
    }
    this.$('preview').textContent = snapshot.preview;
    if (snapshot.history) {
      this.updateHistory(snapshot);
      this.snapshot.history = [...this.tail.values()].sort((a,b) => a.seq - b.seq);
    }
    this.$('empty').hidden = !!this.history.size || !!snapshot.preview || !!snapshot.active;
    this.$('history').hidden = !this.history.size && !snapshot.active;
    const queueIds = new Set(snapshot.queue.map(item => item.id));
    for (const [id, { box }] of this.queueRows) {
      if (!queueIds.has(id)) { box.remove(); this.queueRows.delete(id); }
    }
    for (const item of snapshot.queue) {
      const signature = JSON.stringify([item, this.can('queue')]);
      const existing = this.queueRows.get(item.id);
      if (existing?.signature === signature) { this.$('queue').append(existing.box); continue; }
      existing?.box.remove();
      const box = element('div', undefined, this.$('queue')); box.className = 'pending';
      this.queueRows.set(item.id, { signature, box });
      const label = { queued: 'Queued message', held: 'Waiting message', uncertain: 'Delivery uncertain' }[item.status] || item.status;
      element('b', label + ' · ' + originLabel(item.origin, item.actor, this.viewer), box);
      element('p', item.text, box);
      this.renderAttachments(item.attachments, box);
      if (this.can('queue') && ['queued', 'held'].includes(item.status)) {
        element('button', 'Discard', box).onclick = () => this.action('/requests/' + encodeURIComponent(item.id) + '/discard', {});
      } else if (this.can('queue') && item.status === 'uncertain') {
        element('p', 'Inspect the native conversation before resolving this request. It will not be replayed.', box);
        element('button', 'I checked its outcome', box).onclick = () => this.action('/requests/' + encodeURIComponent(item.id) + '/resolve', {});
      }
    }
    const signature = JSON.stringify([snapshot.approvals, this.can('approve'), snapshot.stopping, snapshot.state === 'interrupting']);
    if (signature !== this.approvalsSignature) {
      this.approvalsSignature = signature; this.$('approvals').replaceChildren();
      for (const approval of snapshot.approvals) this.renderApproval(approval);
    }
  }

  trimHistory(history, keepLatest = true) {
    const items = [...history.values()].sort((a,b) => keepLatest ? b.seq - a.seq : a.seq - b.seq);
    let bytes = 0, removed = false;
    for (const [index, item] of items.entries()) {
      bytes += new TextEncoder().encode(JSON.stringify(item)).length;
      if (index >= HISTORY_ROWS || bytes > HISTORY_BYTES) { history.delete(item.seq); removed = true; }
    }
    return removed;
  }

  updateHistory(snapshot) {
    // Missing history means a state/preview-only update. Append frames carry
    // new immutable records; reconnects and skipped windows replace the tail.
    const reset = !this.snapshotHistorySeen || snapshot.history_mode === 'replace' ||
      (!snapshot.history_mode && snapshot.history.length && !snapshot.history.some(item => this.tail.has(item.seq)));
    if (reset) { this.tail.clear(); this.tailHasEarlier = snapshot.has_earlier ?? snapshot.history.length >= 100; }
    for (const item of snapshot.history) this.tail.set(item.seq, item);
    if (this.trimHistory(this.tail)) this.tailHasEarlier = true;
    this.snapshotHistorySeen = true;
    if (this.browsing) return;
    if (reset) {
      this.history.clear(); this.historyGeneration++;
      this.hasEarlier = this.tailHasEarlier; this.loadingEarlier = false; this.$('earlier').disabled = false;
    }
    for (const item of snapshot.history) this.history.set(item.seq, item);
    if (this.trimHistory(this.history)) this.hasEarlier = true;
    this.renderHistory();
  }

  latest() {
    this.historyGeneration++; this.browsing = false; this.loadingEarlier = false;
    this.history = new Map(this.tail); this.hasEarlier = this.tailHasEarlier;
    this.$('earlier').disabled = false; this.$('latest').hidden = true;
    this.renderHistory(); this.$('history').scrollTop = this.$('history').scrollHeight;
  }

  async detail(item) {
    const generation = this.generation, detailGeneration = ++this.detailGeneration;
    this.$('detail-text').textContent = 'Loading…'; this.$('detail').showModal();
    try {
      const record = await this.request(this.path('/history/' + item.seq));
      if (generation !== this.generation || detailGeneration !== this.detailGeneration) return;
      this.$('detail-text').textContent = record.kind === 'tool' ? JSON.stringify(record.data.details, null, 2) :
        record.data.text || errorText(record.data.error) || record.data.status || JSON.stringify(record.data, null, 2);
    } catch (error) {
      if (generation === this.generation && detailGeneration === this.detailGeneration) this.$('detail-text').textContent = error.message;
    }
  }

  renderHistory() {
    const container = this.$('history'), bottom = container.scrollHeight - container.scrollTop - container.clientHeight < 60;
    for (const [seq, row] of this.rows) {
      if (!this.history.has(seq)) { row.remove(); this.rows.delete(seq); }
    }
    let previous = null;
    for (const item of [...this.history.values()].sort((a,b) => a.seq - b.seq)) {
      let row = this.rows.get(item.seq);
      if (!row) {
        row = element('article'); row.dataset.kind = item.kind; this.rows.set(item.seq, row);
        element('small', item.kind === 'user' ? originLabel(item.data.origin, item.data.actor, this.viewer) : item.kind === 'message' ? 'Agent' : item.kind === 'completed' && item.data.status === 'completed' ? 'Turn completed' : item.data.status || item.kind, row);
        if (item.deferred) {
          element('button', 'Load full output', row).onclick = () => this.detail(item);
        } else if (item.kind === 'tool') {
          const details = element('details', undefined, row); element('summary', 'Tool activity', details);
          element('pre', JSON.stringify(item.data.details, null, 2), details);
        } else if (item.kind !== 'completed' || item.data.error || item.data.text) element('p', item.data.text || errorText(item.data.error) || item.data.status || '', row);
        this.renderAttachments(item.data.attachments, row);
      }
      const next = previous ? previous.nextSibling : container.firstChild;
      if (row !== next) container.insertBefore(row, next);
      previous = row;
    }
    this.$('earlier').hidden = !this.hasEarlier;
    if (bottom) container.scrollTop = container.scrollHeight;
  }

  async earlier() {
    if (this.loadingEarlier || !this.hasEarlier || !this.history.size) return;
    const generation = this.generation, historyGeneration = this.historyGeneration;
    const request = this.request, before = Math.min(...this.history.keys()), path = this.path('/history?before=' + before);
    const current = () => generation === this.generation && historyGeneration === this.historyGeneration;
    this.loadingEarlier = true; this.$('earlier').disabled = true;
    this.browsing = true; this.$('latest').hidden = false;
    try {
      const result = await request(path);
      if (!current()) return;
      for (const item of result.history) this.history.set(item.seq, item);
      this.trimHistory(this.history, false);
      this.hasEarlier = result.has_earlier ?? result.history.length >= 100;
      this.renderHistory();
    } catch (error) { if (current()) this.$('error').textContent = error.message; }
    finally { if (current()) { this.loadingEarlier = false; this.$('earlier').disabled = false; } }
  }

  renderApproval(approval) {
    const box = element('div', undefined, this.$('approvals')); box.className = 'pending';
    element('b', approval.kind === 'input' ? 'Agent has a question' : 'Permission requested', box);
    if (!this.can('approve')) { element('p', this.viewer ? 'Waiting for an operator.' : 'Waiting for the owner.', box); return; }
    if (this.snapshot.stopping || this.snapshot.state === 'interrupting') { element('p', 'Execution is stopping.', box); return; }
    if (approval.kind === 'input') {
      const form = element('form', undefined, box), fields = [];
      for (const question of approval.details.questions || []) {
        const label = element('label', question.question || question.header, form);
        if (question.options?.length) element('small', question.options.map(o => o.label).join(' / '), label);
        const input = element('input', undefined, label); input.required = true;
        fields.push([question.id || question.question, input]);
      }
      element('button', 'Answer', form);
      form.onsubmit = e => { e.preventDefault(); this.action('/approvals/' + approval.id, { answers: Object.fromEntries(fields.map(([id,input]) => [id,input.value])) }); };
    } else {
      const command = approval.details.command;
      if (typeof command === 'string') element('pre', command, box);
      const tool = approval.details._meta?.tool_name || approval.details.tool_name || approval.details.toolName;
      if (tool) element('p', [approval.details.serverName, tool].filter(Boolean).join(' · '), box);
      const details = element('details', undefined, box);
      details.open = typeof command !== 'string' && !tool;
      element('summary', 'Request details', details);
      element('pre', JSON.stringify(approval.details, null, 2), details);
      const actions = element('div', undefined, box); actions.className = 'actions';
      for (const [label, allow] of [['Allow once', true], ['Deny', false]]) {
        element('button', label, actions).onclick = () => this.action('/approvals/' + approval.id, { allow });
      }
    }
  }
}
customElements.define('arke-chat', ArkeChat);
