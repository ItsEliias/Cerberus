/**
 * The app stylesheet is split into static/css/app/NN-name.css. Every part has
 * to be linked in index.html in number order (the order is the cascade) and
 * precached by the service worker, and every linked file has to exist.
 *
 * Run: node --test tests/test_css_files.test.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, readFileSync, readdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const STATIC = fileURLToPath(new URL('../static/', import.meta.url));
const html = readFileSync(STATIC + 'index.html', 'utf8');
const sw = readFileSync(STATIC + 'sw.js', 'utf8');
const parts = readdirSync(STATIC + 'css/app').filter(f => f.endsWith('.css')).sort();
const links = [...html.matchAll(/<link rel="stylesheet" href="\/static\/([^"?]+)/g)].map(m => m[1]);

test('every stylesheet index.html links exists', () => {
  for (const f of links) assert.ok(existsSync(STATIC + f), `missing static/${f}`);
});

test('the app parts are linked once each, in number order', () => {
  const linked = links.filter(f => f.startsWith('css/app/')).map(f => f.slice(8));
  assert.deepEqual(linked, parts);
});

test('the service worker precaches every app part', () => {
  for (const f of parts) assert.ok(sw.includes(`'/static/css/app/${f}'`), `sw.js does not precache ${f}`);
});
