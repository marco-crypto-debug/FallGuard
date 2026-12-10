#!/usr/bin/env node
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { webcrypto } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const crypto = globalThis.crypto ?? webcrypto;

function parseArgs(argv) {
  const opts = {
    worker: 'https://fallguard-relay.marcoattck.workers.dev',
    web: 'https://hku-fallguard.pages.dev',
    room: 'default',
    skipBrowser: false,
    cdpPort: 9239,
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--worker' && argv[i + 1]) opts.worker = argv[++i].replace(/\/+$/, '');
    else if (a === '--web' && argv[i + 1]) opts.web = argv[++i].replace(/\/+$/, '');
    else if (a === '--room' && argv[i + 1]) opts.room = argv[++i];
    else if (a === '--skip-browser') opts.skipBrowser = true;
    else if (a === '--cdp-port' && argv[i + 1]) opts.cdpPort = Number(argv[++i]) || 9239;
  }
  return opts;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function b64urlEncode(buf) {
  return Buffer.from(buf)
    .toString('base64')
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=+$/g, '');
}

function b64urlDecode(str) {
  const pad = str.length % 4 === 0 ? '' : '='.repeat(4 - (str.length % 4));
  return new Uint8Array(Buffer.from(str.replace(/-/g, '+').replace(/_/g, '/') + pad, 'base64'));
}

async function fetchJson(url, init) {
  const res = await fetch(url, init);
  const text = await res.text();
  let json = null;
  try {
    json = JSON.parse(text);
  } catch {}
  return { status: res.status, ok: res.ok, json, text };
}

async function waitForState(worker, room, predicate, timeoutMs = 15000, label = 'state condition') {
  const deadline = Date.now() + timeoutMs;
  let last = null;
  while (Date.now() < deadline) {
    const { ok, json } = await fetchJson(`${worker}/api/state?room=${encodeURIComponent(room)}`, {
      cache: 'no-store',
    });
    if (ok && json) {
      last = json;
      if (predicate(json)) return json;
    }
    await sleep(300);
  }
  throw new Error(`Timed out waiting for ${label}; last state: ${JSON.stringify(last)}`);
}

async function sendCmd(worker, room, payload) {
  const res = await fetchJson(`${worker}/api/command?room=${encodeURIComponent(room)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  assert.equal(res.status, 200, `Command ${payload.type} failed: ${res.text}`);
  assert.equal(res.json?.ok, true);
  return res.json.queued;
}

function findChromeBinary() {
  const candidates = [
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/Applications/Chromium.app/Contents/MacOS/Chromium',
    '/usr/bin/google-chrome',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
  ];
  return candidates.find((p) => fs.existsSync(p)) || null;
}

class CDPClient {
  constructor(wsUrl) {
    this.ws = new WebSocket(wsUrl);
    this.id = 0;
    this.pending = new Map();
    this.ready = new Promise((resolve, reject) => {
      this.ws.addEventListener('open', resolve);
      this.ws.addEventListener('error', reject);
    });
    this.ws.addEventListener('message', (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) reject(new Error(JSON.stringify(msg.error)));
        else resolve(msg.result);
      }
    });
  }
  send(method, params = {}) {
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
  async eval(expression) {
    const r = await this.send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
    if (r.exceptionDetails) {
      throw new Error(`Browser eval error: ${JSON.stringify(r.exceptionDetails)}`);
    }
    return r.result?.value;
  }
  close() {
    try {
      this.ws.close();
    } catch {}
  }
}

async function verifyWebAssets(webUrl) {
  console.log(`[1/5] Checking live web assets at ${webUrl} ...`);
  for (const asset of ['', '/sw.js', '/manifest.webmanifest', '/icon-192.png', '/icon-512.png']) {
    const res = await fetch(`${webUrl}${asset}`, { cache: 'no-store' });
    assert.equal(res.status, 200, `Expected HTTP 200 for ${webUrl}${asset}, got ${res.status}`);
    if (asset === '/manifest.webmanifest') {
      const manifest = await res.json();
      assert.equal(manifest.display, 'standalone');
      assert.equal(manifest.lang, 'zh-Hant');
    } else if (asset.endsWith('.png')) {
      const buf = new Uint8Array(await res.arrayBuffer());
      assert.deepEqual([...buf.subarray(0, 8)], [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
    } else {
      await res.text();
    }
  }
  console.log('  ✓ Web assets verified (index.html, sw.js, manifest.webmanifest, icons)');
}

async function verifyWorkerAndPiTelemetry(worker, room) {
  console.log(`[2/5] Checking Worker health & live Pi telemetry (room=${room}) ...`);
  const health = await fetchJson(`${worker}/api/health`);
  assert.equal(health.status, 200);
  assert.equal(health.json?.ok, true);

  const state = await waitForState(
    worker,
    room,
    (s) => s.pi_online === true && s.telemetry?.camera_ok === true && s.telemetry?.servo_ok === true && Number(s.telemetry?.fps) > 0,
    15000,
    'live Pi telemetry (pi_online, camera_ok, servo_ok, fps > 0)'
  );
  assert.ok(state.telemetry.model, 'Expected telemetry.model for head tracking');
  assert.ok(state.telemetry.fall_detector_model, 'Expected telemetry.fall_detector_model for fall detection');
  console.log(
    `  ✓ Live Pi online: status=${state.telemetry.status}, fps=${state.telemetry.fps}, pan=${state.telemetry.pan}, tilt=${state.telemetry.tilt}, head=${state.telemetry.model}, fall=${state.telemetry.fall_detector_model}`
  );
  return state;
}

async function verifyPushLifecycle(worker, room) {
  console.log(`[3/5] Checking live Web Push lifecycle (room=${room}) ...`);
  const vapid = await fetchJson(`${worker}/api/push/vapid-key?room=${encodeURIComponent(room)}`);
  assert.equal(vapid.status, 200);
  assert.equal(vapid.json?.ok, true);
  const rawPub = b64urlDecode(vapid.json.publicKey);
  assert.equal(rawPub.length, 65);
  assert.equal(rawPub[0], 0x04);

  const kp = await crypto.subtle.generateKey({ name: 'ECDH', namedCurve: 'P-256' }, true, ['deriveBits']);
  const clientPub = new Uint8Array(await crypto.subtle.exportKey('raw', kp.publicKey));
  const clientAuth = crypto.getRandomValues(new Uint8Array(16));
  const testEndpoint = `https://updates.push.services.mozilla.com/wpush/v2/fallguard-e2e-${Date.now()}`;

  try {
    const subRes = await fetchJson(`${worker}/api/push/subscribe?room=${encodeURIComponent(room)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        endpoint: testEndpoint,
        keys: { p256dh: b64urlEncode(clientPub), auth: b64urlEncode(clientAuth) },
        ua: 'FallGuard-E2E',
      }),
    });
    assert.equal(subRes.status, 200, `subscribe failed: ${subRes.text}`);
    assert.equal(subRes.json?.ok, true);

    const testRes = await fetchJson(`${worker}/api/push/test?room=${encodeURIComponent(room)}`, {
      method: 'POST',
    });
    assert.equal(testRes.status, 200, `push/test failed: ${testRes.text}`);
    assert.equal(testRes.json?.ok, true);
    console.log('  ✓ Web Push subscribe + test dispatch verified');
  } finally {
    const unsubRes = await fetchJson(`${worker}/api/push/unsubscribe?room=${encodeURIComponent(room)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ endpoint: testEndpoint }),
    });
    assert.equal(unsubRes.status, 200);
    console.log('  ✓ Web Push test subscription cleaned up');
  }
}

async function verifyCommandRoundTrip(worker, room) {
  console.log(`[4/5] Checking full Pi command round-trip (room=${room}) ...`);
  // 1. center_gimbal
  const c1 = await sendCmd(worker, room, { type: 'center_gimbal' });
  const sCenter = await waitForState(
    worker,
    room,
    (s) => s.telemetry?.last_cmd_ack?.id === c1.id,
    10000,
    'center_gimbal ACK'
  );
  assert.equal(sCenter.telemetry.last_cmd_ack.ok, true);
  assert.ok(Math.abs(sCenter.telemetry.pan - 2048) <= 20);
  assert.ok(Math.abs(sCenter.telemetry.tilt - 2048) <= 20);

  // 1b. reselect_target
  const cReselect = await sendCmd(worker, room, { type: 'reselect_target' });
  const sReselect = await waitForState(
    worker,
    room,
    (s) => s.telemetry?.last_cmd_ack?.id === cReselect.id,
    10000,
    'reselect_target ACK'
  );
  assert.equal(sReselect.telemetry.last_cmd_ack.ok, true);
  assert.ok('target_locked' in sReselect.telemetry, 'Expected target_locked field in telemetry');
  assert.ok('locked_target_id' in sReselect.telemetry, 'Expected locked_target_id field in telemetry');

  // 2. toggle_detection(false) -> standby
  const cOff = await sendCmd(worker, room, { type: 'toggle_detection', enabled: false });
  const sOff = await waitForState(
    worker,
    room,
    (s) => s.telemetry?.last_cmd_ack?.id === cOff.id && s.telemetry?.status === 'standby',
    10000,
    'standby status'
  );
  assert.equal(sOff.telemetry.fall_detection_enabled, false);
  assert.ok(['tracking', 'none'].includes(sOff.telemetry.posture), `Unexpected standby posture: ${sOff.telemetry.posture}`);

  // 3. toggle_detection(true) -> monitoring
  const cOn = await sendCmd(worker, room, { type: 'toggle_detection', enabled: true });
  await waitForState(
    worker,
    room,
    (s) => s.telemetry?.last_cmd_ack?.id === cOn.id && s.telemetry?.status === 'monitoring',
    10000,
    'monitoring status'
  );

  // 4. simulate_fall -> immediate alert (grace=0) or grace -> alert with alert_id
  const cSim = await sendCmd(worker, room, { type: 'simulate_fall' });
  const sAfterSim = await waitForState(
    worker,
    room,
    (s) => s.telemetry?.last_cmd_ack?.id === cSim.id && ['grace', 'alert'].includes(s.telemetry?.status),
    10000,
    'grace or immediate alert state after simulate_fall'
  );
  const graceTotal = Number(sAfterSim.telemetry.grace_total ?? 0);
  if (graceTotal <= 0) {
    assert.equal(sAfterSim.telemetry.status, 'alert', 'grace=0 must trigger immediate alert on simulate_fall');
  }
  const sAlert = await waitForState(
    worker,
    room,
    (s) => s.telemetry?.status === 'alert' && s.telemetry?.alert_active === true && Boolean(s.telemetry?.alert_id),
    (graceTotal + 8) * 1000,
    'alert state with alert_id'
  );
  assert.ok(sAlert.telemetry.alert_id);

  // 5. cancel_alert
  const cCancel = await sendCmd(worker, room, { type: 'cancel_alert' });
  await waitForState(
    worker,
    room,
    (s) => s.telemetry?.last_cmd_ack?.id === cCancel.id && s.telemetry?.alert_active === false,
    10000,
    'cancel_alert clearing alert_active'
  );

  // 6. Optional set_grace > 0 countdown -> cancel_alert -> restore set_grace(0)
  const cGrace3 = await sendCmd(worker, room, { type: 'set_grace', seconds: 3 });
  await waitForState(worker, room, (s) => s.telemetry?.last_cmd_ack?.id === cGrace3.id, 10000, 'set_grace=3 ACK');
  const cSimGrace = await sendCmd(worker, room, { type: 'simulate_fall' });
  await waitForState(
    worker,
    room,
    (s) => s.telemetry?.last_cmd_ack?.id === cSimGrace.id && s.telemetry?.status === 'grace',
    10000,
    'grace countdown when grace_total=3'
  );
  const cCancel2 = await sendCmd(worker, room, { type: 'cancel_alert' });
  await waitForState(
    worker,
    room,
    (s) => s.telemetry?.last_cmd_ack?.id === cCancel2.id && s.telemetry?.alert_active === false,
    10000,
    'cancel_alert after grace countdown'
  );
  const cGrace0 = await sendCmd(worker, room, { type: 'set_grace', seconds: 0 });
  await waitForState(worker, room, (s) => s.telemetry?.last_cmd_ack?.id === cGrace0.id, 10000, 'set_grace=0 restore ACK');

  console.log('  ✓ Command round-trip verified (center -> reselect -> standby -> monitoring -> immediate alert -> optional grace -> cancel)');
}

async function verifyBrowserConsole({ web, worker, room, cdpPort }) {
  const chromePath = findChromeBinary();
  if (!chromePath) {
    throw new Error('Chrome/Chromium binary not found; pass --skip-browser to skip CDP check');
  }
  console.log(`[5/5] Checking headless Chrome CDP console at ${web} ...`);
  const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), 'fg-e2e-chrome-'));
  const targetUrl = `${web}/?worker=${encodeURIComponent(worker)}&room=${encodeURIComponent(room)}`;
  const chrome = spawn(
    chromePath,
    [
      '--headless=new',
      '--disable-gpu',
      '--no-first-run',
      '--no-default-browser-check',
      '--autoplay-policy=no-user-gesture-required',
      `--remote-debugging-port=${cdpPort}`,
      `--user-data-dir=${profileDir}`,
      'about:blank',
    ],
    { stdio: 'ignore' }
  );

  let cdp = null;
  try {
    let page = null;
    for (let i = 0; i < 40; i++) {
      try {
        const res = await fetch(`http://127.0.0.1:${cdpPort}/json/list`);
        if (res.ok) {
          page = (await res.json()).find((t) => t.type === 'page' && t.webSocketDebuggerUrl);
          if (page) break;
        }
      } catch {}
      await sleep(250);
    }
    assert.ok(page, 'Chrome CDP failed to expose page target');

    cdp = new CDPClient(page.webSocketDebuggerUrl);
    await cdp.ready;
    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');
    await cdp.send('Browser.grantPermissions', {
      origin: web,
      permissions: ['notifications'],
    });

    // Inject telemetry hooks BEFORE navigating to targetUrl so page scripts see hooked APIs
    const hookScript = `(() => {
      if (window.__fgTest) return;
      window.__fgTest = { notifs: [], swNotifs: [], audioStarts: 0 };
      const OrigNotif = window.Notification;
      if (OrigNotif) {
        window.Notification = class extends OrigNotif {
          constructor(title, opts) {
            super(title, opts);
            window.__fgTest.notifs.push({ title, opts });
          }
          static get permission() { return 'granted'; }
          static requestPermission() { return Promise.resolve('granted'); }
        };
      }
      if ('ServiceWorkerRegistration' in window) {
        const origShow = ServiceWorkerRegistration.prototype.showNotification;
        ServiceWorkerRegistration.prototype.showNotification = function(title, opts) {
          window.__fgTest.swNotifs.push({ title, opts });
          return origShow.apply(this, arguments).catch(() => {});
        };
      }
      const OrigAC = window.AudioContext || window.webkitAudioContext;
      if (OrigAC) {
        const origCreateOsc = OrigAC.prototype.createOscillator;
        OrigAC.prototype.createOscillator = function() {
          const osc = origCreateOsc.apply(this, arguments);
          const origStart = osc.start.bind(osc);
          osc.start = function() {
            window.__fgTest.audioStarts++;
            return origStart(...arguments);
          };
          return osc;
        };
      }
    })();`;
    await cdp.send('Page.addScriptToEvaluateOnNewDocument', { source: hookScript });
    await cdp.send('Page.navigate', { url: targetUrl });

    // Wait for page load, sw.js registration & #detectBtn ready
    let readyCheck = { hasSw: false, btnText: '', reselectText: '' };
    for (let i = 0; i < 25; i++) {
      await sleep(400);
      readyCheck = await cdp.eval(`(async () => {
        const reg = navigator.serviceWorker ? await navigator.serviceWorker.getRegistration() : null;
        const reselectEl = document.getElementById('reselectBtn') || document.getElementById('reselectTargetBtn');
        return {
          ready: document.readyState,
          hasHook: Boolean(window.__fgTest),
          btnText: document.getElementById('detectBtn')?.textContent || '',
          reselectText: reselectEl?.textContent || '',
          hasSw: Boolean(reg),
        };
      })()`).catch(() => readyCheck);
      if (readyCheck.hasSw && readyCheck.hasHook && readyCheck.reselectText) break;
    }
    assert.ok(readyCheck.hasSw, 'Service Worker sw.js must be registered by web/index.html');
    assert.ok(readyCheck.reselectText.includes('重新選擇目標'), `Expected reselect button, got: ${readyCheck.reselectText}`);

    // Click #notifyBtn to unlock audio & verify button works cleanly
    await cdp.eval(`document.getElementById('notifyBtn')?.click()`);
    await sleep(400);

    // Trigger simulate_fall and verify browser #detectBtn + Notification + Audio trigger
    await sendCmd(worker, room, { type: 'toggle_detection', enabled: true });
    await sendCmd(worker, room, { type: 'simulate_fall' });
    const sAlert = await waitForState(
      worker,
      room,
      (s) => s.telemetry?.status === 'alert' && s.telemetry?.alert_active === true,
      20000,
      'browser alert state'
    );
    await sleep(1000);

    const browserState = await cdp.eval(`(() => ({
      btnText: document.getElementById('detectBtn')?.textContent || '',
      test: window.__fgTest,
      alertId: ${JSON.stringify(sAlert.telemetry.alert_id)},
    }))()`);
    assert.ok(browserState.btnText.includes('已觸發跌倒警報'), `Browser #detectBtn did not sync alert state: ${browserState.btnText}`);
    const notifCount = browserState.test.notifs.length + browserState.test.swNotifs.length;
    assert.ok(notifCount >= 1, 'Browser did not trigger Notification / showNotification on alert');
    assert.ok(browserState.test.audioStarts >= 1, 'Browser did not trigger Web Audio alarm on alert');

    console.log(`  ✓ Browser verified (SW registered, #detectBtn="${browserState.btnText}", reselect="${readyCheck.reselectText}", notifications=${notifCount}, audioOsc=${browserState.test.audioStarts})`);
  } finally {
    if (cdp) cdp.close();
    const exited = new Promise((resolve) => {
      if (chrome.exitCode !== null || chrome.killed) return resolve();
      chrome.once('exit', resolve);
      setTimeout(resolve, 2500);
    });
    chrome.kill('SIGTERM');
    await exited;
    try {
      fs.rmSync(profileDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
    } catch {}
  }
}

async function restoreCleanRoomState(worker, room) {
  try {
    await sendCmd(worker, room, { type: 'set_grace', seconds: 0 });
    await sendCmd(worker, room, { type: 'cancel_alert' });
    await sendCmd(worker, room, { type: 'toggle_detection', enabled: false });
    await sendCmd(worker, room, { type: 'center_gimbal' });
    await waitForState(
      worker,
      room,
      (s) => s.telemetry?.status === 'standby' && s.telemetry?.alert_active === false,
      8000,
      'clean standby restore'
    );
    console.log(`Restored room=${room} to clean standby + centered gimbal state.`);
  } catch (err) {
    console.warn(`Warning: cleanup failed: ${err.message}`);
  }
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  try {
    await verifyWebAssets(opts.web);
    await verifyWorkerAndPiTelemetry(opts.worker, opts.room);
    await verifyPushLifecycle(opts.worker, opts.room);
    await verifyCommandRoundTrip(opts.worker, opts.room);
    if (!opts.skipBrowser) {
      await verifyBrowserConsole(opts);
    } else {
      console.log('[5/5] Skipping headless browser check (--skip-browser)');
    }
    console.log('\nALL E2E CHECKS PASSED');
  } finally {
    await restoreCleanRoomState(opts.worker, opts.room);
  }
}

main().catch((err) => {
  console.error('\nE2E VERIFICATION FAILED:', err);
  process.exit(1);
});
