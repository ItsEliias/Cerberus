// Approval cards, the action log and the "carry on" notice.

import { test } from 'node:test';
import assert from 'node:assert/strict';

const CC = '../static/js/cyberapps/command-center';
const { approvalUrl, buildApprovalCard, outcomeText, timeLeft } = await import(`${CC}/approval-card.js`);
const { runRow, stepRow } = await import(`${CC}/action-log.js`);
const { describeRun } = await import('../static/js/interruptedRun.js');

const EVIL = '<img src=x onerror=alert(1)>';

test('an agent request and a gateway request go to different addresses', () => {
  assert.equal(approvalUrl({ request_id: 'r/1' }), '/api/gateway/approve/r%2F1');
  assert.equal(approvalUrl({ request_id: 'r1', agent_id: 'a 1' }), '/api/agents/a%201/thread/approve/r1');
});

test('nothing in a card or log row is treated as HTML', () => {
  const html = [
    buildApprovalCard({
      request_id: EVIL, agent_id: EVIL, tool: EVIL,
      details: { title: EVIL, effect: EVIL, fields: [{ label: EVIL, value: EVIL }], body: EVIL, hidden_chars: 5 },
    }),
    runRow({ id: EVIL, request: EVIL, source: EVIL, status: EVIL }),
    stepRow({ tool: EVIL, status: EVIL, arguments: EVIL, output: EVIL }),
  ].join('');
  assert.ok(!html.includes('<img'));
  assert.ok(html.includes('5 more characters are not shown here'));
});

test('a tool that ran and failed is not shown as a success', () => {
  assert.deepEqual(outcomeText('approve', { failed: true, message: 'disk full' }),
    { ok: false, text: '// APPROVED, BUT IT FAILED: disk full' });
  assert.equal(outcomeText('approve', { failed: false }).ok, true);
  assert.match(outcomeText('reject').text, /Nothing was run/);
});

test('time left', () => {
  const now = Date.parse('2026-01-01T00:00:00Z');
  assert.equal(timeLeft('2026-01-01T00:00:30Z', now), 'expires in 1 minute');
  assert.equal(timeLeft('2026-01-01T00:20:00Z', now), 'expires in 20 minutes');
  assert.equal(timeLeft('2025-12-31T23:59:00Z', now), 'expired');
  assert.equal(timeLeft(undefined, now), '');
});

test('the notice says what was changed and what is unclear', () => {
  const step = (tool, effect, status) => ({ tool, effect, status });
  const text = describeRun({ steps: [
    step('web_search', 'reads', 'ok'), step('write_file', 'changes', 'ok'), step('send_email', 'changes', 'unknown'),
  ] });
  assert.match(text, /1 change was made/);
  assert.match(text, /isn't clear whether send_email finished/);
  assert.match(describeRun({ steps: [step('web_search', 'reads', 'unknown')] }), /Nothing had been changed yet/);
});
