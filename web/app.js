import './chat.js';
import './projects.js';

const $ = id => document.getElementById(id);
let info, selected, loading = 0, authAttempt = 0;
let request = ArkeAuth.bind();
const chat = document.querySelector('arke-chat');
const room = document.querySelector('arke-projects');
const can = node => info?.role === 'owner' || !!info?.permissions?.[node];
function closeSidebar() { document.body.removeAttribute('data-sidebar-open'); $('sidebar-toggle').setAttribute('aria-expanded', 'false'); }
const executionName = runner => runner === 'container' ? 'Container' : runner === 'local' ? 'Host' : 'Execution';
function workspacePeers(cwd, excluding) {
  return (info?.conversations || []).filter(c => c.id !== excluding && !c.archived && c.cwd === cwd).map(c => c.name);
}
function profileDescription() {
  const profile = info?.profiles.find(p => p.id === $('profiles').value);
  const peers = profile ? workspacePeers(profile.cwd) : [];
  $('profile-description').textContent = profile ? `${executionName(profile.runner)} · Workspace: ${profile.cwd}. Edits and commits affect this checkout directly.${peers.length ? ' Other listed agents sharing it: ' + peers.join(', ') + '. They can work at the same time; coordinate changes.' : ''}` : 'A new conversation in the selected workspace.';
}
function controls(snapshot = chat.snapshot) {
  const owner = info?.role === 'owner', operator = can('arke.agent.archive');
  $('lifecycle').hidden = !operator;
  $('unlock-owner').hidden = !info || owner || info.role === 'user';
  $('lock-owner').hidden = !owner;
  const peers = info && snapshot ? workspacePeers(snapshot.cwd, snapshot.id) : [];
  $('workspace-peers').hidden = !peers.length;
  $('workspace-peers').textContent = peers.length ? 'Other listed agents sharing this checkout: ' + peers.join(', ') + '. Concurrent work is allowed; coordinate edits and Git operations. Refresh agents to update this list.' : '';
  for (const action of ['archive', 'restore']) {
    const control = snapshot?.controls?.[action];
    $(action).hidden = !operator || (action === 'archive' ? !!snapshot?.archived : !snapshot?.archived);
    $(action).disabled = !control?.allowed || chat.controlling;
    $(action).title = control?.reason || '';
  }
  const parent = snapshot?.parent_id || info?.conversations.find(c => c.id === selected)?.parent_id;
  $('parent').replaceChildren(); $('parent').hidden = !parent || !info?.conversations.some(c => c.id === parent);
  if (parent && !$('parent').hidden) {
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
  chat.open({ id, request, owner: info?.role === 'owner', viewer: info?.user, preserveDraft });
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
  let unavailable = false;
  if (candidate && !next.conversations.some(c => c.id === candidate) && (next.role === 'owner' || next.permissions?.['arke.agent.archive'])) {
    try {
      const row = await reading('/api/conversations/' + encodeURIComponent(candidate));
      if (generation !== loading) return;
      next.conversations.push(row);
    } catch (error) {
      if (generation !== loading) return;
      if (error.status !== 403 && error.status !== 404) throw error;
      unavailable = true;
    }
  }
  if (generation !== loading) return;
  const identityChanged = info?.user?.id !== next.user?.id;
  info = next;
  if (identityChanged) { selected = undefined; reconnect = true; }
  $('title').textContent = info.title;
  $('dashboard').hidden = !info.dashboard;
  $('agents').hidden = !!info.shared && info.role !== 'owner';
  $('sidebar-toggle').hidden = $('agents').hidden;
  $('workspace').style.gridTemplateColumns = $('agents').hidden ? '1fr' : '';
  $('select').replaceChildren(...info.conversations.map(c => new Option(c.name + (c.parent_id ? ' (child)' : '') + (c.archived ? ' (archived)' : ''), c.id)));
  const sharedProfile = info.conversations.find(c => c.id === info.shared)?.profile;
  const profiles = info.profiles.filter(p => p.id !== sharedProfile);
  const previousProfile = $('profiles').value;
  $('profiles').replaceChildren(...profiles.map(p => new Option(`${p.id} · ${p.harness} · ${executionName(p.runner)}`, p.id)));
  if (profiles.some(p => p.id === previousProfile)) $('profiles').value = previousProfile;
  profileDescription();
  $('create').hidden = !can('arke.agent.create') || !profiles.length;
  $('identity').textContent = info.user ? 'Signed in as ' + info.user.name : '';
  $('project-toggle').hidden = !info.projects;
  if (!info.projects) clearProjects();
  else if (!room.hidden) room.open({ request, enabled: true, user: info.user, canSend: can('arke.project.send') });
  $('login').hidden = true; $('workspace').hidden = false; $('lock').hidden = false; $('error').textContent = unavailable ? 'Conversation unavailable.' : '';
  select(info.conversations.some(c => c.id === candidate) ? candidate : info.shared || info.conversations[0]?.id, reconnect);
  if (!room.hidden) { chat.hidden = true; $('no-conversation').hidden = true; }
  controls();
}
function showError(error) { $('error').textContent = error.message; }
function cancelOwner() {
  authAttempt++; $('owner-login').hidden = true; $('owner-key').value = ''; $('owner-error').textContent = '';
  $('owner-login').querySelector('button').disabled = false;
}
function clearProjects() {
  room.open({ request, enabled: false }); room.hidden = true; $('project-toggle').hidden = true;
}
function clearView() {
  loading++; selected = undefined; info = undefined;
  chat.open({ id: null, request }); chat.hidden = true;
  clearProjects(); $('identity').textContent = '';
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
    if (!['owner', 'chat', 'user'].includes(next.role)) throw new Error('Conversation access required.');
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
  if (info?.role === 'user' && snapshot.permissions && JSON.stringify(info.permissions) !== JSON.stringify(snapshot.permissions)) {
    info.permissions = snapshot.permissions;
    load().catch(showError);
  }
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
  // Retire the owner-bound room transport before any asynchronous fallback read.
  clearProjects();
  if (!fallback) { clearView(); return; }
  $('show-archived').checked = false;
  // Remove private data immediately, even if the fallback credential was revoked.
  if (!sameConversation) clearView();
  else {
    info = { ...info, role: 'chat', projects: false, profiles: [], conversations: info.conversations.filter(c => c.id === shared) };
    $('agents').hidden = true; $('dashboard').hidden = true; $('create').hidden = true;
    $('sidebar-toggle').hidden = true; closeSidebar();
    $('select').replaceChildren(); $('profiles').replaceChildren();
    $('profile-description').textContent = ''; $('create').reset();
    select(shared, true); controls();
  }
  load(shared).catch(showError);
};
$('lock').onclick = () => { cancelOwner(); ArkeAuth.clear(); request = ArkeAuth.bind(); clearView(); };
$('select').onchange = () => { room.hidden = true; room.open({ request, enabled: false }); select($('select').value); closeSidebar(); };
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

chat.addEventListener('access-revoked', () => { cancelOwner(); ArkeAuth.clear(); request = ArkeAuth.bind(); clearView(); $('error').textContent = 'Access changed. Sign in again.'; });
room.addEventListener('access-revoked', () => { cancelOwner(); ArkeAuth.clear(); request = ArkeAuth.bind(); clearView(); $('error').textContent = 'Access changed. Sign in again.'; });
$('project-toggle').onclick = () => {
  if (!info?.projects) return;
  room.hidden = !room.hidden;
  room.open({ request, enabled: !room.hidden, user: info?.user, canSend: can('arke.project.send') });
  chat.hidden = !room.hidden || !selected;
  $('no-conversation').hidden = !room.hidden || !!selected;
  closeSidebar();
};
