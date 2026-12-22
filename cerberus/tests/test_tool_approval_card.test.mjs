// Approval cards: show everything that will be sent, escape it, and only
// finish on a real answer from the server.

import { test, beforeEach } from 'node:test';
import assert from 'node:assert/strict';

class Node {
  constructor(tag) {
    this.tagName = tag; this.children = []; this.dataset = {}; this.attrs = {};
    this.listeners = {}; this.className = ''; this.disabled = false; this._text = '';
  }
  set textContent(v) { this._text = String(v ?? ''); this.children = []; }
  get textContent() { return this._text + this.children.map((c) => c.textContent).join(' '); }
  set innerHTML(_v) { throw new Error('cards must not use innerHTML'); }
  setAttribute(k, v) { this.attrs[k] = v; }
  appendChild(c) { c.parent = this; this.children.push(c); return c; }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this); }
  addEventListener(type, fn) { this.listeners[type] = fn; }
  click() { return this.listeners.click(); }
  scrollIntoView() {} focus() { this.focused = true; }
  all() { return this.children.flatMap((c) => [c, ...c.all()]); }
  querySelectorAll(sel) { return this.all().filter((n) => n.className.split(' ').includes(sel.slice(1))); }
}

let chatBox;
beforeEach(() => {
  chatBox = new Node('div');
  globalThis.document = {
    createElement: (tag) => new Node(tag),
    getElementById: (id) => (id === 'chat-history' ? chatBox : null),
  };
});

const { buildApprovalCard, decideApproval, showPendingApprovals } =
  await import('../static/js/toolApproval.js');

const ITEM = {
  request_id: 'r1', summary: 'Send an email to a@x.test: Hi', reason: 'Because',
  fields: [['to', 'a@x.test'], ['bcc', 'hidden@x.test'], ['subject', '<img src=x>']],
  body: '<script>alert(1)</script>',
};
const reply = (status, data = {}) => async () => ({ ok: status < 400, status, json: async () => data });
const buttons = (card) => card.all().filter((n) => n.tagName === 'button');

test('shows every field and the body as plain text', () => {
  const text = buildApprovalCard(ITEM).textContent;
  for (const part of ['a@x.test', 'hidden@x.test', '<img src=x>', '<script>alert(1)</script>', 'Because']) {
    assert.ok(text.includes(part), part);
  }
});

test('approve calls once, then the buttons go away', async () => {
  const calls = [];
  const card = buildApprovalCard(ITEM, async (item, action) => {
    calls.push([item.request_id, action]);
    return { ok: true, final: true, text: 'Approved and done.' };
  });
  await buttons(card)[0].click();
  assert.deepEqual(calls, [['r1', 'approve']]);
  assert.equal(buttons(card).length, 0);
  assert.ok(card.textContent.includes('Approved and done.'));
});

test('a dropped connection leaves the buttons and claims nothing', async () => {
  const card = buildApprovalCard(ITEM, async () => { throw new Error('offline'); });
  await buttons(card)[0].click();
  assert.equal(buttons(card).length, 2);
  assert.equal(buttons(card)[0].disabled, false);
  assert.ok(card.textContent.includes('Nothing was confirmed'));
});

test('decideApproval reads the server answer', async () => {
  assert.equal((await decideApproval(ITEM, 'approve', reply(200, { ok: true }))).ok, true);
  const failed = await decideApproval(ITEM, 'approve', reply(200, { ok: false, error: 'smtp' }));
  assert.equal(failed.ok, false);
  assert.ok(failed.text.includes('smtp'));
  assert.equal((await decideApproval(ITEM, 'approve', reply(404))).final, true);
  assert.equal((await decideApproval(ITEM, 'approve', reply(500))).final, false);
  let method;
  await decideApproval(ITEM, 'reject', async (_u, o) => { method = o.method; return reply(200)(); });
  assert.equal(method, 'DELETE');
});

test('draws each waiting action once and not in another chat', async () => {
  const fetchImpl = reply(200, { pending: [ITEM] });
  assert.equal(await showPendingApprovals('s1', { fetchImpl }), 1);
  await showPendingApprovals('s1', { fetchImpl });
  assert.equal(chatBox.children.length, 1);
  chatBox.children = [];
  await showPendingApprovals('s1', { fetchImpl, isCurrent: () => false });
  assert.equal(chatBox.children.length, 0);
});

test('the gateway tab sends each decision to the right endpoint', async () => {
  const { approvalUrl } = await import('../static/js/cyberapps/command-center/approval-card.js');
  const url = (origin, agent_id) => approvalUrl({ request_id: 'a', origin, agent_id });
  assert.equal(url('chat'), '/api/approvals/a');
  assert.equal(url('task'), '/api/approvals/a');
  assert.equal(url('agent', 'g/1'), '/api/agents/g%2F1/thread/approve/a');
  assert.equal(url('gateway'), '/api/gateway/approve/a');
  assert.equal(url(''), '/api/gateway/approve/a');
});

test('a new question from the assistant leaves approval cards alone', async () => {
  const { readFile } = await import('node:fs/promises');
  const chat = await readFile(new URL('../static/js/chat.js', import.meta.url), 'utf8');
  const removals = chat.match(/querySelectorAll\('\.ask-user-card[^']*'\)\.forEach\(n => n\.remove/g) || [];
  assert.ok(removals.length > 0);
  for (const r of removals) assert.ok(r.includes(':not(.tool-approval-card)'), r);
});
