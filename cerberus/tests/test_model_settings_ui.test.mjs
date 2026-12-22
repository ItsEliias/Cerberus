// Pure helpers behind the per-model settings form in the endpoint list.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readSettings, summarize } from '../static/js/modelSettings.js';

const form = (effort, context, tools) => ({
  querySelector: (sel) => ({ value: { effort, context, tools }[sel.match(/"(\w+)"/)[1]] }),
});

test('blank fields are left out, which means automatic', () => {
  assert.deepEqual(readSettings(form('', ' ', '')), {});
});

test('fields map to the names the server stores', () => {
  assert.deepEqual(readSettings(form('high', '8192', 'off')), {
    reasoning_effort: 'high', context_length: 8192, native_tools: false,
  });
});

test('a context size that is not a number is sent as typed, not dropped', () => {
  assert.equal(readSettings(form('', '8k', '')).context_length, '8k');
});

test('summary lists only what is set', () => {
  assert.equal(summarize({}), '');
  assert.equal(summarize({ reasoning_effort: 'low', native_tools: true }), 'effort low, native tools');
});
