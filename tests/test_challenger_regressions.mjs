import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, '..');
const WORKER_PATH = path.join(ROOT, 'worker', 'worker.js');
const WEB_INDEX_PATH = path.join(ROOT, 'web', 'index.html');

const NativeResponse = globalThis.Response;
class CompatResponse {
  constructor(body, init = {}) {
    if (init && init.status === 101 && init.webSocket) {
      this.status = 101;
      this.ok = false;
      this.webSocket = init.webSocket;
      this.headers = new Headers(init.headers || {});
      return this;
    }
    return new NativeResponse(body, init);
  }
}
globalThis.Response = CompatResponse;

class AsyncMemoryStorage {
  constructor(delayMs = 2) {
    this.map = new Map();
    this.delayMs = delayMs;
  }
  async get(key) {
    return this.map.has(key) ? structuredClone(this.map.get(key)) : undefined;
  }
  async put(key, val) {
    if (this.delayMs > 0) await new Promise((r) => setTimeout(r, this.delayMs));
    this.map.set(key, structuredClone(val));
  }
  async delete(key) {
    if (this.delayMs > 0) await new Promise((r) => setTimeout(r, this.delayMs));
    return this.map.delete(key);
  }
  async list(opts = {}) {
    const prefix = opts.prefix || '';
    const out = new Map();
    for (const [k, v] of [...this.map.entries()].sort()) {
      if (k.startsWith(prefix)) out.set(k, structuredClone(v));
    }
    return out;
  }
}

function createAsyncCtx(delayMs = 2) {
  const storage = new AsyncMemoryStorage(delayMs);
  let chain = Promise.resolve();
  return {
    storage,
    blockConcurrencyWhile(fn) {
      const next = chain.then(() => fn());
      chain = next.catch(() => {});
      return next;
    },
    waitUntil() {},
  };
}

function makeSub(idx) {
  const p256dh = new Uint8Array(65);
  p256dh[0] = 0x04;
  p256dh[1] = (idx >> 8) & 0xff;
  p256dh[2] = idx & 0xff;
  const auth = new Uint8Array(16);
  auth[0] = idx & 0xff;
  return {
    endpoint: `https://push.example.test/sub-${idx}`,
    keys: {
      p256dh: Buffer.from(p256dh).toString('base64url'),
      auth: Buffer.from(auth).toString('base64url'),
    },
  };
}

test('worker /api/pi/alert rejects non-object JSON payloads (null, array, primitive) with 400 instead of crashing', async () => {
  const { FallGuardRoom } = await import(pathToFileURL(WORKER_PATH).href);
  const room = new FallGuardRoom(createAsyncCtx(0), {});

  for (const payload of ['null', '[]', '123', '"str"']) {
    const res = await room.fetch(
      new Request('https://w.test/api/pi/alert', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: payload,
      })
    );
    assert.equal(res.status, 400, `Expected 400 for /api/pi/alert body=${payload}, got ${res.status}`);
  }
});

test('worker concurrent /api/push/subscribe enforces MAX_PUSH_SUBSCRIPTIONS (50) across async storage', async () => {
  const { FallGuardRoom } = await import(pathToFileURL(WORKER_PATH).href);
  const room = new FallGuardRoom(createAsyncCtx(2), {});

  for (let i = 1; i <= 50; i++) {
    const res = await room.fetch(
      new Request('https://w.test/api/push/subscribe', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(makeSub(i)),
      })
    );
    assert.equal(res.status, 200);
  }
  assert.equal(room.subscriptions.size, 50);

  await Promise.all(
    [51, 52, 53, 54].map((i) =>
      room.fetch(
        new Request('https://w.test/api/push/subscribe', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(makeSub(i)),
        })
      )
    )
  );
  assert.ok(
    room.subscriptions.size <= 50,
    `Expected subscriptions.size <= 50 after concurrent subscribes, got ${room.subscriptions.size}`
  );
});

test('web console exiting demoMode while alarm is ringing stops alarm loop and resets alarm badge', async () => {
  const html = fs.readFileSync(WEB_INDEX_PATH, 'utf8');
  const scriptSrc = [...html.matchAll(/<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/gi)]
    .map((m) => m[1])
    .join('\n');

  const elements = new Map();
  const classListFor = (el) => ({
    toggle(cls, force) {
      if (force === undefined) el._classes.has(cls) ? el._classes.delete(cls) : el._classes.add(cls);
      else if (force) el._classes.add(cls);
      else el._classes.delete(cls);
      el.className = [...el._classes].join(' ');
    },
    add(...cls) {
      cls.forEach((c) => el._classes.add(c));
      el.className = [...el._classes].join(' ');
    },
    remove(...cls) {
      cls.forEach((c) => el._classes.delete(c));
      el.className = [...el._classes].join(' ');
    },
    contains(cls) {
      return el._classes.has(cls);
    },
  });
  function makeEl(id = '', dataset = {}) {
    const el = {
      id,
      value: '',
      textContent: '',
      innerHTML: '',
      className: '',
      style: {},
      dataset,
      _classes: new Set(),
      _listeners: new Map(),
      addEventListener(type, fn) {
        if (!this._listeners.has(type)) this._listeners.set(type, []);
        this._listeners.get(type).push(fn);
      },
      async click() {
        for (const fn of this._listeners.get('click') || []) {
          await fn({ currentTarget: this, target: this });
        }
      },
    };
    el.classList = classListFor(el);
    return el;
  }
  for (const m of html.matchAll(/id="([^"]+)"/g)) elements.set(m[1], makeEl(m[1]));
  elements.get('workerUrlInput').value = 'https://fallguard-relay.marcoattck.workers.dev';
  elements.get('roomInput').value = 'default';
  elements.get('graceRange').value = '8';

  const intervals = new Map();
  let nextTimerId = 1;
  const localStorageMap = new Map();

  class FakeAudioContext {
    constructor() {
      this.state = 'running';
      this.currentTime = 0;
      this.destination = {};
    }
    async resume() {}
    createBuffer() { return {}; }
    createBufferSource() { return { buffer: null, connect() {}, start() {} }; }
    createOscillator() {
      return { type: 'sine', frequency: { setValueAtTime() {} }, connect() {}, start() {}, stop() {} };
    }
    createGain() {
      return { gain: { setValueAtTime() {}, exponentialRampToValueAtTime() {} }, connect() {} };
    }
  }

  const win = {
    location: { search: '', href: 'https://fallguard-web.marcoattck.workers.dev/' },
    AudioContext: FakeAudioContext,
    webkitAudioContext: FakeAudioContext,
    matchMedia: () => ({ matches: true }),
    localStorage: {
      getItem: (k) => localStorageMap.get(k) ?? null,
      setItem: (k, v) => localStorageMap.set(k, String(v)),
    },
    navigator: { userAgent: 'Mozilla/5.0', standalone: true, vibrate: () => true },
    document: {
      getElementById: (id) => (elements.has(id) ? elements.get(id) : (elements.set(id, makeEl(id)), elements.get(id))),
      querySelectorAll: () => [],
    },
    WebSocket: class {
      static OPEN = 1;
      constructor() { this.readyState = 0; }
      close() {}
      send() {}
    },
    fetch: async () => ({ ok: false, status: 503, json: async () => ({}) }),
    URL: { createObjectURL: () => 'blob:mock', revokeObjectURL: () => {} },
    Blob,
    URLSearchParams,
    setInterval: (fn, ms) => {
      const id = nextTimerId++;
      intervals.set(id, { fn, ms });
      return id;
    },
    clearInterval: (id) => intervals.delete(id),
    setTimeout: () => 0,
    clearTimeout: () => {},
  };
  win.window = win;
  win.self = win;
  vm.runInNewContext(scriptSrc, win, { filename: 'web/index.html' });

  await elements.get('demoModeBtn').click();
  await elements.get('simFallBtn').click();
  for (let i = 0; i < 18; i++) {
    for (const { fn, ms } of intervals.values()) if (ms === 500) fn();
  }
  assert.equal(elements.get('alarmStateText').textContent, '警報音效：警報響鈴中');

  // Exit demo mode while real relay is offline (503)
  await elements.get('demoModeBtn').click();
  const alarmLoopStillActive = [...intervals.values()].some((v) => v.ms === 1600);
  assert.equal(alarmLoopStillActive, false, 'Alarm interval must stop when exiting demoMode');
  assert.equal(elements.get('alarmStateText').textContent, '警報音效：待機');
});
