/**
 * approval-card.js — one approval request, shown the same way everywhere.
 *
 * The server works out what the action would do from its real arguments
 * (src/approval_details.py). This file only draws that and sends the decision.
 */

const BASE = '';

const _MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const _esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => _MAP[c]);

/** Chat, task and skill actions, agent threads and gateway sessions each have
 *  their own endpoint, because each checks different things before running. */
export function approvalUrl(item) {
  const id = encodeURIComponent(item.request_id || '');
  if (item.agent_id) return `${BASE}/api/agents/${encodeURIComponent(item.agent_id)}/thread/approve/${id}`;
  if (item.origin && item.origin !== 'gateway') return `${BASE}/api/approvals/${id}`;
  return `${BASE}/api/gateway/approve/${id}`;
}

export function timeLeft(expiresAt, now = Date.now()) {
  const ms = Date.parse(expiresAt || '') - now;
  if (Number.isNaN(ms)) return '';
  if (ms <= 0) return 'expired';
  const mins = Math.ceil(ms / 60000);
  const hours = Math.round(mins / 60);
  if (mins >= 60) return `expires in ${hours} hour${hours === 1 ? '' : 's'}`;
  return `expires in ${mins} minute${mins === 1 ? '' : 's'}`;
}

export function buildApprovalCard(item) {
  const d = item.details || { title: `Use ${item.tool || ''}`, effect: '', fields: [], body: item.preview || '' };
  const rid = _esc(item.request_id);
  const fields = (d.fields || []).map((f) => `
      <div class="cc-approval-field"><span>${_esc(f.label)}</span><span>${_esc(f.value)}</span></div>`).join('');
  const cut = d.hidden_chars > 0
    ? `<div class="cc-approval-cut">${_esc(d.hidden_chars)} more characters are not shown here.</div>` : '';
  const left = timeLeft(item.expires_at);
  return `
    <div class="cc-gw-approval-card" data-id="${rid}" data-agent-id="${_esc(item.agent_id || '')}" data-origin="${_esc(item.origin || '')}">
      <div class="cc-gw-approval-tool">${_esc(d.title)}</div>
      <div class="cc-approval-effect">${_esc(d.effect)}</div>
      ${item.reason ? `<div class="cc-approval-effect">${_esc(item.reason)}</div>` : ''}
      ${fields}
      ${d.body ? `<div class="cc-gw-approval-preview" tabindex="0">${_esc(d.body)}</div>` : ''}
      ${cut}
      <div class="cc-gw-approval-actions">
        <button class="cc-gw-approve-btn" data-id="${rid}" data-action="approve">✓ APPROVE</button>
        <button class="cc-gw-reject-btn"  data-id="${rid}" data-action="reject">✕ REJECT</button>
        <span class="cc-approval-meta">${_esc(item.tool || '')}${left ? ` · ${_esc(left)}` : ''}</span>
      </div>
      <div class="cc-gw-approval-state" role="status" hidden></div>
    </div>`.trim();
}

/** What to say once a decision came back. A tool can run and still fail. */
export function outcomeText(action, reply) {
  if (action === 'reject') return { ok: true, text: '// REJECTED. Nothing was run.' };
  if (reply && (reply.failed || reply.ok === false)) return { ok: false, text: `// APPROVED, BUT IT FAILED: ${reply.message || reply.error || 'no reason given'}` };
  return { ok: true, text: '// APPROVED AND DONE' };
}

async function _detail(res) {
  try {
    const j = await res.json();
    if (typeof j.detail === 'string') return j.detail;
  } catch (_) { /* not JSON */ }
  return `HTTP ${res.status}`;
}

/** Send the decision and show the result in the card. Resolves to true once it is final. */
export async function decideApproval(card, action) {
  const buttons = card.querySelectorAll('button[data-action]');
  const state = card.querySelector('.cc-gw-approval-state');
  const show = (text, cls) => {
    if (!state) return;
    state.hidden = false;
    state.textContent = text;
    state.className = `cc-gw-approval-state${cls ? ` cc-gw-approval-state--${cls}` : ''}`;
  };
  buttons.forEach((b) => { b.disabled = true; });
  show('// WAITING…');
  const url = approvalUrl({ request_id: card.dataset.id, agent_id: card.dataset.agentId, origin: card.dataset.origin });
  try {
    const res = await fetch(url, { method: action === 'approve' ? 'PATCH' : 'DELETE', credentials: 'same-origin' });
    if (!res.ok) {
      show(`// NOT DONE: ${await _detail(res)}`, 'err');
      // 404: already decided or expired. 500: it ran and broke. Neither can be tried again.
      const final = res.status === 404 || res.status === 500;
      if (!final) buttons.forEach((b) => { b.disabled = false; });
      return final;
    }
    const out = outcomeText(action, await res.json().catch(() => ({})));
    show(out.text, out.ok ? 'ok' : 'err');
    return true;
  } catch (_) {
    // The request may have arrived, so only the server knows. Ask before retrying.
    show('// CONNECTION LOST. Refresh to see whether it was approved.', 'err');
    return false;
  }
}

/** Requests waiting for this user, or for one agent of theirs. */
export async function loadApprovals(agentId = null) {
  const res = await fetch(`${BASE}/api/gateway/approvals`, { credentials: 'same-origin' });
  if (!res.ok) return [];
  const items = (await res.json()).pending;
  if (!Array.isArray(items)) return [];
  return agentId ? items.filter((i) => i.agent_id === agentId) : items;
}
