// Private wake word: listens for one phrase inside this page. No audio leaves
// the computer until the phrase is heard, and nothing here ever falls back to
// the browser's cloud speech service. If it can't listen, it says so and stops.
//
// The model runs in WebAssembly from static/lib/wakeword (see docs/WAKE_WORD.md).

const LIB = new URL('../lib/wakeword/', import.meta.url);
const TAP = new URL('./wakeTap.worklet.js', import.meta.url);
const SETTINGS_KEY = 'cerberus_voice_settings';

const THRESHOLD = 0.6;       // the model's own default is 0.5; higher means fewer false alarms
const DEBOUNCE_SECONDS = 2;
const FRAME_SECONDS = 0.08;
const MAX_BACKLOG = 12;      // about a second of audio; past that, drop rather than lag

export const WAKE_ERRORS = {
  'not-allowed': 'Private wake is off: the microphone is blocked for this page.',
  'audio-capture': 'Private wake is off: no microphone was found.',
  'mic-lost': 'Private wake is off: the microphone was disconnected.',
  unsupported: 'Private wake is off: this browser can’t run it. It needs HTTPS or localhost.',
  failed: 'Private wake is off: the wake word model didn’t load.',
};

// Swapped out by the tests.
export const _platform = {
  getInfo: async () => {
    const res = await fetch('/api/cerberus/voice/wake-word', { credentials: 'same-origin' });
    if (!res.ok) throw new Error(`wake word info: ${res.status}`);
    return res.json();
  },
  loadBytes: async (url) => {
    const res = await fetch(url, { credentials: 'same-origin' });
    if (!res.ok) throw new Error(`wake word model: ${res.status}`);
    return new Uint8Array(await res.arrayBuffer());
  },
  getUserMedia: (constraints) => navigator.mediaDevices.getUserMedia(constraints),
  createContext: () => new AudioContext(),
  createTap: (context, options) => new AudioWorkletNode(context, 'cerberus-wake-tap', options),
  supported: () => typeof AudioWorkletNode !== 'undefined'
    && typeof WebAssembly !== 'undefined'
    && !!globalThis.navigator?.mediaDevices?.getUserMedia,
  gestures: () => document,
};

let _phrase = 'Hey Jarvis';
let _engine = null;          // promise of { model, gate, Resampler, MODEL_RATE }
let _context = null;
let _tapReady = null;
let _suspending = null;
let _listeners = [];         // newest last; the newest one hears the wake word
let _session = null;         // the open microphone, or the attempt to open it

export function isPrivateWakeEnabled() {
  try {
    return JSON.parse(localStorage.getItem(SETTINGS_KEY) || '{}').private_wake_enabled === true;
  } catch (_) {
    return false;
  }
}

export function getPrivateWakePhrase() {
  return _phrase;
}

/** Loads the runtime and the model once. Exported so the tests can run the real ones. */
export async function loadWakeEngine() {
  const [ort, { WakeWordModel, DetectionGate, Resampler, MODEL_RATE }, info] = await Promise.all([
    import(new URL('ort.wasm.min.mjs', LIB).href),
    import(new URL('core.js', LIB).href),
    _platform.getInfo(),
  ]);
  _phrase = info.phrase;
  ort.env.wasm.wasmPaths = LIB.href;
  ort.env.wasm.numThreads = 1; // more threads need a cross-origin isolated page
  const model = new WakeWordModel(ort, { sessionOptions: { executionProviders: ['wasm'] } });
  await model.loadModel(await _platform.loadBytes(info.url), 'wake');
  return { model, gate: new DetectionGate(THRESHOLD, DEBOUNCE_SECONDS), Resampler, MODEL_RATE };
}

function _errorCode(err) {
  if (err?.code && WAKE_ERRORS[err.code]) return err.code;
  if (err?.name === 'NotAllowedError' || err?.name === 'SecurityError') return 'not-allowed';
  if (err?.name === 'NotFoundError' || err?.name === 'NotReadableError') return 'audio-capture';
  return 'failed';
}

function _coded(code) {
  return Object.assign(new Error(WAKE_ERRORS[code]), { code });
}

/**
 * Starts listening for `owner`. `onWake(phrase)` may return false to say the
 * owner is gone, which passes the wake word on. `onState` hears 'loading',
 * 'needs-click' (browsers keep audio off until the page is used) and
 * 'listening'. `onError(code, message)` means listening has stopped.
 */
export function startPrivateWake(owner, { onWake, onState, onError } = {}) {
  _listeners = _listeners.filter((l) => l.owner !== owner);
  _listeners.push({ owner, onWake, onState, onError });
  if (_session) onState?.(_session.state);
  else _open();
}

/** Stops listening for `owner`, and lets go of the microphone if nobody is left. */
export function stopPrivateWake(owner) {
  _listeners = _listeners.filter((l) => l.owner !== owner);
  if (!_listeners.length) _close();
}

export function isPrivateWakeListening() {
  return _session?.state === 'listening';
}

function _setState(session, state) {
  if (session.closed || session.state === state) return;
  session.state = state;
  _listeners.forEach((l) => l.onState?.(state));
}

async function _open() {
  const session = { closed: false, state: '', backlog: 0, cleanup: [] };
  _session = session;
  _setState(session, 'loading');
  try {
    if (!_platform.supported()) throw _coded('unsupported');
    _engine ||= loadWakeEngine().catch((err) => { _engine = null; throw err; });
    const engine = await _engine;
    if (session.closed) return;

    _context ||= _platform.createContext();
    const context = _context;
    await _resume(context, session);
    if (session.closed) return;

    const stream = await _platform.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
    });
    const release = () => stream.getTracks().forEach((t) => t.stop());
    if (session.closed) { release(); return; }
    session.cleanup.push(release);
    for (const track of stream.getTracks()) {
      track.onended = () => _fail(session, _coded('mic-lost'));
    }

    _tapReady ||= context.audioWorklet.addModule(TAP.href)
      .catch((err) => { _tapReady = null; throw err; });
    await _tapReady;
    if (session.closed) return;

    await engine.model.reset();
    if (session.closed) return;
    engine.gate.reset();
    const rate = context.sampleRate;
    session.resampler = rate === engine.MODEL_RATE ? null : new engine.Resampler(rate);
    const source = context.createMediaStreamSource(stream);
    const tap = _platform.createTap(context, {
      numberOfInputs: 1,
      numberOfOutputs: 0,
      channelCount: 1,
      channelCountMode: 'explicit',
      processorOptions: { size: Math.round(rate * FRAME_SECONDS) },
    });
    tap.port.onmessage = (e) => _hear(session, engine, e.data);
    source.connect(tap);
    session.cleanup.push(() => {
      tap.port.onmessage = null;
      source.disconnect();
      tap.disconnect();
    });
    // A phone call or the system can pause audio later on; pick it up again.
    const watch = () => {
      if (context.state === 'running') return;
      _resume(context, session).then(() => _setState(session, 'listening'));
    };
    context.addEventListener('statechange', watch);
    session.cleanup.push(() => context.removeEventListener('statechange', watch));
    _setState(session, 'listening');
  } catch (err) {
    _fail(session, err);
  }
}

// Browsers keep audio off until the page is clicked or a key is pressed.
async function _resume(context, session) {
  await _suspending;
  if (session.closed || context.state === 'running') return;
  await new Promise((resolve) => {
    const page = _platform.gestures();
    const events = ['pointerdown', 'keydown'];
    const wake = () => {
      Promise.resolve(context.resume()).then(check, () => {});
    };
    const done = () => {
      clearTimeout(nudge);
      events.forEach((name) => page.removeEventListener(name, wake, true));
      context.removeEventListener('statechange', check);
      resolve();
    };
    function check() {
      if (session.closed || context.state === 'running') done();
    }
    const nudge = setTimeout(() => _setState(session, 'needs-click'), 500);
    events.forEach((name) => page.addEventListener(name, wake, true));
    context.addEventListener('statechange', check);
    session.cleanup.push(done);
    wake();
  });
}

async function _hear(session, engine, frame) {
  if (session.closed || session.backlog >= MAX_BACKLOG) return;
  session.backlog++;
  try {
    const audio = session.resampler ? session.resampler.process(frame) : frame;
    const scores = await engine.model.predict16k(audio);
    if (session.closed || !engine.gate.check(scores, performance.now())) return;
    void engine.model.reset();
    _notify();
  } catch (err) {
    _fail(session, err);
  } finally {
    session.backlog--;
  }
}

function _notify() {
  while (_listeners.length) {
    const { owner, onWake } = _listeners[_listeners.length - 1];
    if (onWake?.(_phrase) !== false) return;
    stopPrivateWake(owner);
  }
}

function _close() {
  const session = _session;
  _session = null;
  if (!session) return;
  session.closed = true;
  session.cleanup.splice(0).reverse().forEach((fn) => { try { fn(); } catch (_) {} });
  if (_context?.state === 'running') {
    _suspending = Promise.resolve(_context.suspend()).catch(() => {}).then(() => { _suspending = null; });
  }
}

function _fail(session, err) {
  if (session.closed) return;
  const told = _listeners;
  _listeners = [];
  _close();
  const code = _errorCode(err);
  console.warn('[private-wake]', code, err?.message || err);
  told.forEach((l) => l.onError?.(code, WAKE_ERRORS[code]));
}
