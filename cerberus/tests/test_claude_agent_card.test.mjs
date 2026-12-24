// Run: node --test tests/test_claude_agent_card.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';

import { describeStatus } from '../static/js/cerberusClaudeAgent.js';

const ready = { ready: true, enabled: true, claude_version: '2.1.354' };

test('the card says what is missing before anything else', () => {
  assert.match(describeStatus({ ...ready, other_owner: true }), /Another account/);
  assert.equal(describeStatus({ ready: false, error: 'Not signed in.' }), 'Not signed in.');
});

test('the card says whether it is off, on or busy', () => {
  assert.match(describeStatus({ ...ready, enabled: false }), /is off\.$/);
  assert.match(describeStatus(ready), /is on\.$/);
  assert.match(describeStatus({ ...ready, running: true }), /A task is running/);
});
