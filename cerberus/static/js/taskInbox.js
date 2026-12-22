/**
 * taskInbox.js — results of scheduled tasks, kept until you read them.
 *
 * Notifications vanish when the browser is closed. These don't: the server keeps
 * what is unread, so every browser shows the same list.
 */

const API = '/api/task-inbox';
const _MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const _esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => _MAP[c]);

function _ensureStyles() {
  if (document.getElementById('task-inbox-css')) return;
  const link = document.createElement('link');
  link.id = 'task-inbox-css';
  link.rel = 'stylesheet';
  link.href = '/static/css/task-inbox.css';
  document.head.appendChild(link);
}

async function _call(path = '', options = {}) {
  const res = await fetch(`${API}${path}`, { credentials: 'same-origin', ...options });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

const _markRead = (body) => _call('/read', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body),
});

/** Show the unread count on the sidebar button and the Inbox tab. */
export function showUnread(count) {
  _ensureStyles();
  for (const host of [document.getElementById('tool-tasks-btn'), document.querySelector('.tasks-tab[data-tab="inbox"]')]) {
    if (!host) continue;
    let badge = host.querySelector('.task-inbox-count');
    if (!badge) {
      badge = document.createElement('span');
      badge.className = 'memory-count task-inbox-count';
      host.appendChild(badge);
    }
    badge.hidden = !count;
    badge.textContent = count > 99 ? '99+' : String(count);
    badge.title = `${count} unread result${count === 1 ? '' : 's'}`;
  }
}

export async function refreshUnread() {
  try { showUnread((await _call('?unread=true&limit=1')).unread); } catch (_) { /* try again on the next poll */ }
}

export function inboxRow(item) {
  const when = new Date(item.finished_at);
  const time = Number.isNaN(when.getTime()) ? '' : when.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
  return `<details class="task-inbox-item${item.read ? '' : ' is-unread'}" data-id="${_esc(item.id)}">
    <summary>
      <span class="task-inbox-name">${_esc(item.task_name)}</span>
      ${item.failed ? '<span class="task-inbox-failed">Failed</span>' : ''}
      <span class="task-inbox-time">${_esc(time)}</span>
      <span class="task-inbox-preview">${_esc(item.preview)}</span>
    </summary>
    <div class="task-inbox-body"></div>
  </details>`;
}

/**
 * Draw the Inbox tab into `body`.
 * `toHtml` renders Markdown safely, and `runAgain(taskId)` starts the task.
 */
export async function renderInbox(body, { toHtml, runAgain }) {
  _ensureStyles();
  body.innerHTML = `
    <div class="admin-card task-inbox">
      <div class="task-inbox-head">
        <h2>Inbox</h2>
        <button type="button" class="memory-toolbar-btn" data-act="all" hidden>Mark all as read</button>
      </div>
      <div class="task-inbox-list"><div class="task-inbox-empty">Loading…</div></div>
    </div>`;
  const list = body.querySelector('.task-inbox-list');
  const all = body.querySelector('[data-act="all"]');
  let unread = 0;
  const setUnread = (n) => { unread = Math.max(0, n); all.hidden = !unread; showUnread(unread); };

  try {
    const data = await _call();
    list.innerHTML = data.items.length ? data.items.map(inboxRow).join('')
      : '<div class="task-inbox-empty">No results yet. When a scheduled task finishes, its result waits for you here.</div>';
    setUnread(data.unread);
  } catch (_) {
    list.innerHTML = '<div class="task-inbox-empty">Could not load the inbox. Check that Cerberus is running, then open this tab again.</div>';
    return;
  }

  all.addEventListener('click', async () => {
    try {
      await _markRead({ all: true });
      list.querySelectorAll('.is-unread').forEach((el) => el.classList.remove('is-unread'));
      setUnread(0);
    } catch (_) { /* the button stays, so it can be pressed again */ }
  });

  // `toggle` doesn't bubble, so listen on each row.
  list.querySelectorAll('.task-inbox-item').forEach((row) => row.addEventListener('toggle', async () => {
    const box = row.querySelector('.task-inbox-body');
    if (!row.open || row.dataset.loaded) return;
    row.dataset.loaded = '1';
    try {
      const item = await _call(`/${encodeURIComponent(row.dataset.id)}`);
      box.innerHTML = `
        ${item.error ? `<p class="task-inbox-failed">${_esc(item.error)}</p>` : ''}
        ${item.result ? toHtml(item.result) : ''}
        <button type="button" class="memory-toolbar-btn">Run again</button>`;
      box.querySelector(':scope > button').addEventListener('click', () => runAgain(item.task_id));
      if (row.classList.contains('is-unread')) {
        await _markRead({ ids: [item.id] });
        row.classList.remove('is-unread');
        setUnread(unread - 1);
      }
    } catch (_) {
      if (!box.innerHTML) {
        delete row.dataset.loaded;
        box.textContent = 'Could not load this result. Close it and open it to try again.';
      }
    }
  }));
}
