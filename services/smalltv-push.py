#!/usr/bin/env python3
import hashlib
import io
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime
from PIL import Image, ImageDraw, ImageFont

HOME = "/data/data/com.termux/files/home"
ENV_PATH = os.path.join(HOME, "g8-server", ".env")
STATE_URL = "http://127.0.0.1:1880/api/dash/state"
POLL_SEC = 5


def load_env():
    env = {}
    if os.path.exists(ENV_PATH):
        for line in open(ENV_PATH, encoding="utf-8"):
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def get_font(size, bold=False, mono=False):
    candidates = []
    if mono:
        candidates = [
            "/system/fonts/DroidSansMono.ttf",
            "/system/fonts/RobotoMono-Bold.ttf",
            "/system/fonts/RobotoMono-Regular.ttf",
        ]
    elif bold:
        candidates = [
            "/system/fonts/Roboto-Bold.ttf",
            "/system/fonts/NotoSans-Bold.ttf",
        ]
    else:
        candidates = [
            "/system/fonts/Roboto-Regular.ttf",
            "/system/fonts/NotoSans-Regular.ttf",
        ]
    candidates.append("/system/fonts/Roboto-Regular.ttf")
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default(size=size)


def render_antigravity(data):
    ag = (data or {}).get("antigravity") or {}
    q5 = ag.get("quota_5h") or {}
    qw = ag.get("quota_weekly") or {}

    try:
        p5 = max(0.0, min(100.0, float(q5.get("pct", 100))))
    except Exception:
        p5 = 100.0
    try:
        pw = max(0.0, min(100.0, float(qw.get("pct", 100))))
    except Exception:
        pw = 100.0

    r5 = str(q5.get("reset") or "--:--")
    rw = str(qw.get("reset") or "--:--")
    st = str(ag.get("status") or "IDLE").upper()
    footer = str(ag.get("tv_footer") or "Pronto")[:26]

    dot_col = "#22C55E" if st == "RUNNING" else ("#F59E0B" if st == "WAITING" else "#64748B")
    pill_border = "#22C55E" if st == "RUNNING" else ("#F59E0B" if st == "WAITING" else "#1E293B")

    img = Image.new("RGB", (240, 240), "#090D16")
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([4, 4, 236, 236], radius=19, outline="#1E293B", width=2)

    # Cabeçalho
    d.ellipse([17, 20, 27, 30], fill=dot_col)
    d.text((35, 25), "ANTIGRAVITY", fill="#E2E8F0", font=get_font(14, bold=True), anchor="lm")

    # Cota 5H
    d.text((20, 60), "5H", fill="#38BDF8", font=get_font(14, bold=True), anchor="lm")
    d.text((48, 60), f"{r5}", fill="#94A3B8", font=get_font(12, mono=True), anchor="lm")
    d.text((220, 60), f"{p5:.2f}%", fill="#F8FAFC", font=get_font(14, bold=True), anchor="rm")
    d.rounded_rectangle([20, 74, 220, 86], radius=6, fill="#1E293B")
    w5 = max(0, round((p5 / 100.0) * 200))
    if w5 > 0:
        d.rounded_rectangle([20, 74, 20 + w5, 86], radius=6, fill="#EF4444" if p5 <= 15 else "#38BDF8")

    # Cota Weekly
    d.text((20, 120), "WEEKLY", fill="#A78BFA", font=get_font(13, bold=True), anchor="lm")
    d.text((84, 120), f"{rw}", fill="#94A3B8", font=get_font(11, mono=True), anchor="lm")
    d.text((220, 120), f"{pw:.2f}%", fill="#F8FAFC", font=get_font(14, bold=True), anchor="rm")
    d.rounded_rectangle([20, 134, 220, 146], radius=6, fill="#1E293B")
    ww = max(0, round((pw / 100.0) * 200))
    if ww > 0:
        d.rounded_rectangle([20, 134, 20 + ww, 146], radius=6, fill="#EF4444" if pw <= 15 else "#A78BFA")

    # Rodapé
    d.rounded_rectangle([14, 178, 226, 222], radius=11, fill="#111827", outline=pill_border, width=2)
    d.text((120, 200), footer, fill="#F1F5F9", font=get_font(13, mono=True), anchor="mm")

    sig = f"{st}|{p5:.2f}|{r5}|{pw:.2f}|{rw}|{footer}"
    return img, sig


def render_server(data):
    sv = (data or {}).get("server") or {}
    mem = sv.get("mem", 0)
    load = sv.get("load", "0.00")
    bat = sv.get("bat", "--")
    temp = sv.get("temp", "--")
    hhmm = datetime.now().strftime("%H:%M")

    img = Image.new("RGB", (240, 240), "#090D16")
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([4, 4, 236, 236], radius=19, outline="#1E293B", width=2)

    d.text((120, 26), "MOTO G8 SERVER", fill="#64748B", font=get_font(13, bold=True), anchor="mm")
    d.text((120, 78), hhmm, fill="#F8FAFC", font=get_font(56, bold=True), anchor="mm")

    # RAM
    d.rounded_rectangle([18, 122, 114, 166], radius=10, fill="#111827")
    d.text((66, 135), "RAM", fill="#64748B", font=get_font(11, bold=True), anchor="mm")
    d.text((66, 154), f"{mem}%", fill="#38BDF8", font=get_font(17, mono=True), anchor="mm")

    # LOAD
    d.rounded_rectangle([126, 122, 222, 166], radius=10, fill="#111827")
    d.text((174, 135), "LOAD", fill="#64748B", font=get_font(11, bold=True), anchor="mm")
    d.text((174, 154), str(load), fill="#A78BFA", font=get_font(17, mono=True), anchor="mm")

    # BAT + TEMP
    d.rounded_rectangle([18, 176, 222, 218], radius=10, fill="#111827")
    d.text((120, 197), f"BAT {bat}%  •  {temp}°C", fill="#34D399", font=get_font(14, mono=True), anchor="mm")

    sig = f"{hhmm}|{mem}|{load}|{bat}|{temp}"
    return img, sig


def push_jpg(ip, img, filename="dash.jpg"):
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88, subsampling=0)
    jpg_bytes = buf.getvalue()

    boundary = "----SmallTVDashBoundary"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: image/jpeg\r\n\r\n"
    ).encode("utf-8") + jpg_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

    req = urllib.request.Request(
        f"http://{ip}/doUpload?dir=/image/",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8) as r:
        r.read()

    qs = urllib.parse.urlencode({"img": f"/image/{filename}"})
    with urllib.request.urlopen(f"http://{ip}/set?{qs}", timeout=6) as r:
        r.read()


def fetch_state():
    with urllib.request.urlopen(STATE_URL, timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


def main():
    last_sig = {"tv1": None, "tv2": None}
    print("SmallTV Push iniciado.")
    while True:
        try:
            env = load_env()
            tv1 = (env.get("SMALLTV1_IP") or "").strip()
            tv2 = (env.get("SMALLTV2_IP") or "").strip()
            data = fetch_state()

            if tv1:
                img1, sig1 = render_antigravity(data)
                if sig1 != last_sig["tv1"]:
                    push_jpg(tv1, img1, "dash.jpg")
                    last_sig["tv1"] = sig1
                    print(f"[TV1 {tv1}] atualizado: {sig1}")

            if tv2:
                img2, sig2 = render_server(data)
                if sig2 != last_sig["tv2"]:
                    push_jpg(tv2, img2, "dash.jpg")
                    last_sig["tv2"] = sig2
                    print(f"[TV2 {tv2}] atualizado: {sig2}")
        except Exception as e:
            print("Erro SmallTV:", e)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
