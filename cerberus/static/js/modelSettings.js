// Per-model settings inside an endpoint's model list (Settings → endpoints).
// Reasoning effort, context size and native tool calling for one model.
// Backend: GET/PUT /api/model-endpoints/{id}/model-settings.

const FIELD = 'padding:4px 6px;background:var(--bg);border:1px solid var(--border);border-radius:4px;color:var(--fg);font-family:inherit;font-size:11px;-webkit-appearance:none;appearance:none;';

export function readSettings(form) {
  const effort = form.querySelector('[data-ms="effort"]').value;
  const context = form.querySelector('[data-ms="context"]').value.trim();
  const tools = form.querySelector('[data-ms="tools"]').value;
  const settings = {};
  if (effort) settings.reasoning_effort = effort;
  // Sent as typed when it isn't a number, so the server names the problem.
  if (context) settings.context_length = /^\d+$/.test(context) ? Number(context) : context;
  if (tools) settings.native_tools = tools === 'on';
  return settings;
}

export function summarize(settings) {
  const parts = [];
  if (settings.reasoning_effort) parts.push(`effort ${settings.reasoning_effort}`);
  if (settings.context_length) parts.push(`${settings.context_length.toLocaleString('en-US')} tokens`);
  if (settings.native_tools === true) parts.push('native tools');
  if (settings.native_tools === false) parts.push('text tools');
  return parts.join(', ');
}

function _select(name, label, options, value) {
  const wrap = document.createElement('label');
  wrap.style.cssText = 'display:flex;flex-direction:column;align-items:flex-start;gap:3px;font-size:10px;';
  wrap.append(label);
  const el = document.createElement('select');
  el.dataset.ms = name;
  el.style.cssText = FIELD;
  for (const [val, text] of options) {
    const opt = document.createElement('option');
    opt.value = val;
    opt.textContent = text;
    el.append(opt);
  }
  el.value = value;
  wrap.append(el);
  return wrap;
}

function _form(settings, levels) {
  const form = document.createElement('div');
  form.style.cssText = 'display:flex;flex-wrap:wrap;gap:8px;align-items:flex-end;padding:6px 0 10px 22px;';
  if (levels.length) {
    form.append(_select('effort', 'Reasoning effort',
      [['', 'Automatic'], ...levels.map((l) => [l, l])], settings.reasoning_effort || ''));
  } else {
    // Keeps readSettings simple for providers with no effort control.
    const none = document.createElement('input');
    none.type = 'hidden';
    none.dataset.ms = 'effort';
    form.append(none);
  }

  const ctx = document.createElement('label');
  ctx.style.cssText = 'display:flex;flex-direction:column;align-items:flex-start;gap:3px;font-size:10px;';
  ctx.append('Context size (tokens)');
  const input = document.createElement('input');
  input.type = 'text';
  input.inputMode = 'numeric';
  input.placeholder = 'Automatic';
  input.dataset.ms = 'context';
  input.style.cssText = `${FIELD}width:110px;`;
  input.value = settings.context_length || '';
  ctx.append(input);
  form.append(ctx);

  const tools = settings.native_tools === undefined ? '' : settings.native_tools ? 'on' : 'off';
  form.append(_select('tools', 'Native tool calling',
    [['', 'Automatic'], ['on', 'On'], ['off', 'Off']], tools));
  return form;
}

async function _request(epId, body) {
  const res = await fetch(`/api/model-endpoints/${encodeURIComponent(epId)}/model-settings`, {
    method: body ? 'PUT' : 'GET',
    credentials: 'same-origin',
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
  return data;
}

function _addToRow(row, epId, state) {
  const model = row.querySelector('[data-ep-model-id]').dataset.epModelId;
  const note = document.createElement('span');
  note.style.cssText = 'margin-left:auto;font-size:10px;color:var(--fg-secondary);';
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'admin-btn-sm';
  button.textContent = 'Settings';
  button.setAttribute('aria-expanded', 'false');
  row.append(note, button);

  const current = () => state.models[model] || {};
  const refresh = () => { note.textContent = summarize(current()); };
  refresh();

  let form = null;
  button.addEventListener('click', (e) => {
    // The row is a label, so a plain click would also toggle its checkbox.
    e.preventDefault();
    e.stopPropagation();
    if (form) {
      form.remove();
      form = null;
      button.setAttribute('aria-expanded', 'false');
      return;
    }
    form = _form(current(), state.effort_levels);
    const save = document.createElement('button');
    save.type = 'button';
    save.className = 'admin-btn-add';
    save.textContent = 'Save';
    const msg = document.createElement('span');
    msg.setAttribute('role', 'status');
    msg.style.fontSize = '10px';
    save.addEventListener('click', async () => {
      msg.style.color = 'inherit';
      msg.textContent = 'Saving…';
      try {
        const saved = await _request(epId, { model, settings: readSettings(form) });
        state.models[model] = saved.settings;
        refresh();
        msg.textContent = 'Saved.';
      } catch (err) {
        msg.style.color = 'var(--color-error)';
        msg.textContent = err.message;
      }
    });
    form.append(save, msg);
    row.after(form);
    button.setAttribute('aria-expanded', 'true');
  });
}

export async function attachModelSettings(panel, epId) {
  const rows = [...panel.querySelectorAll('[data-ep-model-row]')];
  if (!rows.length) return;
  let state;
  try {
    state = await _request(epId);
  } catch (_) {
    return; // The list still works without the extra controls.
  }
  rows.filter((row) => row.isConnected).forEach((row) => _addToRow(row, epId, state));
}
