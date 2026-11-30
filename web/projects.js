// Project chat uses the same bus history as the dashboard. It never registers a person as an agent.
class ArkeProjects extends HTMLElement {
  constructor() {
    super(); this.generation = 0;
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
      </style>
      <section><header><h2>Project chats</h2><label>Room <select id="room"></select></label></header>
        <small>Messages stay in the project. Agents receive posts only if they join and subscribe.</small>
        <button id="earlier" hidden>Earlier messages</button><button id="latest" hidden>Back to latest</button><div id="feed" role="log" aria-live="polite"></div>
        <p id="error" role="alert"></p><form><textarea id="text" aria-label="Message" placeholder="Message the room" required maxlength="100000"></textarea><button id="send">Send</button></form>
      </section>`;
    this.$('room').onchange = () => { this.switchRoom(); };
    this.$('earlier').onclick = () => this.readEarlier();
    this.$('latest').onclick = () => { this.browsing = false; this.messages.clear(); this.$('latest').hidden = true; clearTimeout(this.timer); this.poll(); };
    this.shadowRoot.querySelector('form').onsubmit = e => { e.preventDefault(); this.send(); };
  }
  $(id) { return this.shadowRoot.getElementById(id); }
  disconnectedCallback() { this.generation++; clearTimeout(this.timer); }
  async open({ request, enabled, user = null, canSend = false }) {
    this.generation++; clearTimeout(this.timer); this.request = request; this.user = user; this.canSend = canSend;
    this.messages = new Map(); this.pending = null; this.project = null; this.browsing = false; this.$('latest').hidden = true;
    this.$('feed').replaceChildren(); this.$('text').value = ''; this.$('error').textContent = ''; this.$('room').replaceChildren();
    this.$('text').disabled = !canSend; this.$('send').disabled = !canSend; this.$('send').textContent = 'Send'; this.$('earlier').hidden = true;
    if (!enabled) return;
    const generation = this.generation;
    try {
      const result = await request('/api/projects');
      if (generation !== this.generation) return;
      this.$('room').replaceChildren(...result.projects.map(p => new Option(p.path, p.path)));
      if (result.projects.some(p => p.path === '/humans')) this.$('room').value = '/humans';
      this.switchRoom();
    } catch (error) { if (generation === this.generation) this.error(error); }
  }
  storageKey() { return 'arke.project.pending.' + (this.user?.id || 'legacy') + '.' + this.project; }
  switchRoom() {
    this.generation++; clearTimeout(this.timer); this.project = this.$('room').value;
    this.messages = new Map(); this.browsing = false; this.$('latest').hidden = true; this.$('feed').replaceChildren(); this.$('error').textContent = ''; this.$('earlier').hidden = true;
    try { this.pending = JSON.parse(sessionStorage.getItem(this.storageKey()) || 'null'); } catch { this.pending = null; }
    this.$('text').value = this.pending?.text || '';
    this.$('send').textContent = this.pending ? 'Retry same message' : 'Send';
    this.$('send').disabled = !this.canSend || !this.project;
    if (this.project) this.poll();
  }
  error(error) {
    this.$('error').textContent = error.message;
    if (error.status === 401 || error.status === 403) {
      this.open({ request: this.request, enabled: false });
      this.dispatchEvent(new CustomEvent('access-revoked', { bubbles: true, composed: true }));
    }
  }
  render(messages, older = false) {
    const feed = this.$('feed'), atEnd = feed.scrollHeight - feed.clientHeight - feed.scrollTop < 60;
    for (const message of messages) this.messages.set(message.id, message);
    // Bound memory and DOM on an unattended tab. Older history remains pageable.
    const sorted = [...this.messages.values()].sort((a,b) => a.id-b.id);
    const keep = older ? sorted.slice(0, 300) : sorted.slice(-300);
    this.messages = new Map(keep.map(m => [m.id, m]));
    feed.replaceChildren(...keep.map(m => {
      const article = document.createElement('article'), author = document.createElement('strong'), text = document.createElement('p'), time = document.createElement('time');
      author.textContent = m.author ? (m.author.id === this.user?.id ? 'You' : m.author.name) : m.from === 'human' ? 'Legacy human' : m.from;
      text.textContent = m.text; time.textContent = new Date(m.ts * 1000).toLocaleString();
      article.append(author, text, time); return article;
    }));
    if (atEnd && !older) feed.scrollTop = feed.scrollHeight;
  }
  async poll() {
    const generation = this.generation;
    try {
      const result = await this.request('/api/project-messages?project=' + encodeURIComponent(this.project));
      if (generation !== this.generation) return;
      if (!this.browsing) {
        if (result.messages.some(m => !this.messages.has(m.id))) this.render(result.messages);
        this.$('earlier').hidden = !this.messages.size || result.messages.length < 100;
      }
    } catch (error) { if (generation === this.generation) this.error(error); }
    if (generation === this.generation) this.timer = setTimeout(() => this.poll(), 2000);
  }
  async readEarlier() {
    const generation = this.generation, before = Math.min(...this.messages.keys());
    this.browsing = true; this.$('latest').hidden = false; this.$('earlier').disabled = true;
    try {
      const result = await this.request('/api/project-messages?project=' + encodeURIComponent(this.project) + '&before=' + before);
      if (generation !== this.generation) return;
      this.render(result.messages, true); this.$('earlier').hidden = result.messages.length < 100;
    } catch (error) { if (generation === this.generation) this.error(error); }
    finally { if (generation === this.generation) this.$('earlier').disabled = false; }
  }
  async send() {
    if (this.$('send').disabled) return;
    if (!this.pending) {
      const text = this.$('text').value;
      if (!text.trim()) return;
      this.pending = { project: this.project, text, request_id: Array.from(crypto.getRandomValues(new Uint8Array(16)), x => x.toString(16).padStart(2, '0')).join('') };
      try { sessionStorage.setItem(this.storageKey(), JSON.stringify(this.pending)); } catch { /* memory only */ }
    }
    const generation = this.generation, key = this.storageKey(), pending = this.pending, request = this.request;
    this.$('send').disabled = true;
    try {
      await request('/api/project-messages', { method: 'POST', body: JSON.stringify(pending) });
      try { if (JSON.parse(sessionStorage.getItem(key) || 'null')?.request_id === pending.request_id) sessionStorage.removeItem(key); } catch { /* memory only */ }
      if (generation !== this.generation) return;
      this.pending = null; this.browsing = false; this.$('latest').hidden = true; if (this.$('text').value === pending.text) this.$('text').value = '';
      this.$('send').textContent = 'Send'; this.$('error').textContent = '';
      clearTimeout(this.timer); this.poll();
    } catch (error) {
      if (generation !== this.generation) return;
      if (error.status && error.status < 500) {
        this.pending = null; try { sessionStorage.removeItem(key); } catch { /* memory only */ }
      }
      this.$('send').textContent = this.pending ? 'Retry same message' : 'Send';
      this.error(error);
    } finally { if (generation === this.generation) this.$('send').disabled = !this.canSend; }
  }
}
customElements.define('arke-projects', ArkeProjects);
