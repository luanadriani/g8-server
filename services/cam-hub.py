#!/usr/bin/env python3
import atexit
import datetime
import hashlib
import json
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ENV_PATH = os.path.expanduser("~/g8-server/.env")
GO2RTC_BIN = os.path.expanduser("~/.local/bin/go2rtc")
TMP_DIR = os.environ.get("TMPDIR", "/data/data/com.termux/files/usr/tmp")
GO2RTC_CFG = os.path.join(TMP_DIR, "go2rtc.yaml")
CLIP_CACHE_DIR = os.path.join(TMP_DIR, "cam_clips")
GO2RTC_API = "http://127.0.0.1:1984"
PORT = int(os.environ.get("CAM_HUB_PORT", "8090"))
MAX_CACHED_CLIPS = 15

clip_locks = {}
clip_locks_guard = threading.Lock()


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


def send_pkt(sock, sid, seq, msg_id, body):
    data = json.dumps(body, separators=(",", ":")).encode() + b"\n\x00"
    hdr = struct.pack("<BB2xII2xHI", 0xFF, 0x00, sid, seq, msg_id, len(data))
    sock.sendall(hdr + data)


def recv_pkt(sock):
    rhdr = b""
    while len(rhdr) < 20:
        c = sock.recv(20 - len(rhdr))
        if not c:
            raise RuntimeError("EOF")
        rhdr += c
    _, _, rsid, _, mid, rlen = struct.unpack("<BB2xII2xHI", rhdr)
    rbuf = b""
    while len(rbuf) < rlen:
        c = sock.recv(rlen - len(rbuf))
        if not c:
            break
        rbuf += c
    return rsid, mid, rbuf


def dvrip_req(sock, sid, seq, msg_id, body):
    send_pkt(sock, sid, seq, msg_id, body)
    rsid, _, rbuf = recv_pkt(sock)
    return rsid, json.loads(rbuf.rstrip(b"\x00\n").decode(errors="ignore"))


def dvrip_connect(cam, timeout=3.5):
    s = socket.create_connection((cam["ip"], 34567), timeout=timeout)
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
        return {"ok": wl.get("Ret") == 100, "mode": cfg.get("WorkMode", "Unknown")}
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


def cam_list_recordings(cam, date_str):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str or ""):
        date_str = datetime.date.today().strftime("%Y-%m-%d")
    s, sid, sid_hex = dvrip_connect(cam, timeout=5)
    try:
        all_items = {}
        cur_begin = f"{date_str} 00:00:00"
        day_end = f"{date_str} 23:59:59"
        seq = 1
        for _ in range(15):
            _, q = dvrip_req(s, sid, seq, 1440, {
                "Name": "OPFileQuery",
                "OPFileQuery": {
                    "BeginTime": cur_begin,
                    "EndTime": day_end,
                    "Channel": 0,
                    "DriverTypeMask": "0x0000FFFF",
                    "Event": "*",
                    "StreamType": "0x00000000",
                    "Type": "h264",
                },
                "SessionID": sid_hex,
            })
            seq += 1
            batch = q.get("OPFileQuery") or []
            if not batch:
                break
            for item in batch:
                fn = item.get("FileName")
                if fn:
                    size_kb = 0
                    fl = item.get("FileLength")
                    if isinstance(fl, str) and fl.startswith("0x"):
                        try:
                            size_kb = int(fl, 16)
                        except ValueError:
                            size_kb = 0
                    all_items[fn] = {
                        "file": fn,
                        "start": item.get("BeginTime", ""),
                        "end": item.get("EndTime", ""),
                        "size_kb": size_kb,
                    }
            if len(batch) < 64:
                break
            last_end = batch[-1].get("EndTime", "")
            if not last_end or last_end <= cur_begin or last_end >= day_end:
                break
            cur_begin = last_end
        clips = sorted(all_items.values(), key=lambda x: x["start"], reverse=True)
        return {"ok": True, "date": date_str, "clips": clips}
    finally:
        s.close()


def demux_xmeye(raw_bytes):
    """Separa vídeo elementar (H.264/H.265) e áudio G.711A do container XiongMai."""
    video = bytearray()
    audio = bytearray()
    fps = 15
    pos = 0
    n = len(raw_bytes)
    while pos + 8 <= n:
        idx = raw_bytes.find(b"\x00\x00\x01", pos)
        if idx < 0 or idx + 8 > n:
            break
        code = raw_bytes[idx + 3]
        if code == 0xFC:  # I-frame (header 16 bytes)
            if idx + 16 > n:
                break
            cand_fps = raw_bytes[idx + 5]
            if 5 <= cand_fps <= 30:
                fps = cand_fps
            length = struct.unpack_from("<I", raw_bytes, idx + 12)[0]
            start = idx + 16
            if length == 0 or start + length > n:
                pos = idx + 4
                continue
            video.extend(raw_bytes[start:start + length])
            pos = start + length
        elif code == 0xFD:  # P-frame (header 8 bytes)
            length = struct.unpack_from("<I", raw_bytes, idx + 4)[0]
            start = idx + 8
            if length == 0 or start + length > n:
                pos = idx + 4
                continue
            video.extend(raw_bytes[start:start + length])
            pos = start + length
        elif code == 0xFA:  # Audio frame (header 8 bytes)
            length = struct.unpack_from("<H", raw_bytes, idx + 6)[0]
            start = idx + 8
            if start + length > n:
                pos = idx + 4
                continue
            audio.extend(raw_bytes[start:start + length])
            pos = start + length
        elif code in (0xF9, 0xFB):  # Info / metadata (header 8 bytes, len 2 bytes)
            length = struct.unpack_from("<H", raw_bytes, idx + 6)[0]
            pos = idx + 8 + length
        elif code == 0xFE:  # JPEG/Snap
            length = struct.unpack_from("<I", raw_bytes, idx + 4)[0]
            pos = idx + 8 + length
        else:
            pos = idx + 4
    return bytes(video), bytes(audio), fps


def detect_video_codec(vbytes):
    idx = vbytes.find(b"\x00\x00\x00\x01")
    if idx >= 0 and idx + 5 <= len(vbytes):
        nal = vbytes[idx + 4]
        hevc_type = (nal >> 1) & 0x3F
        h264_type = nal & 0x1F
        if hevc_type in (32, 33, 34) and h264_type not in (7, 8):
            return "hevc"
    return "h264"


def cleanup_clip_cache():
    if not os.path.isdir(CLIP_CACHE_DIR):
        return
    files = [os.path.join(CLIP_CACHE_DIR, f) for f in os.listdir(CLIP_CACHE_DIR) if f.endswith(".mp4")]
    if len(files) <= MAX_CACHED_CLIPS:
        return
    files.sort(key=lambda p: os.path.getmtime(p))
    for old in files[:-MAX_CACHED_CLIPS]:
        try:
            os.remove(old)
        except OSError:
            pass


def fetch_clip_mp4(cam, file_name, start_time, end_time):
    os.makedirs(CLIP_CACHE_DIR, exist_ok=True)
    key = hashlib.md5(f"{cam['id']}|{file_name}".encode()).hexdigest()
    mp4_path = os.path.join(CLIP_CACHE_DIR, f"{key}.mp4")

    with clip_locks_guard:
        lock = clip_locks.setdefault(key, threading.Lock())

    with lock:
        if os.path.exists(mp4_path) and os.path.getsize(mp4_path) > 1024:
            os.utime(mp4_path, None)
            return mp4_path

        sc, sid, sid_hex = dvrip_connect(cam, timeout=5)
        sd = None
        raw = bytearray()
        try:
            sd = socket.create_connection((cam["ip"], 34567), timeout=5)
            send_pkt(sd, sid, 0, 1424, {
                "Name": "OPPlayBack",
                "OPPlayBack": {
                    "Action": "Claim",
                    "EndTime": end_time,
                    "Parameter": {"FileName": file_name, "TransMode": "TCP", "Value": 0},
                    "StartTime": start_time,
                },
                "SessionID": sid_hex,
            })
            recv_pkt(sd)

            send_pkt(sc, sid, 2, 1420, {
                "Name": "OPPlayBack",
                "OPPlayBack": {
                    "Action": "DownloadStart",
                    "EndTime": end_time,
                    "Parameter": {"FileName": file_name, "TransMode": "TCP", "Value": 0},
                    "StartTime": start_time,
                },
                "SessionID": sid_hex,
            })
            recv_pkt(sc)

            sd.settimeout(2.0)
            while len(raw) < 120 * 1024 * 1024:
                try:
                    _, mid, data = recv_pkt(sd)
                except (socket.timeout, RuntimeError):
                    break
                if mid == 1426:
                    if not data:
                        break
                    raw.extend(data)
                    if len(data) < 4096:
                        sd.settimeout(0.8)
            try:
                send_pkt(sc, sid, 3, 1420, {
                    "Name": "OPPlayBack",
                    "OPPlayBack": {
                        "Action": "DownloadStop",
                        "EndTime": end_time,
                        "Parameter": {"FileName": file_name, "TransMode": "TCP", "Value": 0},
                        "StartTime": start_time,
                    },
                    "SessionID": sid_hex,
                })
            except Exception:
                pass
        finally:
            if sd:
                sd.close()
            sc.close()

        if len(raw) < 512:
            raise RuntimeError("Clipe vazio ou indisponível na câmera")

        vbytes, abytes, fps = demux_xmeye(bytes(raw))
        if len(vbytes) < 256:
            raise RuntimeError("Não foi possível extrair vídeo do clipe")

        codec = detect_video_codec(vbytes)
        vpath = os.path.join(CLIP_CACHE_DIR, f"{key}.{codec}")
        apath = os.path.join(CLIP_CACHE_DIR, f"{key}.alaw")
        tmp_mp4 = os.path.join(CLIP_CACHE_DIR, f"{key}.tmp.mp4")

        with open(vpath, "wb") as f:
            f.write(vbytes)

        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-r", str(fps), "-f", codec, "-i", vpath]
        has_audio = len(abytes) > 512
        if has_audio:
            with open(apath, "wb") as f:
                f.write(abytes)
            cmd += ["-f", "alaw", "-ar", "8000", "-ac", "1", "-i", apath]

        cmd += ["-c:v", "copy"]
        if codec == "hevc":
            cmd += ["-tag:v", "hvc1"]
        if has_audio:
            cmd += ["-c:a", "aac", "-b:a", "32k", "-shortest"]
        cmd += ["-movflags", "+faststart", tmp_mp4]

        try:
            subprocess.run(cmd, check=True, timeout=45)
            os.replace(tmp_mp4, mp4_path)
        finally:
            for p in (vpath, apath, tmp_mp4):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass

        cleanup_clip_cache()
        return mp4_path



import importlib.util as _ilu
import urllib.parse as _up

_CAT_MOD = None
def _get_catalog():
    global _CAT_MOD
    if _CAT_MOD is None:
        cp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cam-catalog.py")
        sp = _ilu.spec_from_file_location("cam_hub_catalog", cp)
        mod = _ilu.module_from_spec(sp)
        sp.loader.exec_module(mod)
        _CAT_MOD = mod
    return _CAT_MOD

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
  button, a.btn { background:#1e293b; color:var(--txt); border:1px solid var(--border); border-radius:8px; padding:6px 10px; font-size:13px; cursor:pointer; display:inline-flex; align-items:center; gap:5px; text-decoration:none; }
  button:active, a.btn:active { transform:scale(.96); }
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

  /* Modal de Gravações */
  .modal { position:fixed; inset:0; background:rgba(0,0,0,.85); z-index:100; display:none; align-items:center; justify-content:center; padding:10px; }
  .modal.open { display:flex; }
  .mbox { background:var(--card); border:1px solid var(--border); border-radius:14px; width:100%; max-width:780px; max-height:92vh; display:flex; flex-direction:column; overflow:hidden; }
  .mhdr { display:flex; align-items:center; justify-content:space-between; gap:8px; padding:10px 14px; border-bottom:1px solid var(--border); flex-wrap:wrap; }
  .mhdr h2 { margin:0; font-size:15px; }
  .mcontrols { display:flex; align-items:center; gap:8px; }
  input[type=date] { background:#1e293b; color:var(--txt); border:1px solid var(--border); border-radius:8px; padding:5px 8px; font-size:13px; color-scheme:dark; }
  .mplayer { background:#000; aspect-ratio:16/9; max-height:44vh; width:100%; position:relative; display:flex; align-items:center; justify-content:center; }
  .mplayer video { width:100%; height:100%; }
  .mstatus { padding:8px 14px; font-size:13px; color:var(--muted); display:flex; align-items:center; justify-content:space-between; gap:8px; border-bottom:1px solid var(--border); }
  .mlist { overflow-y:auto; padding:8px; display:grid; grid-template-columns:repeat(auto-fill,minmax(160px,1fr)); gap:6px; flex:1; }
  .clip-btn { flex-direction:column; align-items:flex-start; gap:2px; padding:8px 10px; text-align:left; }
  .clip-btn small { color:var(--muted); font-size:11px; }
  .clip-btn.active { background:#0c4a6e; border-color:var(--acc); }

  .ev-modal { position:fixed; inset:0; background:rgba(4,7,14,.88); display:none; align-items:center; justify-content:center; padding:12px; z-index:90; }
  .ev-modal.open { display:flex; }
  .ev-box { background:#0C1220; border:1px solid #1E293B; border-radius:14px; width:100%; max-width:960px; max-height:90vh; display:flex; flex-direction:column; overflow:hidden; color:#F8FAFC; }
  .ev-hdr { display:flex; align-items:center; justify-content:space-between; gap:8px; padding:10px 14px; border-bottom:1px solid #1E293B; }
  .ev-filters { display:flex; gap:6px; flex-wrap:wrap; align-items:center; padding:10px 14px; border-bottom:1px solid #1E293B; background:#090E1A; }
  .ev-chip { background:#131C31; color:#CBD5E1; border:1px solid #23304D; border-radius:99px; padding:5px 11px; font-size:12px; font-weight:600; cursor:pointer; }
  .ev-chip.active { background:rgba(56,189,248,.18); border-color:#38BDF8; color:#7DD3FC; }
  .ev-sel { background:#131C31; color:#F8FAFC; border:1px solid #23304D; border-radius:8px; padding:5px 9px; font-size:12px; margin-left:auto; }
  .ev-grid { padding:12px 14px; overflow:auto; display:grid; grid-template-columns:repeat(auto-fill,minmax(210px,1fr)); gap:10px; }
  .ev-card { background:#11192B; border:1px solid #1E293B; border-radius:11px; overflow:hidden; display:flex; flex-direction:column; }
  .ev-card img { width:100%; aspect-ratio:16/9; object-fit:cover; background:#000; cursor:zoom-in; display:block; }
  .ev-meta { padding:8px 10px; display:flex; flex-direction:column; gap:4px; }
  .ev-top { display:flex; justify-content:space-between; font-size:11px; color:#94A3B8; font-family:monospace; }
  .ev-cam { text-transform:uppercase; font-weight:700; color:#7DD3FC; }
  .ev-sum { font-size:12.5px; font-weight:700; color:#F8FAFC; }
  .ev-empty { grid-column:1/-1; text-align:center; color:#94A3B8; padding:32px 10px; font-size:13px; }
  .ev-zoom { position:fixed; inset:0; background:rgba(0,0,0,.92); display:none; align-items:center; justify-content:center; padding:14px; z-index:110; cursor:zoom-out; }
  .ev-zoom.open { display:flex; }
  .ev-zoom img { max-width:96vw; max-height:92vh; border-radius:10px; border:1px solid #334155; }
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

<div class="modal" id="rec-modal">
  <div class="mbox">
    <div class="mhdr">
      <h2 id="rec-title">Gravações</h2>
      <div class="mcontrols">
        <input type="date" id="rec-date">
        <button id="rec-close">✕</button>
      </div>
    </div>
    <div class="mplayer">
      <video id="rec-video" controls playsinline></video>
    </div>
    <div class="mstatus">
      <span id="rec-status">Selecione um clipe abaixo</span>
      <a id="rec-dl" class="btn" style="display:none" download>⬇ Baixar MP4</a>
    </div>
    <div class="mlist" id="rec-list"></div>
  </div>
</div>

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

// --- Modal de Gravações ---
const recModal = document.getElementById('rec-modal');
const recTitle = document.getElementById('rec-title');
const recDate = document.getElementById('rec-date');
const recVideo = document.getElementById('rec-video');
const recStatus = document.getElementById('rec-status');
const recList = document.getElementById('rec-list');
const recDl = document.getElementById('rec-dl');
let recCam = null;

function todayISO() {
  const d = new Date();
  d.setMinutes(d.getMinutes() - d.getTimezoneOffset());
  return d.toISOString().slice(0, 10);
}

async function loadRecordings() {
  if (!recCam) return;
  recList.innerHTML = '';
  recStatus.textContent = 'Buscando gravações no cartão SD...';
  recDl.style.display = 'none';
  try {
    const r = await fetch(`/api/recordings?cam=${recCam.id}&date=${recDate.value}`).then(x => x.json());
    const clips = r.clips || [];
    if (!clips.length) {
      recStatus.textContent = 'Nenhuma gravação encontrada nesta data (ou câmera sem cartão SD).';
      return;
    }
    recStatus.textContent = `${clips.length} clipes encontrados — toque em um horário para assistir`;
    clips.forEach(c => {
      const btn = document.createElement('button');
      btn.className = 'clip-btn';
      const hIni = (c.start.split(' ')[1] || '').slice(0, 5);
      const hFim = (c.end.split(' ')[1] || '').slice(0, 5);
      const mb = c.size_kb ? `${(c.size_kb / 1024).toFixed(1)} MB` : '';
      btn.innerHTML = `<strong>${hIni} – ${hFim}</strong><small>${mb}</small>`;
      btn.onclick = () => playClip(btn, c);
      recList.appendChild(btn);
    });
  } catch (e) {
    recStatus.textContent = 'Erro ao listar gravações.';
  }
}

function playClip(btn, c) {
  recList.querySelectorAll('.clip-btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  const qs = new URLSearchParams({ cam: recCam.id, file: c.file, start: c.start, end: c.end });
  const url = `/api/clip?${qs.toString()}`;
  recStatus.textContent = `Baixando e preparando clipe (${c.start.slice(11,16)} – ${c.end.slice(11,16)})...`;
  recDl.href = url + '&download=1';
  recDl.style.display = 'inline-flex';
  recVideo.src = url;
  recVideo.onloadeddata = () => {
    recStatus.textContent = `Reproduzindo ${c.start.slice(11,16)} – ${c.end.slice(11,16)}`;
  };
  recVideo.onerror = () => {
    recStatus.textContent = 'Erro ao carregar este clipe.';
  };
  recVideo.play().catch(()=>{});
}

function openRecordings(cam) {
  recCam = cam;
  recTitle.textContent = `Gravações — ${cam.name}`;
  recDate.value = todayISO();
  recVideo.removeAttribute('src');
  recVideo.load();
  recModal.classList.add('open');
  loadRecordings();
}

document.getElementById('rec-close').onclick = () => {
  recVideo.pause();
  recVideo.removeAttribute('src');
  recModal.classList.remove('open');
};
recDate.onchange = loadRecordings;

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
        <button class="btn-rec">📼 Rec</button>
      </div>
      <div class="grp">
        <button class="btn-ptz">🎮 PTZ</button>
        <button class="btn-full">⛶</button>
      </div>
    </div>
    <div class="ptz-panel">
      <div class="dpad">
        <span class="empty"></span><button data-cmd="DirectionUp">▲</button><span class="empty"></span>
        <button data-cmd="DirectionRight">◀</button><span class="empty"></span><button data-cmd="DirectionLeft">▶</button>
        <span class="empty"></span><button data-cmd="DirectionDown">▼</button><span class="empty"></span>
      </div>
    </div>
  `;
  const video = card.querySelector('video');
  const dot = card.querySelector('.dot');
  const muteBtn = card.querySelector('.btn-mute');
  const qBtn = card.querySelector('.btn-q');
  const lightBtn = card.querySelector('.btn-light');
  const recBtn = card.querySelector('.btn-rec');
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
  recBtn.onclick = () => openRecordings(cam);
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

let evTag = '';
function _fmtTs(ts) {
  const d = new Date(ts * 1000);
  const p = n => String(n).padStart(2, '0');
  return `${p(d.getDate())}/${p(d.getMonth()+1)} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
function openEvents() {
  document.getElementById('ev-modal').classList.add('open');
  loadEvents();
}
function closeEvents() {
  document.getElementById('ev-modal').classList.remove('open');
}
function setEvTag(btn, tag) {
  evTag = tag;
  document.querySelectorAll('.ev-chip').forEach(b => b.classList.toggle('active', b === btn));
  loadEvents();
}
function zoomEv(url) {
  document.getElementById('ev-zoom-img').src = url;
  document.getElementById('ev-zoom').classList.add('open');
}
async function loadEvents() {
  const grid = document.getElementById('ev-grid');
  grid.innerHTML = '<div class="ev-empty">Carregando eventos...</div>';
  const cam = document.getElementById('ev-cam').value;
  const qs = new URLSearchParams({ limit: '60' });
  if (evTag) qs.set('tag', evTag);
  if (cam) qs.set('camera', cam);
  try {
    const r = await fetch('/api/events?' + qs.toString()).then(x => x.json());
    const list = (r && r.events) || [];
    if (!list.length) {
      grid.innerHTML = '<div class="ev-empty">Nenhum evento encontrado com esse filtro.</div>';
      return;
    }
    grid.innerHTML = list.map(ev => `
      <div class="ev-card">
        <img src="${ev.thumb_url}" loading="lazy" onclick="zoomEv('${ev.thumb_url}')" alt="">
        <div class="ev-meta">
          <div class="ev-top">
            <span class="ev-cam">${ev.camera}</span>
            <span>${_fmtTs(ev.ts)}</span>
          </div>
          <div class="ev-sum">${ev.summary}</div>
        </div>
      </div>
    `).join('');
  } catch (e) {
    grid.innerHTML = `<div class="ev-empty">Erro ao carregar eventos: ${e.message}</div>`;
  }
}
(function mountEvBtn() {
  const hdr = document.querySelector('header') || document.body;
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.textContent = '🕒 Eventos';
  btn.onclick = openEvents;
  const firstBtn = hdr.querySelector('button');
  if (firstBtn && firstBtn.parentElement) {
    firstBtn.parentElement.insertBefore(btn, firstBtn);
  } else {
    hdr.appendChild(btn);
  }
})();
</script>

<div class="ev-modal" id="ev-modal">
  <div class="ev-box">
    <div class="ev-hdr">
      <strong>🕒 Catálogo de Eventos (IA Local)</strong>
      <div style="display:flex;gap:8px">
        <button type="button" onclick="loadEvents()">↻ Atualizar</button>
        <button type="button" onclick="closeEvents()">✕</button>
      </div>
    </div>
    <div class="ev-filters">
      <button type="button" class="ev-chip active" data-tag="" onclick="setEvTag(this,'')">Todos</button>
      <button type="button" class="ev-chip" data-tag="pessoa" onclick="setEvTag(this,'pessoa')">👤 Pessoa</button>
      <button type="button" class="ev-chip" data-tag="carro" onclick="setEvTag(this,'carro')">🚗 Carro</button>
      <button type="button" class="ev-chip" data-tag="moto" onclick="setEvTag(this,'moto')">🏍️ Moto</button>
      <button type="button" class="ev-chip" data-tag="caminhao" onclick="setEvTag(this,'caminhao')">🚚 Caminhão</button>
      <button type="button" class="ev-chip" data-tag="gato" onclick="setEvTag(this,'gato')">🐱 Gato</button>
      <button type="button" class="ev-chip" data-tag="cachorro" onclick="setEvTag(this,'cachorro')">🐶 Cachorro</button>
      <select class="ev-sel" id="ev-cam" onchange="loadEvents()">
        <option value="">Todas câmeras</option>
        <option value="rua">Rua</option>
        <option value="lavanderia">Lavanderia</option>
        <option value="corredor">Corredor</option>
        <option value="fundo">Fundo</option>
      </select>
    </div>
    <div class="ev-grid" id="ev-grid"></div>
  </div>
</div>
<div class="ev-zoom" id="ev-zoom" onclick="this.classList.remove('open')">
  <img id="ev-zoom-img" src="" alt="Evento">
</div>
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

    def _send_mp4(self, path, download_name=None):
        size = os.path.getsize(path)
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        status = 200
        if rng and rng.startswith("bytes="):
            parts = rng.replace("bytes=", "").split("-", 1)
            if parts[0]:
                start = int(parts[0])
            if len(parts) > 1 and parts[1]:
                end = min(int(parts[1]), size - 1)
            status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            rem = length
            while rem > 0:
                chunk = f.read(min(65536, rem))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except BrokenPipeError:
                    break
                rem -= len(chunk)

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
        if parsed.path == "/api/events":
            try:
                q = _up.parse_qs(parsed.query)
                cam = (q.get("camera") or [""])[0]
                tag = (q.get("tag") or [""])[0]
                lim = int((q.get("limit") or ["60"])[0])
                evs = _get_catalog().query_events(camera=cam, tag=tag, limit=lim)
                return self._send(200, "application/json; charset=utf-8", json.dumps({"ok": True, "events": evs}, ensure_ascii=False).encode("utf-8"))
            except Exception as e:
                return self._send(500, "application/json; charset=utf-8", json.dumps({"ok": False, "error": str(e)}).encode("utf-8"))
        if parsed.path.startswith("/api/events/thumb/"):
            try:
                ev_id = int(parsed.path.rsplit("/", 1)[-1])
                tp = _get_catalog().get_thumb_path(ev_id)
                if not tp:
                    return self._send(404, "text/plain", b"not found")
                with open(tp, "rb") as f:
                    return self._send(200, "image/jpeg", f.read())
            except Exception:
                return self._send(404, "text/plain", b"not found")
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
        if parsed.path == "/api/recordings":
            cid = (qs.get("cam") or [""])[0]
            date_str = (qs.get("date") or [""])[0]
            if cid not in CAMS:
                return self._send(404, "application/json", '{"ok":false}')
            try:
                res = cam_list_recordings(CAMS[cid], date_str)
                return self._send(200, "application/json", json.dumps(res))
            except Exception as e:
                return self._send(500, "application/json", json.dumps({"ok": False, "error": str(e)}))
        if parsed.path == "/api/clip":
            cid = (qs.get("cam") or [""])[0]
            fn = (qs.get("file") or [""])[0]
            st = (qs.get("start") or [""])[0]
            en = (qs.get("end") or [""])[0]
            dl = (qs.get("download") or [""])[0] == "1"
            if cid not in CAMS or not fn:
                return self._send(400, "text/plain", "Parâmetros inválidos")
            try:
                mp4 = fetch_clip_mp4(CAMS[cid], fn, st, en)
                dl_name = f"{cid}_{st.replace(':', '-').replace(' ', '_')}.mp4" if dl else None
                return self._send_mp4(mp4, download_name=dl_name)
            except Exception as e:
                return self._send(500, "text/plain", f"Erro ao preparar clipe: {e}")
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
