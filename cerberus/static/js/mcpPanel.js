/**
 * Interactive panels from MCP servers, shown under the tool call that made them.
 *
 * The panel is someone else's page. It runs in a sandboxed frame with an origin
 * of its own and reaches Cerberus only through the messages handled here (the
 * MCP Apps protocol). Tool calls that change something, links and text for the
 * chat box each wait for a click in the bar under the panel, which it can't touch.
 */

const PROTOCOL = '2026-01-26';
const MIN_HEIGHT = 48;
const MAX_HEIGHT = 720;
const START_HEIGHT = 240;
const MAX_RUNNING = 6;          // requests a panel may have open at once
const ASK_GUARD_MS = 600;       // ignore clicks already on their way when a question appears
const METHOD_NOT_FOUND = -32601;
const REFUSED = -32000;

function _el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

class PanelError extends Error {
  constructor(message, code = REFUSED) {
    super(message);
    this.code = code;
  }
}

function _hostStyles() {
  const css = getComputedStyle(document.documentElement);
  const value = (name) => css.getPropertyValue(name).trim();
  const [bg, fg, panel, border] = ['--bg', '--fg', '--panel', '--border'].map(value);
  const variables = {
    '--color-background-primary': bg,
    '--color-background-secondary': panel,
    '--color-text-primary': fg,
    '--color-border-primary': border,
    '--color-text-secondary': value('--fg-secondary'),
    '--color-text-danger': value('--color-danger'),
    '--color-text-success': value('--green'),
    '--color-text-warning': value('--warn'),
  };
  for (const key of Object.keys(variables)) if (!variables[key]) delete variables[key];
  return { variables };
}

function _theme() {
  return document.documentElement.classList.contains('light') ? 'light' : 'dark';
}

export class PanelHost {
  constructor(id, info, frame, { ask, fetchImpl = fetch, openLink, addToChatBox } = {}) {
    Object.assign(this, { id, info, frame, ask, fetchImpl, openLink, addToChatBox });
    this._running = 0;
    this._told = false;
    this._onMessage = (event) => this._receive(event);
    window.addEventListener('message', this._onMessage);
  }

  dispose() {
    window.removeEventListener('message', this._onMessage);
  }

  _send(message) {
    // The frame's origin is opaque, so "*" is the only target that reaches it.
    // Cerberus's own policy keeps the frame from moving to another site.
    this.frame.contentWindow?.postMessage({ jsonrpc: '2.0', ...message }, '*');
  }

  async _receive(event) {
    if (!this.frame.isConnected) { this.dispose(); return; }
    if (event.source !== this.frame.contentWindow) return;
    const message = event.data;
    if (!message || message.jsonrpc !== '2.0' || typeof message.method !== 'string') return;
    const params = message.params && typeof message.params === 'object' ? message.params : {};
    if (message.id === undefined || message.id === null) {
      this._notified(message.method, params);
      return;
    }
    if (this._running >= MAX_RUNNING) {
      this._send({ id: message.id, error: { code: REFUSED, message: 'Too many requests at once' } });
      return;
    }
    this._running++;
    try {
      this._send({ id: message.id, result: await this._answer(message.method, params) });
    } catch (err) {
      const code = err instanceof PanelError ? err.code : REFUSED;
      this._send({ id: message.id, error: { code, message: String(err?.message || err) } });
    } finally {
      this._running--;
    }
  }

  _notified(method, params) {
    if (method === 'ui/notifications/initialized' && !this._told) {
      this._told = true;
      this._send({ method: 'ui/notifications/tool-input', params: { arguments: this.info.arguments || {} } });
      this._send({ method: 'ui/notifications/tool-result', params: this.info.result });
    } else if (method === 'ui/notifications/size-changed') {
      this.resize(params.height);
    }
  }

  resize(height) {
    // Held still while a question is open, so its buttons can't be moved
    // under a click meant for the panel.
    if (!Number.isFinite(height) || this.asking) return;
    this.frame.style.height = `${Math.round(Math.min(MAX_HEIGHT, Math.max(MIN_HEIGHT, height)))}px`;
  }

  async _answer(method, params) {
    switch (method) {
      case 'ping': return {};
      case 'ui/initialize': return this._initialize();
      case 'tools/call': return this._callTool(params);
      case 'resources/read': return this._post('resource', { uri: String(params.uri || '') });
      case 'ui/open-link': return this._openLink(params);
      case 'ui/message': return this._message(params);
      case 'ui/request-display-mode': return { mode: 'inline' };
      default: throw new PanelError(`${method} isn't supported`, METHOD_NOT_FOUND);
    }
  }

  _initialize() {
    return {
      protocolVersion: PROTOCOL,
      hostInfo: { name: 'Cerberus', version: '1.0.0' },
      hostCapabilities: { openLinks: {}, serverTools: {}, serverResources: {}, message: { text: {} } },
      hostContext: {
        toolInfo: { tool: this.info.tool },
        theme: _theme(),
        styles: _hostStyles(),
        displayMode: 'inline',
        availableDisplayModes: ['inline'],
        containerDimensions: { width: this.frame.clientWidth || 600, maxHeight: MAX_HEIGHT },
        locale: navigator.language,
        timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone,
        platform: 'web',
      },
    };
  }

  async _post(action, body) {
    const res = await this.fetchImpl(`/api/mcp-panels/${encodeURIComponent(this.id)}/${action}`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new PanelError(typeof data.detail === 'string' ? data.detail : `Error ${res.status}`);
    return data.needs_confirm ? data : data.result;
  }

  async _question(options) {
    if (this.asking) throw new PanelError('Another question is still open');
    this.asking = true;
    try {
      return await this.ask(options);
    } finally {
      this.asking = false;
    }
  }

  async _callTool(params) {
    const name = String(params.name || '');
    const args = params.arguments && typeof params.arguments === 'object' ? params.arguments : {};
    const first = await this._post('call', { name, arguments: args });
    if (!first.needs_confirm) return first;
    const yes = await this._question({
      text: `This panel wants to run ${name}.`,
      detail: Object.keys(args).length ? JSON.stringify(args, null, 2) : '',
      yes: 'Run',
    });
    if (!yes) throw new PanelError('The user said no');
    return this._post('call', { name, arguments: args, confirmed: true });
  }

  async _openLink(params) {
    let url;
    try { url = new URL(String(params.url || '')); } catch (_) { return { isError: true }; }
    if (!['https:', 'http:'].includes(url.protocol)) return { isError: true };
    const yes = await this._question({ text: 'This panel wants to open a link.', detail: url.href, yes: 'Open' });
    if (!yes) return { isError: true };
    this.openLink(url.href);
    return {};
  }

  async _message(params) {
    const text = (Array.isArray(params.content) ? params.content : [])
      .filter((part) => part?.type === 'text' && typeof part.text === 'string')
      .map((part) => part.text).join('\n').trim();
    if (!text) return { isError: true };
    const yes = await this._question({
      text: 'This panel wants to write in your message box.', detail: text, yes: 'Add it',
    });
    if (!yes) return { isError: true };
    this.addToChatBox(text);
    return {};
  }
}

/** The bar under the panel. Resolves true only on a real click on the yes button. */
export function askUnder(bar, { text, detail, yes }) {
  return new Promise((resolve) => {
    const opened = Date.now();
    bar.replaceChildren(_el('div', 'mcp-panel-ask-text', text));
    if (detail) bar.appendChild(_el('pre', 'mcp-panel-ask-detail', detail));
    const actions = _el('div', 'tool-approval-actions');
    const finish = (answer) => {
      if (Date.now() - opened < ASK_GUARD_MS) return;
      bar.hidden = true;
      bar.replaceChildren();
      resolve(answer);
    };
    for (const [label, answer, cls] of [[yes, true, 'confirm-btn-primary'], ['Not now', false, 'confirm-btn-secondary']]) {
      const btn = _el('button', `confirm-btn ${cls}`, label);
      btn.type = 'button';
      btn.addEventListener('click', () => finish(answer));
      actions.appendChild(btn);
    }
    bar.appendChild(actions);
    bar.hidden = false;
  });
}

function _addToChatBox(text) {
  const input = document.getElementById('message');
  if (!input) return;
  input.value = input.value.trim() ? `${input.value.trimEnd()}\n${text}` : text;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  input.focus();
}

/** Adds a panel to `container`. Returns its element at once; the page loads after. */
export function mountPanel(container, id, { fetchImpl = fetch } = {}) {
  const root = _el('section', 'mcp-panel');
  root.dataset.panelId = id;
  const title = _el('div', 'mcp-panel-title', 'Loading the panel…');
  root.appendChild(title);
  container.appendChild(root);

  root.ready = (async () => {
    const res = await fetchImpl(`/api/mcp-panels/${encodeURIComponent(id)}`, { credentials: 'same-origin' });
    if (!res.ok) throw new Error(res.status === 404 ? 'This panel is no longer saved.' : 'The panel didn’t load.');
    const info = await res.json();
    title.textContent = `${info.tool.name} · ${info.server_name}`;
    root.setAttribute('aria-label', `Panel from ${info.server_name}`);
    if (info.border !== false) root.classList.add('mcp-panel--border');

    const frame = _el('iframe', 'mcp-panel-frame');
    frame.title = `${info.tool.name} from ${info.server_name}`;
    frame.setAttribute('sandbox', 'allow-scripts allow-forms');
    frame.setAttribute('allow', '');
    frame.referrerPolicy = 'no-referrer';
    frame.style.height = `${START_HEIGHT}px`;
    const bar = _el('div', 'mcp-panel-ask');
    bar.hidden = true;
    bar.setAttribute('role', 'group');
    bar.setAttribute('aria-live', 'polite');
    const host = new PanelHost(id, info, frame, {
      ask: (options) => askUnder(bar, options),
      fetchImpl,
      openLink: (url) => window.open(url, '_blank', 'noopener,noreferrer'),
      addToChatBox: _addToChatBox,
    });
    root.append(frame, bar);
    frame.src = `/api/mcp-panels/${encodeURIComponent(id)}/view`;
    return host;
  })().catch((err) => {
    title.textContent = err?.message || 'The panel didn’t load.';
    return null;
  });
  return root;
}

export default { mountPanel };
