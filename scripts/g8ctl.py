#!/usr/bin/env python3
import base64
import concurrent.futures
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request

HOME = "/data/data/com.termux/files/home"
REPO = os.path.join(HOME, "g8-server")
ENV_PATH = os.path.join(REPO, ".env")
CADDYFILE = os.path.join(REPO, "config", "Caddyfile")
CADDY_BIN = os.path.join(HOME, ".local", "bin", "caddy")
CERT_FILE = "/data/data/com.termux/files/usr/etc/tls/cert.pem"
TMP_DIR = os.environ.get("TMPDIR", "/data/data/com.termux/files/usr/tmp")
CLIP_CACHE_DIR = os.path.join(TMP_DIR, "cam_clips")

BASE_ENV = os.environ.copy()
BASE_ENV["PATH"] = "/data/data/com.termux/files/usr/bin:/system/bin:/system/xbin:" + BASE_ENV.get("PATH", "")
BASE_ENV["HOME"] = HOME

SECRET_HINTS = ("PWD", "PASS", "TOKEN", "SECRET", "KEY")

SERVICES = {
    "adguard": {
        "label": "AdGuard Home",
        "desc": "DNS / Bloqueador (53, 8080)",
        "root": True,
        "detached": False,
        "allow_stop": True,
        "cmd": f"cd {HOME}/AdGuardHome && SSL_CERT_FILE={HOME}/AdGuardHome/cert.pem ./AdGuardHome",
        "stop": "su -c 'killall AdGuardHome 2>/dev/null'",
    },
    "caddy": {
        "label": "Caddy Proxy",
        "desc": "Proxy Reverso .g8 + DuckDNS (80, 443)",
        "root": True,
        "detached": True,
        "allow_stop": True,
        "cmd": f"set -a; . {ENV_PATH}; set +a; HOME={HOME} SSL_CERT_FILE={CERT_FILE} {CADDY_BIN} run --config {CADDYFILE}",
        "stop": "su -c 'killall caddy 2>/dev/null'",
    },
    "monitor": {
        "label": "Monitor Web",
        "desc": "ttyd + htop (8081)",
        "root": False,
        "detached": False,
        "allow_stop": True,
        "cmd": "ttyd -p 8081 htop",
        "stop": "killall ttyd 2>/dev/null",
    },
    "nodered": {
        "label": "Node-RED",
        "desc": "Automação + /dash + /admin (1880)",
        "root": False,
        "detached": True,
        "allow_stop": False,
        "cmd": "node-red",
        "stop": "pkill -f node-red 2>/dev/null",
    },
    "9router": {
        "label": "9Router",
        "desc": "Proxy de Modelos IA (20128)",
        "root": False,
        "detached": False,
        "allow_stop": True,
        "cmd": "9router",
        "stop": "pkill -f 9router 2>/dev/null",
    },
    "camera": {
        "label": "Watcher XMeye",
        "desc": "Detecção de movimento (xmeye-watch)",
        "root": False,
        "detached": False,
        "allow_stop": True,
        "cmd": f"python3 {REPO}/services/xmeye-watch.py",
        "stop": "pkill -f xmeye-watch.py 2>/dev/null",
    },
    "camhub": {
        "label": "Hub Câmeras PWA",
        "desc": "go2rtc + WebApp + Gravações (8090)",
        "root": False,
        "detached": False,
        "allow_stop": True,
        "cmd": f"python3 {REPO}/services/cam-hub.py",
        "stop": "pkill -f cam-hub.py 2>/dev/null; killall go2rtc 2>/dev/null",
    },
}


def run_sh(cmd, timeout=15, extra_env=None):
    env = BASE_ENV.copy()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout, env=env)


def load_dotenv():
    env = {}
    if os.path.exists(ENV_PATH):
        for line in open(ENV_PATH, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def tmux_sessions():
    r = run_sh("tmux list-sessions -F '#{session_name}' 2>/dev/null")
    return set(line.strip() for line in r.stdout.splitlines() if line.strip())


def build_start_shell(name):
    svc = SERVICES[name]
    if svc["root"]:
        return (
            f"tmux new-session -d -s {name} && "
            f"tmux send-keys -t {name} 'su' C-m && "
            f"sleep 1 && "
            f"tmux send-keys -t {name} {json.dumps(svc['cmd'])} C-m"
        )
    return (
        f"tmux new-session -d -s {name} && "
        f"tmux send-keys -t {name} {json.dumps(svc['cmd'])} C-m"
    )


def stop_service(name):
    svc = SERVICES[name]
    run_sh(svc["stop"])
    run_sh(f"tmux kill-session -t {name} 2>/dev/null")


def start_service(name):
    if name in tmux_sessions():
        return
    run_sh(build_start_shell(name))


def schedule_detached(sh_cmd):
    subprocess.Popen(
        ["nohup", "sh", "-c", sh_cmd],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=BASE_ENV,
    )


def handle_service(name, op):
    if name not in SERVICES:
        return {"ok": False, "error": f"Serviço inválido: {name}"}
    if op not in ("start", "stop", "restart"):
        return {"ok": False, "error": f"Operação inválida: {op}"}
    svc = SERVICES[name]
    if op == "stop" and not svc["allow_stop"]:
        return {"ok": False, "error": "Por segurança, o Node-RED só pode ser reiniciado pelo painel."}

    if svc["detached"] and op in ("restart", "stop"):
        stop_part = f"{svc['stop']}; tmux kill-session -t {name} 2>/dev/null"
        if op == "restart":
            full = f"sleep 0.8; {stop_part}; sleep 1; {build_start_shell(name)}"
            schedule_detached(full)
            return {"ok": True, "message": f"{svc['label']} reiniciando em segundo plano..."}
        schedule_detached(f"sleep 0.8; {stop_part}")
        return {"ok": True, "message": f"{svc['label']} parando em segundo plano..."}

    if op == "stop":
        stop_service(name)
        return {"ok": True, "message": f"{svc['label']} parado."}
    if op == "start":
        start_service(name)
        return {"ok": True, "message": f"{svc['label']} iniciado."}
    if op == "restart":
        stop_service(name)
        time.sleep(0.5)
        start_service(name)
        return {"ok": True, "message": f"{svc['label']} reiniciado."}


def get_logs(name, lines=80):
    if name not in SERVICES:
        return {"ok": False, "error": f"Serviço inválido: {name}"}
    lines = max(10, min(300, int(lines or 80)))
    if name not in tmux_sessions():
        return {"ok": True, "service": name, "lines": f"(Sessão tmux '{name}' não está rodando)"}
    r = run_sh(f"tmux capture-pane -pt {name} -S -{lines} 2>&1")
    cleaned = "\n".join(l for l in r.stdout.splitlines() if l.strip())
    return {"ok": True, "service": name, "lines": cleaned or "(Sem saída recente)"}


def parse_caddy_blocks(text):
    blocks = []
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        if text[i] == "#":
            nl = text.find("\n", i)
            i = n if nl < 0 else nl + 1
            continue
        start = i
        brace = text.find("{", i)
        if brace < 0:
            break
        header = text[start:brace].strip()
        depth = 0
        j = brace
        while j < n:
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    j += 1
                    break
            j += 1
        raw = text[start:j]
        m = re.search(r"reverse_proxy\s+(\S+)", raw)
        target = m.group(1) if m else ""
        protected = ("automacao.g8" in header) or ("{$" in header) or ("tls" in raw)
        blocks.append({
            "header": header,
            "target": target,
            "protected": protected,
            "start": start,
            "end": j,
        })
        i = j
    return blocks


def list_caddy():
    if not os.path.exists(CADDYFILE):
        return []
    txt = open(CADDYFILE, encoding="utf-8").read()
    return [
        {"header": b["header"], "target": b["target"], "protected": b["protected"]}
        for b in parse_caddy_blocks(txt)
    ]


def validate_and_apply_caddy(new_text):
    bak = CADDYFILE + ".bak"
    shutil.copy2(CADDYFILE, bak)
    try:
        with open(CADDYFILE, "w", encoding="utf-8") as f:
            f.write(new_text)
        env = load_dotenv()
        r = run_sh(f"{CADDY_BIN} validate --config {CADDYFILE} --adapter caddyfile", timeout=10, extra_env=env)
        if r.returncode != 0:
            shutil.copy2(bak, CADDYFILE)
            return False, (r.stderr or r.stdout or "Erro na validação do Caddyfile").strip()
    except Exception as e:
        shutil.copy2(bak, CADDYFILE)
        return False, str(e)

    svc = SERVICES["caddy"]
    stop_part = f"{svc['stop']}; tmux kill-session -t caddy 2>/dev/null"
    schedule_detached(f"sleep 0.6; {stop_part}; sleep 0.8; {build_start_shell('caddy')}")
    return True, "Caddyfile validado e Caddy recarregando!"


def caddy_add(host, target):
    host = (host or "").strip().lower()
    host = re.sub(r"^https?://", "", host).rstrip("/")
    if host and "." not in host:
        host = host + ".g8"
    if not re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9-]+)+", host):
        return {"ok": False, "error": "Domínio inválido (ex.: app.g8)"}

    target = (target or "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9.-]+:\d{1,5}", target):
        return {"ok": False, "error": "Destino inválido (ex.: 127.0.0.1:3000)"}

    header = f"http://{host}"
    txt = open(CADDYFILE, encoding="utf-8").read()
    for b in parse_caddy_blocks(txt):
        if b["header"].lower() in (header, host):
            return {"ok": False, "error": f"A rota {host} já existe no Caddyfile."}

    block = f"\n{header} {{\n    reverse_proxy {target}\n}}\n"
    new_txt = txt.rstrip() + "\n" + block
    ok, msg = validate_and_apply_caddy(new_txt)
    return {"ok": ok, "message": msg if ok else None, "error": None if ok else msg}


def caddy_del(header):
    header = (header or "").strip()
    txt = open(CADDYFILE, encoding="utf-8").read()
    blocks = parse_caddy_blocks(txt)
    target_blk = next((b for b in blocks if b["header"] == header), None)
    if not target_blk:
        return {"ok": False, "error": "Rota não encontrada."}
    if target_blk["protected"]:
        return {"ok": False, "error": "Esta rota é protegida e não pode ser removida pelo painel."}

    new_txt = (txt[:target_blk["start"]] + txt[target_blk["end"]:]).strip() + "\n"
    new_txt = re.sub(r"\n{3,}", "\n\n", new_txt)
    ok, msg = validate_and_apply_caddy(new_txt)
    return {"ok": ok, "message": f"Rota {header} removida. {msg}" if ok else None, "error": None if ok else msg}


def parse_network(ip_out):
    local_ip = None
    tailscale_ip = None
    for line in (ip_out or "").splitlines():
        m = re.search(r"^\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)/", line.strip())
        if not m:
            continue
        iface, ip = m.group(1), m.group(2)
        if ip.startswith("127."):
            continue
        if re.match(r"^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.", ip):
            tailscale_ip = ip
        elif iface.startswith("wlan") or local_ip is None:
            local_ip = ip
    return {
        "local_ip": local_ip or "--",
        "tailscale_ip": tailscale_ip,
        "tailscale_online": bool(tailscale_ip),
    }


def parse_top_procs(ps_out, limit=5):
    procs = []
    for line in (ps_out or "").splitlines():
        toks = line.strip().split(None, 3)
        if len(toks) < 3 or not toks[0].isdigit() or not toks[1].isdigit():
            continue
        pid = int(toks[0])
        rss_kb = int(toks[1])
        if rss_kb <= 0:
            continue
        if len(toks) >= 4:
            cpu = toks[2]
            name = toks[3]
        else:
            cpu = "--"
            name = toks[2]
        if name.startswith("ps"):
            continue
        procs.append({
            "pid": pid,
            "ram_mb": round(rss_kb / 1024.0, 1),
            "cpu": cpu,
            "name": name[:42],
        })
    procs.sort(key=lambda x: x["ram_mb"], reverse=True)
    return procs[:limit]


def check_cameras():
    e = load_dotenv()
    cams = [
        ("Rua",        e.get("CAM_IP")),
        ("Lavanderia", e.get("CAM_LAVANDERIA_IP")),
        ("Corredor",   e.get("CAM_CORREDOR_IP")),
        ("Fundo",      e.get("CAM_FUNDO_IP")),
    ]
    cams = [(n, ip) for n, ip in cams if ip]

    def probe(item):
        name, ip = item
        t0 = time.monotonic()
        try:
            s = socket.create_connection((ip, 34567), timeout=0.8)
            s.close()
            ms = round((time.monotonic() - t0) * 1000)
            return {"name": name, "ip": ip, "online": True, "ms": ms}
        except Exception:
            return {"name": name, "ip": ip, "online": False, "ms": None}

    if not cams:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(cams)) as ex:
        return list(ex.map(probe, cams))


def read_cache_info():
    files = 0
    total = 0
    if os.path.isdir(CLIP_CACHE_DIR):
        for fn in os.listdir(CLIP_CACHE_DIR):
            p = os.path.join(CLIP_CACHE_DIR, fn)
            if os.path.isfile(p):
                files += 1
                try:
                    total += os.path.getsize(p)
                except OSError:
                    pass
    return {"files": files, "size_mb": round(total / (1024 * 1024), 1)}


def clear_cache():
    removed = 0
    freed = 0
    if os.path.isdir(CLIP_CACHE_DIR):
        for fn in os.listdir(CLIP_CACHE_DIR):
            p = os.path.join(CLIP_CACHE_DIR, fn)
            if os.path.isfile(p):
                try:
                    freed += os.path.getsize(p)
                    os.remove(p)
                    removed += 1
                except OSError:
                    pass
    mb = round(freed / (1024 * 1024), 1)
    return {"ok": True, "message": f"Cache limpo: {removed} arquivo(s) removidos ({mb} MB liberados)."}


def duckdns_update():
    e = load_dotenv()
    domain = (e.get("DUCKDNS_DOMAIN") or "").strip()
    token = (e.get("DUCKDNS_TOKEN") or "").strip()
    if not domain or not token:
        return {"ok": False, "error": "DUCKDNS_DOMAIN ou DUCKDNS_TOKEN não configurados no .env."}
    sub = re.sub(r"\.duckdns\.org$", "", domain, flags=re.I)

    r_ip = run_sh('su -c "ip -4 -o addr show 2>/dev/null"', timeout=4)
    net = parse_network(r_ip.stdout)
    target_ip = net.get("tailscale_ip") or ""

    qs = urllib.parse.urlencode({"domains": sub, "token": token, "ip": target_ip})
    url = f"https://www.duckdns.org/update?{qs}"
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            body = resp.read().decode("utf-8", errors="ignore").strip()
        if body.upper() == "OK":
            destino = f"IP VPN {target_ip}" if target_ip else "IP público automático"
            return {"ok": True, "message": f"DuckDNS ({domain}) atualizado para {destino}!"}
        return {"ok": False, "error": f"DuckDNS retornou: {body}"}
    except Exception as ex:
        return {"ok": False, "error": f"Falha ao atualizar DuckDNS: {ex}"}


def is_secret_key(key):
    ku = (key or "").upper()
    return any(h in ku for h in SECRET_HINTS)


def env_get():
    items = []
    if os.path.exists(ENV_PATH):
        for line in open(ENV_PATH, encoding="utf-8"):
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            items.append({"key": k, "value": v, "secret": is_secret_key(k)})
    return {"ok": True, "items": items}


def env_set(items):
    if not isinstance(items, list):
        return {"ok": False, "error": "Lista de variáveis inválida."}

    clean = []
    seen = set()
    for it in items:
        k = str(it.get("key", "")).strip()
        v = str(it.get("value", "")).replace("\n", "").replace("\r", "")
        if not k:
            continue
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
            return {"ok": False, "error": f"Nome de variável inválido: {k}"}
        if k in seen:
            return {"ok": False, "error": f"Variável duplicada: {k}"}
        seen.add(k)
        clean.append((k, v))

    new_map = dict(clean)
    if os.path.exists(ENV_PATH):
        bak = ENV_PATH + ".bak"
        shutil.copy2(ENV_PATH, bak)
        try:
            os.chmod(bak, 0o600)
        except OSError:
            pass
        orig_lines = open(ENV_PATH, encoding="utf-8").read().splitlines()
    else:
        orig_lines = []

    out_lines = []
    written = set()
    for line in orig_lines:
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            out_lines.append(line)
            continue
        k = s.split("=", 1)[0].strip()
        if k in new_map:
            out_lines.append(f"{k}={new_map[k]}")
            written.add(k)

    for k, v in clean:
        if k not in written:
            out_lines.append(f"{k}={v}")

    with open(ENV_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(out_lines) + "\n")
    try:
        os.chmod(ENV_PATH, 0o600)
    except OSError:
        pass
    return {"ok": True, "message": f".env salvo ({len(clean)} variáveis, backup em .env.bak). Reinicie os serviços afetados."}


def read_sys_and_host():
    mem_pct = None
    try:
        mi = {}
        for line in open("/proc/meminfo", encoding="utf-8"):
            k, v = line.split(":", 1)
            mi[k] = int(v.strip().split()[0])
        tot = mi.get("MemTotal", 1)
        avail = mi.get("MemAvailable", mi.get("MemFree", 0))
        mem_pct = round((1 - avail / tot) * 100)
    except Exception:
        pass

    load, uptime_str, bat, temp = "--", "--", None, None
    network = {"local_ip": "--", "tailscale_ip": None, "tailscale_online": False}
    top_procs = []

    try:
        su_cmd = (
            "cat /proc/loadavg 2>/dev/null; echo ===SEP===; "
            "cat /proc/uptime 2>/dev/null; echo ===SEP===; "
            "cat /sys/class/power_supply/battery/capacity 2>/dev/null; echo ===SEP===; "
            "cat /sys/class/power_supply/battery/temp 2>/dev/null; echo ===SEP===; "
            "dumpsys battery 2>/dev/null; echo ===SEP===; "
            "ip -4 -o addr show 2>/dev/null; echo ===SEP===; "
            "ps -A -o PID,RSS,PCPU,NAME 2>/dev/null || ps -eo pid,rss,pcpu,comm 2>/dev/null"
        )
        r = run_sh(f'su -c "{su_cmd}"', timeout=6)
        parts = r.stdout.split("===SEP===")
        if len(parts) >= 1 and parts[0].strip():
            load = parts[0].strip().split()[0]
        if len(parts) >= 2 and parts[1].strip():
            secs = int(float(parts[1].strip().split()[0]))
            d, rem = divmod(secs, 86400)
            h, rem = divmod(rem, 3600)
            m, _ = divmod(rem, 60)
            uptime_str = f"{d}d {h}h {m}m" if d else f"{h}h {m}m"
        if len(parts) >= 3 and parts[2].strip().lstrip("-").isdigit():
            bat = int(parts[2].strip())
        if len(parts) >= 4 and parts[3].strip().lstrip("-").isdigit():
            temp = round(int(parts[3].strip()) / 10.0, 1)
        if len(parts) >= 5 and (bat is None or temp is None):
            dump = parts[4]
            if bat is None:
                m = re.search(r"level:\s*(\d+)", dump)
                if m:
                    bat = int(m.group(1))
            if temp is None:
                m = re.search(r"temperature:\s*(-?\d+)", dump)
                if m:
                    temp = round(int(m.group(1)) / 10.0, 1)
        if len(parts) >= 6:
            network = parse_network(parts[5])
        if len(parts) >= 7:
            top_procs = parse_top_procs(parts[6], limit=5)
    except Exception:
        pass

    disk_free_gb, disk_pct = None, None
    try:
        du = shutil.disk_usage(HOME)
        disk_free_gb = round(du.free / (1024 ** 3), 1)
        disk_pct = round((du.used / du.total) * 100)
    except Exception:
        pass

    git_info = ""
    try:
        r = run_sh(f"git -C {REPO} status -sb 2>/dev/null", timeout=5)
        lines = [l for l in r.stdout.splitlines() if l.strip()]
        if lines:
            dirty = len(lines) - 1
            git_info = lines[0].replace("## ", "") + (f" ({dirty} alterado)" if dirty else " (limpo)")
    except Exception:
        pass

    sys_info = {
        "mem": mem_pct,
        "load": load,
        "uptime": uptime_str,
        "bat": bat,
        "temp": temp,
        "disk_free_gb": disk_free_gb,
        "disk_pct": disk_pct,
        "git": git_info,
    }
    e = load_dotenv()
    network["duckdns_domain"] = e.get("DUCKDNS_DOMAIN", "")
    return sys_info, network, top_procs


def get_status():
    active = tmux_sessions()
    svcs = [
        {
            "id": k,
            "label": v["label"],
            "desc": v["desc"],
            "running": k in active,
            "allow_stop": v["allow_stop"],
        }
        for k, v in SERVICES.items()
    ]
    sys_info, network, top_procs = read_sys_and_host()
    return {
        "ok": True,
        "system": sys_info,
        "network": network,
        "cameras": check_cameras(),
        "top_procs": top_procs,
        "cache": read_cache_info(),
        "services": svcs,
        "caddy": list_caddy(),
    }


def handle_rpc(payload):
    act = payload.get("action")
    if act == "status":
        return get_status()
    if act == "logs":
        return get_logs(payload.get("service", ""), payload.get("lines", 80))
    if act == "service":
        return handle_service(payload.get("service", ""), payload.get("op", ""))
    if act == "caddy_add":
        return caddy_add(payload.get("host", ""), payload.get("target", ""))
    if act == "caddy_del":
        return caddy_del(payload.get("header", ""))
    if act == "duckdns_update":
        return duckdns_update()
    if act == "clear_cache":
        return clear_cache()
    if act == "env_get":
        return env_get()
    if act == "env_set":
        return env_set(payload.get("items", []))
    if act == "git_pull":
        r = run_sh(f"git -C {REPO} pull --ff-only 2>&1", timeout=20)
        return {"ok": r.returncode == 0, "message": (r.stdout or r.stderr).strip() or "Atualizado."}
    if act == "screen_wake":
        run_sh("su -c 'input keyevent 224'")
        return {"ok": True, "message": "Tela acordada."}
    if act == "screen_sleep":
        run_sh("su -c 'input keyevent 223'")
        return {"ok": True, "message": "Tela apagada."}
    if act == "reboot":
        schedule_detached("sleep 1.5; su -c 'reboot'")
        return {"ok": True, "message": "Moto G8 reiniciando em 2s..."}
    return {"ok": False, "error": f"Ação desconhecida: {act}"}


def main():
    if len(sys.argv) < 2 or sys.argv[1] == "status":
        print(json.dumps(get_status(), ensure_ascii=False))
        return
    if sys.argv[1] == "rpc" and len(sys.argv) >= 3:
        raw = base64.b64decode(sys.argv[2]).decode("utf-8")
        res = handle_rpc(json.loads(raw))
        print(json.dumps(res, ensure_ascii=False))
        return
    print(json.dumps({"ok": False, "error": "Uso inválido"}))


if __name__ == "__main__":
    main()
