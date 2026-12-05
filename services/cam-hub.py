#!/usr/bin/env python3
import atexit
import hashlib
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ENV_PATH = os.path.expanduser("~/g8-server/.env")
GO2RTC_BIN = os.path.expanduser("~/.local/bin/go2rtc")
TMP_DIR = os.environ.get("TMPDIR", "/data/data/com.termux/files/usr/tmp")
GO2RTC_CFG = os.path.join(TMP_DIR, "go2rtc.yaml")
GO2RTC_API = "http://127.0.0.1:1984"
PORT = int(os.environ.get("CAM_HUB_PORT", "8090"))


def load_env():
    env = {}
    if os.path.exists(ENV_PATH):
        for line in open(ENV_PATH, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def load_cams():
    e = load_env()
    raw = [
        ("rua",        "Rua",        e.get("CAM_IP"),            e.get("CAM_USER"),            e.get("CAM_PWD")),
        ("lavanderia", "Lavanderia", e.get("CAM_LAVANDERIA_IP"), e.get("CAM_LAVANDERIA_USER"), e.get("CAM_LAVANDERIA_PWD")),
        ("corredor",   "Corredor",   e.get("CAM_CORREDOR_IP"),   e.get("CAM_CORREDOR_USER"),   e.get("CAM_CORREDOR_PWD")),
        ("fundo",      "Fundo",      e.get("CAM_FUNDO_IP"),      e.get("CAM_FUNDO_USER"),      e.get("CAM_FUNDO_PWD")),
    ]
    return {cid: {"id": cid, "name": name, "ip": ip, "user": u or "", "pwd": p or ""} for cid, name, ip, u, p in raw if ip}


CAMS = load_cams()


def sofia_hash(pwd):
    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    md5 = hashlib.md5(pwd.encode()).digest()
    return "".join(chars[(md5[2 * i] + md5[2 * i + 1]) % 62] for i in range(8))


def dvrip_req(sock, sid, seq, msg_id, body):
    data = json.dumps(body, separators=(",", ":")).encode() + b"\n\x00"
    hdr = struct.pack("<BB2xII2xHI", 0xFF, 0x00, sid, seq, msg_id, len(data))
    sock.sendall(hdr + data)
    rhdr = b""
    while len(rhdr) < 20:
        c = sock.recv(20 - len(rhdr))
        if not c:
            raise RuntimeError("EOF")
        rhdr += c
    _, _, rsid, _, _, rlen = struct.unpack("<BB2xII2xHI", rhdr)
    rbuf = b""
    while len(rbuf) < rlen:
        c = sock.recv(rlen - len(rbuf))
        if not c:
            break
        rbuf += c
    return rsid, json.loads(rbuf.rstrip(b"\x00\n").decode(errors="ignore"))


def dvrip_connect(cam):
    s = socket.create_connection((cam["ip"], 34567), timeout=3)
    sid, login = dvrip_req(s, 0, 0, 1000, {
        "EncryptType": "MD5",
        "LoginType": "DVRIP-Web",
        "PassWord": sofia_hash(cam["pwd"]),
        "UserName": cam["user"],
    })
    if login.get("Ret") != 100:
        s.close()
        raise RuntimeError(f"Login falhou (Ret={login.get('Ret')})")
    sid_hex = login.get("SessionID", f"0x{sid:08x}")
    return s, sid, sid_hex


def cam_get_light(cam):
    s, sid, sid_hex = dvrip_connect(cam)
    try:
        _, wl = dvrip_req(s, sid, 1, 1042, {"Name": "Camera.WhiteLight", "SessionID": sid_hex})
        cfg = wl.get("Camera.WhiteLight") or {}
        return {"ok": wl.get("Ret") == 100, "mode": cfg.get("WorkMode", "Unknown"), "raw": cfg}
    finally:
        s.close()


def cam_set_light(cam, mode):
    if mode not in ("KeepOpen", "Close", "Intelligent"):
        return {"ok": False, "error": "Modo inválido"}
    s, sid, sid_hex = dvrip_connect(cam)
    try:
        _, wl = dvrip_req(s, sid, 1, 1042, {"Name": "Camera.WhiteLight", "SessionID": sid_hex})
        cfg = wl.get("Camera.WhiteLight") or {}
        cfg["WorkMode"] = mode
        _, res = dvrip_req(s, sid, 2, 1040, {
            "Name": "Camera.WhiteLight",
            "Camera.WhiteLight": cfg,
            "SessionID": sid_hex,
        })
        return {"ok": res.get("Ret") == 100, "mode": mode, "ret": res.get("Ret")}
    finally:
        s.close()


def cam_ptz(cam, cmd, stop=False, step=6):
    allowed = {"DirectionUp", "DirectionDown", "DirectionLeft", "DirectionRight", "ZoomTile", "ZoomWide"}
    if cmd not in allowed:
        return {"ok": False, "error": "Comando PTZ inválido"}
    s, sid, sid_hex = dvrip_connect(cam)
    try:
        payload = {
            "Name": "OPPTZControl",
            "OPPTZControl": {
                "Command": cmd,
                "Parameter": {
                    "AUX": {"Number": 0, "Status": "Off"},
                    "Channel": 0,
                    "MenuOpts": "Enter",
                    "POINT": {"bottom": 0, "left": 0, "right": 0, "top": 0},
                    "Pattern": "SetBegin",
                    "Preset": -1 if stop else 65535,
                    "Step": 0 if stop else int(step),
                    "Tour": 0,
                },
            },
            "SessionID": sid_hex,
        }
        _, res = dvrip_req(s, sid, 1, 1400, payload)
        return {"ok": res.get("Ret") == 100, "ret": res.get("Ret")}
    finally:
        s.close()


def write_go2rtc_config():
    os.makedirs(TMP_DIR, exist_ok=True)
    lines = [
        "api:",
        '  listen: "127.0.0.1:1984"',
        "rtsp:",
        '  listen: ""',
        "webrtc:",
        '  listen: ":8555"',
        "streams:",
    ]
    for cid, c in CAMS.items():
        u = urllib.parse.quote(c["user"], safe="")
        p = urllib.parse.quote(c["pwd"], safe="")
        ip = c["ip"]
        lines.append(f'  {cid}_sd: "dvrip://{u}:{p}@{ip}:34567?channel=0&subtype=1"')
        lines.append(f'  {cid}_hd: "dvrip://{u}:{p}@{ip}:34567?channel=0&subtype=0"')
    with open(GO2RTC_CFG, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


MANIFEST_JSON = json.dumps({
    "name": "Câmeras Casa",
    "short_name": "Câmeras",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#0b0f17",
    "theme_color": "#0b0f17",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}],
})

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
<rect width="128" height="128" rx="28" fill="#111827"/>
<circle cx="64" cy="64" r="34" fill="#1f2937" stroke="#38bdf8" stroke-width="6"/>
<circle cx="64" cy="64" r="14" fill="#38bdf8"/>
<circle cx="92" cy="36" r="6" fill="#22c55e"/>
</svg>"""

SW_JS = """self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => self.clients.claim());
self.addEventListener('fetch', () => {});"""

INDEX_HTML = """<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<meta name="theme-color" content="#0b0f17">
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icon.svg" type="image/svg+xml">
<title>Câmeras Casa</title>
<style>
  :root { --bg:#0b0f17; --card:#131a26; --border:#243044; --txt:#e5e7eb; --muted:#94a3b8; --acc:#38bdf8; --ok:#22c55e; --warn:#f59e0b; }
  * { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  body { margin:0; background:var(--bg); color:var(--txt); font-family:system-ui,-apple-system,sans-serif; }
  header { display:flex; align-items:center; justify-content:space-between; padding:10px 14px; border-bottom:1px solid var(--border); position:sticky; top:0; background:rgba(11,15,23,.92); backdrop-filter:blur(8px); z-index:10; }
  header h1 { margin:0; font-size:16px; font-weight:600; letter-spacing:.2px; }
  .hdr-btns { display:flex; gap:8px; }
  button { background:#1e293b; color:var(--txt); border:1px solid var(--border); border-radius:8px; padding:6px 10px; font-size:13px; cursor:pointer; display:inline-flex; align-items:center; gap:5px; }
  button:active { transform:scale(.96); }
  button.on { background:#0c4a6e; border-color:var(--acc); color:#e0f2fe; }
  button.light-on { background:#78350f; border-color:var(--warn); color:#fef3c7; }
  .grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:10px; padding:10px; }
  @media (max-width:760px) { .grid { grid-template-columns:1fr; } }
  .card { background:var(--card); border:1px solid var(--border); border-radius:12px; overflow:hidden; display:flex; flex-direction:column; }
  .card.focused { position:fixed; inset:0; z-index:50; border-radius:0; border:none; }
  .vwrap { position:relative; background:#000; aspect-ratio:16/9; flex:1; display:flex; align-items:center; justify-content:center; }
  .card.focused .vwrap { aspect-ratio:auto; }
  video { width:100%; height:100%; object-fit:contain; background:#000; display:block; }
  .badge { position:absolute; top:8px; left:8px; background:rgba(0,0,0,.65); padding:3px 8px; border-radius:6px; font-size:12px; font-weight:600; display:flex; align-items:center; gap:6px; }
  .dot { width:8px; height:8px; border-radius:50%; background:#64748b; }
  .dot.live { background:var(--ok); }
  .dot.err { background:#ef4444; }
  .bar { display:flex; align-items:center; justify-content:space-between; gap:6px; padding:8px; flex-wrap:wrap; background:var(--card); }
  .grp { display:flex; gap:6px; flex-wrap:wrap; }
  .ptz-panel { display:none; padding:10px; border-top:1px solid var(--border); background:#0f1623; align-items:center; justify-content:center; gap:18px; }
  .ptz-panel.open { display:flex; }
  .dpad { display:grid; grid-template-columns:repeat(3,46px); grid-template-rows:repeat(3,42px); gap:5px; }
  .dpad button { justify-content:center; font-size:18px; padding:0; user-select:none; touch-action:none; }
  .dpad .empty { visibility:hidden; }
</style>
</head>
<body>
<header>
  <h1>Câmeras Casa</h1>
  <div class="hdr-btns">
    <button id="btn-reload">↻ Reconectar</button>
  </div>
</header>
<main class="grid" id="grid"></main>

<script>
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(()=>{});

const grid = document.getElementById('grid');
const players = {};

async function connectWebRTC(camId, quality) {
  const st = players[camId];
  if (!st) return;
  if (st.pc) { try { st.pc.close(); } catch {} st.pc = null; }
  st.dot.className = 'dot';
  st.quality = quality || st.quality || 'sd';
  st.qBtn.textContent = st.quality.toUpperCase();
  st.qBtn.classList.toggle('on', st.quality === 'hd');

  const pc = new RTCPeerConnection({ iceServers: [] });
  st.pc = pc;
  pc.addTransceiver('video', { direction: 'recvonly' });
  pc.addTransceiver('audio', { direction: 'recvonly' });
  pc.ontrack = (ev) => {
    if (st.video.srcObject !== ev.streams[0]) {
      st.video.srcObject = ev.streams[0];
      st.video.play().catch(()=>{});
    }
    st.dot.className = 'dot live';
  };
  pc.onconnectionstatechange = () => {
    if (pc.connectionState === 'failed' || pc.connectionState === 'disconnected') {
      st.dot.className = 'dot err';
    }
  };
  try {
    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    await new Promise((resolve) => {
      if (pc.iceGatheringState === 'complete') return resolve();
      const t = setTimeout(resolve, 600);
      pc.onicegatheringstatechange = () => {
        if (pc.iceGatheringState === 'complete') { clearTimeout(t); resolve(); }
      };
    });
    const res = await fetch(`/api/webrtc?src=${camId}_${st.quality}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/sdp' },
      body: pc.localDescription.sdp,
    });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const sdp = await res.text();
    await pc.setRemoteDescription({ type: 'answer', sdp });
  } catch (e) {
    st.dot.className = 'dot err';
  }
}

async function fetchLight(camId) {
  const st = players[camId];
  try {
    const r = await fetch(`/api/light?cam=${camId}`).then(x => x.json());
    updateLightBtn(st, r.mode);
  } catch {}
}

function updateLightBtn(st, mode) {
  st.lightMode = mode || 'Intelligent';
  const map = { KeepOpen: '💡 Ligada', Close: '🌑 Apagada', Intelligent: '💡 Auto' };
  st.lightBtn.textContent = map[st.lightMode] || '💡 Luz';
  st.lightBtn.classList.toggle('light-on', st.lightMode === 'KeepOpen');
}

async function cycleLight(camId) {
  const st = players[camId];
  const order = ['KeepOpen', 'Intelligent', 'Close'];
  const next = order[(order.indexOf(st.lightMode) + 1) % order.length];
  st.lightBtn.disabled = true;
  try {
    const r = await fetch('/api/light', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ cam: camId, mode: next }),
    }).then(x => x.json());
    if (r.ok) updateLightBtn(st, next);
  } finally {
    st.lightBtn.disabled = false;
  }
}

function sendPtz(camId, cmd, stop) {
  fetch('/api/ptz', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ cam: camId, cmd, stop }),
  }).catch(()=>{});
}

function bindPtzBtn(btn, camId, cmd) {
  let active = false;
  const start = (e) => { e.preventDefault(); if (active) return; active = true; sendPtz(camId, cmd, false); };
  const stop = (e) => { if (!active) return; active = false; sendPtz(camId, cmd, true); };
  btn.addEventListener('pointerdown', start);
  btn.addEventListener('pointerup', stop);
  btn.addEventListener('pointercancel', stop);
  btn.addEventListener('pointerleave', stop);
}

function buildCard(cam) {
  const card = document.createElement('section');
  card.className = 'card';
  card.innerHTML = `
    <div class="vwrap">
      <video autoplay playsinline muted></video>
      <div class="badge"><span class="dot"></span><span>${cam.name}</span></div>
    </div>
    <div class="bar">
      <div class="grp">
        <button class="btn-mute">🔇 Mudo</button>
        <button class="btn-q">SD</button>
        <button class="btn-light">💡 ...</button>
      </div>
      <div class="grp">
        <button class="btn-ptz">🎮 PTZ</button>
        <button class="btn-full">⛶</button>
      </div>
    </div>
    <div class="ptz-panel">
      <div class="dpad">
        <span class="empty"></span><button data-cmd="DirectionUp">▲</button><span class="empty"></span>
        <button data-cmd="DirectionLeft">◀</button><span class="empty"></span><button data-cmd="DirectionRight">▶</button>
        <span class="empty"></span><button data-cmd="DirectionDown">▼</button><span class="empty"></span>
      </div>
    </div>
  `;
  const video = card.querySelector('video');
  const dot = card.querySelector('.dot');
  const muteBtn = card.querySelector('.btn-mute');
  const qBtn = card.querySelector('.btn-q');
  const lightBtn = card.querySelector('.btn-light');
  const ptzBtn = card.querySelector('.btn-ptz');
  const fullBtn = card.querySelector('.btn-full');
  const ptzPanel = card.querySelector('.ptz-panel');

  players[cam.id] = { card, video, dot, muteBtn, qBtn, lightBtn, quality: 'sd', lightMode: 'Intelligent', pc: null };

  muteBtn.onclick = () => {
    video.muted = !video.muted;
    muteBtn.textContent = video.muted ? '🔇 Mudo' : '🔊 Som';
    muteBtn.classList.toggle('on', !video.muted);
  };
  qBtn.onclick = () => connectWebRTC(cam.id, players[cam.id].quality === 'sd' ? 'hd' : 'sd');
  lightBtn.onclick = () => cycleLight(cam.id);
  ptzBtn.onclick = () => {
    ptzPanel.classList.toggle('open');
    ptzBtn.classList.toggle('on', ptzPanel.classList.contains('open'));
  };
  fullBtn.onclick = () => {
    const foc = card.classList.toggle('focused');
    fullBtn.textContent = foc ? '✕' : '⛶';
    if (foc && players[cam.id].quality === 'sd') connectWebRTC(cam.id, 'hd');
  };
  card.querySelectorAll('[data-cmd]').forEach(b => bindPtzBtn(b, cam.id, b.dataset.cmd));

  grid.appendChild(card);
  connectWebRTC(cam.id, 'sd');
  fetchLight(cam.id);
}

async function init() {
  const cams = await fetch('/api/cams').then(r => r.json());
  cams.forEach(buildCard);
}

document.getElementById('btn-reload').onclick = () => {
  Object.keys(players).forEach(id => connectWebRTC(id, players[id].quality));
};

init();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, ctype, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/":
            return self._send(200, "text/html; charset=utf-8", INDEX_HTML)
        if parsed.path == "/manifest.json":
            return self._send(200, "application/manifest+json", MANIFEST_JSON)
        if parsed.path == "/icon.svg":
            return self._send(200, "image/svg+xml", ICON_SVG)
        if parsed.path == "/sw.js":
            return self._send(200, "application/javascript", SW_JS)
        if parsed.path == "/api/cams":
            data = [{"id": c["id"], "name": c["name"]} for c in CAMS.values()]
            return self._send(200, "application/json", json.dumps(data))
        if parsed.path == "/api/light":
            cid = (qs.get("cam") or [""])[0]
            if cid not in CAMS:
                return self._send(404, "application/json", '{"ok":false}')
            try:
                res = cam_get_light(CAMS[cid])
                return self._send(200, "application/json", json.dumps(res))
            except Exception as e:
                return self._send(500, "application/json", json.dumps({"ok": False, "error": str(e)}))
        return self._send(404, "text/plain", "Not Found")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length > 0 else b""

        if parsed.path == "/api/webrtc":
            url = f"{GO2RTC_API}/api/webrtc?{parsed.query}"
            try:
                req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/sdp"}, method="POST")
                with urllib.request.urlopen(req, timeout=8) as r:
                    return self._send(r.status, "application/sdp", r.read())
            except Exception as e:
                return self._send(502, "text/plain", str(e))

        try:
            data = json.loads(body.decode("utf-8") or "{}")
        except Exception:
            return self._send(400, "application/json", '{"ok":false,"error":"JSON inválido"}')

        cid = data.get("cam", "")
        if cid not in CAMS:
            return self._send(404, "application/json", '{"ok":false,"error":"Câmera não encontrada"}')

        try:
            if parsed.path == "/api/ptz":
                res = cam_ptz(CAMS[cid], data.get("cmd", ""), stop=bool(data.get("stop", False)))
                return self._send(200, "application/json", json.dumps(res))
            if parsed.path == "/api/light":
                res = cam_set_light(CAMS[cid], data.get("mode", ""))
                return self._send(200, "application/json", json.dumps(res))
        except Exception as e:
            return self._send(500, "application/json", json.dumps({"ok": False, "error": str(e)}))

        return self._send(404, "text/plain", "Not Found")


def main():
    write_go2rtc_config()
    proc = subprocess.Popen([GO2RTC_BIN, "-config", GO2RTC_CFG])

    def cleanup(*_):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
        sys.exit(0)

    atexit.register(lambda: proc.terminate() if proc.poll() is None else None)
    signal.signal(signal.SIGTERM, cleanup)
    signal.signal(signal.SIGINT, cleanup)

    print(f"[cam-hub] Servindo {len(CAMS)} câmeras em http://0.0.0.0:{PORT}", flush=True)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.serve_forever()


if __name__ == "__main__":
    main()
