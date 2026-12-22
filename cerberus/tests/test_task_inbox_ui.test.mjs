import { test } from 'node:test';
import assert from 'node:assert/strict';

const { inboxRow } = await import('../static/js/taskInbox.js');
const item = { id: 'r1', task_name: 'News', preview: 'All quiet', finished_at: '2026-01-01T09:00:00Z', read: true };

test('unread and failed results stand out', () => {
  assert.doesNotMatch(inboxRow(item), /is-unread|Failed/);
  assert.match(inboxRow({ ...item, read: false }), /is-unread/);
  assert.match(inboxRow({ ...item, failed: true }), />Failed</);
});

test('nothing in a row is treated as HTML', () => {
  const evil = '"><img src=x onerror=alert(1)>';
  const html = inboxRow({ id: evil, task_name: evil, preview: evil, finished_at: evil });
  assert.ok(!html.includes('<img'));
});
