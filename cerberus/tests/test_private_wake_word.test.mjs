// Private wake word: the real vendored runtime and model hear real (synthetic)
// speech, the microphone is let go when it should be, and nothing falls back to
// the browser's cloud speech service.

import { test, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const ROOT = new URL('../', import.meta.url);
const wake = await import(new URL('static/js/privateWakeWord.js', ROOT).href);
const { _platform } = wake;

const BUILT_IN = { custom: false, phrase: 'Hey Jarvis', url: '/static/lib/wakeword/hey_jarvis.onnx' };
const FRAME = 1280; // 80 ms at 16 kHz

function speech(name) {
  const wav = readFileSync(new URL(`tests/fixtures/wakeword/${name}.wav`, ROOT));
  const pcm = new Int16Array(wav.buffer.slice(wav.byteOffset + 44, wav.byteOffset + wav.length));
  return Float32Array.from(pcm, (v) => v / 32768);
}

function upsample(audio, times) {
  const out = new Float32Array(audio.length * times);
  for (let i = 0; i < out.length; i++) {
    const at = i / times;
    const left = Math.floor(at);
    const next = audio[Math.min(left + 1, audio.length - 1)];
    out[i] = audio[left] + (next - audio[left]) * (at - left);
  }
  return out;
}

const pc = { tracks: [], taps: [], contexts: [], asked: [] };

class FakeContext extends EventTarget {
  constructor(state = 'running', sampleRate = 16000) {
    super();
    Object.assign(this, { state, sampleRate, locked: state !== 'running' });
    this.audioWorklet = { addModule: async (url) => { this.module = url; } };
    pc.contexts.push(this);
  }
  _set(state) { this.state = state; this.dispatchEvent(new Event('statechange')); }
  async resume() { if (!this.locked) this._set('running'); }
  async suspend() { this._set('suspended'); }
  createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
}

const page = new EventTarget();
let nextContext = () => new FakeContext();
Object.assign(_platform, {
  supported: () => true,
  getInfo: async () => { pc.asked.push('info'); return BUILT_IN; },
  loadBytes: async (url) => {
    pc.asked.push(url);
    return new Uint8Array(readFileSync(new URL(`.${url}`, ROOT)));
  },
  getUserMedia: async () => {
    const track = { live: true, stop() { this.live = false; } };
    pc.tracks.push(track);
    return { getTracks: () => [track] };
  },
  createContext: () => nextContext(),
  createTap: (_context, options) => {
    const tap = { port: {}, size: options.processorOptions.size, disconnect() {} };
    pc.taps.push(tap);
    return tap;
  },
  gestures: () => page,
});

const until = async (done, what) => {
  for (let i = 0; i < 600; i++) {
    if (done()) return;
    await new Promise((r) => setTimeout(r, 5));
  }
  assert.fail(`timed out waiting for ${what}`);
};

async function listen(owner = 'home') {
  const heard = { wakes: [], errors: [], states: [] };
  wake.startPrivateWake(owner, {
    onWake: (phrase) => { heard.wakes.push(phrase); },
    onError: (code) => { heard.errors.push(code); },
    onState: (state) => { heard.states.push(state); },
  });
  await until(() => wake.isPrivateWakeListening() || heard.errors.length, 'the listener');
  return heard;
}

async function play(audio) {
  const tap = pc.taps.at(-1);
  for (let i = 0; i + tap.size <= audio.length; i += tap.size) {
    tap.port.onmessage?.({ data: audio.slice(i, i + tap.size) });
    await new Promise((r) => setTimeout(r, 2)); // let each step finish, as real time would
  }
  await new Promise((r) => setTimeout(r, 60));
}

afterEach(() => {
  wake.stopPrivateWake('home');
  wake.stopPrivateWake('command-center');
});

test('it hears "Hey Jarvis" and not "Hey Cerberus"', async () => {
  const heard = await listen();
  assert.equal(pc.taps.at(-1).size, FRAME);
  await play(speech('hey_cerberus'));
  assert.deepEqual(heard.wakes, []);
  await play(speech('hey_jarvis'));
  assert.deepEqual(heard.wakes, ['Hey Jarvis']);
  assert.deepEqual(heard.states, ['loading', 'listening']);
});

test('it hears the phrase from a microphone running at 48 kHz', async () => {
  pc.contexts.at(-1).sampleRate = 48000;
  const heard = await listen();
  assert.equal(pc.taps.at(-1).size, FRAME * 3);
  await play(upsample(speech('hey_jarvis'), 3));
  assert.deepEqual(heard.wakes, ['Hey Jarvis']);
  pc.contexts.at(-1).sampleRate = 16000;
});

test('stopping lets go of the microphone, and it can start again', async () => {
  await listen();
  const first = pc.tracks.at(-1);
  wake.stopPrivateWake('home');
  assert.equal(first.live, false);
  assert.equal(wake.isPrivateWakeListening(), false);
  const heard = await listen();
  assert.notEqual(pc.tracks.at(-1), first);
  await play(speech('hey_jarvis'));
  assert.deepEqual(heard.wakes, ['Hey Jarvis']);
});

test('stopping while it is still starting never leaves the microphone open', async () => {
  wake.startPrivateWake('home', {});
  wake.stopPrivateWake('home');
  await new Promise((r) => setTimeout(r, 50));
  assert.equal(pc.tracks.filter((t) => t.live).length, 0);
  assert.equal(wake.isPrivateWakeListening(), false);
});

test('a blocked microphone is reported once and nothing keeps listening', async () => {
  const real = _platform.getUserMedia;
  _platform.getUserMedia = async () => { throw Object.assign(new Error('no'), { name: 'NotAllowedError' }); };
  const heard = await listen();
  _platform.getUserMedia = real;
  assert.deepEqual(heard.errors, ['not-allowed']);
  assert.equal(wake.isPrivateWakeListening(), false);
});

test('unplugging the microphone is reported', async () => {
  const heard = await listen();
  pc.tracks.at(-1).onended();
  assert.deepEqual(heard.errors, ['mic-lost']);
  assert.equal(wake.isPrivateWakeListening(), false);
});

test('only the newest listener hears it, and one that has gone passes it on', async () => {
  const home = await listen('home');
  let gone = 0;
  wake.startPrivateWake('command-center', { onWake: () => { gone++; return false; } });
  await play(speech('hey_jarvis'));
  assert.equal(gone, 1);
  assert.deepEqual(home.wakes, ['Hey Jarvis']);
});

test('paused audio says a click is needed, and a click starts it', async () => {
  const context = pc.contexts.at(-1);
  await until(() => context.state === 'suspended', 'the last test to finish');
  context.locked = true;
  const states = [];
  wake.startPrivateWake('home', { onState: (s) => states.push(s) });
  await until(() => states.includes('needs-click'), 'needs-click');
  assert.equal(pc.tracks.filter((t) => t.live).length, 0);
  context.locked = false;
  page.dispatchEvent(new Event('pointerdown'));
  await until(() => wake.isPrivateWakeListening(), 'the listener');
  assert.deepEqual(states, ['loading', 'needs-click', 'listening']);
});

test('everything it loads comes from this Cerberus', () => {
  assert.deepEqual([...new Set(pc.asked)], ['info', BUILT_IN.url]);
  const own = readFileSync(new URL('static/js/privateWakeWord.js', ROOT), 'utf8');
  assert.doesNotMatch(own, /https?:\/\//);
  assert.doesNotMatch(own, /SpeechRecognition/);
});

test('it is off until switched on', () => {
  const store = new Map();
  globalThis.localStorage = { getItem: (k) => store.get(k) ?? null };
  assert.equal(wake.isPrivateWakeEnabled(), false);
  store.set('cerberus_voice_settings', '{"private_wake_enabled":true}');
  assert.equal(wake.isPrivateWakeEnabled(), true);
  store.set('cerberus_voice_settings', 'not json');
  assert.equal(wake.isPrivateWakeEnabled(), false);
  delete globalThis.localStorage;
});

test('while private wake is on, the home bar cannot open browser speech to wait for the phrase', () => {
  const home = readFileSync(new URL('static/js/cerberusVoiceMode.js', ROOT), 'utf8');
  const start = home.slice(home.indexOf('function _startRecognition('));
  assert.ok(start.indexOf("if (mode === 'wake' && _privateWake)") < start.indexOf('new SR()'));
  const privateStart = home.slice(home.indexOf('function _startPrivateWakeListening('), home.indexOf('function _startRecognition('));
  assert.doesNotMatch(privateStart, /_startWakeListening|_scheduleWakeRestart|new SR/);
});
