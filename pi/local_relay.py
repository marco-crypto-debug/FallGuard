#!/usr/bin/env python3
import asyncio
import base64
import hashlib
import json
import mimetypes
import struct
import time
import urllib.parse
from pathlib import Path

HOST = '127.0.0.1'
PORT = 8787
WEB_DIR = Path('/home/group4/gimbal/web')
WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'

STATE = {
    'telemetry': {
        'status': 'standby',
        'posture': 'none',
        'confidence': 0.0,
        'fall_reason': '',
        'fps': 0.0,
        'pan': 2048,
        'tilt': 2048,
        'tracking_enabled': True,
        'fall_detection_enabled': False,
        'stream_enabled': True,
        'alert_active': False,
        'grace_total': 0.0,
        'grace_remaining': 0.0,
        'sensitivity': 'medium',
        'camera_ok': False,
        'servo_ok': False,
    },
    'events': [],
    'commands': [],
    'frame': b'',
    'last_pi_ts': 0.0,
}
WS_CLIENTS = set()

FALLBACK_HTML = r"""<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>FallGuard 本機監察系統</title>
<style>
  body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Noto Sans TC",sans-serif;background:#f4f5f7;color:#111}
  header{background:#fff;padding:12px 20px;display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid #e5e7eb}
  .brand{display:flex;align-items:center;gap:10px;font-weight:700;font-size:18px}
  .badge{background:#dc2626;color:#fff;padding:4px 8px;border-radius:8px;font-size:13px}
  .pill{padding:5px 12px;border-radius:999px;font-size:13px;background:#eef2ff;color:#1d4ed8}
  .pill.alert{background:#dc2626;color:#fff;animation:pulse 1s infinite}
  @keyframes pulse{0%,100%{opacity:1}50%{opacity:.65}}
  .alert-bar{display:none;background:#dc2626;color:#fff;padding:14px 20px;align-items:center;justify-content:space-between}
  .alert-bar.show{display:flex}
  .wrap{display:grid;grid-template-columns:2fr 1fr;gap:16px;padding:16px;max-width:1320px;margin:0 auto}
  .card{background:#fff;border-radius:16px;padding:16px;box-shadow:0 1px 4px rgba(0,0,0,.06)}
  .row{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px}
  button{border:1px solid #d1d5db;background:#fff;padding:8px 14px;border-radius:10px;cursor:pointer;font-size:14px;font-weight:600}
  button.active{background:#111;color:#fff;border-color:#111}
  button.danger{background:#dc2626;color:#fff;border-color:#dc2626}
  .video-box{position:relative;background:#0b0f17;border-radius:12px;overflow:hidden;aspect-ratio:4/3;display:flex;align-items:center;justify-content:center}
  .video-box img{width:100%;height:100%;object-fit:contain;display:block}
  .overlay{position:absolute;top:10px;right:10px;background:rgba(0,0,0,.65);color:#fff;padding:4px 10px;border-radius:999px;font-size:12px}
  .metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:12px}
  .metric{background:#f9fafb;border-radius:12px;padding:10px;border:1px solid #eef0f3}
  .metric .k{font-size:12px;color:#6b7280}
  .metric .v{font-size:18px;font-weight:700;margin-top:4px}
  .dpad{display:grid;grid-template-columns:repeat(3,56px);gap:8px;justify-content:center;margin:14px 0}
  .dpad button{height:48px;font-size:18px}
  .events{max-height:220px;overflow:auto;font-size:13px;line-height:1.5}
  .ev{padding:6px 0;border-bottom:1px solid #f0f0f0}
  @media(max-width:900px){.wrap{grid-template-columns:1fr}}
</style>
</head>
<body>
<header>
  <div class="brand"><span class="badge">FG</span> FallGuard 本機模式（無須雲端）</div>
  <div id="statusPill" class="pill">連線中...</div>
</header>
<div id="alertBar" class="alert-bar">
  <div><strong id="alertTitle">緊急跌倒警報已觸發！</strong> <span id="alertDesc"></span></div>
  <div class="row" style="margin:0">
    <button onclick="sendCmd({type:'cancel_alert'})">取消誤報</button>
    <button onclick="sendCmd({type:'ack_alert'})">家屬已確認</button>
  </div>
</div>
<div class="wrap">
  <section class="card">
    <div class="row">
      <button id="streamBtn" onclick="toggleStream()">私隱遮罩：關</button>
      <button id="trackBtn" class="active" onclick="toggleTracking()">停止追蹤（追蹤中）</button>
      <button onclick="sendCmd({type:'reselect_target'})">重新選擇目標</button>
      <button id="detectBtn" class="active" onclick="toggleDetection()">開始偵測跌倒</button>
    </div>
    <div class="video-box">
      <img id="cam" alt="即時畫面">
      <div id="fpsTag" class="overlay">FPS 0.0</div>
    </div>
    <div class="metrics">
      <div class="metric"><div class="k">當前姿態</div><div id="mPosture" class="v">--</div></div>
      <div class="metric"><div class="k">AI 信心度</div><div id="mConf" class="v">0%</div></div>
      <div class="metric"><div class="k">緩衝倒數</div><div id="mGrace" class="v">--</div></div>
      <div class="metric"><div class="k">雲台座標</div><div id="mGimbal" class="v">2048 / 2048</div></div>
    </div>
    <div id="reasonLine" style="margin-top:10px;font-size:13px;color:#4b5563">等待樹莓派狀態...</div>
  </section>
  <aside style="display:flex;flex-direction:column;gap:16px">
    <section class="card">
      <div style="display:flex;justify-content:space-between;align-items:center">
        <strong>雲台微調</strong>
        <button onclick="sendCmd({type:'center_gimbal'})">雲台置中</button>
      </div>
      <div class="dpad">
        <div></div><button onclick="sendCmd({type:'nudge_gimbal',dpan:0,dtilt:80})">↑</button><div></div>
        <button onclick="sendCmd({type:'nudge_gimbal',dpan:-80,dtilt:0})">←</button>
        <button class="active" onclick="sendCmd({type:'center_gimbal'})">◎</button>
        <button onclick="sendCmd({type:'nudge_gimbal',dpan:80,dtilt:0})">→</button>
        <div></div><button onclick="sendCmd({type:'nudge_gimbal',dpan:0,dtilt:-80})">↓</button><div></div>
      </div>
      <div style="margin-top:10px;font-size:13px;font-weight:600">跌倒偵測靈敏度</div>
      <div class="row" style="margin-top:6px">
        <button id="sensLow" onclick="sendCmd({type:'set_sensitivity',level:'low'})">低</button>
        <button id="sensMed" class="active" onclick="sendCmd({type:'set_sensitivity',level:'medium'})">中（標準）</button>
        <button id="sensHigh" onclick="sendCmd({type:'set_sensitivity',level:'high'})">高</button>
      </div>
      <div style="margin-top:8px;font-size:13px;font-weight:600">誤報緩衝秒數：<span id="graceVal">0</span> 秒</div>
      <div class="row" style="margin-top:6px;align-items:center">
        <input id="graceRange" type="range" min="0" max="15" step="1" value="0" oninput="document.getElementById('graceVal').textContent=this.value" style="flex:1">
        <button onclick="sendCmd({type:'set_grace',seconds:Number(document.getElementById('graceRange').value)})">套用</button>
      </div>
    </section>
    <section class="card">
      <strong>即時事件紀錄</strong>
      <div id="events" class="events" style="margin-top:8px">尚無事件</div>
    </section>
  </aside>
</div>
<script>
const postureMap = {fall:'跌倒',falling:'正在跌倒（預警）',pre_fall:'跌倒前兆（預警）',standing:'站立',walking:'行走',sitting:'坐姿',bending:'彎腰',tracking:'追蹤中',none:'無目標'};
let lastState = null, alarmTimer = null, audioCtx = null;

function beep() {
  try {
    audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    const osc = audioCtx.createOscillator(), gain = audioCtx.createGain();
    osc.type = 'sine'; osc.frequency.value = 880; gain.gain.value = 0.15;
    osc.connect(gain); gain.connect(audioCtx.destination);
    osc.start(); osc.stop(audioCtx.currentTime + 0.25);
  } catch (e) {}
}
function syncAlarm(active) {
  if (active && !alarmTimer) { beep(); alarmTimer = setInterval(beep, 1200); }
  else if (!active && alarmTimer) { clearInterval(alarmTimer); alarmTimer = null; }
}
async function sendCmd(cmd) {
  await fetch('/api/command?room=default', {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(cmd)
  });
}
function toggleStream() { sendCmd({type:'set_stream', enabled: !(lastState?.stream_enabled ?? true)}); }
function toggleTracking() { sendCmd({type:'toggle_tracking', enabled: !(lastState?.tracking_enabled ?? true)}); }
function toggleDetection() {
  if (lastState?.alert_active) sendCmd({type:'cancel_alert'});
  else sendCmd({type:'toggle_detection', enabled: !(lastState?.fall_detection_enabled ?? false)});
}
function renderState(data) {
  const t = data.telemetry || {};
  lastState = t;
  const pill = document.getElementById('statusPill');
  pill.textContent = data.pi_online ? (t.alert_active ? '警報觸發中' : (t.fall_detection_enabled ? '監察中' : '待機追蹤中')) : '等待鏡頭啟動...';
  pill.className = 'pill' + (t.alert_active ? ' alert' : '');
  document.getElementById('fpsTag').textContent = `FPS ${Number(t.fps || 0).toFixed(1)}`;
  document.getElementById('mPosture').textContent = postureMap[t.posture] || t.posture || '--';
  document.getElementById('mConf').textContent = `${Math.round((t.confidence || 0) * 100)}%`;
  document.getElementById('mGrace').textContent = t.grace_remaining > 0 ? `${Number(t.grace_remaining).toFixed(1)}s` : '--';
  document.getElementById('mGimbal').textContent = `${t.pan ?? 2048} / ${t.tilt ?? 2048}`;
  document.getElementById('reasonLine').textContent = t.fall_reason || '本機即時運作中';
  document.getElementById('streamBtn').textContent = t.stream_enabled === false ? '私隱遮罩：開' : '私隱遮罩：關';
  const tb = document.getElementById('trackBtn');
  tb.textContent = t.tracking_enabled === false ? '開啟追蹤' : '停止追蹤（追蹤中）';
  tb.className = t.tracking_enabled === false ? '' : 'active';
  const db = document.getElementById('detectBtn');
  if (t.alert_active) { db.textContent = '已觸發跌倒警報！（點擊重設）'; db.className = 'danger'; }
  else if (t.fall_detection_enabled) { db.textContent = '停止偵測跌倒（監察中）'; db.className = 'active'; }
  else { db.textContent = '開始偵測跌倒'; db.className = ''; }
  ['low','medium','high'].forEach((lvl, i) => {
    const id = ['sensLow','sensMed','sensHigh'][i];
    document.getElementById(id).className = (t.sensitivity || 'medium') === lvl ? 'active' : '';
  });
  const ab = document.getElementById('alertBar');
  ab.className = 'alert-bar' + (t.alert_active ? ' show' : '');
  document.getElementById('alertDesc').textContent = t.fall_reason || '';
  syncAlarm(Boolean(t.alert_active));
  if (Array.isArray(data.events) && data.events.length) {
    document.getElementById('events').innerHTML = data.events.slice(-15).reverse().map(e =>
      `<div class="ev"><strong>${e.title || '事件'}</strong><br>${e.detail || ''}</div>`
    ).join('');
  }
}
function connectWS() {
  const ws = new WebSocket(`ws://${location.host}/api/ws?room=default`);
  ws.binaryType = 'blob';
  let lastUrl = null;
  ws.onmessage = (ev) => {
    if (typeof ev.data === 'string') {
      const msg = JSON.parse(ev.data);
      if (msg.type === 'state') renderState(msg);
    } else {
      const url = URL.createObjectURL(ev.data);
      document.getElementById('cam').src = url;
      if (lastUrl) URL.revokeObjectURL(lastUrl);
      lastUrl = url;
    }
  };
  ws.onclose = () => setTimeout(connectWS, 1500);
}
connectWS();
setInterval(async () => {
  try {
    const r = await fetch('/api/state?room=default');
    if (r.ok) renderState(await r.json());
  } catch (e) {}
}, 1500);
</script>
</body>
</html>
"""

def ws_pack(payload: bytes, opcode: int) -> bytes:
    n = len(payload)
    if n < 126:
        header = struct.pack('!BB', 0x80 | opcode, n)
    elif n < 65536:
        header = struct.pack('!BBH', 0x80 | opcode, 126, n)
    else:
        header = struct.pack('!BBQ', 0x80 | opcode, 127, n)
    return header + payload

async def broadcast(payload: bytes, opcode: int):
    frame = ws_pack(payload, opcode)
    dead = []
    for w in list(WS_CLIENTS):
        try:
            w.write(frame)
            await w.drain()
        except Exception:
            dead.append(w)
    for w in dead:
        WS_CLIENTS.discard(w)

def make_state_payload():
    return {
        'type': 'state',
        'ok': True,
        'pi_online': (time.time() - STATE['last_pi_ts']) < 10.0,
        'telemetry': STATE['telemetry'],
        'events': STATE['events'][-30:],
        'viewer_active': True,
    }

def enqueue_cmd(cmd: dict):
    cmd = dict(cmd)
    cmd.setdefault('id', f'{int(time.time() * 1000)}-local')
    cmd.setdefault('ts', int(time.time() * 1000))
    STATE['commands'].append(cmd)
    return cmd

async def send_http(writer, status: str, body: bytes, content_type: str = 'application/json; charset=utf-8'):
    headers = (
        f'HTTP/1.1 {status}\r\n'
        f'Content-Type: {content_type}\r\n'
        f'Content-Length: {len(body)}\r\n'
        f'Access-Control-Allow-Origin: *\r\n'
        f'Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n'
        f'Access-Control-Allow-Headers: Content-Type, X-Room, X-Token, Authorization\r\n'
        f'Cache-Control: no-store\r\n'
        f'Connection: close\r\n\r\n'
    ).encode('utf-8')
    writer.write(headers + body)
    await writer.drain()

async def handle_ws(reader, writer, sec_key: str):
    accept = base64.b64encode(hashlib.sha1((sec_key + WS_GUID).encode()).digest()).decode()
    writer.write((
        'HTTP/1.1 101 Switching Protocols\r\n'
        'Upgrade: websocket\r\n'
        'Connection: Upgrade\r\n'
        f'Sec-WebSocket-Accept: {accept}\r\n\r\n'
    ).encode('utf-8'))
    await writer.drain()
    WS_CLIENTS.add(writer)
    try:
        writer.write(ws_pack(json.dumps(make_state_payload()).encode('utf-8'), 0x1))
        if STATE['frame']:
            writer.write(ws_pack(STATE['frame'], 0x2))
        await writer.drain()
        while True:
            hdr = await reader.readexactly(2)
            b1, b2 = hdr[0], hdr[1]
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack('!H', await reader.readexactly(2))[0]
            elif length == 127:
                length = struct.unpack('!Q', await reader.readexactly(8))[0]
            mask = await reader.readexactly(4) if masked else b''
            data = bytearray(await reader.readexactly(length))
            if masked:
                for i in range(length):
                    data[i] ^= mask[i & 3]
            if opcode == 0x8:
                break
            elif opcode == 0x9:
                writer.write(ws_pack(bytes(data), 0xA))
                await writer.drain()
            elif opcode == 0x1:
                try:
                    msg = json.loads(data.decode('utf-8'))
                except Exception:
                    continue
                if msg.get('type') == 'ping':
                    pong = {'type': 'pong', 'client_ts': msg.get('ts'), 'server_ts': int(time.time() * 1000)}
                    writer.write(ws_pack(json.dumps(pong).encode('utf-8'), 0x1))
                    await writer.drain()
                elif msg.get('type') == 'command' and isinstance(msg.get('command'), dict):
                    enqueue_cmd(msg['command'])
                elif isinstance(msg, dict) and msg.get('type'):
                    enqueue_cmd(msg)
    except Exception:
        pass
    finally:
        WS_CLIENTS.discard(writer)
        try:
            writer.close()
        except Exception:
            pass

async def handle_client(reader, writer):
    try:
        raw = await reader.readuntil(b'\r\n\r\n')
    except Exception:
        writer.close()
        return
    lines = raw.decode('iso-8859-1').split('\r\n')
    if not lines or len(lines[0].split(' ')) < 2:
        writer.close()
        return
    method, target = lines[0].split(' ', 2)[:2]
    headers = {}
    for ln in lines[1:]:
        if ':' in ln:
            k, v = ln.split(':', 1)
            headers[k.strip().lower()] = v.strip()

    path = urllib.parse.urlsplit(target).path
    if headers.get('upgrade', '').lower() == 'websocket' and path == '/api/ws':
        await handle_ws(reader, writer, headers.get('sec-websocket-key', ''))
        return

    clen = int(headers.get('content-length', '0') or '0')
    body = await reader.readexactly(clen) if clen > 0 else b''

    if method == 'OPTIONS':
        await send_http(writer, '204 No Content', b'', 'text/plain')
    elif path == '/api/health':
        await send_http(writer, '200 OK', json.dumps({'ok': True, 'service': 'fallguard-local'}).encode())
    elif path == '/api/state':
        await send_http(writer, '200 OK', json.dumps(make_state_payload()).encode())
    elif path == '/api/frame':
        if STATE['frame']:
            await send_http(writer, '200 OK', STATE['frame'], 'image/jpeg')
        else:
            await send_http(writer, '404 Not Found', b'{}')
    elif path == '/api/command' and method == 'POST':
        cmd = enqueue_cmd(json.loads(body.decode('utf-8') or '{}'))
        await send_http(writer, '200 OK', json.dumps({'ok': True, 'queued': cmd}).encode())
    elif path in ('/api/pi/commands', '/api/pi/poll') and method == 'GET':
        cmds = list(STATE['commands'])
        STATE['commands'].clear()
        await send_http(writer, '200 OK', json.dumps({'ok': True, 'commands': cmds, 'viewer_active': True}).encode())
    elif path == '/api/pi/telemetry' and method == 'POST':
        data = json.loads(body.decode('utf-8') or '{}')
        if isinstance(data, dict):
            STATE['telemetry'].update(data)
            STATE['last_pi_ts'] = time.time()
            await broadcast(json.dumps(make_state_payload()).encode('utf-8'), 0x1)
        cmds = list(STATE['commands'])
        STATE['commands'].clear()
        await send_http(writer, '200 OK', json.dumps({'ok': True, 'viewer_active': True, 'commands': cmds}).encode())
    elif path == '/api/pi/frame' and method == 'POST':
        frame_bytes = body
        if headers.get('content-type', '').startswith('application/json'):
            obj = json.loads(body.decode('utf-8') or '{}')
            b64 = obj.get('frame') or obj.get('jpeg') or ''
            frame_bytes = base64.b64decode(b64.split(',')[-1]) if b64 else b''
        if frame_bytes:
            STATE['frame'] = frame_bytes
            STATE['last_pi_ts'] = time.time()
            await broadcast(frame_bytes, 0x2)
        await send_http(writer, '200 OK', json.dumps({'ok': True, 'viewer_active': True}).encode())
    elif path == '/api/pi/alert' and method == 'POST':
        ev = json.loads(body.decode('utf-8') or '{}')
        if isinstance(ev, dict):
            STATE['events'].append(ev)
            STATE['events'] = STATE['events'][-50:]
            STATE['telemetry']['status'] = 'alert'
            STATE['telemetry']['alert_active'] = True
            STATE['last_pi_ts'] = time.time()
            await broadcast(json.dumps({'type': 'event', 'event': ev}).encode('utf-8'), 0x1)
            await broadcast(json.dumps(make_state_payload()).encode('utf-8'), 0x1)
        await send_http(writer, '200 OK', json.dumps({'ok': True}).encode())
    else:
        rel = 'index.html' if path in ('/', '') else path.lstrip('/')
        file_path = (WEB_DIR / rel).resolve()
        if WEB_DIR.exists() and str(file_path).startswith(str(WEB_DIR.resolve())) and file_path.is_file():
            ctype = mimetypes.guess_type(str(file_path))[0] or 'application/octet-stream'
            await send_http(writer, '200 OK', file_path.read_bytes(), ctype)
        elif path in ('/', '/index.html'):
            await send_http(writer, '200 OK', FALLBACK_HTML.encode('utf-8'), 'text/html; charset=utf-8')
        else:
            await send_http(writer, '404 Not Found', b'Not Found', 'text/plain')
    try:
        writer.close()
    except Exception:
        pass

async def main():
    server = await asyncio.start_server(handle_client, HOST, PORT)
    print(f'[local-relay] listening on http://{HOST}:{PORT}', flush=True)
    async with server:
        await server.serve_forever()

if __name__ == '__main__':
    asyncio.run(main())
