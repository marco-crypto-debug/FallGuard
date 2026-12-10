import test from 'node:test';
import assert from 'node:assert/strict';
import { webcrypto } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const crypto = globalThis.crypto ?? webcrypto;
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WORKER_PATH = path.resolve(__dirname, '..', 'worker', 'worker.js');

// --- Base64url helpers ---
function b64urlEncode(buf) {
  return Buffer.from(buf)
    .toString('base64')
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=+$/g, '');
}

function b64urlDecode(str) {
  const pad = str.length % 4 === 0 ? '' : '='.repeat(4 - (str.length % 4));
  const b64 = str.replace(/-/g, '+').replace(/_/g, '/') + pad;
  return new Uint8Array(Buffer.from(b64, 'base64'));
}

// --- Node Response & WebSocketPair shims for Cloudflare DO execution ---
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
  static json(data, init) {
    return NativeResponse.json(data, init);
  }
}
globalThis.Response = CompatResponse;

class MockWebSocket {
  constructor() {
    this.readyState = 1;
    this.sent = [];
    this.listeners = new Map();
    this._peer = null;
  }
  accept() {
    this.readyState = 1;
  }
  send(data) {
    this.sent.push(data);
  }
  close() {
    this.readyState = 3;
    for (const fn of this.listeners.get('close') || []) fn({});
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  dispatch(type, event) {
    for (const fn of this.listeners.get(type) || []) fn(event);
  }
}

if (typeof globalThis.WebSocketPair === 'undefined') {
  globalThis.WebSocketPair = function WebSocketPair() {
    const client = new MockWebSocket();
    const server = new MockWebSocket();
    client._peer = server;
    server._peer = client;
    return { 0: client, 1: server, client, server };
  };
}

// --- In-memory Durable Object Storage & Context ---
class MemoryStorage {
  constructor() {
    this.map = new Map();
  }
  async get(key) {
    if (Array.isArray(key)) {
      const out = new Map();
      for (const k of key) {
        if (this.map.has(k)) out.set(k, structuredClone(this.map.get(k)));
      }
      return out;
    }
    return this.map.has(key) ? structuredClone(this.map.get(key)) : undefined;
  }
  async put(keyOrObj, val) {
    if (typeof keyOrObj === 'object' && keyOrObj !== null && arguments.length === 1) {
      for (const [k, v] of Object.entries(keyOrObj)) {
        this.map.set(k, structuredClone(v));
      }
      return;
    }
    this.map.set(keyOrObj, structuredClone(val));
  }
  async delete(key) {
    if (Array.isArray(key)) {
      let n = 0;
      for (const k of key) if (this.map.delete(k)) n++;
      return n;
    }
    return this.map.delete(key);
  }
  async list(opts = {}) {
    const prefix = opts.prefix || '';
    const out = new Map();
    const entries = [...this.map.entries()].filter(([k]) => k.startsWith(prefix));
    entries.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
    const limited = typeof opts.limit === 'number' ? entries.slice(0, opts.limit) : entries;
    for (const [k, v] of limited) out.set(k, structuredClone(v));
    return out;
  }
}

function createMockCtx() {
  const storage = new MemoryStorage();
  const waitUntilPromises = [];
  let concurrencyChain = Promise.resolve();
  return {
    storage,
    _waitUntilPromises: waitUntilPromises,
    blockConcurrencyWhile(fn) {
      const next = concurrencyChain.then(() => fn());
      concurrencyChain = next.catch(() => {});
      return next;
    },
    waitUntil(promise) {
      waitUntilPromises.push(Promise.resolve(promise));
    },
    async flushWaitUntil() {
      while (waitUntilPromises.length > 0) {
        const batch = waitUntilPromises.splice(0, waitUntilPromises.length);
        await Promise.allSettled(batch);
      }
    },
    acceptWebSocket(ws) {
      ws.accept?.();
    },
  };
}

function createHarness(workerMod, extraEnv = {}) {
  const rooms = new Map();
  const env = {
    ...extraEnv,
    ROOM: {
      idFromName(name) {
        return { name };
      },
      get(id) {
        if (!rooms.has(id.name)) {
          const ctx = createMockCtx();
          const instance = new workerMod.FallGuardRoom(ctx, env);
          rooms.set(id.name, { ctx, instance });
        }
        return rooms.get(id.name).instance;
      },
    },
  };

  async function req(urlPath, init = {}) {
    const request = new Request(`https://relay.test${urlPath}`, init);
    const res = await workerMod.default.fetch(request, env);
    for (const r of rooms.values()) await r.ctx.flushWaitUntil();
    return res;
  }

  return { env, rooms, req };
}

async function makeClientPushSubscription(endpoint = 'https://push.example.test/sub/1') {
  const kp = await crypto.subtle.generateKey({ name: 'ECDH', namedCurve: 'P-256' }, true, ['deriveBits']);
  const rawPub = new Uint8Array(await crypto.subtle.exportKey('raw', kp.publicKey));
  const auth = crypto.getRandomValues(new Uint8Array(16));
  return {
    endpoint,
    keys: {
      p256dh: b64urlEncode(rawPub),
      auth: b64urlEncode(auth),
    },
    _kp: kp,
    _auth: auth,
    _rawPub: rawPub,
  };
}

const workerMod = await import(pathToFileURL(WORKER_PATH).href);

test('preserves /api/health, /api/state, /api/command, and room isolation', async () => {
  const { req } = createHarness(workerMod);

  const healthRes = await req('/api/health');
  assert.equal(healthRes.status, 200);
  const health = await healthRes.json();
  assert.equal(health.ok, true);
  assert.equal(health.service, 'fallguard-relay');

  // Room A telemetry
  const telA = await req('/api/pi/telemetry?room=alpha', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ status: 'monitoring', posture: 'standing', pan: 2100, tilt: 1980, fps: 14.2 }),
  });
  assert.equal(telA.status, 200);
  const telAData = await telA.json();
  assert.equal(telAData.ok, true);
  assert.ok(Array.isArray(telAData.commands));

  // Room B via X-Room header remains isolated
  const stateB = await (await req('/api/state', { headers: { 'X-Room': 'beta' } })).json();
  assert.equal(stateB.pi_online, false);
  assert.equal(stateB.telemetry.status, 'offline');

  const stateA = await (await req('/api/state?room=alpha')).json();
  assert.equal(stateA.pi_online, true);
  assert.equal(stateA.telemetry.status, 'monitoring');
  assert.equal(stateA.telemetry.pan, 2100);

  // Queue command in alpha, verify telemetry drains it once
  const cmdRes = await req('/api/command?room=alpha', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ type: 'toggle_detection', enabled: true }),
  });
  assert.equal(cmdRes.status, 200);
  const poll1 = await (await req('/api/pi/telemetry?room=alpha', { method: 'POST', body: '{}' })).json();
  assert.equal(poll1.commands.length, 1);
  assert.equal(poll1.commands[0].type, 'toggle_detection');
  const poll2 = await (await req('/api/pi/telemetry?room=alpha', { method: 'POST', body: '{}' })).json();
  assert.equal(poll2.commands.length, 0);
});

test('reselect_target command and locked_target_id / target_locked telemetry persistence', async () => {
  const { req } = createHarness(workerMod);

  // Pi reports locked target telemetry
  const tRes = await req('/api/pi/telemetry?room=lockroom', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      status: 'standby',
      posture: 'tracking',
      tracking_enabled: true,
      target_locked: true,
      locked_target_id: 3,
    }),
  });
  assert.equal(tRes.status, 200);

  const state1 = await (await req('/api/state?room=lockroom')).json();
  assert.equal(state1.telemetry.target_locked, true);
  assert.equal(state1.telemetry.locked_target_id, 3);

  // Send reselect_target command
  const cmdRes = await req('/api/command?room=lockroom', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ type: 'reselect_target' }),
  });
  assert.equal(cmdRes.status, 200);
  const cmdJson = await cmdRes.json();
  assert.equal(cmdJson.ok, true);
  assert.equal(cmdJson.queued.type, 'reselect_target');

  const state2 = await (await req('/api/state?room=lockroom')).json();
  assert.ok(
    state2.events.some((e) => e.title.includes('重新選擇') || e.detail.includes('鎖定')),
    `Expected Traditional Chinese reselect_target event log, got: ${JSON.stringify(state2.events)}`
  );

  const drain = await (await req('/api/pi/telemetry?room=lockroom', { method: 'POST', body: '{}' })).json();
  assert.equal(drain.commands.length, 1);
  assert.equal(drain.commands[0].type, 'reselect_target');
});

test('N7 default grace_total === 0, set_grace(0), and pre_fall / falling Traditional Chinese labels', async () => {
  const { req } = createHarness(workerMod);

  const initState = await (await req('/api/state?room=n7room')).json();
  assert.equal(initState.telemetry.grace_total, 0);

  const gRes = await req('/api/command?room=n7room', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ type: 'set_grace', seconds: 0 }),
  });
  assert.equal(gRes.status, 200);

  // Telemetry alert transition with posture='pre_fall' -> Traditional Chinese label in event
  await req('/api/pi/telemetry?room=n7room', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      status: 'alert',
      alert_active: true,
      alert_id: 'alert-prefall-1',
      posture: 'pre_fall',
      confidence: 0.89,
    }),
  });
  const stPre = await (await req('/api/state?room=n7room')).json();
  const alertEvt1 = stPre.events.find((e) => e.type === 'alert');
  assert.ok(alertEvt1, 'Expected alert event for pre_fall');
  assert.ok(alertEvt1.detail.includes('跌倒前兆'), `Expected 跌倒前兆 in detail, got: ${alertEvt1.detail}`);

  // Reset & test posture='falling'
  await req('/api/pi/telemetry?room=n7room', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ status: 'monitoring', alert_active: false, alert_id: null, posture: 'walking' }),
  });
  await req('/api/pi/telemetry?room=n7room', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      status: 'alert',
      alert_active: true,
      alert_id: 'alert-falling-2',
      posture: 'falling',
      confidence: 0.91,
    }),
  });
  const stFalling = await (await req('/api/state?room=n7room')).json();
  const alertEvt2 = stFalling.events.find((e) => e.type === 'alert');
  assert.ok(alertEvt2, 'Expected alert event for falling');
  assert.ok(alertEvt2.detail.includes('正在跌倒'), `Expected 正在跌倒 in detail, got: ${alertEvt2.detail}`);
});

test('/api/pi/alert syncs telemetry state, lastPiSeenTs, and broadcasts event + state over WS', async () => {
  const { req } = createHarness(workerMod);

  const wsRes = await req('/api/ws?room=wsroom', {
    headers: { Upgrade: 'websocket' },
  });
  assert.equal(wsRes.status, 101);
  const serverWs = wsRes.webSocket._peer;
  const sentBefore = serverWs.sent.length;

  const alertRes = await req('/api/pi/alert?room=wsroom', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      type: 'alert',
      title: '緊急跌倒警報已觸發',
      detail: '偵測到 fall',
      level: 'danger',
      alert_id: 'alert-sync-001',
      posture: 'fall',
      confidence: 0.94,
    }),
  });
  assert.equal(alertRes.status, 200);

  const state = await (await req('/api/state?room=wsroom')).json();
  assert.equal(state.pi_online, true, 'lastPiSeenTs must be updated by /api/pi/alert');
  assert.equal(state.telemetry.alert_active, true);
  assert.equal(state.telemetry.status, 'alert');
  assert.equal(state.telemetry.alert_id, 'alert-sync-001');

  const newFrames = serverWs.sent.slice(sentBefore).map((s) => JSON.parse(s));
  const types = newFrames.map((f) => f.type);
  assert.ok(types.includes('event'), 'WS must broadcast event frame on /api/pi/alert');
  assert.ok(types.includes('state'), 'WS must broadcast state frame on /api/pi/alert');
});

test('VAPID keygen returns 65-byte uncompressed P-256 key and handles concurrent cold-start', async () => {
  const { req } = createHarness(workerMod);

  const [r1, r2, r3] = await Promise.all([
    req('/api/push/vapid-key?room=cold'),
    req('/api/push/vapid-key?room=cold'),
    req('/api/push/vapid-key?room=cold'),
  ]);
  assert.equal(r1.status, 200);
  const [j1, j2, j3] = await Promise.all([r1.json(), r2.json(), r3.json()]);
  assert.equal(j1.ok, true);
  assert.equal(j1.publicKey, j2.publicKey);
  assert.equal(j2.publicKey, j3.publicKey);

  const raw = b64urlDecode(j1.publicKey);
  assert.equal(raw.length, 65, 'Uncompressed P-256 VAPID publicKey must be 65 bytes');
  assert.equal(raw[0], 0x04);
});

test('subscription validation rejects SSRF / bad keys, enforces max 50 cap, and unsubscribes', async () => {
  const { req } = createHarness(workerMod);
  const valid = await makeClientPushSubscription('https://fcm.googleapis.com/fcm/send/abc');

  // SSRF http: rejection
  const httpRes = await req('/api/push/subscribe?room=subtest', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ endpoint: 'http://169.254.169.254/latest/meta-data/', keys: valid.keys }),
  });
  assert.ok(httpRes.status >= 400 && httpRes.status < 500, `Expected 4xx for http endpoint, got ${httpRes.status}`);

  // Bad p256dh length
  const badKeyRes = await req('/api/push/subscribe?room=subtest', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      endpoint: valid.endpoint,
      keys: { p256dh: b64urlEncode(new Uint8Array(32)), auth: valid.keys.auth },
    }),
  });
  assert.ok(badKeyRes.status >= 400 && badKeyRes.status < 500);

  // Bad auth length
  const badAuthRes = await req('/api/push/subscribe?room=subtest', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      endpoint: valid.endpoint,
      keys: { p256dh: valid.keys.p256dh, auth: b64urlEncode(new Uint8Array(8)) },
    }),
  });
  assert.ok(badAuthRes.status >= 400 && badAuthRes.status < 500);

  // Valid subscription
  const okRes = await req('/api/push/subscribe?room=subtest', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ endpoint: valid.endpoint, keys: valid.keys }),
  });
  assert.equal(okRes.status, 200);
  assert.equal((await okRes.json()).count, 1);

  // Max 50 cap
  let lastCount = 1;
  let saw429 = false;
  let lastAddedEndpoint = valid.endpoint;
  for (let i = 2; i <= 55; i++) {
    const sub = await makeClientPushSubscription(`https://push.example.test/sub/${i}`);
    const r = await req('/api/push/subscribe?room=subtest', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ endpoint: sub.endpoint, keys: sub.keys }),
    });
    if (r.status === 429) {
      saw429 = true;
      break;
    }
    assert.equal(r.status, 200);
    lastAddedEndpoint = sub.endpoint;
    lastCount = (await r.json()).count;
  }
  assert.ok(saw429 || lastCount <= 50, `Subscription count must never exceed 50 (count=${lastCount})`);

  // Unsubscribe removes a retained endpoint (last added, not evicted)
  const unsubRes = await req('/api/push/unsubscribe?room=subtest', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ endpoint: lastAddedEndpoint }),
  });
  assert.equal(unsubRes.status, 200);
  const unsubJson = await unsubRes.json();
  assert.equal(unsubJson.ok, true);
  assert.equal(unsubJson.count, lastCount - 1);
});

test('Web Push RFC 8292 VAPID JWT, RFC 8291 aes128gcm headers/payload, idempotency, and 410 pruning', async () => {
  const outboundCalls = [];
  const origFetch = globalThis.fetch;
  let nextPushStatus = 201;

  globalThis.fetch = async (url, init = {}) => {
    const bodyBuf = init.body ? new Uint8Array(await new Response(init.body).arrayBuffer()) : new Uint8Array();
    outboundCalls.push({
      url: String(url),
      method: init.method,
      headers: new Headers(init.headers || {}),
      body: bodyBuf,
    });
    return new NativeResponse('', { status: nextPushStatus });
  };

  try {
    const { req } = createHarness(workerMod);
    const sub1 = await makeClientPushSubscription('https://push.example.test/device/1');
    const vapidRes = await (await req('/api/push/vapid-key?room=pushtest')).json();
    const vapidRawPub = b64urlDecode(vapidRes.publicKey);

    await req('/api/push/subscribe?room=pushtest', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ endpoint: sub1.endpoint, keys: sub1.keys }),
    });

    // 1. Test push endpoint (/api/push/test)
    const testRes = await req('/api/push/test?room=pushtest', { method: 'POST' });
    assert.equal(testRes.status, 200);
    assert.equal(outboundCalls.length, 1);

    const pushReq = outboundCalls[0];
    assert.equal(pushReq.url, sub1.endpoint);
    assert.equal(pushReq.method, 'POST');
    assert.equal(pushReq.headers.get('ttl'), '86400');
    assert.equal(pushReq.headers.get('urgency'), 'high');
    assert.equal(pushReq.headers.get('content-encoding'), 'aes128gcm');

    const authHdr = pushReq.headers.get('authorization') || '';
    const m = authHdr.match(/^vapid\s+t=([^,\s]+),\s*k=([^,\s]+)$/i);
    assert.ok(m, `Authorization header must match RFC 8292 'vapid t=..., k=...', got: ${authHdr}`);
    assert.equal(m[2], vapidRes.publicKey);

    const [jwtHdrB64, jwtPayB64, jwtSigB64] = m[1].split('.');
    assert.ok(jwtHdrB64 && jwtPayB64 && jwtSigB64);
    const jwtHdr = JSON.parse(Buffer.from(b64urlDecode(jwtHdrB64)).toString('utf8'));
    const jwtPay = JSON.parse(Buffer.from(b64urlDecode(jwtPayB64)).toString('utf8'));
    assert.equal(jwtHdr.alg, 'ES256');
    assert.equal(jwtHdr.typ, 'JWT');
    assert.equal(jwtPay.aud, 'https://push.example.test');
    assert.ok(String(jwtPay.sub).startsWith('mailto:'));
    assert.ok(jwtPay.exp > Math.floor(Date.now() / 1000));

    // Cryptographically verify ES256 VAPID signature using exported VAPID publicKey
    const verifyKey = await crypto.subtle.importKey(
      'raw',
      vapidRawPub,
      { name: 'ECDSA', namedCurve: 'P-256' },
      false,
      ['verify']
    );
    const sigBytes = b64urlDecode(jwtSigB64);
    assert.equal(sigBytes.length, 64, 'ES256 P-1363 signature must be 64 bytes');
    const verified = await crypto.subtle.verify(
      { name: 'ECDSA', hash: 'SHA-256' },
      verifyKey,
      sigBytes,
      new TextEncoder().encode(`${jwtHdrB64}.${jwtPayB64}`)
    );
    assert.equal(verified, true, 'VAPID JWT ES256 signature must verify against publicKey');

    // Verify RFC 8291 aes128gcm header: 16B salt + 4B rs + 1B idlen(65) + 65B key(0x04...) + ciphertext
    assert.ok(pushReq.body.length > 86 + 16, 'aes128gcm body too short');
    const idLen = pushReq.body[20];
    assert.equal(idLen, 65);
    assert.equal(pushReq.body[21], 0x04);

    // 2. Idempotency: /api/pi/alert + /api/pi/telemetry with same alert_id -> ONLY 1 alert push
    outboundCalls.length = 0;
    await req('/api/pi/alert?room=pushtest', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ alert_id: 'alert-idem-1', posture: 'fall', confidence: 0.95 }),
    });
    assert.equal(outboundCalls.length, 1, 'First /api/pi/alert must dispatch push');

    await req('/api/pi/telemetry?room=pushtest', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ status: 'alert', alert_active: true, alert_id: 'alert-idem-1', posture: 'fall' }),
    });
    assert.equal(outboundCalls.length, 1, 'Same alert_id in telemetry must NOT double-push');

    // Cancel alert resets lastPushedAlertId so new alert pushes again
    await req('/api/command?room=pushtest', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ type: 'cancel_alert' }),
    });
    await req('/api/pi/alert?room=pushtest', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ alert_id: 'alert-idem-2', posture: 'fall', confidence: 0.93 }),
    });
    assert.equal(outboundCalls.length, 2, 'New alert_id after cancel_alert must push again');

    // 3. 410 Gone prunes expired subscription
    nextPushStatus = 410;
    await req('/api/push/test?room=pushtest', { method: 'POST' });
    outboundCalls.length = 0;
    await req('/api/push/test?room=pushtest', { method: 'POST' });
    assert.equal(outboundCalls.length, 0, '410 Gone endpoint must be pruned from room storage');
  } finally {
    globalThis.fetch = origFetch;
  }
});

function createMockD1Database() {
  const sqlite = new DatabaseSync(':memory:');

  function wrapStatement(sql, boundArgs = []) {
    return {
      bind(...args) {
        const normalized = args.map((v) => (v === undefined ? null : v));
        return wrapStatement(sql, normalized);
      },
      async run() {
        const stmt = sqlite.prepare(sql);
        const info = stmt.run(...boundArgs);
        return {
          success: true,
          meta: {
            changes: Number(info.changes || 0),
            last_row_id: Number(info.lastInsertRowid || 0),
          },
        };
      },
      async first(colName) {
        const stmt = sqlite.prepare(sql);
        const row = stmt.get(...boundArgs);
        if (!row) return null;
        if (typeof colName === 'string') {
          return Object.prototype.hasOwnProperty.call(row, colName) ? row[colName] : null;
        }
        return { ...row };
      },
      async all() {
        const stmt = sqlite.prepare(sql);
        const rows = stmt.all(...boundArgs).map((r) => ({ ...r }));
        return {
          success: true,
          results: rows,
          meta: {},
        };
      },
    };
  }

  return {
    prepare(sql) {
      return wrapStatement(sql);
    },
    async batch(stmts) {
      const out = [];
      for (const s of stmts) {
        out.push(await s.run());
      }
      return out;
    },
    close() {
      sqlite.close();
    },
  };
}

test('DO quota exhaustion automatically falls back to handleRoomWithD1 across all room APIs', async () => {
  const db = createMockD1Database();
  const waitUntilPromises = [];
  const ctx = {
    waitUntil(p) {
      waitUntilPromises.push(Promise.resolve(p));
    },
    async flushWaitUntil() {
      while (waitUntilPromises.length > 0) {
        const batch = waitUntilPromises.splice(0, waitUntilPromises.length);
        await Promise.allSettled(batch);
      }
    },
  };

  let doAttempts = 0;
  const env = {
    DB: db,
    ROOM: {
      idFromName(name) {
        return { name };
      },
      get() {
        return {
          async fetch() {
            doAttempts += 1;
            throw new Error('Exceeded allowed volume of requests in Durable Objects free tier.');
          },
        };
      },
    },
  };

  async function req(urlPath, init = {}) {
    const request = new Request(`https://relay.test${urlPath}`, init);
    const res = await workerMod.default.fetch(request, env, ctx);
    await ctx.flushWaitUntil();
    return res;
  }

  try {
    // 1. Initial /api/state hits DO, catches quota error, falls back to handleRoomWithD1
    const stateRes = await req('/api/state?room=d1fallback');
    assert.equal(stateRes.status, 200);
    const stateJson = await stateRes.json();
    assert.equal(stateJson.ok, true);
    assert.equal(stateJson.pi_online, false);
    assert.equal(stateJson.telemetry.status, 'offline');
    assert.equal(doAttempts, 1);

    // /api/health reports backend='d1' once DO quota exhaustion has tripped
    const healthRes = await req('/api/health');
    assert.equal(healthRes.status, 200);
    const healthJson = await healthRes.json();
    assert.equal(healthJson.ok, true);
    assert.equal(healthJson.backend, 'd1');

    // 2. /api/push/vapid-key generates and persists a 65-byte P-256 key in D1
    const vapidRes = await req('/api/push/vapid-key?room=d1fallback');
    assert.equal(vapidRes.status, 200);
    const vapidJson = await vapidRes.json();
    assert.equal(vapidJson.ok, true);
    const rawVapid = b64urlDecode(vapidJson.publicKey);
    assert.equal(rawVapid.length, 65);
    assert.equal(rawVapid[0], 0x04);
    assert.equal(doAttempts, 1, 'Subsequent requests must bypass DO once quota exhausted');

    // 3. /api/command queues command in D1
    const cmdRes = await req('/api/command?room=d1fallback', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ type: 'toggle_detection', enabled: true }),
    });
    assert.equal(cmdRes.status, 200);
    const cmdJson = await cmdRes.json();
    assert.equal(cmdJson.ok, true);
    assert.equal(cmdJson.queued.type, 'toggle_detection');

    // 4. /api/pi/telemetry persists state and drains queued command once
    const tel1Res = await req('/api/pi/telemetry?room=d1fallback', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ status: 'monitoring', posture: 'standing', pan: 2048, tilt: 1900, fps: 15.0 }),
    });
    assert.equal(tel1Res.status, 200);
    const tel1Json = await tel1Res.json();
    assert.equal(tel1Json.ok, true);
    assert.equal(tel1Json.commands.length, 1);
    assert.equal(tel1Json.commands[0].type, 'toggle_detection');

    const tel2Res = await req('/api/pi/telemetry?room=d1fallback', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ status: 'monitoring', posture: 'standing' }),
    });
    assert.equal(tel2Res.status, 200);
    const tel2Json = await tel2Res.json();
    assert.equal(tel2Json.commands.length, 0);

    // 5. /api/pi/alert sets alert state and logs event in D1
    const alertRes = await req('/api/pi/alert?room=d1fallback', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ alert_id: 'd1-alert-1', posture: 'fall', confidence: 0.96 }),
    });
    assert.equal(alertRes.status, 200);
    const alertJson = await alertRes.json();
    assert.equal(alertJson.ok, true);
    assert.equal(alertJson.alert_id, 'd1-alert-1');
    assert.equal(alertJson.event.type, 'alert');

    const stateAfterAlert = await (await req('/api/state?room=d1fallback')).json();
    assert.equal(stateAfterAlert.pi_online, true);
    assert.equal(stateAfterAlert.telemetry.alert_active, true);
    assert.equal(stateAfterAlert.telemetry.status, 'alert');

    // 6. /api/pi/frame -> /api/frame round-trip through D1 fallback
    const frameBytes = new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 0x4a, 0x46]);
    const postFrameRes = await req('/api/pi/frame?room=d1fallback', {
      method: 'POST',
      headers: { 'Content-Type': 'image/jpeg' },
      body: frameBytes,
    });
    assert.equal(postFrameRes.status, 200);
    const postFrameJson = await postFrameRes.json();
    assert.equal(postFrameJson.ok, true);
    assert.equal(postFrameJson.bytes, frameBytes.length);

    const getFrameRes = await req('/api/frame?room=d1fallback');
    assert.equal(getFrameRes.status, 200);
    assert.equal(getFrameRes.headers.get('content-type'), 'image/jpeg');
    const gotBytes = new Uint8Array(await getFrameRes.arrayBuffer());
    assert.deepEqual(gotBytes, frameBytes);

    // Verify rows were actually persisted in SQLite tables
    const roomRow = await db
      .prepare('SELECT vapid_jwk_json, telemetry_json FROM fg_rooms WHERE room = ?')
      .bind('d1fallback')
      .first();
    assert.ok(roomRow?.vapid_jwk_json, 'Expected VAPID JWK persisted in fg_rooms');
    assert.equal(JSON.parse(roomRow.telemetry_json).alert_id, 'd1-alert-1');

    const frameRow = await db
      .prepare('SELECT frame_b64, frame_ts FROM fg_frames WHERE room = ?')
      .bind('d1fallback')
      .first();
    assert.ok(frameRow?.frame_b64, 'Expected frame_b64 persisted in fg_frames');
    assert.ok(Number(frameRow.frame_ts) > 0);
  } finally {
    db.close();
  }
});
