// Project chat uses the same bus history as the dashboard. It never registers a person as an agent.
class ArkeProjects extends HTMLElement {
  constructor() {
    super(); this.generation = 0; this.draftRevision = 0;
    this.attachShadow({ mode: 'open' }).innerHTML = `
      <style>
        :host { display:block; min-width:0; height:100%; font:inherit; color:inherit; }
        :host([hidden]) { display:none; }
        section { display:flex; flex-direction:column; height:100%; min-height:400px; padding:24px; box-sizing:border-box; gap:16px; }
        header { display:flex; align-items:center; gap:16px; flex-wrap:wrap; } h2,p { margin:0; }
        select,textarea,button { font:inherit; color:inherit; background:var(--surface,Canvas); border:1px solid #8886; border-radius:8px; padding:10px; }
        button { cursor:pointer; } button:disabled { opacity:.5; cursor:default; }
        #feed { flex:1; overflow:auto; min-height:180px; max-height:60vh; }
        article { margin:16px 0; } article p { white-space:pre-wrap; overflow-wrap:anywhere; margin:6px 0; line-height:1.5; }
        time,small { opacity:.7; font-size:12px; } form { display:flex; align-items:end; gap:12px; } textarea { resize:vertical; flex:1; min-width:0; min-height:70px; }
        [hidden] { display:none !important; } #error { white-space:pre-wrap; }
        #retry-recovery { display:flex; align-items:center; flex-wrap:wrap; gap:8px 12px; font-size:12px; }
        #retry-recovery span { flex:1 1 240px; }
      </style>
      <section><header><h2>Project chats</h2><label>Room <select id="room"></select></label></header>
        <small>Messages stay in the project. Agents receive posts only if they join and subscribe.</small>
        <small id="notification-topic" hidden></small>
        <button id="earlier" hidden>Earlier messages</button><button id="latest" hidden>Back to latest</button><div id="feed" role="log" aria-live="polite"></div>
        <p id="error" role="alert"></p><form><textarea id="text" aria-label="Message" placeholder="Message the room" required maxlength="100000"></textarea><button id="send">Send</button></form>
        <div id="retry-recovery" hidden><span>This message may already have been accepted. Stopping retries does not cancel it. Check the conversation before sending it again.</span><button id="stop-retrying" type="button">Stop retrying</button></div>
      </section>`;
    this.$('room').onchange = () => { this.switchRoom(); };
    this.$('earlier').onclick = () => this.readEarlier();
    this.$('latest').onclick = () => this.latest();
    this.$('stop-retrying').onclick = () => this.stopRetrying();
    this.$('text').oninput = () => { this.draftRevision++; };
    this.shadowRoot.querySelector('form').onsubmit = e => { e.preventDefault(); this.send(); };
  }
  $(id) { return this.shadowRoot.getElementById(id); }
  disconnectedCallback() { this.generation++; this.invalidateHistory(); }
  invalidateHistory() {
    this.historyEpoch = (this.historyEpoch || 0) + 1;
    clearTimeout(this.timer); this.polling = null; this.refresh = false;
    this.$('earlier').disabled = false;
  }
  controls() {
    this.$('text').disabled = !this.canSend || !this.project;
    this.$('send').disabled = !this.canSend || !this.project || this.sending;
    this.$('retry-recovery').hidden = !this.pending || !!this.sending;
    this.$('stop-retrying').disabled = !this.pending || !!this.sending;
  }
  async open({ request, enabled, user = null, canSend = false }) {
    if (enabled && this.enabled && user?.id === this.user?.id && request === this.request) {
      this.user = user; this.canSend = canSend; this.controls(); return;
    }
    this.generation++; this.invalidateHistory(); this.request = request; this.user = user; this.canSend = canSend; this.enabled = enabled;
    this.messages = new Map(); this.pending = null; this.project = null; this.browsing = false; this.sending = false; this.cursor = null;
    this.$('latest').hidden = true; this.$('earlier').hidden = true;
    this.$('feed').replaceChildren(); this.$('text').value = ''; this.$('error').textContent = ''; this.$('room').replaceChildren();
    this.$('notification-topic').textContent = ''; this.$('notification-topic').hidden = true;
    this.$('send').textContent = 'Send'; this.controls();
    if (!enabled) return;
    const generation = this.generation;
    try {
      const result = await request('/api/projects');
      if (generation !== this.generation) return;
      this.canSend = result.can_send; this.projects = result.projects;
      this.$('room').replaceChildren(...result.projects.map(p => new Option(p.path, p.path)));
      if (result.projects.some(p => p.path === '/humans')) this.$('room').value = '/humans';
      this.switchRoom();
    } catch (error) { if (generation === this.generation) this.error(error); }
  }
  storageKey() { return 'arke.project.pending.' + (this.user?.id || 'legacy') + '.' + this.project; }
  clearStoredPending(key, pending) {
    try {
      if (JSON.parse(sessionStorage.getItem(key) || 'null')?.request_id === pending.request_id) sessionStorage.removeItem(key);
    } catch { /* memory only */ }
  }
  stopRetrying() {
    if (!this.pending || this.sending) return;
    // Only forget the browser's retry receipt; accepted work is unaffected.
    this.clearStoredPending(this.storageKey(), this.pending);
    this.pending = null; this.$('send').textContent = 'Send'; this.$('error').textContent = '';
    this.controls();
  }
  switchRoom() {
    this.generation++; this.invalidateHistory(); this.project = this.$('room').value;
    const topic = this.projects?.find(p => p.path === this.project)?.ntfy_topic;
    this.$('notification-topic').textContent = topic ? 'ntfy topic: ' + topic : '';
    this.$('notification-topic').hidden = !topic;
    this.messages = new Map(); this.cursor = null; this.browsing = false; this.sending = false;
    this.$('latest').hidden = true; this.$('feed').replaceChildren(); this.$('error').textContent = ''; this.$('earlier').hidden = true;
    try { this.pending = JSON.parse(sessionStorage.getItem(this.storageKey()) || 'null'); } catch { this.pending = null; }
    this.pendingDraftRevision = this.draftRevision;
    this.$('text').value = this.pending?.text || '';
    this.$('send').textContent = this.pending ? 'Retry same message' : 'Send';
    this.controls();
    if (this.project) this.pollSoon();
  }
  latest() {
    this.invalidateHistory(); this.browsing = false; this.messages.clear(); this.cursor = null;
    this.$('feed').replaceChildren(); this.$('latest').hidden = true; this.$('earlier').hidden = true;
    this.pollSoon();
  }
  error(error, reading = true) {
    this.$('error').textContent = error.message;
    if (error.status === 401 || (reading && error.status === 403)) {
      this.open({ request: this.request, enabled: false });
      this.dispatchEvent(new CustomEvent('access-revoked', { bubbles: true, composed: true }));
    }
  }
  render(messages, older = false) {
    const feed = this.$('feed'), height = feed.scrollHeight, top = feed.scrollTop;
    const atEnd = height - feed.clientHeight - top < 60;
    for (const message of messages) this.messages.set(message.id, message);
    const sorted = [...this.messages.values()].sort((a,b) => a.id-b.id);
    const ordered = older ? sorted : sorted.reverse(), keep = [];
    let bytes = 0;
    // Bound both records and payload retained by an unattended tab.
    for (const message of ordered) {
      const size = new TextEncoder().encode(JSON.stringify(message)).length;
      if (keep.length && (keep.length >= 300 || bytes + size > 1024 * 1024)) break;
      keep.push(message); bytes += size;
    }
    if (!older) keep.reverse();
    this.messages = new Map(keep.map(m => [m.id, m]));
    feed.replaceChildren(...keep.map(m => {
      const article = document.createElement('article'), author = document.createElement('strong'), text = document.createElement('p'), time = document.createElement('time');
      author.textContent = m.author ? (m.author.id === this.user?.id ? 'You' : m.author.name) : m.from === 'human' ? 'Legacy human' : m.from;
      text.textContent = m.text; time.textContent = new Date(m.ts * 1000).toLocaleString();
      article.append(author, text, time);
      for (const file of m.attachments || []) {
        const button = document.createElement('button'); button.textContent = file.name + ' · Download'; article.append(button);
        button.onclick = async () => {
          const generation = this.generation, request = this.request, project = this.project;
          try {
            const response = await request('/api/project-files/' + file.id + '?project=' + encodeURIComponent(project), { stream: true });
            const blob = await response.blob();
            if (generation !== this.generation) return;
            const url = URL.createObjectURL(blob), link = document.createElement('a');
            link.href = url; link.download = file.name; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
          } catch (error) { if (generation === this.generation) this.error(error, false); }
        };
      }
      return article;
    }));
    if (older) feed.scrollTop = Math.max(0, top + feed.scrollHeight - height);
    else if (atEnd) feed.scrollTop = feed.scrollHeight;
    return keep.length < sorted.length;
  }
  pollSoon() {
    clearTimeout(this.timer);
    if (this.polling) { this.refresh = true; return; }
    this.timer = setTimeout(() => this.poll(), 0);
  }
  async poll() {
    if (this.polling || !this.enabled || !this.project) return;
    const generation = this.generation, epoch = this.historyEpoch, token = {};
    this.polling = token; this.refresh = false;
    let more = false;
    try {
      // Browsing old history still checks access, without downloading the latest page repeatedly.
      const url = this.browsing ? '/api/projects' : '/api/project-messages?project=' + encodeURIComponent(this.project) + (this.cursor === null ? '' : '&since=' + this.cursor);
      const result = await this.request(url);
      if (generation !== this.generation || epoch !== this.historyEpoch) return;
      this.canSend = result.can_send; this.controls();
      if (!this.browsing) {
        if (this.cursor === null) this.$('earlier').hidden = !result.has_earlier;
        if (result.messages.length && this.render(result.messages)) this.$('earlier').hidden = false;
        this.cursor = result.cursor; more = result.has_more;
      }
    } catch (error) { if (generation === this.generation && epoch === this.historyEpoch) this.error(error); }
    finally {
      if (this.polling === token) {
        this.polling = null;
        this.timer = setTimeout(() => this.poll(), this.refresh || more ? 0 : 2000);
      }
    }
  }
  async readEarlier() {
    if (this.$('earlier').disabled || !this.messages.size) return;
    this.invalidateHistory();
    const generation = this.generation, epoch = this.historyEpoch, before = Math.min(...this.messages.keys());
    this.browsing = true; this.$('latest').hidden = false; this.$('earlier').disabled = true;
    this.pollSoon();
    try {
      const result = await this.request('/api/project-messages?project=' + encodeURIComponent(this.project) + '&before=' + before);
      if (generation !== this.generation || epoch !== this.historyEpoch) return;
      this.canSend = result.can_send; this.controls();
      this.render(result.messages, true); this.$('earlier').hidden = !result.has_earlier;
    } catch (error) { if (generation === this.generation && epoch === this.historyEpoch) this.error(error); }
    finally { if (generation === this.generation && epoch === this.historyEpoch) this.$('earlier').disabled = false; }
  }
  async send() {
    if (this.$('send').disabled) return;
    const retrying = !!this.pending;
    if (!this.pending) {
      const text = this.$('text').value;
      if (!text.trim()) return;
      this.pending = { project: this.project, text, request_id: Array.from(crypto.getRandomValues(new Uint8Array(16)), x => x.toString(16).padStart(2, '0')).join('') };
      this.pendingDraftRevision = this.draftRevision;
      try { sessionStorage.setItem(this.storageKey(), JSON.stringify(this.pending)); } catch { /* memory only */ }
    }
    const generation = this.generation, key = this.storageKey(), pending = this.pending, request = this.request;
    const draftRevision = this.pendingDraftRevision;
    this.sending = true; this.controls();
    try {
      await request('/api/project-messages', { method: 'POST', body: JSON.stringify(pending) });
      this.clearStoredPending(key, pending);
      if (generation !== this.generation) return;
      this.pending = null; if (this.draftRevision === draftRevision && this.$('text').value === pending.text) this.$('text').value = '';
      this.$('send').textContent = 'Send'; this.$('error').textContent = '';
      if (this.browsing) this.latest(); else this.pollSoon();
    } catch (error) {
      if (generation !== this.generation) return;
      // Rejecting a retry says nothing about whether an earlier attempt committed.
      if (!retrying && error.status && error.status < 500) {
        this.pending = null; this.clearStoredPending(key, pending);
      }
      this.$('send').textContent = this.pending ? 'Retry same message' : 'Send';
      if (error.status === 403) this.canSend = false;
      this.error(error, false);
    } finally { if (generation === this.generation) { this.sending = false; this.controls(); } }
  }
}
customElements.define('arke-projects', ArkeProjects);
