#!/usr/bin/env python3
import hashlib
import json
import os
import socket
import struct
import sys
import time
import urllib.request


def load_env():
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if not os.path.isfile(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

CAM_IP = os.getenv("CAM_IP", "192.168.15.100")
CAM_PORT = int(os.getenv("CAM_PORT", "34567"))
CAM_USER = os.getenv("CAM_USER", "")
CAM_PWD = os.getenv("CAM_PWD", "")

NODERED_URL = "http://127.0.0.1:1880/api/dash"
SNAP_PATH = "/data/data/com.termux/files/usr/tmp/cam_live.jpg"

SIZE_DIFF_PCT = 0.65    # Variação % no tamanho do JPEG para disparar
HOLD_SECONDS = 12       # Tempo que fica na tela após parar o movimento
IDLE_INTERVAL = 1.5     # Intervalo em repouso
ACTIVE_INTERVAL = 0.7   # Intervalo durante movimento


def sofia_hash(pwd):
    digest = hashlib.md5(pwd.encode("utf-8")).digest()
    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    return "".join(chars[(digest[2 * i] + digest[2 * i + 1]) % 62] for i in range(8))


def send_pkt(sock, sid, seq, msg_id, obj):
    payload = (json.dumps(obj) + "\n\x00").encode("utf-8")
    pkt = struct.pack("<BB2xIIBBHI", 0xFF, 0x00, sid, seq, 0, 0, msg_id, len(payload)) + payload
    sock.sendall(pkt)


def recv_pkt(sock):
    hdr = b""
    while len(hdr) < 20:
        chunk = sock.recv(20 - len(hdr))
        if not chunk:
            return None, b""
        hdr += chunk
    _, _, _, _, _, _, r_id, length = struct.unpack("<BB2xIIBBHI", hdr)
    body = b""
    while len(body) < length:
        chunk = sock.recv(length - len(body))
        if not chunk:
            break
        body += chunk
    return r_id, body


class CameraClient:
    def __init__(self):
        self.sock = None
        self.sid = 0
        self.sid_hex = "0x0"
        self.seq = 1

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

    def ensure_login(self):
        if self.sock is not None:
            return
        s = socket.create_connection((CAM_IP, CAM_PORT), timeout=3.5)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        send_pkt(s, 0, 0, 1000, {
            "EncryptType": "MD5",
            "LoginType": "DVRIP-Web",
            "PassWord": sofia_hash(CAM_PWD),
            "UserName": CAM_USER,
        })
        _, body = recv_pkt(s)
        login = json.loads(body.decode("utf-8", "ignore").rstrip("\x00\r\n"))
        if login.get("Ret") != 100:
            s.close()
            raise RuntimeError("Falha no login da câmera")
        self.sock = s
        self.sid_hex = login.get("SessionID", "0x0")
        self.sid = int(self.sid_hex, 16)
        self.seq = 1

    def grab_jpeg(self):
        for _ in range(2):
            try:
                self.ensure_login()
                send_pkt(self.sock, self.sid, self.seq, 1560, {
                    "Name": "OPSnap",
                    "SessionID": self.sid_hex,
                    "OPSnap": {"Channel": 0, "PicType": 0},
                })
                self.seq += 1
                _, snap = recv_pkt(self.sock)
                if snap.startswith(b"\xff\xd8"):
                    os.makedirs(os.path.dirname(SNAP_PATH), exist_ok=True)
                    tmp = SNAP_PATH + ".tmp"
                    with open(tmp, "wb") as f:
                        f.write(snap)
                    os.replace(tmp, SNAP_PATH)
                    return snap
            except Exception:
                self.close()
        return None



import importlib.util as _ilu
import threading as _th

_CAT_MOD = None
def _get_catalog():
    global _CAT_MOD
    if _CAT_MOD is None:
        cp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cam-catalog.py")
        sp = _ilu.spec_from_file_location("cam_catalog_mod", cp)
        mod = _ilu.module_from_spec(sp)
        sp.loader.exec_module(mod)
        _CAT_MOD = mod
    return _CAT_MOD

def _catalog_async(cam_name, img_bytes, ev_label):
    if not img_bytes:
        return
    try:
        _get_catalog().record_event(cam_name, img_bytes, event_label=ev_label)
    except Exception as e:
        print("Catalog error:", e)

def push_camera_state(motion, event_label=""):
    if motion:
        _raw = None
        try:
            if os.path.exists(SNAP_PATH):
                with open(SNAP_PATH, "rb") as _f:
                    _raw = _f.read()
        except Exception:
            pass
        if _raw:
            _th.Thread(target=_catalog_async, args=("rua", _raw, event_label or "Motion"), daemon=True).start()
    body = json.dumps({
        "camera": {
            "motion": bool(motion),
            "event": event_label,
            "ts": int(time.time()),
        }
    }).encode("utf-8")
    req = urllib.request.Request(
        NODERED_URL,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=1.5)
    except Exception:
        pass


def main():
    cam = CameraClient()

    if "--test-motion" in sys.argv:
        snap = cam.grab_jpeg()
        print("Snapshot OK:", bool(snap))
        push_camera_state(True, "TESTE MOVIMENTO")
        time.sleep(10)
        push_camera_state(False, "")
        cam.close()
        return

    push_camera_state(False, "")
    print(f"[{time.strftime('%H:%M:%S')}] Monitor ativo (limite={SIZE_DIFF_PCT}%, hold={HOLD_SECONDS}s)", flush=True)

    prev_len = None
    motion_until = 0.0
    was_active = False

    while True:
        snap = cam.grab_jpeg()
        now = time.time()

        if snap:
            cur_len = len(snap)
            if prev_len and prev_len > 0:
                pct_change = abs(cur_len - prev_len) / prev_len * 100.0
                if pct_change >= SIZE_DIFF_PCT:
                    motion_until = now + HOLD_SECONDS
                    if not was_active:
                        print(f"[{time.strftime('%H:%M:%S')}] MOVIMENTO var={pct_change:.2f}% ({cur_len}B)", flush=True)
            prev_len = cur_len

        active = now < motion_until
        if active and not was_active:
            push_camera_state(True, "MOVIMENTO")
            was_active = True
        elif not active and was_active:
            push_camera_state(False, "")
            was_active = False
            print(f"[{time.strftime('%H:%M:%S')}] FIM MOVIMENTO -> volta ao server", flush=True)

        time.sleep(ACTIVE_INTERVAL if active else IDLE_INTERVAL)


if __name__ == "__main__":
    main()
