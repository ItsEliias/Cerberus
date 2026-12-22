// Cerberus — Settings → Sandbox → Sandbox credentials (admin)
//
// Talks to routes/sandbox_credential_routes.py. A stored secret never comes
// back from the server, so editing leaves the secret field empty to keep it.

const API = '/api/sandbox/credentials';
const _el = (id) => document.getElementById(id);

let _bound = false;

function _setMsg(text, isError) {
  const msg = _el('sandbox-cred-msg');
  if (!msg) return;
  msg.textContent = text || '';
  msg.style.color = isError ? 'var(--color-error)' : 'inherit';
}

async function _request(method, url, body) {
  const res = await fetch(url, {
    method,
    credentials: 'same-origin',
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
  return data;
}

export function describeCredential(c) {
  const state = c.enabled ? 'on' : 'off';
  return `${c.host} · ${c.methods.join(', ')} ${c.paths.join(', ')} · ${state}`;
}

export function readForm(get = _el) {
  const split = (id) => get(id).value.split(',').map((v) => v.trim()).filter(Boolean);
  const body = {
    name: get('sandbox-cred-name').value.trim(),
    host: get('sandbox-cred-host').value.trim(),
    auth_type: get('sandbox-cred-auth').value,
    header: get('sandbox-cred-header').value.trim(),
    env_var: get('sandbox-cred-env').value.trim(),
    methods: split('sandbox-cred-methods'),
    paths: split('sandbox-cred-paths'),
    enabled: get('sandbox-cred-enabled').checked,
  };
  // Leave it out when empty so the server keeps the stored one.
  const secret = get('sandbox-cred-secret').value;
  if (secret) body.secret = secret;
  return body;
}

function _fillForm(c) {
  _el('sandbox-cred-name').value = c.name;
  _el('sandbox-cred-host').value = c.host;
  _el('sandbox-cred-auth').value = c.auth_type;
  _el('sandbox-cred-header').value = c.header || '';
  _el('sandbox-cred-env').value = c.env_var || '';
  _el('sandbox-cred-methods').value = c.methods.join(', ');
  _el('sandbox-cred-paths').value = c.paths.join(', ');
  _el('sandbox-cred-enabled').checked = !!c.enabled;
  _el('sandbox-cred-secret').value = '';
  _setMsg('Leave the secret empty to keep the stored one.');
}

function _button(label, className, onClick) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = className;
  btn.textContent = label;
  btn.addEventListener('click', onClick);
  return btn;
}

function _render(credentials) {
  const list = _el('sandbox-cred-list');
  if (!list) return;
  list.textContent = '';
  if (!credentials.length) {
    list.textContent = 'No credentials yet.';
    return;
  }
  for (const c of credentials) {
    const row = document.createElement('div');
    row.className = 'settings-row';
    row.style.cssText = 'align-items:center;gap:8px;padding:6px 0;font-size:12px;';
    const text = document.createElement('div');
    text.style.cssText = 'margin-right:auto;min-width:0;overflow-wrap:anywhere;';
    const name = document.createElement('strong');
    name.textContent = c.name;
    const detail = document.createElement('div');
    detail.style.cssText = 'font-size:11px;color:var(--fg-secondary);';
    detail.textContent = describeCredential(c);
    text.append(name, detail);
    row.append(
      text,
      _button('Edit', 'admin-btn-sm', () => _fillForm(c)),
      _button('Delete', 'admin-btn-delete', () => _remove(c.name)),
    );
    list.append(row);
  }
}

async function _load() {
  try {
    _render((await _request('GET', API)).credentials);
  } catch (e) {
    _setMsg(`Could not load credentials: ${e.message}`, true);
  }
}

async function _save() {
  _setMsg('Saving…');
  try {
    await _request('PUT', API, readForm());
    _el('sandbox-cred-secret').value = '';
    _setMsg('Saved. The next sandbox uses it.');
    await _load();
  } catch (e) {
    _setMsg(`Not saved: ${e.message}`, true);
  }
}

async function _remove(name) {
  if (!window.confirm(`Delete the credential "${name}"? Agent code stops being able to use it.`)) return;
  try {
    await _request('DELETE', `${API}/${encodeURIComponent(name)}`);
    _setMsg('Deleted.');
    await _load();
  } catch (e) {
    _setMsg(`Not deleted: ${e.message}`, true);
  }
}

function _bind() {
  if (_bound) return;
  const nav = document.querySelector('[data-settings-tab="sandbox"]');
  const save = _el('sandbox-cred-save');
  if (!nav || !save) return;
  _bound = true;
  nav.addEventListener('click', _load);
  save.addEventListener('click', _save);
}

if (typeof document !== 'undefined') {
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', _bind);
  else _bind();
}
