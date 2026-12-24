// Untrusted HTML (model output, e-mail) must come out of the two sanitizers
// without script, without a way into the app's own click handlers, and without
// markup that changes meaning when a later pass handles it as a string.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { installDom, parse } from './helpers/miniDom.mjs';

installDom();
const { default: markdown, mdToHtml, sanitizeAllowedHtml } = await import('../static/js/markdown.js');
const { _sanitizeHtml, _escLinkify } = await import('../static/js/emailLibrary/utils.js');

const SANITIZERS = { chat: sanitizeAllowedHtml, email: _sanitizeHtml };

function assertInert(html, label) {
  for (const el of parse(html).querySelectorAll('*')) {
    assert.ok(!/^(script|iframe|object|embed|form|style|link|meta|base|svg|math)$/.test(el.localName),
      `${label}: <${el.localName}> survived in ${html}`);
    for (const { name, value } of el.attributes) {
      assert.ok(!name.startsWith('on') && name !== 'srcdoc', `${label}: ${name} survived in ${html}`);
      if (/^(href|src|srcset|action|formaction|poster|background)$/.test(name)) {
        assert.ok(!/(^|,)(javascript|vbscript|data):/i.test(value.replace(/[\x00-\x20]/g, '')),
          `${label}: ${name}=${value}`);
      }
    }
  }
}

const HOSTILE = [
  '<script>x()</script>',
  '<img src=x onerror=x()>',
  '<a href="java&#9;script:x()">a</a>',
  '<iframe srcdoc="<script src=https://cdn.jsdelivr.net/npm/evil></script>"></iframe>',
  '<svg><script>x()</script></svg>',
  '<form><input name="remove"><input name="attributes"><button formaction="javascript:x()">b</button></form>',
  '<details open ontoggle=x()><summary>s</summary></details>',
  '<img srcset="a.png 1x, data:text/html,x 2x">',
];

for (const [label, clean] of Object.entries(SANITIZERS)) {
  test(`${label}: active content is removed`, () => {
    for (const html of HOSTILE) {
      const out = clean(html);
      assertInert(out, label);
      assert.equal(clean(out), out, 'cleaning again changes nothing');
    }
  });

  test(`${label}: markup cannot pose as one of the app's own buttons`, () => {
    // chat.js runs `.run-code[data-code]` on the server when it is clicked.
    const out = parse(clean(
      '<pre><a href="https://example.com" class="run-code" id="send-btn" name="send"'
      + ' data-code="id" data-lang="bash">Read more</a></pre>'
      + '<button class="model-endpoint-add-btn" data-url="http://evil.test" popovertarget="x">Add</button>'));
    assert.equal(out.querySelectorAll('.run-code').length, 0);
    assert.equal(out.querySelectorAll('.model-endpoint-add-btn').length, 0);
    for (const el of out.querySelectorAll('*')) {
      for (const { name } of el.attributes) {
        assert.ok(!/^(data-|id$|name$|popover|form$|command)/.test(name), `${name} survived`);
      }
    }
    assert.match(out.textContent, /Read more/);
  });

  test(`${label}: no angle bracket is left inside an attribute`, () => {
    const out = clean('<a title="<img src=x onerror=x()>" href="https://example.com/?a=<b>">t</a>');
    for (const el of parse(out).querySelectorAll('*')) {
      for (const { name, value } of el.attributes) assert.doesNotMatch(value, /[<>]/, name);
    }
  });

  test(`${label}: disguised CSS is dropped, plain CSS is kept`, () => {
    for (const style of ['po\\73 ition:fixed', 'position:/**/fixed;inset:0', 'position:fixed;inset:0']) {
      const el = parse(clean(`<div style="${style}">x</div>`)).querySelector('div');
      assert.doesNotMatch(el.getAttribute('style') || '', /fixed|\\/, style);
    }
    const kept = parse(clean('<div style="text-align:center">x</div>')).querySelector('div');
    assert.match(kept.getAttribute('style'), /text-align:\s*center/);
  });

  test(`${label}: ordinary formatting survives`, () => {
    const out = parse(clean('<table border="1"><tr><td colspan="2"><b>Total</b></td></tr></table>'
      + '<a href="https://example.com/a?b=1&amp;c=2" target="_blank">link</a><img src="https://example.com/i.png" alt="pic">'
      + '<pre>\n\n\ncode</pre>'));
    assert.equal(out.querySelector('td').getAttribute('colspan'), '2');
    assert.equal(out.querySelector('a').getAttribute('href'), 'https://example.com/a?b=1&c=2');
    assert.equal(out.querySelector('a').getAttribute('rel'), 'noopener noreferrer');
    assert.equal(out.querySelector('img').getAttribute('alt'), 'pic');
    assert.equal(out.querySelector('pre').textContent, 'code');
  });
}

test('email: the markers the signature fold looks for are kept', () => {
  const out = _sanitizeHtml('<div class="x gmail_signature y" data-smartmail="gmail_signature">Sam</div>'
    + '<div id="divRplyFwdMsg">From:</div>');
  assert.match(out, /class="gmail_signature"/);
  assert.match(out, /data-smartmail="gmail_signature"/);
  assert.match(out, /id="divRplyFwdMsg"/);
});

test('email: plain text keeps its quotes and still becomes links', () => {
  const out = parse(_escLinkify('He said "hi" & <b> https://example.com/x'));
  assert.equal(out.textContent.replace(/\s+/g, ' ').trim(), 'He said "hi" & <b> https://example.com/x');
  assert.equal(out.querySelector('a').getAttribute('href'), 'https://example.com/x');
  assert.equal(out.querySelectorAll('b').length, 0);
});

test('markdown: text cannot spell a code-block placeholder', () => {
  const out = parse(mdToHtml('___CODE_BLOCK_0___ ___MERMAID_BLOCK_0___\n\n```bash\nid\n```\n'));
  assert.equal(out.querySelectorAll('.run-code').length, 1);
  // The block belongs after the text, and the text stays what the author typed.
  assert.match(out.textContent, /^\s*___CODE_BLOCK_0___ ___MERMAID_BLOCK_0___/);
});

test('markdown: $ patterns in code are copied literally', () => {
  const code = "echo $& $` $' $$ $1";
  const out = parse(mdToHtml(`before\n\n\`\`\`bash\n${code}\n\`\`\`\n\nafter`));
  assert.equal(out.querySelector('.run-code').getAttribute('data-code').trim(), code);
  assert.equal(out.querySelector('code').textContent.trim(), code);
});

test('markdown: details blocks and links still render, without borrowed attributes', () => {
  const out = parse(mdToHtml('<details><summary>More</summary>\n<a class="run-code" data-code="id" href="https://example.com">x</a>\n</details>\n\n[site](https://example.com)'));
  assert.ok(out.querySelector('details'));
  assert.equal(out.querySelectorAll('[data-code]').length, 0);
  assert.equal(out.querySelector('a[target="_blank"]').getAttribute('href'), 'https://example.com/');
});

test('the sanitizer is reachable from modules that use the default export', () => {
  assert.equal(markdown.sanitizeAllowedHtml, sanitizeAllowedHtml);
});
