import './chat.js';

const $ = id => document.getElementById(id);
let info, selected, loading = 0, authAttempt = 0;
let request = ArkeAuth.bind();
const chat = document.querySelector('arke-chat');
function closeSidebar() { document.body.removeAttribute('data-sidebar-open'); $('sidebar-toggle').setAttribute('aria-expanded', 'false'); }
function profileDescription() {
  const profile = info?.profiles.find(p => p.id === $('profiles').value);
  $('profile-description').textContent = profile ? `Workspace: ${profile.cwd}. Agents in this workspace share files.` : 'A new conversation in the selected workspace.';
}
function controls(snapshot = chat.snapshot) {
  const owner = info?.role === 'owner';
  $('lifecycle').hidden = !owner;
  $('unlock-owner').hidden = !info || owner;
  $('lock-owner').hidden = !owner;
  for (const action of ['archive', 'restore']) {
    const control = snapshot?.controls?.[action];
    $(action).hidden = !owner || (action === 'archive' ? !!snapshot?.archived : !snapshot?.archived);
    $(action).disabled = !control?.allowed || chat.controlling;
    $(action).title = control?.reason || '';
  }
  const parent = snapshot?.parent_id || info?.conversations.find(c => c.id === selected)?.parent_id;
  $('parent').replaceChildren(); $('parent').hidden = !owner || !parent;
  if (owner && parent) {
    $('parent').append('Created by another agent. ');
    const button = document.createElement('button'); button.textContent = 'Open parent';
    button.onclick = () => load(parent).catch(showError);
    $('parent').append(button);
  }
}
function select(id, reconnect = false) {
  $('select').value = id || '';
  chat.hidden = !id;
  $('no-conversation').hidden = !!id;
  if (id === selected && !reconnect) { controls(); return; }
  const preserveDraft = reconnect && id === selected;
  loading++; // Invalidate list/deep-link reads from the previous selection.
  selected = id;
  history.replaceState(null, '', location.pathname + (id ? '#' + encodeURIComponent(id) : ''));
  chat.open({ id, request, owner: info?.role === 'owner', preserveDraft });
  controls();
}
async function load(preferred, supplied, reconnect = false) {
  const generation = ++loading, reading = request;
  const next = supplied || await reading('/api/conversations' + ($('show-archived').checked ? '?include_archived=true' : '')).catch(error => {
    if (generation === loading) throw error;
    return null;
  });
  if (generation !== loading) return;
  const candidate = preferred || selected || decodeURIComponent(location.hash.slice(1));
  if (candidate && !next.conversations.some(c => c.id === candidate) && next.role === 'owner') {
    try {
      const row = await reading('/api/conversations/' + encodeURIComponent(candidate));
      if (generation !== loading) return;
      next.conversations.push(row);
    } catch (error) { if (generation !== loading) return; if (error.status !== 404) throw error; }
  }
  if (generation !== loading) return;
  info = next;
  $('title').textContent = info.title;
  $('dashboard').hidden = !info.dashboard || info.role !== 'owner';
  $('agents').hidden = !!info.shared && info.role !== 'owner';
  $('sidebar-toggle').hidden = $('agents').hidden;
  $('workspace').style.gridTemplateColumns = $('agents').hidden ? '1fr' : '';
  $('select').replaceChildren(...info.conversations.map(c => new Option(c.name + (c.parent_id ? ' (child)' : '') + (c.archived ? ' (archived)' : ''), c.id)));
  const sharedProfile = info.conversations.find(c => c.id === info.shared)?.profile;
  const profiles = info.profiles.filter(p => p.id !== sharedProfile);
  const previousProfile = $('profiles').value;
  $('profiles').replaceChildren(...profiles.map(p => new Option(`${p.id} · ${p.harness}`, p.id)));
  if (profiles.some(p => p.id === previousProfile)) $('profiles').value = previousProfile;
  profileDescription();
  $('create').hidden = info.role !== 'owner' || !profiles.length;
  $('login').hidden = true; $('workspace').hidden = false; $('lock').hidden = false; $('error').textContent = '';
  select(info.conversations.some(c => c.id === candidate) ? candidate : info.shared || info.conversations[0]?.id, reconnect);
  controls();
}
function showError(error) { $('error').textContent = error.message; }
function cancelOwner() {
  authAttempt++; $('owner-login').hidden = true; $('owner-key').value = ''; $('owner-error').textContent = '';
  $('owner-login').querySelector('button').disabled = false;
}
function clearView() {
  loading++; selected = undefined; info = undefined;
  chat.open({ id: null, request }); chat.hidden = true;
  $('workspace').hidden = true; $('login').hidden = false; $('lock').hidden = true;
  $('sidebar-toggle').hidden = true; closeSidebar();
  $('dashboard').hidden = true; $('select').replaceChildren(); $('profiles').replaceChildren();
  $('profile-description').textContent = ''; $('create').reset();
  $('show-archived').checked = false; $('key').value = ''; $('error').textContent = '';
  $('login').querySelector('button').disabled = false;
  history.replaceState(null, '', location.pathname); controls();
}
async function authenticate(candidate, ownerOnly = false) {
  const attempt = ++authAttempt, reading = ArkeAuth.bind(candidate);
  try {
    const next = await reading('/api/conversations');
    if (attempt !== authAttempt) return;
    if (ownerOnly && next.role !== 'owner') throw new Error('Owner key required.');
    if (!['owner', 'chat'].includes(next.role)) throw new Error('Conversation access required.');
    ArkeAuth.use(candidate, next.role); request = reading;
    $('key').value = ''; $('owner-key').value = ''; $('owner-login').hidden = true;
    await load(undefined, next, true);
  } catch (error) {
    if (attempt === authAttempt) $(ownerOnly ? 'owner-error' : 'error').textContent = error.message;
  } finally {
    if (attempt === authAttempt) $(ownerOnly ? 'owner-login' : 'login').querySelector('button').disabled = false;
  }
}
chat.addEventListener('lifecycle-change', event => {
  if (event.detail.id !== selected) return;
  const snapshot = event.detail.snapshot;
  controls(snapshot);
  const old = info?.conversations.find(c => c.id === selected);
  if (old && old.archived !== snapshot.archived) {
    Object.assign(old, snapshot);
    load().catch(showError);
  }
});
$('show-archived').onchange = () => load().catch(showError);
$('refresh-agents').onclick = () => load().catch(showError);
for (const action of ['archive', 'restore']) $(action).onclick = async () => {
  $(action).disabled = true;
  await chat.lifecycle(action);
  controls();
};
$('login').onsubmit = e => {
  e.preventDefault(); $('login').querySelector('button').disabled = true;
  authenticate($('key').value);
};
$('unlock-owner').onclick = () => {
  cancelOwner(); $('owner-login').hidden = false; $('owner-key').focus();
};
$('owner-login').onsubmit = e => {
  e.preventDefault(); $('owner-login').querySelector('button').disabled = true; $('owner-error').textContent = '';
  authenticate($('owner-key').value, true);
};
$('cancel-owner').onclick = cancelOwner;
$('lock-owner').onclick = () => {
  cancelOwner(); loading++;
  const shared = info?.shared, sameConversation = shared && selected === shared;
  const fallback = ArkeAuth.lockOwner(); request = ArkeAuth.bind();
  if (!fallback) { clearView(); return; }
  $('show-archived').checked = false;
  // Remove private data immediately, even if the fallback credential was revoked.
  if (!sameConversation) clearView();
  else {
    info = { ...info, role: 'chat', profiles: [], conversations: info.conversations.filter(c => c.id === shared) };
    $('agents').hidden = true; $('dashboard').hidden = true; $('create').hidden = true;
    $('sidebar-toggle').hidden = true; closeSidebar();
    $('select').replaceChildren(); $('profiles').replaceChildren();
    $('profile-description').textContent = ''; $('create').reset();
    select(shared, true); controls();
  }
  load(shared).catch(showError);
};
$('lock').onclick = () => { cancelOwner(); ArkeAuth.clear(); request = ArkeAuth.bind(); clearView(); };
$('select').onchange = () => { select($('select').value); closeSidebar(); };
$('profiles').onchange = profileDescription;
$('sidebar-toggle').onclick = () => {
  const open = document.body.toggleAttribute('data-sidebar-open');
  $('sidebar-toggle').setAttribute('aria-expanded', String(open));
};
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && document.body.hasAttribute('data-sidebar-open')) { closeSidebar(); $('sidebar-toggle').focus(); }
});
document.addEventListener('pointerdown', e => {
  if (!e.composedPath().includes($('agents')) && !e.composedPath().includes($('sidebar-toggle'))) closeSidebar();
});
$('create').onsubmit = async e => {
  e.preventDefault(); const form = new FormData(e.target), button = e.target.querySelector('button'); button.disabled = true;
  const generation = loading, creating = request;
  try {
    const result = await creating('/api/conversations', { method: 'POST', body: JSON.stringify(Object.fromEntries(form)) });
    if (generation === loading) { await load(result.id); e.target.reset(); profileDescription(); closeSidebar(); }
  } catch (error) { if (generation === loading) showError(error); }
  finally { button.disabled = false; }
};
if (ArkeAuth.key()) authenticate(ArkeAuth.key());
