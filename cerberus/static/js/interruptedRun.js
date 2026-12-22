/**
 * interruptedRun.js — offers to carry on a turn that a restart cut off.
 *
 * Nothing runs by itself: "Carry on" sends an ordinary message that lists what
 * was finished and what is uncertain (src/agent_journal.py writes it).
 */

const BASE = '';

const _plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

/** One plain sentence about where the turn stopped. */
export function describeRun(run) {
  const steps = (run.steps || []).filter((s) => s.effect === 'changes');
  const done = steps.filter((s) => s.status === 'ok').length;
  const unsure = steps.filter((s) => s.status === 'unknown');
  const parts = ['Cerberus restarted before this was finished.'];
  if (done) parts.push(`${_plural(done, 'change was', 'changes were')} made.`);
  if (unsure.length) {
    const names = [...new Set(unsure.map((s) => s.tool))].join(', ');
    parts.push(`It isn't clear whether ${names} finished.`);
  }
  if (!done && !unsure.length) parts.push('Nothing had been changed yet.');
  return parts.join(' ');
}

/**
 * Add the notice to `box` when the newest turn of `sessionId` was cut off.
 * `send(message)` puts the message through the normal send path.
 */
export async function showInterruptedRun(box, sessionId, send, stillOpen = () => true) {
  if (!box || !sessionId) return null;
  let run = null;
  try {
    const res = await fetch(`${BASE}/api/agent-runs/interrupted?session_id=${encodeURIComponent(sessionId)}`,
      { credentials: 'same-origin' });
    if (!res.ok) return null;
    run = (await res.json()).run;
  } catch (_) { return null; }
  if (!run || !stillOpen()) return null;

  box.querySelector('.interrupted-run')?.remove();
  const note = document.createElement('div');
  note.className = 'stopped-indicator rounds-exhausted interrupted-run';
  const label = document.createElement('span');
  label.className = 'rounds-exhausted-label';
  label.textContent = describeRun(run);
  note.appendChild(label);

  const button = (text, path, after) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'continue-btn';
    b.textContent = text;
    b.addEventListener('click', async () => {
      note.querySelectorAll('button').forEach((x) => { x.disabled = true; });
      try {
        const res = await fetch(`${BASE}/api/agent-runs/${encodeURIComponent(run.id)}/${path}`,
          { method: 'POST', credentials: 'same-origin' });
        if (!res.ok && res.status !== 409) throw new Error(`HTTP ${res.status}`);
        const reply = res.ok ? await res.json() : {};
        note.remove();
        after(reply);
      } catch (_) {
        label.textContent = 'That did not work. Check that Cerberus is running, then try again.';
        note.querySelectorAll('button').forEach((x) => { x.disabled = false; });
      }
    });
    note.appendChild(b);
  };
  button('Carry on ▸', 'resume', (reply) => { if (reply.message) send(reply.message); });
  button('Leave it', 'dismiss', () => {});
  box.appendChild(note);
  return note;
}
