// Interactive MCP panels, page side: what a panel can and can't get Cerberus to do.

import { test, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const ROOT = new URL('../', import.meta.url);

globalThis.window = new EventTarget();
globalThis.document = { documentElement: { classList: { contains: () => false } } };
globalThis.getComputedStyle = () => ({ getPropertyValue: (n) => (n === '--bg' ? ' #1a1d23' : '') });

const { PanelHost } = await import(new URL('static/js/mcpPanel.js', ROOT).href);

const INFO = {
  tool: { name: 'show_board', inputSchema: { type: 'object' } },
  arguments: { team: 'red' },
  result: { content: [{ type: 'text', text: 'ok' }] },
  server_name: 'Demo',
};

let sent, posts, asked, opened, typed, answer, replies, host, frame;

beforeEach(() => {
  host?.dispose();
  sent = []; posts = []; asked = []; opened = []; typed = []; answer = true;
  replies = () => ({ result: { content: [] } });
  frame = {
    isConnected: true, clientWidth: 640, style: {},
    contentWindow: { postMessage: (message) => sent.push(message) },
  };
  host = new PanelHost('p1', INFO, frame, {
    ask: async (q) => { asked.push(q); return answer; },
    fetchImpl: async (url, init) => {
      const body = JSON.parse(init.body);
      posts.push([url, body]);
      const data = replies(body);
      return { ok: !data.detail, status: data.detail ? 403 : 200, json: async () => data };
    },
    openLink: (url) => opened.push(url),
    addToChatBox: (text) => typed.push(text),
  });
});

const settle = () => new Promise((r) => setTimeout(r, 5));

async function say(message, source = frame.contentWindow) {
  const event = new Event('message');
  event.data = { jsonrpc: '2.0', ...message };
  event.source = source;
  window.dispatchEvent(event);
  await settle();
  return sent.at(-1);
}

test('the handshake, then the call and its result, once', async () => {
  const { result } = await say({ id: 1, method: 'ui/initialize', params: {} });
  assert.equal(result.protocolVersion, '2026-01-26');
  assert.equal(result.hostContext.theme, 'dark');
  assert.deepEqual(result.hostContext.styles.variables, { '--color-background-primary': '#1a1d23' });
  assert.equal(sent.length, 1, 'nothing goes to the panel before it says it is ready');
  await say({ method: 'ui/notifications/initialized' });
  await say({ method: 'ui/notifications/initialized' });
  assert.deepEqual(sent.slice(1).map((m) => m.method), ['ui/notifications/tool-input', 'ui/notifications/tool-result']);
  assert.deepEqual(sent[1].params, { arguments: { team: 'red' } });
  assert.deepEqual(sent[2].params, INFO.result);
});

test('messages from any other window are ignored', async () => {
  await say({ id: 1, method: 'tools/call', params: { name: 'x' } }, {});
  assert.deepEqual([sent, posts], [[], []]);
});

test('a reading tool runs without a question', async () => {
  const reply = await say({ id: 7, method: 'tools/call', params: { name: 'get_card', arguments: { id: 1 } } });
  assert.deepEqual(reply, { jsonrpc: '2.0', id: 7, result: { content: [] } });
  assert.deepEqual(posts, [['/api/mcp-panels/p1/call', { name: 'get_card', arguments: { id: 1 } }]]);
  assert.equal(asked.length, 0);
});

test('a changing tool runs only after the user says yes, and shows what it sends', async () => {
  replies = (body) => (body.confirmed ? { result: { content: [] } } : { needs_confirm: true });
  await say({ id: 1, method: 'tools/call', params: { name: 'move_card', arguments: { to: 'done' }, confirmed: true } });
  assert.equal(asked[0].text, 'This panel wants to run move_card.');
  assert.match(asked[0].detail, /"to": "done"/);
  assert.deepEqual(posts.map((p) => p[1].confirmed), [undefined, true], 'the panel cannot confirm for the user');

  posts.length = 0;
  answer = false;
  const reply = await say({ id: 2, method: 'tools/call', params: { name: 'move_card' } });
  assert.equal(reply.error.message, 'The user said no');
  assert.equal(posts.length, 1);
});

test('links need a yes and must be web links', async () => {
  await say({ id: 1, method: 'ui/open-link', params: { url: 'https://example.com/a' } });
  assert.deepEqual(opened, ['https://example.com/a']);
  assert.equal(asked[0].detail, 'https://example.com/a');
  for (const url of ['javascript:alert(1)', 'file:///etc/passwd', 'nope', undefined]) {
    const reply = await say({ id: 2, method: 'ui/open-link', params: { url } });
    assert.deepEqual(reply.result, { isError: true });
  }
  answer = false;
  await say({ id: 3, method: 'ui/open-link', params: { url: 'https://example.com/b' } });
  assert.equal(opened.length, 1);
});

test('text for the chat goes in the message box after a yes, and is never sent', async () => {
  const params = { role: 'user', content: [{ type: 'text', text: 'Summarise card 3' }] };
  await say({ id: 1, method: 'ui/message', params });
  assert.deepEqual(typed, ['Summarise card 3']);
  answer = false;
  const reply = await say({ id: 2, method: 'ui/message', params });
  assert.deepEqual(reply.result, { isError: true });
  assert.equal(typed.length, 1);
});

test('one question at a time, and the panel holds still while it is open', async () => {
  let decide;
  host.ask = () => new Promise((resolve) => { decide = resolve; });
  await say({ method: 'ui/notifications/size-changed', params: { height: 300 } });
  await say({ id: 1, method: 'ui/open-link', params: { url: 'https://example.com' } });
  await say({ method: 'ui/notifications/size-changed', params: { height: 60 } });
  assert.equal(frame.style.height, '300px');
  const second = await say({ id: 2, method: 'ui/open-link', params: { url: 'https://example.com' } });
  assert.match(second.error.message, /still open/);
  decide(true);
  await settle();
  assert.equal(opened.length, 1);
});

test('its height is kept in bounds', async () => {
  for (const [height, expected] of [[5, '48px'], [99999, '720px'], [333.4, '333px']]) {
    await say({ method: 'ui/notifications/size-changed', params: { height } });
    assert.equal(frame.style.height, expected);
  }
  await say({ method: 'ui/notifications/size-changed', params: { height: '1px;position:fixed' } });
  assert.equal(frame.style.height, '333px');
});

test('a flood of requests is refused', async () => {
  let release;
  const gate = new Promise((r) => { release = r; });
  host.fetchImpl = async () => { await gate; return { ok: true, json: async () => ({ result: {} }) }; };
  for (let i = 0; i < 7; i++) await say({ id: i, method: 'tools/call', params: { name: 'get_card' } });
  assert.equal(sent.length, 1);
  assert.match(sent[0].error.message, /Too many/);
  release();
});

test('unknown methods and server errors come back as errors', async () => {
  const unknown = await say({ id: 1, method: 'ui/update-model-context', params: {} });
  assert.equal(unknown.error.code, -32601);
  replies = () => ({ detail: 'move_card is switched off in Settings' });
  const refused = await say({ id: 2, method: 'tools/call', params: { name: 'move_card' } });
  assert.equal(refused.error.message, 'move_card is switched off in Settings');
});

test('a removed panel stops listening', async () => {
  frame.isConnected = false;
  await say({ id: 1, method: 'ping' });
  frame.isConnected = true;
  await say({ id: 2, method: 'ping' });
  assert.deepEqual(sent, []);
});

test('the frame is sandboxed without access to this page, live and in reopened chats', () => {
  const source = readFileSync(new URL('static/js/mcpPanel.js', ROOT), 'utf8');
  assert.match(source, /setAttribute\('sandbox', 'allow-scripts allow-forms'\)/);
  assert.doesNotMatch(source, /allow-same-origin|allow-popups|allow-top-navigation|innerHTML/);
  for (const file of ['chat', 'chatRenderer']) {
    assert.match(readFileSync(new URL(`static/js/${file}.js`, ROOT), 'utf8'), /mountPanel\(.*panel_id\)/);
  }
});
