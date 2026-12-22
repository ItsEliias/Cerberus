/**
 * action-log.js — what the agents did, in the Observability tab.
 *
 * Reads /api/agent-runs (src/agent_journal.py). A turn's steps are loaded when
 * it is opened, so a long log stays quick.
 */

const BASE = '';
const _MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const _esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => _MAP[c]);

const SOURCES = {
  chat: 'Chat', agent_thread: 'Agent', task: 'Scheduled task',
  follow_up: 'Background job', gateway: 'Gateway',
};
const RUN_STATUS = {
  running: 'Working', done: 'Finished', waiting: 'Waiting for you', stopped: 'Stopped',
  error: 'Failed', interrupted: 'Cut off by a restart', expired: 'Approval ran out of time',
};
const STEP_STATUS = {
  started: 'Working', ok: 'Done', failed: 'Failed', blocked: 'Not allowed',
  waiting: 'Waiting for your approval', rejected: 'You rejected it',
  expired: 'Approval ran out of time', unknown: 'Not clear if it finished',
};
const BAD = new Set(['failed', 'error', 'blocked', 'unknown', 'interrupted']);

const _when = (iso) => {
  const d = new Date(iso || '');
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
};
const _status = (map, key) =>
  `<span class="cc-log-status${BAD.has(key) ? ' cc-log-status--bad' : ''}">${_esc(map[key] || key)}</span>`;

function _buildSection() {
  return `
  <div class="cc-obs-spark-section">
    <div class="cc-log-head">
      <span class="cc-section-label">ACTION LOG</span>
      <button class="cc-gw-reject-btn" id="cc-log-clear" type="button" hidden>CLEAR LOG</button>
    </div>
    <div id="cc-action-log" class="cc-log"><div class="cc-empty">Loading…</div></div>
  </div>`;
}

export function runRow(run) {
  const n = run.actions || 0;
  return `<details class="cc-log-run" data-id="${_esc(run.id)}">
    <summary>
      <span class="cc-log-when">${_esc(_when(run.started_at))}</span>
      <span class="cc-log-what">${_esc(run.request || '(no message)')}</span>
      <span class="cc-log-src">${_esc(SOURCES[run.source] || run.source)} · ${n} action${n === 1 ? '' : 's'}</span>
      ${_status(RUN_STATUS, run.status)}
    </summary>
    <div class="cc-log-steps"></div>
  </details>`;
}

export function stepRow(step) {
  return `<div class="cc-log-step">
    <div class="cc-log-step-head"><span>${_esc(step.tool)}</span>${_status(STEP_STATUS, step.status)}</div>
    ${step.arguments ? `<pre>${_esc(step.arguments)}</pre>` : ''}
    ${step.output ? `<pre class="cc-log-out">${_esc(step.output)}</pre>` : ''}
  </div>`;
}

async function _json(url, opts = {}) {
  const res = await fetch(`${BASE}${url}`, { credentials: 'same-origin', ...opts });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

async function _openRun(row) {
  const box = row.querySelector('.cc-log-steps');
  if (!row.open || !box || row.dataset.loaded) return;
  row.dataset.loaded = '1';
  box.innerHTML = '<div class="cc-empty">Loading…</div>';
  try {
    const run = await _json(`/api/agent-runs/${encodeURIComponent(row.dataset.id)}`);
    box.innerHTML = (run.steps || []).map(stepRow).join('') || '<div class="cc-empty">No tools were used.</div>';
  } catch (_) {
    delete row.dataset.loaded;
    box.innerHTML = '<div class="cc-empty">Could not load the steps. Close and open this row to try again.</div>';
  }
}

export async function loadActionLog(container) {
  const section = container.querySelector('#cc-action-log-section');
  if (section && !section.firstElementChild) section.innerHTML = _buildSection();
  const list = container.querySelector('#cc-action-log');
  const clear = container.querySelector('#cc-log-clear');
  if (!list) return;
  try {
    const data = await _json('/api/agent-runs');
    const runs = data.runs || [];
    list.innerHTML = runs.length ? runs.map(runRow).join('')
      : `<div class="cc-empty">No agent has used a tool yet. Entries are kept for ${_esc(data.keep_days)} days.</div>`;
    if (clear) clear.hidden = !runs.length;
    // `toggle` does not bubble, so listen on each row.
    list.querySelectorAll('.cc-log-run').forEach((row) => row.addEventListener('toggle', () => _openRun(row)));
  } catch (_) {
    list.innerHTML = '<div class="cc-empty">Could not load the action log.</div>';
  }
  if (clear) {
    clear.onclick = async () => {
      if (!confirm('Clear the action log? This cannot be undone.')) return;
      try { await _json('/api/agent-runs', { method: 'DELETE' }); } catch (_) { /* the reload shows what is left */ }
      loadActionLog(container);
    };
  }
}
