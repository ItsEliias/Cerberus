/**
 * Approval cards for actions the assistant is holding (sending email, say).
 *
 * One path for live turns and reopened chats: both ask GET /api/approvals and
 * draw whatever is still waiting, so a card can't disagree with the server.
 * Everything shown comes from tool arguments the model wrote, so it goes in
 * through textContent only.
 */

const CARD_CLASS = 'tool-approval-card';

function _el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

export async function decideApproval(item, action, fetchImpl = fetch) {
  const res = await fetchImpl(`/api/approvals/${encodeURIComponent(item.request_id)}`, {
    method: action === 'approve' ? 'PATCH' : 'DELETE',
    credentials: 'same-origin',
  });
  let data = {};
  try { data = await res.json(); } catch (_) { /* empty or non-JSON body */ }
  if (res.status === 404) return { ok: false, final: true, text: 'This was already decided, or it expired.' };
  if (!res.ok) return { ok: false, final: false, text: `Couldn't do that: ${data.detail || res.status}` };
  if (action !== 'approve') return { ok: true, final: true, text: 'Rejected. Nothing was done.' };
  if (!data.ok) return { ok: false, final: true, text: `Approved, but it failed: ${data.error || 'unknown error'}` };
  return { ok: true, final: true, text: 'Approved and done.' };
}

export function buildApprovalCard(item, decide = decideApproval) {
  const card = _el('div', `ask-user-card ${CARD_CLASS}`);
  card.dataset.requestId = item.request_id;
  card.setAttribute('role', 'group');
  card.setAttribute('aria-label', `Approval needed: ${item.summary}`);
  card.tabIndex = -1;

  card.appendChild(_el('div', 'ask-user-question', item.summary));
  if (item.reason) card.appendChild(_el('div', 'tool-approval-reason', item.reason));

  if ((item.fields || []).length) {
    const list = _el('dl', 'tool-approval-fields');
    for (const [label, value] of item.fields) {
      list.appendChild(_el('dt', '', label));
      list.appendChild(_el('dd', '', value));
    }
    card.appendChild(list);
  }
  if (item.body) card.appendChild(_el('pre', 'tool-approval-body', item.body));
  if (item.truncated) {
    card.appendChild(_el('div', 'tool-approval-reason', 'The text is longer than shown here.'));
  }

  const actions = _el('div', 'tool-approval-actions');
  const state = _el('div', 'tool-approval-state');
  state.setAttribute('role', 'status');
  const buttons = [['approve', 'Approve', 'confirm-btn-primary'], ['reject', 'Reject', 'confirm-btn-secondary']]
    .map(([action, label, cls]) => {
      const btn = _el('button', `confirm-btn ${cls}`, label);
      btn.type = 'button';
      btn.addEventListener('click', async () => {
        buttons.forEach((b) => { b.disabled = true; });
        state.textContent = 'Working…';
        let result;
        try {
          result = await decide(item, action);
        } catch (_) {
          result = { ok: false, final: false, text: 'No connection. Nothing was confirmed, so check before you try again.' };
        }
        state.textContent = result.text;
        if (result.final) actions.remove();
        else buttons.forEach((b) => { b.disabled = false; });
      });
      actions.appendChild(btn);
      return btn;
    });
  card.appendChild(actions);
  card.appendChild(state);
  return card;
}

/** Draw a card for every action still waiting in this chat. */
export async function showPendingApprovals(sessionId, { focus = false, fetchImpl = fetch, isCurrent = () => true } = {}) {
  if (!sessionId) return 0;
  let items = [];
  try {
    const res = await fetchImpl(`/api/approvals?session_id=${encodeURIComponent(sessionId)}`, { credentials: 'same-origin' });
    if (!res.ok) return 0;
    items = (await res.json()).pending || [];
  } catch (_) {
    return 0;
  }
  const chatBox = document.getElementById('chat-history');
  if (!chatBox || !isCurrent()) return 0;  // user moved on while we fetched
  const shown = new Set(
    Array.from(chatBox.querySelectorAll(`.${CARD_CLASS}`)).map((n) => n.dataset.requestId),
  );
  let last = null;
  for (const item of items.slice().reverse()) {  // the API lists newest first
    if (shown.has(item.request_id)) continue;
    last = buildApprovalCard(item);
    chatBox.appendChild(last);
  }
  if (last && focus) {
    last.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    try { last.focus(); } catch (_) { /* not focusable yet */ }
  }
  return items.length;
}

export default { buildApprovalCard, decideApproval, showPendingApprovals };
