// Cerberus — Settings → Add Models → Sandbox agent (admin)
//
// Talks to routes/claude_agent_routes.py: the switch for the Claude
// subscription's agent mode, and a test that starts a sandbox and tries its walls.

const API = '/api/claude-agent';
const _el = (id) => document.getElementById(id);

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

function _setMsg(text, isError) {
  const msg = _el('claude-agent-msg');
  if (!msg) return;
  msg.textContent = text || '';
  msg.style.color = isError ? 'var(--color-error)' : 'inherit';
}

export function describeStatus(s) {
  if (s.other_owner) return 'Another account turned this on. It has to turn it off before you can use it.';
  if (!s.ready) return s.error || 'Claude Code is not ready.';
  const signedIn = `Claude Code ${s.claude_version} is signed in to your subscription.`;
  if (!s.enabled) return `${signedIn} Sandbox agent is off.`;
  return s.running ? `${signedIn} A task is running.` : `${signedIn} Sandbox agent is on.`;
}

function _render(s) {
  _el('claude-agent-status').textContent = describeStatus(s);
  const box = _el('claude-agent-enabled');
  box.checked = !!s.enabled;
  box.disabled = !!s.other_owner;
  _el('claude-agent-save').disabled = !!s.other_owner;
  _el('claude-agent-minutes').value = s.minutes;
}

async function _load() {
  try {
    _render(await _request('GET', API));
  } catch (e) {
    _el('claude-agent-status').textContent = `Could not check: ${e.message}`;
  }
}

async function _save() {
  _setMsg('Saving…');
  try {
    _render(await _request('PUT', API, {
      enabled: _el('claude-agent-enabled').checked,
      minutes: Number(_el('claude-agent-minutes').value),
    }));
    _setMsg('Saved.');
  } catch (e) {
    _setMsg(`Not saved: ${e.message}`, true);
  }
}

async function _check() {
  const btn = _el('claude-agent-check');
  const list = _el('claude-agent-checks');
  btn.disabled = true;
  list.textContent = '';
  _setMsg('Starting a sandbox. This can take a minute…');
  try {
    const result = await _request('POST', `${API}/check`);
    for (const c of result.checks) {
      const row = document.createElement('li');
      row.textContent = `${c.ok ? '✓' : c.ok === null ? '–' : '✗'} ${c.name}${c.detail ? `: ${c.detail}` : ''}`;
      row.style.color = c.ok === false ? 'var(--color-error)' : 'inherit';
      row.style.overflowWrap = 'anywhere';
      list.append(row);
    }
    _setMsg(result.ok ? 'The sandbox works.' : 'The sandbox is not ready.', !result.ok);
  } catch (e) {
    _setMsg(`Test failed: ${e.message}`, true);
  } finally {
    btn.disabled = false;
  }
}

// Called by admin.js when the settings window first opens.
export function initClaudeAgentCard() {
  const card = _el('claude-agent-card');
  if (!card) return;
  const panel = card.closest('[data-settings-panel]');
  const nav = document.querySelector(`[data-settings-tab="${panel.dataset.settingsPanel}"]`);
  if (nav) nav.addEventListener('click', _load);
  _el('claude-agent-save').addEventListener('click', _save);
  _el('claude-agent-check').addEventListener('click', _check);
  _load();
}
