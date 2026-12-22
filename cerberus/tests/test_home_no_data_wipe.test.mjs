// Opening Home must only read. It used to ask the server to erase calendar
// events, goals and finance the first time it ran in a browser.
//
// node:test — run with: node --test tests/test_home_no_data_wipe.test.mjs

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';

const STATIC = join(dirname(fileURLToPath(import.meta.url)), '..', 'static');

/** Stands in for any module or DOM object: callable, chainable, harmless. */
function stub() {
  const fn = () => stub();
  return new Proxy(fn, {
    get: (_t, key) => (key === 'then' || typeof key === 'symbol' ? undefined : stub()),
    set: () => true,
  });
}

function loadHome(storage) {
  const requests = [];
  const src = readFileSync(join(STATIC, 'js', 'home.js'), 'utf8');
  const names = [...src.matchAll(/^import\s+([\s\S]*?)\s+from\s+['"][^'"]+['"];?/gm)]
    .flatMap((m) => m[1].replace(/[{}]/g, ',').split(','))
    .map((n) => n.trim().split(/\s+as\s+/).pop().trim())
    .filter(Boolean);
  const body = src
    .replace(/^import\s+[\s\S]*?from\s+['"][^'"]+['"];?/gm, '')
    .replace(/^export\s+\{[^}]*\}[^;\n]*;?/gm, '')
    .replace(/^export\s+default\s+/gm, 'const __default = ')
    .replace(/^export\s+/gm, '')
    .replace(/\bimport\(/g, '__import(');
  const context = {
    console,
    localStorage: storage,
    sessionStorage: storage,
    document: stub(),
    setTimeout: () => 0,
    setInterval: () => 0,
    requestAnimationFrame: () => 0,
    location: { pathname: '/home', search: '' },
    fetch: async (url, options = {}) => {
      requests.push({ url: String(url), method: (options.method || 'GET').toUpperCase() });
      return { ok: false, status: 503, json: async () => ({}), text: async () => '' };
    },
    __import: async () => ({ default: stub() }),
  };
  for (const name of names) context[name] = stub();
  context.window = context;
  context.addEventListener = () => {};
  vm.createContext(context);
  vm.runInContext(`${body}\n;globalThis.__boot = bootAtlasHome;`, context);
  return { boot: context.__boot, requests };
}

test('opening Home in a browser with no saved state only reads', async () => {
  const { boot, requests } = loadHome({ getItem: () => null, setItem() {}, removeItem() {} });
  boot();
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.ok(requests.length > 0, 'Home should load its data');
  assert.deepEqual(requests.filter((r) => r.method !== 'GET'), []);
});

test('only the admin Danger Zone can ask for a wipe', () => {
  const files = readdirSync(STATIC, { recursive: true })
    .filter((f) => /\.(js|html)$/.test(f) && !/[\\/]?(lib|vendor|assets)[\\/]/.test(f));
  const callers = files.filter((f) => {
    const src = readFileSync(join(STATIC, f), 'utf8');
    return /\/api\/[^'"`\s]*wipe/.test(src);
  });
  assert.deepEqual(callers.map((f) => f.replaceAll('\\', '/')), ['js/admin.js']);
});
