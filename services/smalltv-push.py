#!/usr/bin/env python3
import io
import json
import math
import os
import re
import time
import urllib.parse
import urllib.error
import urllib.request
from datetime import datetime
from PIL import Image, ImageDraw, ImageFont, ImageOps

HOME = "/data/data/com.termux/files/home"
TMP_DIR = os.environ.get("TMPDIR", "/data/data/com.termux/files/usr/tmp")
ENV_PATH = os.path.join(HOME, "g8-server", ".env")
SNAP_PATH = os.path.join(TMP_DIR, "cam_live.jpg")
STATE_URL = "http://127.0.0.1:1880/api/dash/state"

IDLE_POLL_SEC = 1.0
CAM_REFRESH_SEC = 1.0
WEATHER_TTL_SEC = 900      # 15 min
YT_TTL_SEC = 900           # 15 min
COZINHA_PING_TTL = 300     # 5 min

DIAS_PT = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]
MESES_PT = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"]

_WEATHER_CACHE = {"ts": 0, "data": None}
_YT_CACHE = {"ts": 0, "data": None}
_PING_CACHE = {"ts": 0, "ok": True, "ms": 0}
STRIPE_TTL_SEC = 600       # 10 min
_STRIPE_CACHE = {"ts": 0, "data": None}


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


def fmt_num(n):
    if n is None:
        return "--"
    if isinstance(n, str):
        return n
    n = int(n)
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n/1_000:.1f}k"
    return f"{n:,}".replace(",", ".")


def check_cozinha_online(url="https://cozinha.pro"):
    now = time.time()
    if (now - _PING_CACHE["ts"]) < COZINHA_PING_TTL:
        return _PING_CACHE["ok"], _PING_CACHE["ms"]
    t0 = time.monotonic()
    ok = False
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "G8-Monitor/1.0"})
        with urllib.request.urlopen(req, timeout=5) as r:
            ok = (200 <= r.status < 400)
    except Exception:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "G8-Monitor/1.0"})
            with urllib.request.urlopen(req, timeout=5) as r:
                ok = (200 <= r.status < 400)
        except Exception:
            ok = False
    ms = int((time.monotonic() - t0) * 1000)
    _PING_CACHE.update({"ts": now, "ok": ok, "ms": ms})
    return ok, ms


def fetch_youtube_stats(handle, api_key=""):
    now = time.time()
    if _YT_CACHE["data"] and (now - _YT_CACHE["ts"]) < YT_TTL_SEC:
        return _YT_CACHE["data"]

    clean_handle = handle.lstrip("@").strip()
    data = None

    # 1) Via YouTube Data API v3 (exato, se YOUTUBE_API_KEY estiver no .env)
    if api_key:
        try:
            qs = urllib.parse.urlencode({
                "part": "statistics,snippet",
                "forHandle": clean_handle,
                "key": api_key,
            })
            url = f"https://www.googleapis.com/youtube/v3/channels?{qs}"
            with urllib.request.urlopen(url, timeout=6) as r:
                j = json.loads(r.read().decode("utf-8"))
            items = j.get("items") or []
            if items:
                st = items[0].get("statistics") or {}
                data = {
                    "subs": int(st.get("subscriberCount", 0)),
                    "subs_txt": fmt_num(int(st.get("subscriberCount", 0))),
                    "views_txt": fmt_num(int(st.get("viewCount", 0))),
                    "videos_txt": fmt_num(int(st.get("videoCount", 0))),
                    "source": "api",
                }
        except Exception:
            data = None

    # 2) Fallback automático sem API Key (lê página pública do canal)
    if not data:
        try:
            req = urllib.request.Request(
                f"https://www.youtube.com/@{clean_handle}",
                headers={
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
                    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
                },
            )
            with urllib.request.urlopen(req, timeout=8) as r:
                html = r.read().decode("utf-8", errors="ignore")

            subs_txt = "--"
            subs_num = None
            m_sub = re.search(r'"content"\s*:\s*"([^"]*(?:inscrito|subscriber)[^"]*)"', html, re.I)
            if not m_sub:
                m_sub = re.search(r'"subscriberCountText"\s*:\s*\{\s*"simpleText"\s*:\s*"([^"]+)"', html)
            if m_sub:
                raw = m_sub.group(1)
                subs_txt = re.sub(r'\s*(de\s+)?(inscritos?|subscribers?)\s*', '', raw, flags=re.I).strip()
                m_digits = re.match(r'^(\d+(?:[.,]\d+)?)\s*(mil|k|m)?$', subs_txt.lower())
                if m_digits:
                    val = float(m_digits.group(1).replace(",", "."))
                    unit = m_digits.group(2)
                    if unit in ("mil", "k"):
                        val *= 1000
                    elif unit == "m":
                        val *= 1_000_000
                    subs_num = int(round(val))

            vids_txt = "--"
            m_vid = re.search(r'"content"\s*:\s*"([^"]*(?:v[íi]deos?)[^"]*)"', html, re.I)
            if m_vid:
                vids_txt = re.sub(r'\s*v[íi]deos?\s*', '', m_vid.group(1), flags=re.I).strip()

            views_txt = "--"
            m_vw = re.search(r'"viewCountText"\s*:\s*"([^"]+)"', html)
            if m_vw:
                views_txt = re.sub(r'\s*(visualiza[çc][õo]es|views?)\s*', '', m_vw.group(1), flags=re.I).strip()

            data = {
                "subs": subs_num,
                "subs_txt": subs_txt or "--",
                "views_txt": views_txt or "--",
                "videos_txt": vids_txt or "--",
                "source": "web",
            }
        except Exception:
            data = _YT_CACHE["data"]

    if data:
        _YT_CACHE["ts"] = now
        _YT_CACHE["data"] = data
    return data


def next_goal(n):
    for g in (100, 250, 500, 1000, 2500, 5000, 10000, 25000, 50000, 100000):
        if n < g:
            return g
    return ((n // 100000) + 1) * 100000


def render_cozinha_pro(data, env):
    cp = (data or {}).get("cozinha_pro") or {}
    online, ping_ms = check_cozinha_online(env.get("COZINHA_URL") or "https://cozinha.pro")

    users = cp.get("totalUsers", "--")
    pro = cp.get("totalPro", "--")
    past_due = int(cp.get("pastDue", 0) or 0)
    novos = cp.get("novos", 0)
    receitas = cp.get("receitas", 0)
    vendas = cp.get("vendas", 0)

    border_col = "#EF4444" if not online else ("#F59E0B" if past_due > 0 else "#1E293B")
    status_col = "#22C55E" if online else "#EF4444"
    status_txt = f"ON {ping_ms}ms" if online else "OFFLINE"

    img = Image.new("RGB", (240, 240), "#090D16")
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([4, 4, 236, 236], radius=20, outline=border_col, width=2)

    # Topo
    d.ellipse([16, 19, 26, 29], fill=status_col)
    d.text((34, 24), "COZINHA PRO", fill="#F8FAFC", font=get_font(14, bold=True), anchor="lm")
    d.text((224, 24), status_txt, fill=status_col, font=get_font(11, mono=True), anchor="rm")

    # Cards principais: PRO e USERS
    d.rounded_rectangle([14, 44, 115, 132], radius=14, fill="#11192B", outline="#334155", width=1)
    d.text((64, 60), "ASSINANTES", fill="#94A3B8", font=get_font(10, bold=True), anchor="mm")
    d.text((64, 92), str(pro), fill="#FBBF24", font=get_font(34, bold=True), anchor="mm")
    d.text((64, 118), "PRO", fill="#FDE68A", font=get_font(11, bold=True), anchor="mm")

    d.rounded_rectangle([125, 44, 226, 132], radius=14, fill="#11192B", outline="#334155", width=1)
    d.text((175, 60), "USUÁRIOS", fill="#94A3B8", font=get_font(10, bold=True), anchor="mm")
    d.text((175, 92), str(users), fill="#38BDF8", font=get_font(34, bold=True), anchor="mm")
    d.text((175, 118), f"+{novos} hoje", fill="#34D399", font=get_font(11, bold=True), anchor="mm")

    # Bloco inferior: Movimento de Hoje
    d.rounded_rectangle([14, 144, 226, 224], radius=14, fill="#0E1525", outline="#1E293B", width=1)
    d.text((26, 158), "HOJE", fill="#64748B", font=get_font(10, bold=True), anchor="lm")
    if past_due > 0:
        d.text((214, 158), f"PAST DUE: {past_due}", fill="#F87171", font=get_font(10.5, bold=True), anchor="rm")
    else:
        d.text((214, 158), "SEM ATRASO", fill="#34D399", font=get_font(10, bold=True), anchor="rm")

    # Receitas e Vendas
    d.rounded_rectangle([24, 172, 116, 214], radius=10, fill="#151F34")
    d.text((70, 184), "RECEITAS", fill="#94A3B8", font=get_font(9.5, bold=True), anchor="mm")
    d.text((70, 202), str(receitas), fill="#E2E8F0", font=get_font(16, mono=True), anchor="mm")

    d.rounded_rectangle([124, 172, 216, 214], radius=10, fill="#151F34")
    d.text((170, 184), "VENDAS", fill="#94A3B8", font=get_font(9.5, bold=True), anchor="mm")
    d.text((170, 202), str(vendas), fill="#A78BFA", font=get_font(16, mono=True), anchor="mm")

    sig = f"cp|{online}|{users}|{pro}|{past_due}|{novos}|{receitas}|{vendas}"
    return img, sig


# --- STRIPE_START ---
def fmt_brl(cents):
    if cents is None:
        return "--"
    reais = cents / 100.0
    if abs(reais) >= 10_000:
        return f"R${reais/1000:.1f}k"
    s = f"{reais:,.2f}" if (cents % 100) != 0 and abs(reais) < 1000 else f"{int(round(reais)):,}"
    return "R$ " + s.replace(",", "X").replace(".", ",").replace("X", ".")


def _stripe_get(path, api_key):
    req = urllib.request.Request(
        f"https://api.stripe.com{path}",
        headers={
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "G8-SmallTV/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="ignore")[:240]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {e.code} em {path}: {body}")


def _sub_mrr_cents(sub):
    total_cents = 0
    items = ((sub.get("items") or {}).get("data")) or []
    for it in items:
        price = it.get("price") or {}
        unit = int(price.get("unit_amount") or 0)
        qty = int(it.get("quantity") or 1)
        rec = price.get("recurring") or {}
        interval = rec.get("interval") or "month"
        icount = max(1, int(rec.get("interval_count") or 1))
        amt = unit * qty
        if interval == "month":
            total_cents += int(round(amt / icount))
        elif interval == "year":
            total_cents += int(round(amt / (12 * icount)))
        elif interval == "week":
            total_cents += int(round((amt * 52) / (12 * icount)))
        elif interval == "day":
            total_cents += int(round((amt * 30) / icount))

    disc = sub.get("discount") or {}
    coupon = disc.get("coupon") or {}
    if coupon.get("percent_off"):
        total_cents = int(round(total_cents * (1.0 - float(coupon["percent_off"]) / 100.0)))
    elif coupon.get("amount_off"):
        total_cents = max(0, total_cents - int(coupon["amount_off"]))
    return total_cents


def fetch_stripe_stats(api_key):
    if not api_key:
        return None
    now = time.time()
    if _STRIPE_CACHE["data"] and (now - _STRIPE_CACHE["ts"]) < STRIPE_TTL_SEC:
        return _STRIPE_CACHE["data"]

    try:
        # 1) Assinaturas ativas + MRR
        mrr_cents = 0
        active_count = 0
        after = None
        for _ in range(5):
            qs = "/v1/subscriptions?status=active&limit=100" + (f"&starting_after={after}" if after else "")
            res = _stripe_get(qs, api_key)
            rows = res.get("data") or []
            for s in rows:
                active_count += 1
                mrr_cents += _sub_mrr_cents(s)
            if not res.get("has_more") or not rows:
                break
            after = rows[-1]["id"]

        # 2) Inadimplentes (past_due)
        past_due = 0
        try:
            pd_res = _stripe_get("/v1/subscriptions?status=past_due&limit=100", api_key)
            past_due = len(pd_res.get("data") or [])
        except Exception as e:
            print("Stripe past_due:", e)

        # 3) Saldo (disponível + pendente em BRL)
        avail_cents = None
        pend_cents = None
        try:
            bal = _stripe_get("/v1/balance", api_key)
            avail_cents, pend_cents = 0, 0
            for b in (bal.get("available") or []):
                if (b.get("currency") or "").lower() == "brl":
                    avail_cents += int(b.get("amount") or 0)
            for b in (bal.get("pending") or []):
                if (b.get("currency") or "").lower() == "brl":
                    pend_cents += int(b.get("amount") or 0)
        except Exception as e:
            print("Stripe balance:", e)

        # 4) Falhas de pagamento nas últimas 24h (deduplicadas)
        since_24h = int(now) - 86400
        pay_fails_24h = None
        try:
            pf_qs = (
                f"/v1/events?limit=100&created[gte]={since_24h}"
                "&types[]=invoice.payment_failed"
                "&types[]=payment_intent.payment_failed"
                "&types[]=charge.failed"
            )
            pf_res = _stripe_get(pf_qs, api_key)
            seen = set()
            for ev in (pf_res.get("data") or []):
                obj = ((ev.get("data") or {}).get("object")) or {}
                key = obj.get("payment_intent") or obj.get("charge") or obj.get("invoice") or obj.get("id") or ev.get("id")
                seen.add(key)
            pay_fails_24h = len(seen)
        except Exception as e:
            print("Stripe pay_fails:", e)

        # 5) Erros de entrega em Webhooks nas últimas 24h (ignora últimos 90s em trânsito)
        wh_errors_24h = None
        try:
            cutoff_90s = int(now) - 90
            wh_qs = (
                f"/v1/events?delivery_success=false&limit=100"
                f"&created[gte]={since_24h}&created[lte]={cutoff_90s}"
            )
            wh_res = _stripe_get(wh_qs, api_key)
            wh_errors_24h = len(wh_res.get("data") or [])
        except Exception as e:
            print("Stripe wh_errors:", e)

        # 6) Endpoints de webhook desabilitados pelo Stripe
        wh_disabled = 0
        try:
            ep_res = _stripe_get("/v1/webhook_endpoints?limit=50", api_key)
            for ep in (ep_res.get("data") or []):
                if ep.get("status") != "enabled":
                    wh_disabled += 1
        except Exception:
            pass

        data = {
            "mrr_cents": mrr_cents,
            "arr_cents": mrr_cents * 12,
            "active": active_count,
            "past_due": past_due,
            "avail_cents": avail_cents,
            "pend_cents": pend_cents,
            "pay_fails_24h": pay_fails_24h,
            "wh_errors_24h": wh_errors_24h,
            "wh_disabled": wh_disabled,
        }
        _STRIPE_CACHE["ts"] = now
        _STRIPE_CACHE["data"] = data
        return data
    except Exception as e:
        print("Erro Stripe:", e)
        return _STRIPE_CACHE["data"]


def render_stripe_card(env):
    api_key = (env.get("STRIPE_API_KEY") or "").strip()
    st = fetch_stripe_stats(api_key) or {
        "mrr_cents": None, "arr_cents": None, "active": "--",
        "past_due": 0, "avail_cents": None, "pend_cents": None,
        "pay_fails_24h": None, "wh_errors_24h": None, "wh_disabled": 0,
    }

    past_due = int(st.get("past_due") or 0)
    pay_fails = st.get("pay_fails_24h")
    wh_errs = st.get("wh_errors_24h")
    wh_dis = int(st.get("wh_disabled") or 0)

    has_wh_issue = (wh_dis > 0) or (isinstance(wh_errs, int) and wh_errs > 0)
    has_pay_issue = (isinstance(pay_fails, int) and pay_fails > 0) or (past_due > 0)

    border_col = "#EF4444" if has_wh_issue else ("#F59E0B" if has_pay_issue else "#312E81")

    img = Image.new("RGB", (240, 240), "#090A17")
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([4, 4, 236, 236], radius=20, outline=border_col, width=2)

    # Cabeçalho
    d.rounded_rectangle([16, 13, 32, 29], radius=5, fill="#635BFF")
    d.text((24, 21), "S", fill="#FFFFFF", font=get_font(12, bold=True), anchor="mm")
    d.text((40, 21), "STRIPE", fill="#F8FAFC", font=get_font(13, bold=True), anchor="lm")
    if has_wh_issue:
        d.text((224, 21), "ALERTA WH!", fill="#F87171", font=get_font(10.5, bold=True), anchor="rm")
    elif has_pay_issue:
        d.text((224, 21), "FALHA PAG", fill="#FBBF24", font=get_font(10.5, bold=True), anchor="rm")
    else:
        d.text((224, 21), "SAUDÁVEL", fill="#34D399", font=get_font(10.5, bold=True), anchor="rm")

    # Bloco 1: MRR + Assinaturas
    d.rounded_rectangle([14, 38, 226, 112], radius=14, fill="#12142B", outline="#2E2A5E", width=1)
    d.text((120, 50), "MRR • RECEITA RECORRENTE", fill="#A5B4FC", font=get_font(9.5, bold=True), anchor="mm")
    mrr_txt = fmt_brl(st["mrr_cents"])
    mrr_size = 30 if len(mrr_txt) <= 9 else 25
    d.text((120, 76), mrr_txt, fill="#34D399", font=get_font(mrr_size, bold=True), anchor="mm")
    sub_line = f"Ativas: {st['active']}  •  PastDue: {past_due}"
    d.text((120, 100), sub_line, fill="#F87171" if past_due > 0 else "#94A3B8", font=get_font(10.5, mono=True), anchor="mm")

    # Bloco 2: Saldo Disponível e Pendente
    d.rounded_rectangle([14, 118, 122, 166], radius=12, fill="#12142B", outline="#23254A", width=1)
    d.text((68, 131), "SALDO DISP.", fill="#94A3B8", font=get_font(9, bold=True), anchor="mm")
    av_txt = fmt_brl(st["avail_cents"])
    d.text((68, 151), av_txt, fill="#38BDF8", font=get_font(14 if len(av_txt) <= 9 else 12, bold=True), anchor="mm")

    d.rounded_rectangle([128, 118, 226, 166], radius=12, fill="#12142B", outline="#23254A", width=1)
    d.text((177, 131), "PENDENTE", fill="#94A3B8", font=get_font(9, bold=True), anchor="mm")
    pd_txt = fmt_brl(st["pend_cents"])
    d.text((177, 151), pd_txt, fill="#C4B5FD", font=get_font(14 if len(pd_txt) <= 9 else 12, bold=True), anchor="mm")

    # Bloco 3: Falhas de Pagamento (24h) + Erros de Webhook (24h)
    pf_bad = isinstance(pay_fails, int) and pay_fails > 0
    pf_bg = "#2B1218" if pf_bad else "#12142B"
    pf_out = "#EF4444" if pf_bad else "#23254A"
    pf_val = "--" if pay_fails is None else (f"{pay_fails} (24h)" if pf_bad else "0 (24h)")
    pf_col = "#F87171" if pf_bad else "#34D399"
    d.rounded_rectangle([14, 172, 122, 226], radius=12, fill=pf_bg, outline=pf_out, width=1)
    d.text((68, 187), "PAG. FALHOS", fill="#FCA5A5" if pf_bad else "#94A3B8", font=get_font(9.5, bold=True), anchor="mm")
    d.text((68, 210), pf_val, fill=pf_col, font=get_font(15, bold=True), anchor="mm")

    wh_bg = "#2B1218" if has_wh_issue else "#12142B"
    wh_out = "#EF4444" if has_wh_issue else "#23254A"
    if wh_dis > 0:
        wh_val = f"OFF ({wh_dis})"
        wh_col = "#F87171"
    elif wh_errs is None:
        wh_val = "--"
        wh_col = "#94A3B8"
    elif wh_errs > 0:
        wh_val = f"{wh_errs} ERROS"
        wh_col = "#F87171"
    else:
        wh_val = "OK (24h)"
        wh_col = "#34D399"
    d.rounded_rectangle([128, 172, 226, 226], radius=12, fill=wh_bg, outline=wh_out, width=1)
    d.text((177, 187), "WEBHOOKS", fill="#FCA5A5" if has_wh_issue else "#94A3B8", font=get_font(9.5, bold=True), anchor="mm")
    d.text((177, 210), wh_val, fill=wh_col, font=get_font(15, bold=True), anchor="mm")

    sig = f"stripe2|{st['mrr_cents']}|{st['active']}|{past_due}|{st['avail_cents']}|{st['pend_cents']}|{pay_fails}|{wh_errs}|{wh_dis}"
    return img, sig
# --- STRIPE_END ---


def render_youtube_card(env):
    handle = (env.get("YOUTUBE_HANDLE") or "@vocesobreviveria_sp").strip()
    api_key = (env.get("YOUTUBE_API_KEY") or "").strip()
    yt = fetch_youtube_stats(handle, api_key) or {
        "subs": None, "subs_txt": "--", "views_txt": "--", "videos_txt": "--"
    }

    img = Image.new("RGB", (240, 240), "#0C0910")
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([4, 4, 236, 236], radius=20, outline="#3B1822", width=2)

    # Ícone Play YouTube + @handle
    d.rounded_rectangle([16, 16, 44, 34], radius=6, fill="#EF4444")
    d.polygon([(27, 20), (27, 30), (36, 25)], fill="#FFFFFF")
    short_handle = handle if len(handle) <= 20 else handle[:19] + "…"
    d.text((52, 25), short_handle, fill="#F8FAFC", font=get_font(12.5, bold=True), anchor="lm")

    # Card principal de Inscritos
    d.rounded_rectangle([14, 46, 226, 152], radius=16, fill="#16111D", outline="#441E2B", width=1)
    d.text((120, 64), "INSCRITOS", fill="#FDA4AF", font=get_font(11, bold=True), anchor="mm")
    d.text((120, 102), str(yt["subs_txt"]), fill="#FFFFFF", font=get_font(44, bold=True), anchor="mm")

    # Barra de progresso para a próxima meta (se souber o número exato)
    if isinstance(yt.get("subs"), int):
        goal = next_goal(yt["subs"])
        pct = min(1.0, yt["subs"] / max(1, goal))
        d.rounded_rectangle([28, 132, 212, 141], radius=4, fill="#2A1C28")
        fill_w = max(8, int(184 * pct))
        d.rounded_rectangle([28, 132, 28 + fill_w, 141], radius=4, fill="#EF4444")
        d.text((212, 124), f"meta {fmt_num(goal)}", fill="#94A3B8", font=get_font(9.5, mono=True), anchor="rm")
    else:
        d.text((120, 136), "YouTube Dark Channel", fill="#94A3B8", font=get_font(10.5), anchor="mm")

    # Rodapé: Views e Vídeos
    d.rounded_rectangle([14, 164, 116, 224], radius=14, fill="#16111D", outline="#2E1C28", width=1)
    d.text((65, 180), "VIEWS", fill="#94A3B8", font=get_font(10, bold=True), anchor="mm")
    d.text((65, 203), str(yt["views_txt"])[:9], fill="#38BDF8", font=get_font(17, mono=True), anchor="mm")

    d.rounded_rectangle([124, 164, 226, 224], radius=14, fill="#16111D", outline="#2E1C28", width=1)
    d.text((175, 180), "VÍDEOS", fill="#94A3B8", font=get_font(10, bold=True), anchor="mm")
    d.text((175, 203), str(yt["videos_txt"])[:9], fill="#FBBF24", font=get_font(17, mono=True), anchor="mm")

    sig = f"yt|{yt['subs_txt']}|{yt['views_txt']}|{yt['videos_txt']}"
    return img, sig


def fetch_weather(lat, lon):
    now = time.time()
    if _WEATHER_CACHE["data"] and (now - _WEATHER_CACHE["ts"]) < WEATHER_TTL_SEC:
        return _WEATHER_CACHE["data"]
    url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
        "&current=temperature_2m,weather_code,is_day"
        "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
        "&timezone=America%2FSao_Paulo&forecast_days=1"
    )
    try:
        with urllib.request.urlopen(url, timeout=6) as r:
            j = json.loads(r.read().decode("utf-8"))
        cur = j.get("current") or {}
        daily = j.get("daily") or {}
        data = {
            "temp": round(float(cur.get("temperature_2m", 0))),
            "code": int(cur.get("weather_code", 0)),
            "is_day": int(cur.get("is_day", 1)),
            "tmax": round(float((daily.get("temperature_2m_max") or [0])[0])),
            "tmin": round(float((daily.get("temperature_2m_min") or [0])[0])),
            "rain": int((daily.get("precipitation_probability_max") or [0])[0] or 0),
        }
        _WEATHER_CACHE["ts"] = now
        _WEATHER_CACHE["data"] = data
        return data
    except Exception:
        return _WEATHER_CACHE["data"]


def weather_label(code, is_day):
    if code == 0:
        return "Céu limpo" if is_day else "Noite limpa"
    if code in (1, 2):
        return "Parc. nublado"
    if code == 3:
        return "Nublado"
    if code in (45, 48):
        return "Neblina"
    if code in (51, 53, 55, 61, 63, 65, 80, 81, 82):
        return "Chuva"
    if code in (95, 96, 99):
        return "Tempestade"
    return "Tempo firme"


def draw_pastel_bg(w=240, h=240):
    img = Image.new("RGB", (w, h))
    d = ImageDraw.Draw(img)
    c1 = (252, 214, 230)
    c2 = (244, 186, 213)
    c3 = (229, 166, 206)
    for y in range(h):
        t = y / max(1, h - 1)
        if t < 0.5:
            u = t * 2.0
            r = int(c1[0] + (c2[0] - c1[0]) * u)
            g = int(c1[1] + (c2[1] - c1[1]) * u)
            b = int(c1[2] + (c2[2] - c1[2]) * u)
        else:
            u = (t - 0.5) * 2.0
            r = int(c2[0] + (c3[0] - c2[0]) * u)
            g = int(c2[1] + (c3[1] - c2[1]) * u)
            b = int(c2[2] + (c3[2] - c2[2]) * u)
        d.line([(0, y), (w, y)], fill=(r, g, b))
    return img


def draw_heart(d, cx, cy, s, fill):
    r = s * 0.5
    d.ellipse([cx - s, cy - r, cx, cy + r], fill=fill)
    d.ellipse([cx, cy - r, cx + s, cy + r], fill=fill)
    d.polygon([(cx - s, cy + r * 0.15), (cx + s, cy + r * 0.15), (cx, cy + s * 1.25)], fill=fill)


def draw_sparkle(d, cx, cy, r, fill):
    ri = max(1, r * 0.32)
    pts = [
        (cx, cy - r), (cx + ri, cy - ri),
        (cx + r, cy), (cx + ri, cy + ri),
        (cx, cy + r), (cx - ri, cy + ri),
        (cx - r, cy), (cx - ri, cy - ri),
    ]
    d.polygon(pts, fill=fill)


def draw_drop(d, cx, cy, s=4.5, fill="#3B7DDD"):
    d.polygon([(cx, cy - s * 1.3), (cx - s, cy + s * 0.3), (cx + s, cy + s * 0.3)], fill=fill)
    d.ellipse([cx - s, cy - s * 0.4, cx + s, cy + s * 1.2], fill=fill)


def draw_cute_cloud(d, cx, cy, scale=0.95, fill="#FFFFFF", outline="#8B5A7A"):
    s = scale
    pad = 2.2
    d.ellipse([cx - 20*s - pad, cy - 8*s - pad, cx - 2*s + pad, cy + 10*s + pad], fill=outline)
    d.ellipse([cx - 10*s - pad, cy - 16*s - pad, cx + 12*s + pad, cy + 6*s + pad], fill=outline)
    d.ellipse([cx + 4*s - pad, cy - 9*s - pad, cx + 22*s + pad, cy + 10*s + pad], fill=outline)
    d.rounded_rectangle(
        [cx - 19*s - pad, cy - 2*s - pad, cx + 21*s + pad, cy + 11*s + pad],
        radius=int(6*s + pad),
        fill=outline,
    )
    d.ellipse([cx - 20*s, cy - 8*s, cx - 2*s, cy + 10*s], fill=fill)
    d.ellipse([cx - 10*s, cy - 16*s, cx + 12*s, cy + 6*s], fill=fill)
    d.ellipse([cx + 4*s, cy - 9*s, cx + 22*s, cy + 10*s], fill=fill)
    d.rounded_rectangle([cx - 19*s, cy - 2*s, cx + 21*s, cy + 11*s], radius=int(6*s), fill=fill)
    d.ellipse([cx - 7.5*s, cy + 0.5*s, cx - 4*s, cy + 4*s], fill="#4A1D36")
    d.ellipse([cx + 4*s, cy + 0.5*s, cx + 7.5*s, cy + 4*s], fill="#4A1D36")
    d.ellipse([cx - 12*s, cy + 4*s, cx - 7.5*s, cy + 7.5*s], fill="#F472B6")
    d.ellipse([cx + 7.5*s, cy + 4*s, cx + 12*s, cy + 7.5*s], fill="#F472B6")


def draw_weather_icon(d, cx, cy, code, is_day):
    rain = code in (51, 53, 55, 61, 63, 65, 80, 81, 82, 95, 96, 99)
    cloudy = code in (1, 2, 3, 45, 48) or rain

    if not is_day:
        bg_fill, bg_out = "#4C3159", "#8E5EA2"
    elif rain or code == 3:
        bg_fill, bg_out = "#C7DDF7", "#7DA8DC"
    else:
        bg_fill, bg_out = "#D6EAFF", "#8EBCE8"
    d.ellipse([cx - 27, cy - 27, cx + 27, cy + 27], fill=bg_fill, outline=bg_out, width=2)

    if not cloudy and is_day:
        for a in range(0, 360, 45):
            rad = math.radians(a)
            x1 = cx + math.cos(rad) * 14
            y1 = cy + math.sin(rad) * 14
            x2 = cx + math.cos(rad) * 20
            y2 = cy + math.sin(rad) * 20
            d.line([(x1, y1), (x2, y2)], fill="#F59E0B", width=3)
        d.ellipse([cx - 12, cy - 12, cx + 12, cy + 12], fill="#FDE047", outline="#D97706", width=2)
        d.ellipse([cx - 5, cy - 2, cx - 2.5, cy + 0.5], fill="#5E1D3D")
        d.ellipse([cx + 2.5, cy - 2, cx + 5, cy + 0.5], fill="#5E1D3D")
        d.ellipse([cx - 9, cy + 1.5, cx - 5.5, cy + 4], fill="#F472B6")
        d.ellipse([cx + 5.5, cy + 1.5, cx + 9, cy + 4], fill="#F472B6")
    elif not cloudy and not is_day:
        d.ellipse([cx - 12, cy - 12, cx + 12, cy + 12], fill="#FDE68A")
        d.ellipse([cx - 5, cy - 14, cx + 16, cy + 8], fill=bg_fill)
        draw_sparkle(d, cx + 11, cy - 9, 5, "#F9A8D4")
    else:
        if code in (1, 2) and is_day:
            d.ellipse([cx + 2, cy - 19, cx + 19, cy - 2], fill="#FDE047", outline="#D97706", width=1)
        cloud_out = "#5B7FA6" if is_day else "#A989BD"
        draw_cute_cloud(d, cx, cy - (4 if rain else 0), scale=0.88, fill="#FFFFFF", outline=cloud_out)
        if rain:
            for dx in (-10, 0, 10):
                draw_drop(d, cx + dx, cy + 14, s=3.2, fill="#2563EB")


def render_pastel_clock(env):
    now = datetime.now()
    hhmm = now.strftime("%H:%M")
    dia_sem = DIAS_PT[now.weekday()]
    mes = MESES_PT[now.month - 1]
    data_txt = f"{dia_sem}, {now.day:02d} {mes}"

    city = (env.get("WEATHER_CITY") or "Catanduva").strip()
    lat = (env.get("WEATHER_LAT") or "-21.1378").strip()
    lon = (env.get("WEATHER_LON") or "-48.9728").strip()
    w = fetch_weather(lat, lon)

    img = draw_pastel_bg(240, 240)
    d = ImageDraw.Draw(img)

    d.rounded_rectangle([5, 5, 235, 235], radius=22, outline="#D474A2", width=2)
    draw_sparkle(d, 23, 22, 6, "#D84A8B")
    draw_sparkle(d, 217, 22, 5, "#9C4DCC")
    draw_heart(d, 216, 132, 4.5, "#E05292")
    draw_sparkle(d, 24, 132, 4.5, "#D84A8B")

    d.text((120, 22), city.upper(), fill="#6B1E44", font=get_font(12, bold=True), anchor="mm")

    d.rounded_rectangle([14, 36, 226, 126], radius=18, fill="#FFF8FB", outline="#D97FA8", width=2)
    d.text((122, 74), hhmm, fill="#F3B8D3", font=get_font(54, bold=True), anchor="mm")
    d.text((120, 72), hhmm, fill="#5A183B", font=get_font(54, bold=True), anchor="mm")

    d.rounded_rectangle([50, 99, 190, 119], radius=10, fill="#F9D0E2", outline="#E08CB3", width=1)
    draw_heart(d, 64, 108, 3.5, "#D83A7E")
    d.text((125, 109), data_txt, fill="#631C41", font=get_font(12, bold=True), anchor="mm")

    d.rounded_rectangle([14, 138, 226, 224], radius=18, fill="#FFF8FB", outline="#D97FA8", width=2)

    if w:
        draw_weather_icon(d, 50, 181, w["code"], w["is_day"])
        temp_str = f"{w['temp']}°"
        minmax_str = f"{w['tmin']}°/{w['tmax']}°"
        lbl = weather_label(w["code"], w["is_day"])

        d.text((86, 158), temp_str, fill="#5A183B", font=get_font(28, bold=True), anchor="lm")
        d.text((216, 160), minmax_str, fill="#7D2F56", font=get_font(12, bold=True), anchor="rm")
        d.text((86, 184), lbl, fill="#73284E", font=get_font(12.5, bold=True), anchor="lm")
        draw_drop(d, 91, 205, s=3.8, fill="#2563EB")
        d.text((100, 205), f"Chuva {w['rain']}%", fill="#1D4ED8", font=get_font(12, bold=True), anchor="lm")
        wsig = f"{w['temp']}|{w['code']}|{w['is_day']}|{w['tmin']}|{w['tmax']}|{w['rain']}"
    else:
        draw_weather_icon(d, 50, 181, 2, 1)
        d.text((148, 174), "Clima...", fill="#6B1E44", font=get_font(14, bold=True), anchor="mm")
        d.text((148, 196), city, fill="#8F4469", font=get_font(12), anchor="mm")
        wsig = "none"

    sig = f"pastel2|{hhmm}|{data_txt}|{wsig}"
    return img, sig


def render_camera_alert(data):
    cam = (data or {}).get("camera") or {}
    ev_label = str(cam.get("event") or "MOVIMENTO").strip().upper()[:18]

    mtime = 0
    snap_img = None
    if os.path.exists(SNAP_PATH):
        try:
            mtime = int(os.path.getmtime(SNAP_PATH) * 10)
            with open(SNAP_PATH, "rb") as f:
                snap_img = Image.open(io.BytesIO(f.read())).convert("RGB")
        except Exception:
            snap_img = None

    if snap_img is not None:
        img = ImageOps.fit(snap_img, (240, 240), method=Image.Resampling.BILINEAR)
    else:
        img = Image.new("RGB", (240, 240), "#090D16")

    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 239, 239], outline="#EF4444", width=2)
    d.ellipse([8, 8, 16, 16], fill="#EF4444", outline="#FFFFFF", width=1)

    bucket = int(time.monotonic() // CAM_REFRESH_SEC)
    sig = f"cam|{ev_label}|{mtime}|{bucket}"
    return img, sig


def push_jpg(ip, img, filename="dash.jpg", quality=86, subsampling=0):
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, subsampling=subsampling)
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
    with urllib.request.urlopen(req, timeout=4) as r:
        r.read()

    qs = urllib.parse.urlencode({"img": f"/image/{filename}"})
    with urllib.request.urlopen(f"http://{ip}/set?{qs}", timeout=4) as r:
        r.read()


def fetch_state():
    with urllib.request.urlopen(STATE_URL, timeout=3) as r:
        return json.loads(r.read().decode("utf-8"))


def main():
    last_sig = {"tv1": None, "tv2": None}
    print("SmallTV Push iniciado (TV1 CozinhaPro/YouTube + TV2 Pastel/Cam).")
    while True:
        t0 = time.monotonic()
        cam_motion = False
        try:
            env = load_env()
            tv1 = (env.get("SMALLTV1_IP") or "").strip()
            tv2 = (env.get("SMALLTV2_IP") or "").strip()
            cam_target = (env.get("SMALLTV_CAM_TARGET") or "tv2").strip().lower()
            rotate_sec = max(15, int(env.get("SMALLTV1_ROTATE_SEC") or 60))

            data = fetch_state()
            cam_motion = bool(((data or {}).get("camera") or {}).get("motion"))

            if tv1:
                if cam_motion and cam_target in ("tv1", "both"):
                    img1, sig1 = render_camera_alert(data)
                    q1, sub1 = 62, 2
                else:
                    cards = ["cozinha", "youtube"]
                    if (env.get("STRIPE_API_KEY") or "").strip():
                        cards.insert(1, "stripe")
                    cur_card = cards[int(time.time() // rotate_sec) % len(cards)]
                    if cur_card == "cozinha":
                        img1, sig1 = render_cozinha_pro(data, env)
                    elif cur_card == "stripe":
                        img1, sig1 = render_stripe_card(env)
                    else:
                        img1, sig1 = render_youtube_card(env)
                    q1, sub1 = 88, 0
                if sig1 != last_sig["tv1"]:
                    push_jpg(tv1, img1, "dash.jpg", quality=q1, subsampling=sub1)
                    last_sig["tv1"] = sig1

            if tv2:
                if cam_motion and cam_target in ("tv2", "both"):
                    img2, sig2 = render_camera_alert(data)
                    q2, sub2 = 62, 2
                else:
                    img2, sig2 = render_pastel_clock(env)
                    q2, sub2 = 88, 0
                if sig2 != last_sig["tv2"]:
                    push_jpg(tv2, img2, "dash.jpg", quality=q2, subsampling=sub2)
                    last_sig["tv2"] = sig2
        except Exception as e:
            print("Erro SmallTV:", e)

        elapsed = time.monotonic() - t0
        target_sleep = CAM_REFRESH_SEC if cam_motion else IDLE_POLL_SEC
        time.sleep(max(0.05, target_sleep - elapsed))


if __name__ == "__main__":
    main()
