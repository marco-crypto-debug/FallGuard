const CORS_HEADERS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
  'Access-Control-Allow-Headers': 'Content-Type, X-Room, X-Token, Authorization',
  'Access-Control-Max-Age': '86400',
};

const MAX_PUSH_SUBSCRIPTIONS = 50;
const PUSH_TIMEOUT_MS = 4000;
const VAPID_SUBJECT = 'mailto:fallguard@example.com';
const PUSH_RECORD_SIZE = 4096;

const textEncoder = new TextEncoder();

const POSTURE_ZH = {
  fall: '跌倒',
  'fall detected': '跌倒',
  pre_fall: '跌倒前兆（預警）',
  falling: '正在跌倒（預警）',
  sitting: '坐姿',
  walking: '行走',
  standing: '站立',
  bending: '彎腰',
  tracking: '追蹤中',
  none: '未偵測到人員',
};

export function formatPostureZh(posture) {
  if (typeof posture !== 'string') return '跌倒';
  const trimmed = posture.trim();
  if (!trimmed) return '跌倒';
  if (/[\u4e00-\u9fff]/.test(trimmed)) return trimmed;
  return POSTURE_ZH[trimmed.toLowerCase()] || '異常姿態';
}

function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'no-store',
      ...CORS_HEADERS,
    },
  });
}

export function normalizeRoomName(raw) {
  return (
    String(raw || 'default')
      .trim()
      .toLowerCase()
      .replace(/[^a-z0-9_-]/g, '') || 'default'
  );
}

export function base64UrlEncode(input) {
  const bytes = input instanceof Uint8Array ? input : new Uint8Array(input);
  let binary = '';
  const chunkSize = 0x8000;
  for (let i = 0; i < bytes.length; i += chunkSize) {
    const chunk = bytes.subarray(i, Math.min(i + chunkSize, bytes.length));
    binary += String.fromCharCode(...chunk);
  }
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

export function base64UrlDecode(str) {
  if (typeof str !== 'string' || !str.length) {
    throw new Error('Invalid base64url string');
  }
  if (!/^[A-Za-z0-9_-]+={0,2}$/.test(str)) {
    throw new Error('Malformed base64url characters');
  }
  const padded = str.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (str.length % 4)) % 4);
  const binary = atob(padded);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

function concatBytes(...arrays) {
  let total = 0;
  for (const arr of arrays) total += arr.length;
  const out = new Uint8Array(total);
  let offset = 0;
  for (const arr of arrays) {
    out.set(arr, offset);
    offset += arr.length;
  }
  return out;
}

function padBytesLeft(bytes, targetLength) {
  if (bytes.length === targetLength) return bytes;
  if (bytes.length > targetLength) return bytes.subarray(bytes.length - targetLength);
  const out = new Uint8Array(targetLength);
  out.set(bytes, targetLength - bytes.length);
  return out;
}

export function deriveUncompressedPublicKeyFromJwk(publicJwk) {
  if (!publicJwk || publicJwk.kty !== 'EC' || publicJwk.crv !== 'P-256') {
    throw new Error('Invalid P-256 JWK');
  }
  const x = padBytesLeft(base64UrlDecode(publicJwk.x), 32);
  const y = padBytesLeft(base64UrlDecode(publicJwk.y), 32);
  const uncompressed = new Uint8Array(65);
  uncompressed[0] = 0x04;
  uncompressed.set(x, 1);
  uncompressed.set(y, 33);
  return uncompressed;
}

export async function generateVapidKeyPair() {
  const keyPair = await crypto.subtle.generateKey(
    { name: 'ECDSA', namedCurve: 'P-256' },
    true,
    ['sign', 'verify']
  );
  const privateJwk = await crypto.subtle.exportKey('jwk', keyPair.privateKey);
  const publicJwk = await crypto.subtle.exportKey('jwk', keyPair.publicKey);
  const publicKeyBytes = deriveUncompressedPublicKeyFromJwk(publicJwk);
  return {
    privateKey: keyPair.privateKey,
    privateJwk,
    publicJwk,
    publicKeyBytes,
    publicKey: base64UrlEncode(publicKeyBytes),
  };
}

export async function importVapidKeysFromJwk(privateJwk, publicJwk) {
  const pubJwk = publicJwk || {
    kty: privateJwk.kty,
    crv: privateJwk.crv,
    x: privateJwk.x,
    y: privateJwk.y,
    ext: true,
  };
  const publicKeyBytes = deriveUncompressedPublicKeyFromJwk(pubJwk);
  const privateKey = await crypto.subtle.importKey(
    'jwk',
    { ...privateJwk, ext: true },
    { name: 'ECDSA', namedCurve: 'P-256' },
    true,
    ['sign']
  );
  return {
    privateKey,
    privateJwk,
    publicJwk: pubJwk,
    publicKeyBytes,
    publicKey: base64UrlEncode(publicKeyBytes),
  };
}

export async function importVapidKeysFromRaw(publicKeyB64Url, privateKeyB64Url) {
  const publicKeyBytes = base64UrlDecode(publicKeyB64Url);
  if (publicKeyBytes.length !== 65 || publicKeyBytes[0] !== 0x04) {
    throw new Error('VAPID public key must be 65-byte uncompressed P-256 point');
  }
  const privateKeyBytes = base64UrlDecode(privateKeyB64Url);
  if (privateKeyBytes.length !== 32) {
    throw new Error('VAPID private key must be 32-byte P-256 scalar');
  }
  const x = base64UrlEncode(publicKeyBytes.subarray(1, 33));
  const y = base64UrlEncode(publicKeyBytes.subarray(33, 65));
  const d = base64UrlEncode(privateKeyBytes);
  const publicJwk = { kty: 'EC', crv: 'P-256', x, y, ext: true };
  const privateJwk = { ...publicJwk, d };
  return importVapidKeysFromJwk(privateJwk, publicJwk);
}

export async function createVapidJwt(endpoint, vapidKeys, options = {}) {
  const url = new URL(endpoint);
  const aud = `${url.protocol}//${url.host}`;
  const nowSec = typeof options.nowSec === 'number' ? options.nowSec : Math.floor(Date.now() / 1000);
  const exp = nowSec + (typeof options.ttlSec === 'number' ? options.ttlSec : 12 * 3600);
  const sub = options.subject || VAPID_SUBJECT;

  const header = base64UrlEncode(textEncoder.encode(JSON.stringify({ typ: 'JWT', alg: 'ES256' })));
  const payload = base64UrlEncode(textEncoder.encode(JSON.stringify({ aud, exp, sub })));
  const signingInput = `${header}.${payload}`;

  const signature = new Uint8Array(
    await crypto.subtle.sign(
      { name: 'ECDSA', hash: 'SHA-256' },
      vapidKeys.privateKey,
      textEncoder.encode(signingInput)
    )
  );

  return `${signingInput}.${base64UrlEncode(signature)}`;
}

export async function encryptWebPushPayload(p256dhB64Url, authB64Url, payload) {
  const uaPublicBytes = base64UrlDecode(p256dhB64Url);
  if (uaPublicBytes.length !== 65 || uaPublicBytes[0] !== 0x04) {
    throw new Error('Subscriber p256dh key must be 65 bytes starting with 0x04');
  }
  const authSecretBytes = base64UrlDecode(authB64Url);
  if (authSecretBytes.length !== 16) {
    throw new Error('Subscriber auth secret must be 16 bytes');
  }

  const plaintextBytes =
    typeof payload === 'string'
      ? textEncoder.encode(payload)
      : payload instanceof Uint8Array
        ? payload
        : textEncoder.encode(JSON.stringify(payload));

  const asKeyPair = await crypto.subtle.generateKey(
    { name: 'ECDH', namedCurve: 'P-256' },
    true,
    ['deriveBits']
  );
  const asPublicBytes = new Uint8Array(await crypto.subtle.exportKey('raw', asKeyPair.publicKey));

  const uaPublicKey = await crypto.subtle.importKey(
    'raw',
    uaPublicBytes,
    { name: 'ECDH', namedCurve: 'P-256' },
    false,
    []
  );

  const sharedSecret = new Uint8Array(
    await crypto.subtle.deriveBits(
      { name: 'ECDH', public: uaPublicKey },
      asKeyPair.privateKey,
      256
    )
  );

  const sharedHkdfKey = await crypto.subtle.importKey('raw', sharedSecret, 'HKDF', false, ['deriveBits']);
  const keyInfo = concatBytes(textEncoder.encode('WebPush: info\0'), uaPublicBytes, asPublicBytes);
  const ikm = new Uint8Array(
    await crypto.subtle.deriveBits(
      { name: 'HKDF', hash: 'SHA-256', salt: authSecretBytes, info: keyInfo },
      sharedHkdfKey,
      256
    )
  );

  const salt = crypto.getRandomValues(new Uint8Array(16));
  const ikmHkdfKey = await crypto.subtle.importKey('raw', ikm, 'HKDF', false, ['deriveBits']);

  const cekBits = new Uint8Array(
    await crypto.subtle.deriveBits(
      {
        name: 'HKDF',
        hash: 'SHA-256',
        salt,
        info: textEncoder.encode('Content-Encoding: aes128gcm\0'),
      },
      ikmHkdfKey,
      128
    )
  );

  const nonce = new Uint8Array(
    await crypto.subtle.deriveBits(
      {
        name: 'HKDF',
        hash: 'SHA-256',
        salt,
        info: textEncoder.encode('Content-Encoding: nonce\0'),
      },
      ikmHkdfKey,
      96
    )
  );

  const cek = await crypto.subtle.importKey('raw', cekBits, { name: 'AES-GCM' }, false, ['encrypt']);
  const paddedPlaintext = concatBytes(plaintextBytes, new Uint8Array([0x02]));
  const ciphertext = new Uint8Array(
    await crypto.subtle.encrypt({ name: 'AES-GCM', iv: nonce, tagLength: 128 }, cek, paddedPlaintext)
  );

  const header = new Uint8Array(21 + asPublicBytes.length);
  header.set(salt, 0);
  const view = new DataView(header.buffer);
  view.setUint32(16, PUSH_RECORD_SIZE, false);
  header[20] = asPublicBytes.length;
  header.set(asPublicBytes, 21);

  return concatBytes(header, ciphertext);
}

export function validatePushSubscription(body) {
  if (!body || typeof body !== 'object') {
    return { valid: false, error: 'Missing subscription object' };
  }
  if (typeof body.endpoint !== 'string' || !body.endpoint.trim()) {
    return { valid: false, error: 'Missing endpoint' };
  }
  let parsedUrl;
  try {
    parsedUrl = new URL(body.endpoint.trim());
  } catch {
    return { valid: false, error: 'Invalid endpoint URL' };
  }
  if (parsedUrl.protocol !== 'https:') {
    return { valid: false, error: 'Endpoint must use https:' };
  }
  if (!body.keys || typeof body.keys !== 'object') {
    return { valid: false, error: 'Missing subscription keys' };
  }
  let p256dhBytes;
  let authBytes;
  try {
    p256dhBytes = base64UrlDecode(body.keys.p256dh);
  } catch {
    return { valid: false, error: 'Invalid keys.p256dh encoding' };
  }
  if (p256dhBytes.length !== 65 || p256dhBytes[0] !== 0x04) {
    return { valid: false, error: 'keys.p256dh must decode to 65 bytes starting with 0x04' };
  }
  try {
    authBytes = base64UrlDecode(body.keys.auth);
  } catch {
    return { valid: false, error: 'Invalid keys.auth encoding' };
  }
  if (authBytes.length !== 16) {
    return { valid: false, error: 'keys.auth must decode to 16 bytes' };
  }

  return {
    valid: true,
    subscription: {
      endpoint: parsedUrl.toString(),
      keys: {
        p256dh: body.keys.p256dh,
        auth: body.keys.auth,
      },
    },
  };
}

async function sha256Hex(input) {
  const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', textEncoder.encode(input)));
  let hex = '';
  for (let i = 0; i < digest.length; i++) {
    hex += digest[i].toString(16).padStart(2, '0');
  }
  return hex;
}

export default {
  async fetch(request, env) {
    if (request.method === 'OPTIONS') {
      return new Response(null, { status: 204, headers: CORS_HEADERS });
    }

    const url = new URL(request.url);
    if (url.pathname === '/' || url.pathname === '/api/health') {
      return jsonResponse({
        ok: true,
        service: 'fallguard-relay',
        time: new Date().toISOString(),
      });
    }

    const roomName = normalizeRoomName(url.searchParams.get('room') || request.headers.get('X-Room') || 'default');
    const id = env.ROOM.idFromName(roomName);
    const stub = env.ROOM.get(id);
    return stub.fetch(request);
  },
};

export class FallGuardRoom {
  constructor(ctx, env) {
    this.ctx = ctx;
    this.env = env;
    this.sockets = new Set();
    this.latestFrame = null;
    this.latestFrameTs = 0;
    this.lastPiSeenTs = 0;
    this.lastViewerTs = 0;
    this.pendingCommands = [];
    this.events = [];
    this.subscriptions = new Map();
    this._subMutex = Promise.resolve();
    this.lastPushedAlertId = null;
    this.vapid = null;
    this.telemetry = {
      device: 'HKUAI (Raspberry Pi)',
      zone: 'Living Room & Kitchen Threshold',
      status: 'offline',
      posture: 'none',
      confidence: 0,
      grace_remaining: 0,
      grace_total: 0,
      alert_active: false,
      alert_id: null,
      tracking_enabled: true,
      fall_detection_enabled: false,
      stream_enabled: true,
      sensitivity: 'medium',
      pan: 2048,
      tilt: 2048,
      fps: 0,
      stream_fps: 0,
      detections: [],
      camera_ok: false,
      servo_ok: false,
      model: 'best.pt',
      fall_detector_model: null,
      fall_reason: null,
      inference_ms: null,
      locked_target_id: null,
      target_locked: false,
      last_cmd_ack: null,
      updated_at: 0,
    };

    if (this.ctx && typeof this.ctx.blockConcurrencyWhile === 'function') {
      this._readyPromise = this.ctx.blockConcurrencyWhile(() => this.initState());
    } else {
      this._readyPromise = this.initState();
    }
  }

  async initState() {
    this.vapid = await this.loadOrCreateVapidKeys();
    const lastAlertId = await this.ctx.storage.get('push:lastAlertId');
    this.lastPushedAlertId = typeof lastAlertId === 'string' && lastAlertId.length ? lastAlertId : null;

    const storedSubs = await this.ctx.storage.list({ prefix: 'push:sub:' });
    this.subscriptions.clear();
    for (const [key, value] of storedSubs.entries()) {
      if (value && typeof value.endpoint === 'string' && value.keys) {
        this.subscriptions.set(key, value);
      }
    }
  }

  async ensureReady() {
    if (!this._readyPromise) {
      this._readyPromise = this.initState();
    }
    return this._readyPromise;
  }

  withSubLock(fn) {
    const run = this._subMutex.then(() => fn());
    this._subMutex = run.catch(() => {});
    return run;
  }

  async loadOrCreateVapidKeys() {
    const envPub = this.env?.VAPID_PUBLIC_KEY;
    const envPriv = this.env?.VAPID_PRIVATE_KEY;
    if (typeof envPub === 'string' && envPub.trim() && typeof envPriv === 'string' && envPriv.trim()) {
      try {
        if (envPriv.trim().startsWith('{')) {
          const privJwk = JSON.parse(envPriv.trim());
          const pubJwk = envPub.trim().startsWith('{') ? JSON.parse(envPub.trim()) : null;
          return await importVapidKeysFromJwk(privJwk, pubJwk);
        }
        return await importVapidKeysFromRaw(envPub.trim(), envPriv.trim());
      } catch {
        // Fall back to DO-persisted VAPID keypair if env override is malformed
      }
    }

    const stored = await this.ctx.storage.get('vapid:jwk');
    if (stored && stored.privateJwk && stored.publicJwk) {
      try {
        return await importVapidKeysFromJwk(stored.privateJwk, stored.publicJwk);
      } catch {
        // Regenerate below if corrupted
      }
    }

    const generated = await generateVapidKeyPair();
    await this.ctx.storage.put('vapid:jwk', {
      privateJwk: generated.privateJwk,
      publicJwk: generated.publicJwk,
    });
    return generated;
  }

  runInBackground(promise) {
    const safePromise = Promise.resolve(promise).catch(() => null);
    if (this.ctx && typeof this.ctx.waitUntil === 'function') {
      this.ctx.waitUntil(safePromise);
    }
    return safePromise;
  }

  async resetLastPushedAlertId() {
    await this.ensureReady();
    this.lastPushedAlertId = null;
    await this.ctx.storage.delete('push:lastAlertId');
  }

  async dispatchAlertPushIfNew(alertId, payload) {
    await this.ensureReady();
    if (!alertId || typeof alertId !== 'string') {
      return { ok: true, skipped: true, reason: 'missing_alert_id', sent: 0, total: this.subscriptions.size, results: [] };
    }
    if (this.lastPushedAlertId === alertId) {
      return { ok: true, skipped: true, reason: 'duplicate', sent: 0, total: this.subscriptions.size, results: [] };
    }
    this.lastPushedAlertId = alertId;
    await this.ctx.storage.put('push:lastAlertId', alertId);
    return this.sendPushToAll(payload);
  }

  async sendPushToSubscription(storageKey, sub, payloadJson) {
    try {
      const body = await encryptWebPushPayload(sub.keys.p256dh, sub.keys.auth, payloadJson);
      const jwt = await createVapidJwt(sub.endpoint, this.vapid);
      const res = await fetch(sub.endpoint, {
        method: 'POST',
        headers: {
          TTL: '86400',
          Urgency: 'high',
          'Content-Encoding': 'aes128gcm',
          'Content-Type': 'application/octet-stream',
          Authorization: `vapid t=${jwt}, k=${this.vapid.publicKey}`,
        },
        body,
        signal: AbortSignal.timeout(PUSH_TIMEOUT_MS),
      });

      const expired = res.status === 404 || res.status === 410;
      const ok = res.status >= 200 && res.status < 300;
      return {
        storageKey,
        endpoint: sub.endpoint,
        status: res.status,
        ok,
        pruned: expired,
      };
    } catch (err) {
      return {
        storageKey,
        endpoint: sub.endpoint,
        status: 0,
        ok: false,
        pruned: false,
        error: err && err.message ? err.message : 'Push delivery error',
      };
    }
  }

  async sendPushToAll(payload) {
    await this.ensureReady();
    const entries = Array.from(this.subscriptions.entries());
    if (entries.length === 0) {
      return { ok: true, sent: 0, total: 0, results: [] };
    }

    const payloadJson = JSON.stringify(payload);
    const settled = await Promise.all(
      entries.map(([storageKey, sub]) => this.sendPushToSubscription(storageKey, sub, payloadJson))
    );

    const pruneKeys = [];
    let sent = 0;
    const results = settled.map((item) => {
      if (item.ok) sent += 1;
      if (item.pruned) {
        pruneKeys.push(item.storageKey);
      }
      const { storageKey, ...publicResult } = item;
      return publicResult;
    });

    if (pruneKeys.length > 0) {
      await this.withSubLock(async () => {
        for (const k of pruneKeys) {
          this.subscriptions.delete(k);
        }
        await Promise.all(pruneKeys.map((k) => this.ctx.storage.delete(k)));
      });
    }

    return {
      ok: true,
      sent,
      total: entries.length,
      results,
    };
  }

  broadcast(payload) {
    const text = JSON.stringify(payload);
    for (const ws of this.sockets) {
      if (typeof ws.readyState === 'number' && ws.readyState !== 1) {
        this.sockets.delete(ws);
        continue;
      }
      try {
        ws.send(text);
      } catch {
        this.sockets.delete(ws);
      }
    }
  }

  broadcastBinary(buf) {
    for (const ws of this.sockets) {
      if (typeof ws.readyState === 'number' && ws.readyState !== 1) {
        this.sockets.delete(ws);
        continue;
      }
      try {
        ws.send(buf);
      } catch {
        this.sockets.delete(ws);
      }
    }
  }

  enqueueCommand(cmd) {
    const item = { ...cmd, id: `${Date.now()}-${Math.random().toString(36).slice(2, 6)}`, ts: Date.now() };
    this.pendingCommands.push(item);
    if (this.pendingCommands.length > 20) this.pendingCommands.shift();

    if (
      cmd.type === 'cancel_alert' ||
      cmd.type === 'ack_alert' ||
      (cmd.type === 'toggle_detection' && !cmd.enabled)
    ) {
      this.lastPushedAlertId = null;
      this.runInBackground(this.resetLastPushedAlertId());
    }

    const sensLabelMap = { low: '低（低誤報）', medium: '中（標準）', high: '高（最早預警）' };
    const sensText = sensLabelMap[String(cmd.level || cmd.sensitivity || 'medium').toLowerCase()] || String(cmd.level || cmd.sensitivity || 'medium');

    const labels = {
      cancel_alert: ['已發送取消警報指令', '家屬透過 App 取消跌倒倒數／誤報', 'ok'],
      ack_alert: ['家屬已確認緊急通知', '正在聯絡長者或安排協助', 'warn'],
      center_gimbal: ['雲台置中指令已發送', '將水平與俯仰伺服復歸至中心位置', 'info'],
      nudge_gimbal: ['雲台微調指令已發送', `偏移 Δpan=${cmd.dpan || 0}, Δtilt=${cmd.dtilt || 0}`, 'info'],
      toggle_tracking: ['切換 AI 追蹤模式', cmd.enabled ? '已開啟自動雲台追蹤' : '已暫停自動雲台追蹤', 'info'],
      toggle_detection: [
        '切換跌倒偵測狀態',
        cmd.enabled ? '已啟動跌倒偵測，開始監察跌倒風險' : '已停止跌倒偵測（僅維持雲台追蹤）',
        cmd.enabled ? 'ok' : 'info',
      ],
      set_stream: ['切換即時影像串流', cmd.enabled ? '已開啟按需即時影像' : '已開啟私隱遮罩模式', 'info'],
      set_grace: ['更新緩衝倒數秒數', `緩衝期已設定為 ${cmd.seconds} 秒`, 'info'],
      set_sensitivity: ['更新偵測靈敏度', `跌倒偵測靈敏度已設定為：${sensText}`, 'info'],
      simulate_fall: ['啟動演示跌倒測試', '模擬偵測到跌倒並開始緩衝倒數', 'warn'],
      reselect_target: ['已要求重新鎖定畫面中心目標', '已重置鎖定並鎖定畫面中心最接近的人員', 'info'],
    };
    const meta = labels[cmd.type];
    if (meta) this.pushEvent('command', meta[0], meta[1], meta[2]);

    this.broadcast({ type: 'state', data: this.buildState() });
    return item;
  }

  pushEvent(type, title, detail, level = 'info') {
    const evt = {
      id: `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
      ts: Date.now(),
      type,
      level,
      title,
      detail,
    };
    this.events.unshift(evt);
    if (this.events.length > 40) this.events.length = 40;
    return evt;
  }

  buildState() {
    const now = Date.now();
    const piOnline = this.lastPiSeenTs > 0 && now - this.lastPiSeenTs < 12000;
    return {
      ok: true,
      now,
      pi_online: piOnline,
      last_pi_seen_ms: this.lastPiSeenTs,
      viewers: this.sockets.size,
      frame_ts: this.latestFrameTs,
      has_frame: this.latestFrame !== null,
      telemetry: {
        ...this.telemetry,
        status: piOnline ? this.telemetry.status : 'offline',
      },
      events: this.events.slice(0, 20),
    };
  }

  async fetch(request) {
    if (request.method === 'OPTIONS') {
      return new Response(null, { status: 204, headers: CORS_HEADERS });
    }

    await this.ensureReady();

    const url = new URL(request.url);
    const path = url.pathname;

    if (path === '/api/ws') {
      if (request.headers.get('Upgrade') !== 'websocket') {
        return new Response('Expected WebSocket', { status: 426, headers: CORS_HEADERS });
      }
      const pair = new WebSocketPair();
      const [client, server] = Object.values(pair);
      server.accept();
      this.sockets.add(server);
      this.lastViewerTs = Date.now();

      server.send(JSON.stringify({ type: 'state', data: this.buildState() }));
      if (this.latestFrame) {
        try {
          server.send(this.latestFrame);
        } catch {}
      }

      server.addEventListener('message', (ev) => {
        this.lastViewerTs = Date.now();
        try {
          const msg = JSON.parse(typeof ev.data === 'string' ? ev.data : '');
          if (!msg || typeof msg !== 'object') return;
          if (msg.type === 'ping') {
            server.send(JSON.stringify({ type: 'pong', ts: Date.now(), client_ts: typeof msg.ts === 'number' ? msg.ts : null }));
          } else if (msg.type === 'request_state') {
            server.send(JSON.stringify({ type: 'state', data: this.buildState() }));
          } else if (msg.type === 'command') {
            const payload = msg.payload || msg.data || msg.cmd;
            if (payload && typeof payload === 'object' && !Array.isArray(payload) && typeof payload.type === 'string') {
              const queued = this.enqueueCommand(payload);
              server.send(JSON.stringify({ type: 'cmd_queued', client_req_id: msg.req_id || null, queued }));
            }
          }
        } catch {}
      });

      server.addEventListener('close', () => {
        this.sockets.delete(server);
      });
      server.addEventListener('error', () => {
        this.sockets.delete(server);
      });

      return new Response(null, { status: 101, webSocket: client });
    }

    if (path === '/api/state' && request.method === 'GET') {
      this.lastViewerTs = Date.now();
      return jsonResponse(this.buildState());
    }

    if (path === '/api/frame' && request.method === 'GET') {
      this.lastViewerTs = Date.now();
      if (!this.latestFrame) {
        return new Response(null, { status: 204, headers: CORS_HEADERS });
      }
      return new Response(this.latestFrame, {
        status: 200,
        headers: {
          'Content-Type': 'image/jpeg',
          'Cache-Control': 'no-store, no-cache, must-revalidate',
          'X-Frame-Ts': String(this.latestFrameTs),
          ...CORS_HEADERS,
        },
      });
    }

    if (path === '/api/push/vapid-key' && request.method === 'GET') {
      return jsonResponse({
        ok: true,
        publicKey: this.vapid.publicKey,
      });
    }

    if (path === '/api/push/subscribe' && request.method === 'POST') {
      let body = {};
      try {
        body = await request.json();
      } catch {
        return jsonResponse({ ok: false, error: 'Invalid JSON' }, 400);
      }

      const check = validatePushSubscription(body);
      if (!check.valid) {
        return jsonResponse({ ok: false, error: check.error }, 400);
      }

      const subHash = await sha256Hex(check.subscription.endpoint);
      const storageKey = `push:sub:${subHash}`;
      const uaRaw = typeof body.ua === 'string' ? body.ua : request.headers.get('User-Agent') || '';
      const ua = uaRaw.trim() ? uaRaw.trim().slice(0, 256) : undefined;

      const count = await this.withSubLock(async () => {
        const existing = this.subscriptions.get(storageKey);

        if (!existing && this.subscriptions.size >= MAX_PUSH_SUBSCRIPTIONS) {
          let oldestKey = null;
          let oldestTs = Infinity;
          for (const [k, v] of this.subscriptions.entries()) {
            const ts = typeof v.created_at === 'number' ? v.created_at : 0;
            if (ts < oldestTs) {
              oldestTs = ts;
              oldestKey = k;
            }
          }
          if (oldestKey) {
            this.subscriptions.delete(oldestKey);
            await this.ctx.storage.delete(oldestKey);
          }
        }

        const now = Date.now();
        const record = {
          endpoint: check.subscription.endpoint,
          keys: check.subscription.keys,
          ...(ua ? { ua } : {}),
          created_at: existing?.created_at || now,
          updated_at: now,
        };

        this.subscriptions.set(storageKey, record);
        await this.ctx.storage.put(storageKey, record);
        return this.subscriptions.size;
      });
      return jsonResponse({ ok: true, count });
    }

    if (path === '/api/push/unsubscribe' && request.method === 'POST') {
      let body = {};
      try {
        body = await request.json();
      } catch {
        return jsonResponse({ ok: false, error: 'Invalid JSON' }, 400);
      }
      if (!body || typeof body.endpoint !== 'string' || !body.endpoint.trim()) {
        return jsonResponse({ ok: false, error: 'Missing endpoint' }, 400);
      }

      const subHash = await sha256Hex(body.endpoint.trim());
      const storageKey = `push:sub:${subHash}`;
      const count = await this.withSubLock(async () => {
        if (this.subscriptions.has(storageKey)) {
          this.subscriptions.delete(storageKey);
          await this.ctx.storage.delete(storageKey);
        }
        return this.subscriptions.size;
      });
      return jsonResponse({ ok: true, count });
    }

    if (path === '/api/push/test' && request.method === 'POST') {
      let body = {};
      const ct = request.headers.get('content-type') || '';
      if (ct.includes('application/json')) {
        try {
          body = await request.json();
        } catch {
          body = {};
        }
      }
      const now = Date.now();
      const testPayload = {
        title: (typeof body?.title === 'string' && body.title.trim()) || 'FallGuard 測試通知',
        body:
          (typeof body?.body === 'string' && body.body.trim()) ||
          '手機推播與通知通道運作正常，跌倒發生時將即時發送警報。',
        alert_id: `test-${now}`,
        tag: 'fallguard-test',
        url: '/',
        ts: now,
        level: 'info',
      };
      const result = await this.sendPushToAll(testPayload);
      return jsonResponse(result);
    }

    if (path === '/api/pi/telemetry' && request.method === 'POST') {
      let body = {};
      try {
        body = await request.json();
      } catch {
        return jsonResponse({ ok: false, error: 'Invalid JSON' }, 400);
      }
      if (!body || typeof body !== 'object' || Array.isArray(body)) {
        return jsonResponse({ ok: false, error: 'Invalid telemetry payload' }, 400);
      }

      const now = Date.now();
      const prevStatus = this.telemetry.status;
      const prevAlert = Boolean(this.telemetry.alert_active);
      const prevAlertId = this.telemetry.alert_id;

      this.lastPiSeenTs = now;
      this.telemetry = {
        ...this.telemetry,
        ...body,
        updated_at: now,
      };

      const isAlertActive = Boolean(this.telemetry.alert_active);
      const currentAlertId =
        typeof this.telemetry.alert_id === 'string' && this.telemetry.alert_id.trim()
          ? this.telemetry.alert_id.trim()
          : null;
      const postureLabel = formatPostureZh(this.telemetry.posture);
      const graceTotal = Number.isFinite(Number(this.telemetry.grace_total))
        ? Number(this.telemetry.grace_total)
        : 0;

      if (isAlertActive && !prevAlert) {
        const detail = `偵測到${postureLabel}（信心度 ${Math.round((this.telemetry.confidence || 0) * 100)}%），${graceTotal > 0 ? '倒數結束未取消' : '即時觸發緊急警報'}`;
        this.pushEvent('alert', '緊急跌倒警報已觸發', detail, 'danger');
        if (currentAlertId) {
          this.runInBackground(
            this.dispatchAlertPushIfNew(currentAlertId, {
              title: 'FallGuard 緊急跌倒警報',
              body: detail,
              alert_id: currentAlertId,
              tag: `fallguard-alert-${currentAlertId}`,
              url: '/',
              ts: now,
              level: 'danger',
            })
          );
        }
      } else if (isAlertActive && currentAlertId && currentAlertId !== prevAlertId) {
        const detail = `偵測到${postureLabel}（信心度 ${Math.round((this.telemetry.confidence || 0) * 100)}%），請立即確認長者狀況`;
        this.runInBackground(
          this.dispatchAlertPushIfNew(currentAlertId, {
            title: 'FallGuard 緊急跌倒警報',
            body: detail,
            alert_id: currentAlertId,
            tag: `fallguard-alert-${currentAlertId}`,
            url: '/',
            ts: now,
            level: 'danger',
          })
        );
      } else if (this.telemetry.status === 'grace' && prevStatus !== 'grace') {
        this.pushEvent(
          'grace',
          '偵測到疑似跌倒，進入緩衝倒數',
          `緩衝時間 ${graceTotal} 秒，家屬或長者可隨時取消誤報`,
          'warn'
        );
      } else if (prevAlert && !isAlertActive) {
        this.pushEvent('resolved', '警報已解除', '系統恢復正常監察狀態', 'ok');
        if (body.alert_id === undefined) {
          this.telemetry.alert_id = null;
        }
        this.lastPushedAlertId = null;
        this.runInBackground(this.resetLastPushedAlertId());
      }

      const commands = this.pendingCommands.splice(0, this.pendingCommands.length);
      const state = this.buildState();
      this.broadcast({ type: 'state', data: state });

      const viewerActive = this.sockets.size > 0 || now - this.lastViewerTs < 15000;
      return jsonResponse({
        ok: true,
        viewer_active: viewerActive,
        commands,
      });
    }

    if (path === '/api/pi/frame' && request.method === 'POST') {
      const buf = await request.arrayBuffer();
      if (buf.byteLength > 0 && buf.byteLength <= 1_500_000) {
        this.latestFrame = buf;
        this.latestFrameTs = Date.now();
        this.lastPiSeenTs = this.latestFrameTs;
        this.broadcastBinary(buf);
      }
      return jsonResponse({ ok: true, bytes: buf.byteLength, ts: this.latestFrameTs });
    }

    if (path === '/api/pi/alert' && request.method === 'POST') {
      let body = {};
      try {
        body = await request.json();
      } catch {
        return jsonResponse({ ok: false, error: 'Invalid JSON' }, 400);
      }
      if (!body || typeof body !== 'object' || Array.isArray(body)) {
        return jsonResponse({ ok: false, error: 'Invalid alert payload' }, 400);
      }

      const now = Date.now();
      this.lastPiSeenTs = now;
      const alertId =
        (typeof body.alert_id === 'string' && body.alert_id.trim()) ||
        this.telemetry.alert_id ||
        `alert-${now}`;

      this.telemetry.alert_active = true;
      this.telemetry.status = 'alert';
      this.telemetry.alert_id = alertId;
      if (typeof body.posture === 'string') {
        this.telemetry.posture = body.posture;
      }
      if (typeof body.confidence === 'number') {
        this.telemetry.confidence = body.confidence;
      }
      this.telemetry.updated_at = now;

      const title = body.title || '緊急跌倒警報';
      const detail = body.detail || 'Raspberry Pi 本地邏輯確認跌倒事件';
      const level = body.level || 'danger';

      const evt = this.pushEvent(body.type || 'alert', title, detail, level);
      this.broadcast({ type: 'event', data: evt });
      this.broadcast({ type: 'state', data: this.buildState() });

      this.runInBackground(
        this.dispatchAlertPushIfNew(alertId, {
          title: title.startsWith('FallGuard') ? title : `FallGuard ${title}`,
          body: detail,
          alert_id: alertId,
          tag: `fallguard-alert-${alertId}`,
          url: '/',
          ts: now,
          level,
        })
      );

      return jsonResponse({ ok: true, event: evt, alert_id: alertId });
    }

    if (path === '/api/command' && request.method === 'POST') {
      let cmd = {};
      try {
        cmd = await request.json();
      } catch {
        return jsonResponse({ ok: false, error: 'Invalid JSON' }, 400);
      }
      if (!cmd || typeof cmd !== 'object' || Array.isArray(cmd) || typeof cmd.type !== 'string') {
        return jsonResponse({ ok: false, error: 'Missing command type' }, 400);
      }

      const item = this.enqueueCommand(cmd);
      return jsonResponse({ ok: true, queued: item });
    }

    return jsonResponse({ ok: false, error: 'Not found' }, 404);
  }
}
