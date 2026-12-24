// A small HTML parser and DOM for testing the browser-side sanitizers in Node.
//
// There is no jsdom in this repo. This covers only what the sanitizers use, and
// it is deliberately pessimistic where browsers differ: `<` and `>` inside
// attribute values are serialized as they are, which browsers did until 2025.

const VOID = new Set(['area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input',
  'link', 'meta', 'source', 'track', 'wbr']);
const RAWTEXT = new Set(['script', 'style', 'iframe', 'noscript', 'noembed', 'noframes', 'xmp']);
const RCDATA = new Set(['textarea', 'title']);
const ENTITIES = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: '\u00a0', colon: ':', Tab: '\t', NewLine: '\n' };

export function decodeEntities(s) {
  return s.replace(/&(?:#x([0-9a-f]+)|#(\d+)|([a-z]+));?/gi, (m, hex, dec, name) => {
    if (hex) return String.fromCodePoint(parseInt(hex, 16));
    if (dec) return String.fromCodePoint(Number(dec));
    return Object.hasOwn(ENTITIES, name) ? ENTITIES[name] : m;
  });
}

const escText = s => s.replace(/&/g, '&amp;').replace(/\u00a0/g, '&nbsp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const escAttr = s => s.replace(/&/g, '&amp;').replace(/\u00a0/g, '&nbsp;').replace(/"/g, '&quot;');

export class Text {
  constructor(data) { this.nodeType = 3; this.data = data; this.parentNode = null; }
  get textContent() { return this.data; }
}

const camel = s => s.replace(/-([a-z])/g, (_, c) => c.toUpperCase());

export class Element {
  constructor(tag) {
    this.nodeType = 1;
    this.localName = tag.toLowerCase();
    this.tagName = tag.toUpperCase();
    this.childNodes = [];
    this.parentNode = null;
    this._attrs = new Map();
    this.style = { setProperty() {} };
    this._listeners = {};
    if (this.localName === 'template') this.content = new Element('#fragment');
  }

  get attributes() { return [...this._attrs].map(([name, value]) => new Attr(this, name, value)); }
  getAttribute(n) { return this._attrs.has(n) ? this._attrs.get(n) : null; }
  setAttribute(n, v) {
    this._attrs.set(n, String(v));
    if (n !== 'style') return;
    for (const decl of String(v).split(';')) {
      const at = decl.indexOf(':');
      if (at > 0) this.style[camel(decl.slice(0, at).trim())] = decl.slice(at + 1).trim();
    }
  }
  hasAttribute(n) { return this._attrs.has(n); }
  removeAttribute(n) { this._attrs.delete(n); }
  get id() { return this.getAttribute('id') || ''; }
  set id(v) { this.setAttribute('id', v); }
  get className() { return this.getAttribute('class') || ''; }
  set className(v) { this.setAttribute('class', v); }
  get classList() {
    const get = () => this.className.split(/\s+/).filter(Boolean);
    return {
      contains: c => get().includes(c),
      add: (...cs) => { this.className = [...new Set([...get(), ...cs])].join(' '); },
      toggle(c, on = !get().includes(c)) { if (on) this.add(c); else this.remove(c); return on; },
      remove: (...cs) => { this.className = get().filter(c => !cs.includes(c)).join(' '); },
    };
  }
  get dataset() {
    const out = {};
    for (const [k, v] of this._attrs) if (k.startsWith('data-')) out[camel(k.slice(5))] = v;
    return out;
  }

  get firstChild() { return this.childNodes[0] || null; }
  get parentElement() { return this.parentNode; }
  appendChild(node) {
    if (node.parentNode) node.parentNode.childNodes.splice(node.parentNode.childNodes.indexOf(node), 1);
    node.parentNode = this;
    this.childNodes.push(node);
    return node;
  }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.childNodes.splice(this.parentNode.childNodes.indexOf(this), 1);
    this.parentNode = null;
  }

  get textContent() { return this.childNodes.map(c => c.textContent).join(''); }
  set textContent(v) { this.childNodes = []; if (String(v)) this.appendChild(new Text(String(v))); }
  get innerHTML() { return (this.content || this).childNodes.map(serialize).join(''); }
  set innerHTML(html) {
    const target = this.content || this;
    target.childNodes = [];
    parseInto(target, String(html));
  }

  _descendants(out = []) {
    for (const c of this.childNodes) if (c.nodeType === 1) { out.push(c); c._descendants(out); }
    return out;
  }
  matches(selector) { return selector.split(',').some(s => matchesCompound(this, s.trim())); }
  closest(selector) {
    for (let el = this; el; el = el.parentNode) if (el.nodeType === 1 && el.matches(selector)) return el;
    return null;
  }
  querySelectorAll(selector) { return this._descendants().filter(el => el.matches(selector)); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }

  addEventListener(type, fn) { (this._listeners[type] ||= []).push(fn); }
  /** Bubble a click from this element up to the root. */
  click() {
    const event = { type: 'click', target: this, preventDefault() {}, stopPropagation() {} };
    for (let el = this; el; el = el.parentNode) (el._listeners.click || []).forEach(fn => fn(event));
  }
}

class FormControl extends Element {
  get value() { return this.getAttribute('value') || ''; }
  set value(v) { this.setAttribute('value', v); }
}

class Attr {
  constructor(owner, name, value) { this._owner = owner; this.name = name; this._value = value; }
  get value() { return this._owner._attrs.has(this.name) ? this._owner._attrs.get(this.name) : this._value; }
}

// Compound selectors only (tag, #id, .class, [attr], [attr="v"]), no combinators.
function matchesCompound(el, sel) {
  const parts = sel.match(/\*|[#.]?[\w-]+|\[[^\]]+\]/g) || [];
  if (parts.join('') !== sel) throw new Error(`miniDom: unsupported selector ${sel}`);
  return parts.every(p => {
    if (p === '*') return true;
    if (p[0] === '#') return el.id === p.slice(1);
    if (p[0] === '.') return el.className.split(/\s+/).includes(p.slice(1));
    if (p[0] === '[') {
      const [, name, value] = p.match(/^\[([\w-]+)(?:=["']?([^"'\]]*)["']?)?\]$/);
      return el.hasAttribute(name) && (value === undefined || el.getAttribute(name) === value);
    }
    return el.localName === p.toLowerCase();
  });
}

function serialize(node) {
  if (node.nodeType === 3) {
    return node.parentNode && RAWTEXT.has(node.parentNode.localName) ? node.data : escText(node.data);
  }
  const attrs = [...node._attrs].map(([k, v]) => ` ${k}="${escAttr(v)}"`).join('');
  if (VOID.has(node.localName)) return `<${node.localName}${attrs}>`;
  return `<${node.localName}${attrs}>${node.innerHTML}</${node.localName}>`;
}

const TAG_RE = /<(\/?)([a-z][^\s/>]*)((?:[^>"']|"[^"]*"|'[^']*')*?)>/iy;
const ATTR_RE = /([^\s=/>"']+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g;

function parseInto(root, html) {
  const stack = [root];
  const top = () => { const el = stack[stack.length - 1]; return el.content || el; };
  const text = s => { if (s) top().appendChild(new Text(s)); };
  let i = 0;
  while (i < html.length) {
    if (html.startsWith('<!--', i)) {
      const end = html.indexOf('-->', i + 4);
      i = end < 0 ? html.length : end + 3;
      continue;
    }
    TAG_RE.lastIndex = i;
    const m = html[i] === '<' ? TAG_RE.exec(html) : null;
    if (!m) {
      const next = html.indexOf('<', i + 1);
      const end = next < 0 ? html.length : next;
      text(decodeEntities(html.slice(i, end)));
      i = end;
      continue;
    }
    i = TAG_RE.lastIndex;
    const tag = m[2].toLowerCase();
    if (m[1]) {
      const at = stack.findLastIndex((el, n) => n > 0 && el.localName === tag);
      if (at > 0) stack.length = at;
      continue;
    }
    const el = new Element(tag);
    for (const a of m[3].matchAll(ATTR_RE)) {
      const name = a[1].toLowerCase();
      if (!el.hasAttribute(name)) el.setAttribute(name, decodeEntities(a[2] ?? a[3] ?? a[4] ?? ''));
    }
    top().appendChild(el);
    if (VOID.has(tag)) continue;
    if (RAWTEXT.has(tag) || RCDATA.has(tag)) {
      const close = html.slice(i).search(new RegExp(`</${tag}[\\s/>]`, 'i'));
      const end = close < 0 ? html.length : i + close;
      const raw = html.slice(i, end);
      if (raw) el.appendChild(new Text(RCDATA.has(tag) ? decodeEntities(raw) : raw));
      i = close < 0 ? html.length : html.indexOf('>', end) + 1;
      continue;
    }
    stack.push(el);
  }
}

export class DOMParser {
  parseFromString(html) {
    const body = new Element('body');
    body.innerHTML = html;
    return {
      body,
      createElement: tag => new Element(tag),
      querySelectorAll: s => body.querySelectorAll(s),
      querySelector: s => body.querySelector(s),
    };
  }
}

/** Parse an HTML string and return its container element. */
export function parse(html) {
  const el = new Element('div');
  el.innerHTML = html;
  return el;
}

/** Install the globals the browser modules expect. Returns the fake document. */
export function installDom() {
  const root = new Element('html');
  const document = {
    documentElement: root,
    head: root.appendChild(new Element('head')),
    body: root.appendChild(new Element('body')),
    createElement: tag => new Element(tag),
    createTextNode: data => new Text(data),
    getElementById: id => root.querySelector(`#${id}`),
    querySelector: s => root.querySelector(s),
    querySelectorAll: s => root.querySelectorAll(s),
    addEventListener() {},
    removeEventListener() {},
  };
  // ui.js polls for this element until it exists.
  document.body.innerHTML = '<div id="chat-history"></div>';
  const store = new Map();
  // Modules start clocks and pollers on import; don't let those hold the test open.
  const realInterval = globalThis.setInterval;
  globalThis.setInterval = (...args) => realInterval(...args).unref();
  Object.assign(globalThis, {
    document,
    window: globalThis,
    Element,
    DOMParser,
    HTMLElement: Element,
    HTMLInputElement: FormControl,
    HTMLTextAreaElement: FormControl,
    HTMLSelectElement: FormControl,
    CSS: { escape: v => String(v).replace(/[^\w-]/g, c => `\\${c}`) },
    MutationObserver: class { observe() {} disconnect() {} },
    requestAnimationFrame: () => 0,
    cancelAnimationFrame() {},
    fetch: async () => ({ ok: false, status: 404, json: async () => ({}), text: async () => '' }),
    Node: { TEXT_NODE: 3, ELEMENT_NODE: 1 },
    localStorage: {
      getItem: k => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => store.set(k, String(v)),
      removeItem: k => store.delete(k),
    },
    addEventListener() {},
    removeEventListener() {},
    matchMedia: () => ({ matches: false, addEventListener() {} }),
    location: { origin: 'http://cerberus.test', hash: '', pathname: '/', href: 'http://cerberus.test/' },
  });
  return document;
}
