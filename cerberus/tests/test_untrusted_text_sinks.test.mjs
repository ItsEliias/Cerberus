// Names, titles, tickers, colors and URLs that other people or models control
// must stay text when the frontend builds HTML from them.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join, relative } from 'node:path';
import vm from 'node:vm';
import { installDom, parse, Element } from './helpers/miniDom.mjs';

const JS = join(dirname(fileURLToPath(import.meta.url)), '..', 'static', 'js');
const document = installDom();
const read = path => readFileSync(join(JS, path), 'utf8');
const EVIL = `"'><img src=x onerror=x()>`;

/** Run one top-level function of a module on its own. */
function extract(source, name, extra = '') {
  const start = source.search(new RegExp(`(?:async )?function ${name}\\(`));
  assert.ok(start >= 0, `${name} not found`);
  const end = source.indexOf('\n}\n', start);
  return vm.runInNewContext(`${extra};(${source.slice(start, end + 2)})`, { document, encodeURIComponent });
}

test('every escaper built on a detached div also escapes quotes', () => {
  // innerHTML leaves " and ' alone, yet these are used inside title="..." etc.
  const files = readdirSync(JS, { recursive: true }).filter(f => f.endsWith('.js'));
  const pattern = /function (_?esc\w*|_?escHtml|_?escapeHtml)\((\w+)\) \{([^{}]*createElement\('div'\)[^{}]*)\}/g;
  let seen = 0;
  for (const file of files) {
    for (const [, name, arg, body] of read(file).matchAll(pattern)) {
      if (!body.includes('innerHTML')) continue;
      seen += 1;
      const out = vm.runInNewContext(`(function(${arg}) {${body}})`, { document })(EVIL);
      assert.doesNotMatch(out, /["'<>]/, `${name} in ${relative(JS, join(JS, file))}`);
    }
  }
  assert.ok(seen >= 15, `only ${seen} escapers found`);
});

test('calendar: event colors cannot leave the style attribute', async () => {
  const { _cssColor, _calBgCss } = await import('../static/js/calendar/utils.js');
  for (const ok of ['#5b8abf', '#fff', 'red', 'var(--accent)', 'rgb(1, 2, 3)', 'hsl(200 50% 50% / .5)']) {
    assert.equal(_cssColor(ok), ok);
  }
  for (const bad of ['red;position:fixed;inset:0', 'red"><img src=x>', 'url(//evil.test/x)', "expression('x')", '#fff"', null]) {
    assert.equal(_cssColor(bad, 'blue'), 'blue', String(bad));
  }
  assert.equal(_calBgCss('red" onmouseover="x()', 'var(--accent)'), 'var(--accent)');
});

test('calendar: background image URLs cannot leave url(...)', async () => {
  const { _cssUrlEscape } = await import('../static/js/calendar/utils.js');
  const out = _cssUrlEscape(`https://a.test/i.png'); position:fixed; x:url('" onload="x()\\`);
  assert.doesNotMatch(out, /(^|[^\\])'|["<>\n]/);
  assert.ok(out.endsWith('\\\\'), 'a trailing backslash is escaped');
  assert.equal(_cssUrlEscape('/api/gallery/image/a b.png?x=1&y=2'), '/api/gallery/image/a b.png?x=1&y=2');
});

test('calendar: an invite location is text apart from its links', () => {
  const source = read('calendar.js');
  const esc = "const _e = s => String(s).replace(/[&<>\"']/g, c => `&#${c.charCodeAt(0)};`)";
  const locHtml = extract(source, '_locHTML', esc);
  const el = parse(locHtml('<img src=x onerror=x()> https://meet.test/a?b=1&c=2 room "4"'));
  assert.equal(el.querySelectorAll('img').length, 0);
  assert.equal(el.querySelector('a').getAttribute('href'), 'https://meet.test/a?b=1&c=2');
  assert.match(el.textContent, /<img src=x onerror=x\(\)>.* room "4"/);
});

test('trader: hostile tickers stay data and the order button still works', async () => {
  const ticker = `KX');window.pwned=1;//${EVIL}`;
  const json = body => ({ ok: true, status: 200, json: async () => body });
  const realFetch = globalThis.fetch;
  globalThis._isAdmin = true;
  globalThis.fetch = async url => {
    if (url.includes('/candidates')) {
      return json({ candidates: [{ ticker, side: 'yes', live_price_cents: 40, title: EVIL }] });
    }
    if (url.includes('/briefs')) {
      return json({ briefs: [{ id: 'b1', direction: 'YES', confidence: 60, contract_ticker: ticker, rationale: EVIL }] });
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };
  try {
    const { buildTraderTab, loadTrader } = await import('../static/js/cyberapps/command-center/trader.js');
    const host = document.body.appendChild(new Element('div'));
    host.innerHTML = buildTraderTab();
    loadTrader(host);
    await new Promise(resolve => setTimeout(resolve, 20));

    const row = host.querySelector('.cc-trader-brief-row');
    assert.ok(row, 'brief is listed');
    row.click();
    await new Promise(resolve => setTimeout(resolve, 20));
    for (const el of host.querySelectorAll('*')) {
      assert.notEqual(el.localName, 'img');
      for (const { name } of el.attributes) assert.ok(!name.startsWith('on'), `${name} on <${el.localName}>`);
    }

    const order = host.querySelector('.cc-trader-order-btn');
    assert.ok(order, 'order button is shown');
    const calls = [];
    globalThis._traderPlaceOrder = (...args) => calls.push(args);
    order.click();
    assert.equal(calls.length, 1);
    assert.equal(calls[0][0], 'b1');
    assert.equal(calls[0][1], ticker);
  } finally {
    globalThis.fetch = realFetch;
  }
});

test('run HTML: the code gets a sandboxed frame, not the app origin', async () => {
  const { runHTML } = await import('../static/js/codeRunner.js');
  const written = [];
  const popup = {
    opener: globalThis,
    document: {
      body: new Element('body'),
      open() {}, close() {},
      write: html => written.push(html),
      createElement: tag => new Element(tag),
    },
  };
  globalThis.open = () => popup;
  const code = '<h1>hi</h1><script>parent.x()</script>';
  runHTML(code, new Element('div'));
  assert.equal(popup.opener, null);
  assert.ok(written.every(html => !html.includes('<h1>')), 'code is never written into the popup itself');
  const frame = popup.document.body.querySelector('iframe');
  assert.equal(frame.srcdoc, code);
  assert.match(frame.getAttribute('sandbox'), /allow-scripts/);
  assert.doesNotMatch(frame.getAttribute('sandbox'), /allow-same-origin|allow-top-navigation|allow-popups/);
});

test('spinner messages are text', async () => {
  const { Spinner } = await import('../static/js/spinner.js');
  const el = new Spinner(`Reading ${EVIL}`, 'left').createElement();
  assert.equal(el.querySelectorAll('img').length, 0);
  assert.ok(el.textContent.includes(EVIL));
});

test('text to speech reads a message without building it in the live page', async () => {
  const { AITTSManager } = await import('../static/js/tts-ai.js');
  const realCreate = document.createElement;
  let created = 0;
  document.createElement = tag => { created += 1; return realCreate(tag); };
  try {
    const text = AITTSManager.prototype.extractPlainText('Hello <img src=x onerror=x()><b>there</b> <code>id</code>');
    assert.equal(text, 'Hello there');
    assert.equal(created, 0);
  } finally {
    document.createElement = realCreate;
  }
});

test('document links only open document ids', () => {
  const pattern = read('document.js').match(/\.match\((\/\^#document-.*?\/)\)/)[1];
  const re = vm.runInNewContext(pattern);
  assert.ok(re.test('#document-3f2c9a1e-7a55-4a7e-9b1f-000000000001'));
  for (const bad of ['#document-../../auth/logout', '#document-a/b', '#document-a?x=1', '#document-']) {
    assert.ok(!re.test(bad), bad);
  }
});
