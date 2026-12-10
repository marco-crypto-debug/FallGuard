import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WEB_DIR = path.resolve(__dirname, '..', 'web');

function stripJsonComments(src) {
  return src.replace(/^\s*\/\/.*$/gm, '').replace(/\/\*[\s\S]*?\*\//g, '');
}

function readWeb(rel) {
  return fs.readFileSync(path.join(WEB_DIR, rel), 'utf8');
}

function extractInlineScripts(html) {
  const scripts = [];
  const re = /<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/gi;
  let m;
  while ((m = re.exec(html)) !== null) {
    scripts.push(m[1]);
  }
  return scripts;
}

test('web/wrangler.jsonc configures fallguard-web static assets', () => {
  const raw = readWeb('wrangler.jsonc');
  const cfg = JSON.parse(stripJsonComments(raw));
  assert.equal(cfg.name, 'fallguard-web');
  assert.equal(cfg.assets?.directory, '.');
});

test('web/manifest.webmanifest and PWA icons are valid', () => {
  const manifest = JSON.parse(readWeb('manifest.webmanifest'));
  assert.equal(manifest.display, 'standalone');
  assert.equal(manifest.lang, 'zh-Hant');
  assert.ok(Array.isArray(manifest.icons) && manifest.icons.length >= 2);

  for (const iconName of ['icon-192.png', 'icon-512.png']) {
    const iconPath = path.join(WEB_DIR, iconName);
    assert.ok(fs.existsSync(iconPath), `${iconName} must exist`);
    const bytes = fs.readFileSync(iconPath);
    assert.ok(bytes.length > 100, `${iconName} must be non-empty`);
    assert.deepEqual(
      [...bytes.subarray(0, 8)],
      [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a],
      `${iconName} must have valid PNG header`
    );
  }
});

test('web/sw.js syntax and push/notificationclick handlers', () => {
  const swSrc = readWeb('sw.js');
  new vm.Script(swSrc, { filename: 'web/sw.js' });

  const listeners = new Map();
  const shown = [];
  const opened = [];

  const swCtx = {
    self: null,
    clients: {
      matchAll: async () => [],
      openWindow: async (u) => {
        opened.push(u);
      },
    },
    registration: {
      showNotification: async (title, opts) => {
        shown.push({ title, opts });
      },
    },
    addEventListener(type, fn) {
      listeners.set(type, fn);
    },
  };
  swCtx.self = swCtx;
  vm.runInNewContext(swSrc, swCtx);

  assert.ok(listeners.has('push'), 'sw.js must register push handler');
  assert.ok(listeners.has('notificationclick'), 'sw.js must register notificationclick handler');

  let waitPromise = null;
  listeners.get('push')({
    data: {
      json: () => ({
        title: '緊急跌倒警報',
        body: '偵測到疑似跌倒',
        alert_id: 'alert-sw-1',
        tag: 'fallguard-alert',
        url: '/',
      }),
      text: () => '緊急跌倒警報',
    },
    waitUntil: (p) => {
      waitPromise = p;
    },
  });
  return Promise.resolve(waitPromise).then(async () => {
    assert.equal(shown.length, 1);
    assert.equal(shown[0].title, '緊急跌倒警報');
    assert.equal(shown[0].opts.requireInteraction, true);

    let clickWait = null;
    listeners.get('notificationclick')({
      notification: { data: { url: '/' }, close: () => {} },
      waitUntil: (p) => {
        clickWait = p;
      },
    });
    await Promise.resolve(clickWait);
    assert.ok(opened.length >= 1);
  });
});

test('web/index.html static contract: D-pad directions, controls, iOS guidance, Traditional Chinese, valid JS', () => {
  const html = readWeb('index.html');
  assert.ok(html.includes('lang="zh-Hant"'));

  // Inline script parses cleanly
  const scripts = extractInlineScripts(html);
  assert.ok(scripts.length >= 1, 'Expected inline <script> in web/index.html');
  for (const s of scripts) {
    new vm.Script(s, { filename: 'web/index.html' });
  }

  // Required UI controls
  for (const id of ['detectBtn', 'notifyBtn', 'testNotifyBtn', 'muteAlarmBtn', 'cancelAlertBtn', 'ackAlertBtn']) {
    assert.ok(html.includes(`id="${id}"`), `Missing #${id} in web/index.html`);
  }
  assert.ok(
    html.includes('id="reselectBtn"') || html.includes('id="reselectTargetBtn"'),
    'Missing #reselectBtn / #reselectTargetBtn in web/index.html'
  );
  assert.ok(html.includes('重新選擇目標'));
  assert.ok(html.includes('reselect_target'));
  assert.ok(html.includes('locked_target_id'));
  assert.ok(html.includes('target_locked'));

  // D-pad ↑ dtilt="90", ↓ dtilt="-90"
  assert.match(html, /data-dpan="0"\s+data-dtilt="90"[^>]*>↑</);
  assert.match(html, /data-dpan="0"\s+data-dtilt="-90"[^>]*>↓</);

  // Traditional Chinese labels & iOS guidance
  assert.ok(html.includes('啟用手機推播與警報音效'));
  assert.ok(html.includes('測試推播與音效'));
  assert.ok(html.includes('靜音警報音效'));
  assert.ok(html.includes('加入主畫面'));
  assert.ok(html.includes("'Notification' in window"));
  assert.ok(html.includes('alert_id'));
  assert.ok(html.includes('pre_fall'));
  assert.ok(html.includes('falling'));
  assert.ok(html.includes('跌倒前兆'));
  assert.ok(html.includes('正在跌倒'));
});

function createDomSandbox({ hasNotification = true, userAgent = 'Mozilla/5.0', standalone = true } = {}) {
  const html = readWeb('index.html');
  const script = extractInlineScripts(html).join('\n');

  const elements = new Map();
  const classListFor = (el) => ({
    toggle(cls, force) {
      if (force === undefined) {
        if (el._classes.has(cls)) el._classes.delete(cls);
        else el._classes.add(cls);
      } else if (force) {
        el._classes.add(cls);
      } else {
        el._classes.delete(cls);
      }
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
      disabled: false,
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

  // Pre-seed IDs from HTML
  for (const m of html.matchAll(/id="([^"]+)"/g)) {
    elements.set(m[1], makeEl(m[1]));
  }
  elements.get('workerUrlInput').value = 'https://fallguard-relay.marcoattck.workers.dev';
  elements.get('roomInput').value = 'default';
  elements.get('graceRange').value = '0';

  const dpadBtns = [];
  for (const m of html.matchAll(/data-dpan="([^"]+)"\s+data-dtilt="([^"]+)"/g)) {
    dpadBtns.push(makeEl('', { dpan: m[1], dtilt: m[2] }));
  }

  const notifications = [];
  const swNotifications = [];
  const fetchCalls = [];
  let mockStateResponse = { ok: false, status: 503, json: async () => ({}) };
  let oscStartCount = 0;
  let oscStopCount = 0;
  let audioCtxCreated = 0;

  class FakeAudioContext {
    constructor() {
      audioCtxCreated++;
      this.state = 'running';
      this.currentTime = 0;
      this.destination = {};
    }
    async resume() {
      this.state = 'running';
    }
    createBuffer() {
      return {};
    }
    createBufferSource() {
      return {
        buffer: null,
        connect() {},
        start() {},
      };
    }
    createOscillator() {
      return {
        type: 'sine',
        frequency: { setValueAtTime() {}, value: 880 },
        connect() {},
        start() {
          oscStartCount++;
        },
        stop() {
          oscStopCount++;
        },
      };
    }
    createGain() {
      return {
        gain: {
          value: 0,
          setValueAtTime() {},
          exponentialRampToValueAtTime() {},
          linearRampToValueAtTime() {},
        },
        connect() {},
      };
    }
  }

  const intervals = new Map();
  let nextTimerId = 1;
  const localStorageMap = new Map();

  const windowObj = {
    location: { search: '', href: 'https://fallguard-web.marcoattck.workers.dev/' },
    AudioContext: FakeAudioContext,
    webkitAudioContext: FakeAudioContext,
    matchMedia: () => ({ matches: standalone }),
    PushManager: function PushManager() {},
    localStorage: {
      getItem: (k) => (localStorageMap.has(k) ? localStorageMap.get(k) : null),
      setItem: (k, v) => localStorageMap.set(k, String(v)),
    },
    navigator: {
      userAgent,
      standalone,
      vibrate: () => true,
      serviceWorker: {
        register: async () => ({
          showNotification: async (title, opts) => {
            swNotifications.push({ title, opts });
          },
          pushManager: {
            getSubscription: async () => null,
            subscribe: async () => ({
              endpoint: 'https://push.example.test/1',
              toJSON: () => ({
                endpoint: 'https://push.example.test/1',
                keys: { p256dh: 'BAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA', auth: 'AAAAAAAAAAAAAAAAAAAAAA' },
              }),
            }),
          },
        }),
      },
    },
    document: {
      getElementById: (id) => {
        if (!elements.has(id)) elements.set(id, makeEl(id));
        return elements.get(id);
      },
      querySelectorAll: (sel) => (sel.includes('data-dpan') ? dpadBtns : []),
    },
    WebSocket: class {
      static OPEN = 1;
      constructor() {
        this.readyState = 0;
      }
      close() {}
      send() {}
    },
    fetch: async (url, init = {}) => {
      fetchCalls.push({ url: String(url), init });
      if (String(url).includes('/api/state')) {
        return mockStateResponse;
      }
      if (String(url).includes('/api/command')) {
        return { ok: true, status: 200, json: async () => ({ ok: true, queued: { id: 'cmd-1', type: 'ok' } }) };
      }
      return { ok: false, status: 503, json: async () => ({}) };
    },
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

  if (hasNotification) {
    windowObj.Notification = class FakeNotification {
      static permission = 'granted';
      static requestPermission = async () => 'granted';
      constructor(title, opts) {
        notifications.push({ title, opts });
      }
    };
  }

  windowObj.window = windowObj;
  windowObj.globalThis = windowObj;

  const ctx = vm.createContext(windowObj);
  vm.runInContext(script, ctx, { filename: 'web/index.html' });

  return {
    elements,
    intervals,
    notifications,
    swNotifications,
    fetchCalls,
    setMockState: (stateObj) => {
      mockStateResponse = { ok: true, status: 200, json: async () => stateObj };
    },
    getAudioStats: () => ({ audioCtxCreated, oscStartCount, oscStopCount }),
    cleanup: () => intervals.clear(),
  };
}

test('web/index.html #detectBtn 4-state sync, immediate grace=0 alert & optional grace>0 countdown, audio stop', async () => {
  const sb = createDomSandbox({ hasNotification: true });
  try {
    const detectBtn = sb.elements.get('detectBtn');
    const demoModeBtn = sb.elements.get('demoModeBtn');
    const simFallBtn = sb.elements.get('simFallBtn');
    const cancelAlertBtn = sb.elements.get('cancelAlertBtn');
    const notifyBtn = sb.elements.get('notifyBtn');
    const graceRange = sb.elements.get('graceRange');
    const applyGraceBtn = sb.elements.get('applyGraceBtn');

    // Grant/setup push & audio via notifyBtn gesture
    await notifyBtn.click();

    // Enter demoMode -> standby state
    await demoModeBtn.click();
    assert.ok(detectBtn.textContent.includes('開始偵測跌倒'));

    // Click #detectBtn -> monitoring state
    await detectBtn.click();
    assert.ok(detectBtn.textContent.includes('停止偵測跌倒'));
    assert.ok(detectBtn.textContent.includes('監察中'));

    // 1. Default grace_total === 0 -> simFallBtn triggers IMMEDIATE alert without grace countdown
    await simFallBtn.click();
    assert.ok(detectBtn.textContent.includes('已觸發跌倒警報'), `Expected immediate alert at grace=0, got: ${detectBtn.textContent}`);
    const totalNotifs1 = sb.notifications.length + sb.swNotifications.length;
    assert.ok(totalNotifs1 >= 1, 'Immediate alert with new alert_id must trigger browser/SW Notification');
    assert.ok(sb.getAudioStats().oscStartCount >= 1, 'Immediate alert must trigger Web Audio alarm');

    // Cancel alert stops alarm & returns to monitoring
    const activeIntervalsBefore = sb.intervals.size;
    await cancelAlertBtn.click();
    assert.ok(detectBtn.textContent.includes('停止偵測跌倒'));
    assert.ok(sb.intervals.size <= activeIntervalsBefore);

    // 2. Setting #graceRange=8 + #applyGraceBtn -> simFallBtn enters grace countdown -> ticks -> alert
    graceRange.value = '8';
    await applyGraceBtn.click();
    await simFallBtn.click();
    assert.ok(detectBtn.textContent.includes('疑似跌倒'), `Expected grace label when grace=8, got: ${detectBtn.textContent}`);

    for (let i = 0; i < 18; i++) {
      for (const { fn, ms } of sb.intervals.values()) {
        if (ms === 500) fn();
      }
    }
    assert.ok(detectBtn.textContent.includes('已觸發跌倒警報'), `Expected alert after grace expiry, got: ${detectBtn.textContent}`);
    await cancelAlertBtn.click();
  } finally {
    sb.cleanup();
  }
});

test('web/index.html postureMap renders pre_fall and falling in Traditional Chinese', async () => {
  const sb = createDomSandbox({ hasNotification: true });
  try {
    const mPosture = sb.elements.get('mPosture');
    const connectBtn = sb.elements.get('connectBtn');
    sb.setMockState({
      ok: true,
      pi_online: true,
      telemetry: { status: 'alert', posture: 'pre_fall', alert_active: true, alert_id: 'a-pf-1' },
      events: [],
    });
    await connectBtn.click();
    await new Promise((r) => setTimeout(r, 15));
    assert.ok(mPosture.textContent.includes('跌倒前兆'), `Expected 跌倒前兆 for pre_fall, got: ${mPosture.textContent}`);

    sb.setMockState({
      ok: true,
      pi_online: true,
      telemetry: { status: 'alert', posture: 'falling', alert_active: true, alert_id: 'a-fl-2' },
      events: [],
    });
    await connectBtn.click();
    await new Promise((r) => setTimeout(r, 15));
    assert.ok(mPosture.textContent.includes('正在跌倒'), `Expected 正在跌倒 for falling, got: ${mPosture.textContent}`);
  } finally {
    sb.cleanup();
  }
});

test('web/index.html #reselectBtn / reselect_target command dispatch and locked_target_id UI sync', async () => {
  const sb = createDomSandbox({ hasNotification: true });
  try {
    const html = readWeb('index.html');
    const reselectId = html.includes('id="reselectBtn"') ? 'reselectBtn' : 'reselectTargetBtn';
    const reselectBtn = sb.elements.get(reselectId);
    assert.ok(reselectBtn, `Expected #${reselectId} element`);

    // Verify locked_target_id / target_locked UI sync via /api/state poll
    sb.setMockState({
      ok: true,
      pi_online: true,
      telemetry: {
        device: 'HKUAI',
        status: 'standby',
        posture: 'tracking',
        tracking_enabled: true,
        fall_detection_enabled: false,
        target_locked: true,
        locked_target_id: 7,
      },
      events: [],
    });
    const connectBtn = sb.elements.get('connectBtn');
    await connectBtn.click();
    await new Promise((r) => setTimeout(r, 15));
    const allTextLocked = [...sb.elements.values()].map((e) => e.textContent).join('\n');
    assert.ok(
      allTextLocked.includes('已鎖定目標 #7') || allTextLocked.includes('#7'),
      `Expected locked target #7 in UI, got:\n${allTextLocked}`
    );

    // Click reselect button -> dispatches { type: 'reselect_target' } to /api/command
    sb.fetchCalls.length = 0;
    await reselectBtn.click();
    const cmdCall = sb.fetchCalls.find((c) => c.url.includes('/api/command'));
    assert.ok(cmdCall, 'Clicking reselect button must POST to /api/command');
    const body = JSON.parse(cmdCall.init.body);
    assert.equal(body.type, 'reselect_target');
  } finally {
    sb.cleanup();
  }
});

test('web/index.html iOS Safari non-standalone safe degradation (no ReferenceError when Notification missing)', () => {
  const sb = createDomSandbox({
    hasNotification: false,
    userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1',
    standalone: false,
  });
  try {
    const allText = [...sb.elements.values()].map((e) => e.textContent).join('\n');
    assert.ok(allText.includes('加入主畫面') || allText.includes('不支援'), 'Must display iOS standalone guidance or unsupported status');
  } finally {
    sb.cleanup();
  }
});
