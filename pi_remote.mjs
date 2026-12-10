import { spawn } from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

const rawArgs = process.argv.slice(2);
let timeoutSec = Number(process.env.PI_TIMEOUT_SEC || 120);
if (!Number.isFinite(timeoutSec) || timeoutSec <= 0) timeoutSec = 120;

let uploadLocal = null;
let uploadRemote = null;
const cmdArgs = [];

for (let i = 0; i < rawArgs.length; i++) {
  const a = rawArgs[i];
  if (a === '--timeout' && i + 1 < rawArgs.length) {
    const val = Number(rawArgs[++i]);
    if (!Number.isFinite(val) || val <= 0) {
      console.error('Invalid --timeout value');
      process.exit(1);
    }
    timeoutSec = val;
  } else if (a.startsWith('--timeout=')) {
    const val = Number(a.slice('--timeout='.length));
    if (!Number.isFinite(val) || val <= 0) {
      console.error('Invalid --timeout value');
      process.exit(1);
    }
    timeoutSec = val;
  } else if (a === '--upload' && i + 2 < rawArgs.length) {
    uploadLocal = rawArgs[++i];
    uploadRemote = rawArgs[++i];
  } else {
    cmdArgs.push(a);
  }
}

const cmd = cmdArgs.join(' ');
if (!uploadLocal && !cmd) {
  console.error('Usage:');
  console.error('  node pi_remote.mjs [--timeout <sec>] <shell command>');
  console.error('  node pi_remote.mjs [--timeout <sec>] --upload <localPath> <remotePath>');
  process.exit(1);
}

if (uploadLocal && !fs.existsSync(uploadLocal)) {
  console.error(`Local file not found: ${uploadLocal}`);
  process.exit(1);
}

const profileDir = '/private/var/folders/68/j807sbrd263583y57ddh_j040000gn/T/opencode/rpi_chrome_profile';
fs.mkdirSync(profileDir, { recursive: true });
const chromePath = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
const port = Number(process.env.PI_CDP_PORT || 9231);
const targetUrl = 'https://connect.raspberrypi.com/devices/ab779af3-0d14-408f-85a7-1d247c6b2a5e/remote-shell-session';

const chrome = spawn(chromePath, [
  '--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
  `--remote-debugging-port=${port}`, `--user-data-dir=${profileDir}`, targetUrl
], { stdio: 'ignore' });

const sleep = ms => new Promise(r => setTimeout(r, ms));

async function getTargets() {
  for (let i = 0; i < 40; i++) {
    try {
      const res = await fetch(`http://127.0.0.1:${port}/json/list`);
      if (res.ok) {
        const page = (await res.json()).find(t => t.type === 'page');
        if (page && page.webSocketDebuggerUrl) return page;
      }
    } catch {}
    await sleep(250);
  }
  throw new Error('Chrome CDP did not start');
}

class CDP {
  constructor(wsUrl) {
    this.ws = new WebSocket(wsUrl);
    this.id = 0;
    this.pending = new Map();
    this.ready = new Promise((res, rej) => {
      this.ws.addEventListener('open', res);
      this.ws.addEventListener('error', rej);
    });
    this.ws.addEventListener('message', (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { res, rej } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) rej(new Error(JSON.stringify(msg.error)));
        else res(msg.result);
      }
    });
  }
  send(method, params = {}) {
    const id = ++this.id;
    return new Promise((res, rej) => {
      this.pending.set(id, { res, rej });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
  async eval(expression) {
    const r = await this.send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
    return r.result?.value;
  }
  close() { this.ws.close(); }
}

async function ensureSignedIn(cdp) {
  for (let step = 0; step < 10; step++) {
    await sleep(2000);
    const url = await cdp.eval('location.href');
    if (url.includes('connect.raspberrypi.com/sign-in')) {
      await cdp.eval(`(() => {
        const btns = [...document.querySelectorAll('button')];
        const b = btns.find(x => x.innerText.includes('marcotsk210'))
               || btns.find(x => x.innerText.includes('Sign in') && !x.innerText.includes('another'));
        if (b) b.click();
      })()`);
      continue;
    }
    if (url.includes('id.raspberrypi.com/sign-in')) {
      await cdp.eval(`(() => {
        const email = document.querySelector('input[type=email], input[name*=email], input[id*=email]');
        const pass = document.querySelector('input[type=password]');
        if (email) { email.value = 'marcotsk210@gmail.com'; email.dispatchEvent(new Event('input', {bubbles:true})); }
        if (pass) { pass.value = '1552gtsK'; pass.dispatchEvent(new Event('input', {bubbles:true})); }
        document.querySelector('input[type=submit], button[type=submit]')?.click();
      })()`);
      continue;
    }
    if (url.includes('remote-shell-session')) return;
    if (url.includes('connect.raspberrypi.com')) {
      await cdp.send('Page.navigate', { url: targetUrl });
    }
  }
}

async function readTerminal(cdp) {
  return await cdp.eval(`(() => {
    const rows = [...document.querySelectorAll('.xterm-rows > div')];
    if (rows.length) return rows.map(r => r.textContent).join(String.fromCharCode(10));
    return document.body ? document.body.innerText : '';
  })()`).catch(() => '');
}

async function focusTerminal(cdp) {
  await cdp.eval(`(() => {
    const ta = document.querySelector('.xterm-helper-textarea');
    if (ta) ta.focus();
  })()`);
}

async function sendLine(cdp, text) {
  await cdp.send('Input.insertText', { text });
  await cdp.send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 });
  await cdp.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 });
}

async function sendPaste(cdp, text) {
  return await cdp.eval(`(() => {
    const ta = document.querySelector('.xterm-helper-textarea');
    if (!ta) return 'no-ta';
    ta.focus();
    const dt = new DataTransfer();
    dt.setData('text/plain', ${JSON.stringify(text)});
    const ev = new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true });
    ta.dispatchEvent(ev);
    return 'ok';
  })()`);
}

async function runCommand(cdp, command, maxWaitSec) {
  await focusTerminal(cdp);
  const tag = String(Date.now()).slice(-7);
  const markerStart = `__S${tag}__`;
  const markerEnd = `__E${tag}__`;
  const fullCmd = `printf '\\n${markerStart}\\n'; ${command}; printf '\\n${markerEnd}:%d\\n' "$?"`;

  await sendLine(cdp, fullCmd);

  let out = '';
  const endRe = new RegExp(`(?:^|\\n)${markerEnd}:(\\d+)`);
  const deadline = Date.now() + maxWaitSec * 1000;
  while (Date.now() < deadline) {
    await sleep(500);
    out = await readTerminal(cdp);
    if (out && endRe.test(out)) break;
  }

  const lines = out.split('\n');
  let sIdx = -1, eIdx = -1;
  const lineEndRe = new RegExp(`^${markerEnd}:\\d+`);
  for (let i = lines.length - 1; i >= 0; i--) {
    const trimmed = lines[i].trim();
    if (eIdx === -1 && lineEndRe.test(trimmed)) eIdx = i;
    if (eIdx !== -1 && trimmed === markerStart) { sIdx = i; break; }
  }
  if (eIdx !== -1) {
    return {
      ok: true,
      stdout: lines.slice(sIdx !== -1 ? sIdx + 1 : 0, eIdx).join('\n'),
      exitMarker: lines[eIdx].trim(),
      raw: out,
    };
  }
  return { ok: false, stdout: out, exitMarker: null, raw: out };
}

function wrapBase64(b64, width = 76) {
  const lines = [];
  for (let i = 0; i < b64.length; i += width) {
    lines.push(b64.slice(i, i + width));
  }
  return lines.join('\n');
}

function shellQuote(s) {
  return `'${s.replace(/'/g, `'\\''`)}'`;
}

async function uploadFile(cdp, localPath, remotePath, maxWaitSec) {
  const rawBuf = fs.readFileSync(localPath);
  const localSha = crypto.createHash('sha256').update(rawBuf).digest('hex');
  const sizeMB = (rawBuf.length / (1024 * 1024)).toFixed(2);

  // 1. Check remote sha256sum first
  const checkCmd = `S=$(sha256sum ${shellQuote(remotePath)} 2>/dev/null | awk '{print $1}'); echo "RSHA=$S"`;
  const checkRes = await runCommand(cdp, checkCmd, 20);
  const shaMatch = (checkRes.stdout || '').replace(/\r?\n/g, '').match(/RSHA=([0-9a-f]{64})/);
  if (shaMatch && shaMatch[1] === localSha) {
    console.log(`UPLOAD_SKIPPED: ${remotePath} already matches sha256 ${localSha} (${sizeMB} MB)`);
    return;
  }

  console.log(`Uploading ${localPath} (${sizeMB} MB, sha256=${localSha.slice(0, 12)}...) -> ${remotePath}`);

  const b64All = rawBuf.toString('base64');
  // Choose chunk size in base64 chars (multiple of 4, default 128 KB raw b64)
  const chunkChars = Number(process.env.PI_CHUNK_CHARS || 32768);
  const subSize = Number(process.env.PI_SUB_CHARS || 16384);
  const subDelayMs = Number(process.env.PI_SUB_DELAY_MS || 120);
  const totalChunks = Math.max(1, Math.ceil(b64All.length / chunkChars));
  const remoteTmp = `${remotePath}.part.${Date.now()}`;
  const startTag = `PYUP_${Date.now().toString().slice(-6)}`;
  const pyReceiver = [
    'import sys, base64, hashlib, os',
    `dst = ${JSON.stringify(remotePath)}`,
    `tmp = ${JSON.stringify(remoteTmp)}`,
    'os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)',
    'fh = open(tmp, "wb")',
    'h_all = hashlib.sha256()',
    'buf = []',
    'cur = None',
    `print("READY:${startTag}", flush=True)`,
    'for raw in sys.stdin:',
    '    line = raw.strip()',
    '    if line == "===DONE===": break',
    '    if line == "===RESET===": buf = []; cur = None; continue',
    '    if line.startswith("===CHUNK "):',
    '        parts = line.split()',
    '        cur = (int(parts[1]), int(parts[2]), parts[3].rstrip("="))',
    '        buf = []',
    '        continue',
    '    if line == "===ENDCHUNK===":',
    '        if cur is None: print("BAD:-1", flush=True); continue',
    '        idx, exp_len, exp_h = cur',
    '        data = "".join(buf)',
    '        got_h = hashlib.sha256(data.encode()).hexdigest()[:12]',
    '        if len(data) != exp_len or got_h != exp_h:',
    '            print(f"BAD:{idx}:{len(data)}!={exp_len}", flush=True)',
    '        else:',
    '            dec = base64.b64decode(data)',
    '            fh.write(dec)',
    '            h_all.update(dec)',
    '            print(f"OK:{idx}", flush=True)',
    '        buf = []; cur = None',
    '        continue',
    '    if cur is not None and line:',
    '        buf.append(line)',
    'fh.close()',
    'os.replace(tmp, dst)',
    'print("UPLOAD_DONE:" + h_all.hexdigest(), flush=True)',
  ].join('\n');

  const pyB64 = Buffer.from(pyReceiver, 'utf8').toString('base64');

  await focusTerminal(cdp);
  // Disable bracketed paste & echo so raw chunks flow cleanly into python stdin
  const launchCmd = `printf '\\e[?2004l'; stty -echo; python3 -u -c "import base64;exec(base64.b64decode('${pyB64}').decode())"; stty echo`;
  await sendLine(cdp, launchCmd);

  let ready = false;
  for (let i = 0; i < 40; i++) {
    await sleep(250);
    const term = await readTerminal(cdp);
    if (term.includes(`READY:${startTag}`)) {
      ready = true;
      break;
    }
  }
  if (!ready) {
    await sendLine(cdp, '===DONE===');
    throw new Error('Remote Python upload receiver did not start');
  }

  const tStart = Date.now();
  try {
    for (let idx = 0; idx < totalChunks; idx++) {
      const tChunk = Date.now();
      const slice = b64All.slice(idx * chunkChars, (idx + 1) * chunkChars);
      const chunkHash = crypto.createHash('sha256').update(slice).digest('hex').slice(0, 12);
      const wrapped = wrapBase64(slice, 76);

      let chunkOk = false;
      for (let attempt = 1; attempt <= 4; attempt++) {
        if (attempt > 1) {
          await sendLine(cdp, '===RESET===');
          await sleep(250);
        }
        const payload = `===CHUNK ${idx} ${slice.length} ${chunkHash}===\n${wrapped}\n===ENDCHUNK===\n`;
        // Send via ClipboardEvent('paste') in sub-slices so WebRTC/PTY doesn't drop chars
        for (let p = 0; p < payload.length; p += subSize) {
          await sendPaste(cdp, payload.slice(p, p + subSize));
          if (p + subSize < payload.length) await sleep(subDelayMs);
        }

        const ackToken = `OK:${idx}`;
        const badToken = `BAD:${idx}:`;
        const waitMs = 15000;
        const deadline = Date.now() + waitMs;
        let lastTerm = '';
        while (Date.now() < deadline) {
          await sleep(40);
          lastTerm = await readTerminal(cdp);
          const lines = lastTerm.split('\n');
          const lastLines = lines.slice(-12).join('\n');
          if (lastLines.includes(ackToken)) {
            chunkOk = true;
            break;
          }
          if (lastLines.includes(badToken)) {
            console.warn(`Chunk ${idx}/${totalChunks} checksum/len mismatch on attempt ${attempt}, retrying...`);
            break;
          }
        }
        if (!chunkOk && attempt === 4) {
          console.error('Last terminal lines:', lastTerm.split('\n').slice(-10).join('\n'));
        }
        if (chunkOk) break;
      }

      if (!chunkOk) {
        throw new Error(`Failed to upload chunk ${idx}/${totalChunks} after retries`);
      }

      if (idx === 0 || (idx + 1) % 5 === 0 || idx === totalChunks - 1) {
        const pct = (((idx + 1) / totalChunks) * 100).toFixed(1);
        const elapsedSec = (Date.now() - tStart) / 1000;
        const sentKB = (Math.min(b64All.length, (idx + 1) * chunkChars) / 1024);
        const kbps = (sentKB / Math.max(elapsedSec, 0.1)).toFixed(1);
        const chunkMs = Date.now() - tChunk;
        console.log(`  progress: ${idx + 1}/${totalChunks} chunks (${pct}%, ${elapsedSec.toFixed(1)}s, ${kbps} KB/s, last=${chunkMs}ms)`);
      }
    }

    await sendLine(cdp, '===DONE===');

    let remoteSha = null;
    const doneDeadline = Date.now() + 30000;
    while (Date.now() < doneDeadline) {
      await sleep(200);
      const term = await readTerminal(cdp);
      const m = term.replace(/\r?\n/g, '').match(/UPLOAD_DONE:([0-9a-f]{64})/);
      if (m) {
        remoteSha = m[1];
        break;
      }
    }
    if (!remoteSha) {
      throw new Error('Did not observe UPLOAD_DONE hash confirmation on Pi');
    }
    if (remoteSha !== localSha) {
      throw new Error(`SHA256 mismatch! local=${localSha} remote=${remoteSha}`);
    }

    // Double-check via sha256sum on disk
    const verifyRes = await runCommand(cdp, `S=$(sha256sum ${shellQuote(remotePath)} | awk '{print $1}'); echo "VSHA=$S"`, 20);
    const vMatch = (verifyRes.stdout || '').replace(/\r?\n/g, '').match(/VSHA=([0-9a-f]{64})/);
    if (!vMatch || vMatch[1] !== localSha) {
      throw new Error(`Disk sha256sum verification failed: ${verifyRes.stdout}`);
    }

    const totalElapsed = ((Date.now() - tStart) / 1000).toFixed(1);
    console.log(`UPLOAD_VERIFIED: ${remotePath} sha256=${localSha} (${sizeMB} MB in ${totalElapsed}s)`);
  } catch (err) {
    // Attempt cleanup of receiver and restore echo
    await sendLine(cdp, '===DONE===').catch(() => {});
    await sendLine(cdp, 'stty echo').catch(() => {});
    await runCommand(cdp, `rm -f ${shellQuote(remoteTmp)}; stty echo`, 10).catch(() => {});
    throw err;
  }
}

try {
  const page = await getTargets();
  const cdp = new CDP(page.webSocketDebuggerUrl);
  await cdp.ready;
  await cdp.send('Page.enable');
  await cdp.send('Runtime.enable');

  await ensureSignedIn(cdp);

  let connected = false;
  for (let i = 0; i < 40; i++) {
    await sleep(1000);
    const state = await cdp.eval(`(() => {
      const txt = document.body ? document.body.innerText : '';
      const rows = [...document.querySelectorAll('.xterm-rows > div')].map(r => r.textContent).join(String.fromCharCode(10));
      const hasXterm = !!document.querySelector('.xterm-helper-textarea, .xterm, canvas');
      const combined = rows || txt;
      return { url: location.href, hasXterm, txt: combined.slice(-600) };
    })()`).catch(() => null);
    if (!state) continue;
    if (state.txt.includes('$') || state.txt.includes('group4@') || state.txt.includes('HKUAI')) {
      connected = true;
      break;
    }
  }

  if (!connected) {
    const snap = await cdp.eval(`({ url: location.href, txt: document.body ? document.body.innerText : '', hasXterm: !!document.querySelector('.xterm-helper-textarea'), hasCanvas: !!document.querySelector('canvas') })`);
    console.error('NOT_CONNECTED_SNAP:', JSON.stringify(snap));
    process.exit(2);
  }

  if (uploadLocal) {
    await uploadFile(cdp, uploadLocal, uploadRemote, timeoutSec);
  } else {
    const res = await runCommand(cdp, cmd, timeoutSec);
    if (res.ok) {
      console.log(res.stdout);
      console.log('EXIT_MARKER:', res.exitMarker);
    } else {
      console.log('RAW_TERMINAL:\n' + res.raw);
      process.exitCode = 1;
    }
  }
  cdp.close();
} catch (e) {
  console.error('ERR:', e.message);
  process.exit(1);
} finally {
  chrome.kill('SIGTERM');
}
