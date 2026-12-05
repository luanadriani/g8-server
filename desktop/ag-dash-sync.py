#!/usr/bin/env python3
from datetime import datetime, timezone
import glob
import json
import os
import re
import sqlite3
import ssl
import subprocess
import sys
import time
import urllib.parse
import urllib.request

G8_URL = "http://automacao.g8/api/dash"
AG_DIR = os.path.expanduser("~/.gemini/antigravity")
DB_PATH = os.path.join(AG_DIR, "conversation_summaries.db")
DIAS_PT = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"]
SSL_CTX = ssl._create_unverified_context()

_ENDPOINT_CACHE = {"base": None, "csrf": None}
_HOLD_STATE = {"until": 0.0, "conv": None}


def parse_dt(val):
    if not val:
        return None
    try:
        if isinstance(val, dict) and "seconds" in val:
            return datetime.fromtimestamp(int(val["seconds"]), tz=timezone.utc).astimezone()
        if isinstance(val, (int, float)) or (isinstance(val, str) and val.isdigit()):
            ts = int(val)
            if ts > 1e12:
                ts //= 1000
            return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone()
        if isinstance(val, str):
            s = val.strip().replace("Z", "+00:00")
            s = re.sub(r"\.\d+", "", s)
            return datetime.fromisoformat(s).astimezone()
    except Exception:
        pass
    return None


def find_server_credentials():
    pid, csrf = None, None
    for p in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            args = [a for a in open(p, "rb").read().decode("utf-8", "ignore").split("\0") if a]
        except Exception:
            continue
        if not args or "language_server" not in os.path.basename(args[0]):
            continue

        pid = p.split("/")[2]
        try:
            env = open(f"/proc/{pid}/environ", "rb").read().decode("utf-8", "ignore").split("\0")
            for item in env:
                if item.startswith("ANTIGRAVITY_SERVER_CSRF_TOKEN="):
                    csrf = item.split("=", 1)[1]
                    break
        except Exception:
            pass
        break

    if not pid:
        return [], None

    if not csrf:
        for hub_file in glob.glob(os.path.join(AG_DIR, "daemon", "hub_*.json")):
            try:
                data = json.load(open(hub_file, "r", encoding="utf-8"))
                csrf = data.get("csrfToken") or data.get("csrf_token")
                if csrf:
                    break
            except Exception:
                continue

    try:
        ss = subprocess.check_output(["ss", "-tlnp"], text=True, stderr=subprocess.DEVNULL)
        ports = sorted({
            l.split()[3].rsplit(":", 1)[-1]
            for l in ss.splitlines()
            if re.search(rf"\bpid={pid}\b", l) and len(l.split()) >= 4
        })
    except Exception:
        ports = []

    return ports, csrf


def call_rpc(method, payload_bytes=b'{}'):
    def _post(base, csrf):
        req = urllib.request.Request(
            f"{base}/exa.language_server_pb.LanguageServerService/{method}",
            data=payload_bytes,
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "X-Codeium-Csrf-Token": csrf,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, context=SSL_CTX, timeout=1.2) as resp:
            return json.loads(resp.read().decode())

    if _ENDPOINT_CACHE["base"] and _ENDPOINT_CACHE["csrf"]:
        try:
            return _post(_ENDPOINT_CACHE["base"], _ENDPOINT_CACHE["csrf"])
        except Exception:
            _ENDPOINT_CACHE["base"] = None
            _ENDPOINT_CACHE["csrf"] = None

    ports, csrf = find_server_credentials()
    if not ports or not csrf:
        return None

    for port in ports:
        for sch in ("https", "http"):
            base = f"{sch}://127.0.0.1:{port}"
            try:
                res = _post(base, csrf)
                _ENDPOINT_CACHE["base"] = base
                _ENDPOINT_CACHE["csrf"] = csrf
                return res
            except Exception:
                continue
    return None


def get_antigravity_quotas():
    data = call_rpc("RetrieveUserQuotaSummary", b'{"metadata":{"ideName":"antigravity"}}')
    if not data:
        return None, None, "Gemini Models"

    groups = data.get("response", {}).get("groups", [])
    if not groups:
        return None, None, "Gemini Models"

    gemini_group = next(
        (g for g in groups if "gemini" in (g.get("displayName") or "").lower()),
        groups[0],
    )
    model_label = (gemini_group.get("displayName") or "Gemini Models")[:22]

    q5, qw = None, None
    for b in gemini_group.get("buckets", []):
        win = (b.get("window") or "").lower()
        bid = (b.get("bucketId") or "").lower()
        frac = float(b.get("remainingFraction", 0.0))
        pct = round(frac * 100, 2)
        dt = parse_dt(b.get("resetTime"))

        if win == "5h" or "5h" in bid:
            q5 = {"pct": pct, "reset": dt.strftime("%H:%M") if dt else "--:--"}
        elif win == "weekly" or "week" in bid:
            wk_str = f"{DIAS_PT[dt.weekday()]} {dt.strftime('%H:%M')}" if dt else "--:--"
            qw = {"pct": pct, "reset": wk_str}

    return q5, qw, model_label


def decode_workspace(uri):
    if not uri:
        return ""
    try:
        path = urllib.parse.unquote(urllib.parse.urlparse(uri).path).rstrip("/")
        return os.path.basename(path)[:24]
    except Exception:
        return ""


def normalize_status(raw_status, killed=False, not_fully_idle=False):
    s = (raw_status or "").upper()
    if any(k in s for k in ("RUNNING", "IN_PROGRESS", "EXECUTING", "STREAMING", "ACTIVE")):
        return "running"
    if "WAITING" in s:
        return "waiting"
    if "ERROR" in s or "FAILED" in s:
        return "error"
    if killed or "CANCEL" in s:
        return "cancelled"
    if not_fully_idle:
        return "running"
    return "done"


def load_db_summaries():
    result = {}
    if not os.path.exists(DB_PATH):
        return result
    con = None
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=1.0)
        rows = con.execute(
            """
            SELECT conversation_id, title, preview, last_modified_time,
                   workspace_uris, status, parent_conversation_id,
                   nesting_depth, not_fully_idle, killed
            FROM conversation_summaries
            ORDER BY last_modified_time DESC
            LIMIT 80
            """
        ).fetchall()
        for r in rows:
            cid, title, preview, lmt, uris_raw, status, parent_id, depth, nfi, killed = r
            ws = ""
            if uris_raw:
                try:
                    uris = json.loads(uris_raw)
                    if isinstance(uris, list) and uris:
                        ws = decode_workspace(uris[0])
                except Exception:
                    pass
            clean_title = (title or "").strip()
            if not clean_title and preview:
                clean_title = preview.strip().splitlines()[0]
            dt = parse_dt(lmt)
            result[cid] = {
                "title": clean_title,
                "workspace": ws,
                "updated_ts": int(dt.timestamp()) if dt else 0,
                "status": status or "",
                "parent_id": parent_id or "",
                "depth": int(depth or 0),
                "not_fully_idle": bool(nfi),
                "killed": bool(killed),
            }
    except Exception:
        pass
    finally:
        if con:
            con.close()
    return result


def read_tasks_for_conversation(conv_id):
    task_file = os.path.join(AG_DIR, "brain", conv_id, "task.md")
    if not os.path.exists(task_file):
        return []
    try:
        with open(task_file, "r", encoding="utf-8") as f:
            lines = f.readlines()
        parsed = []
        for line in lines:
            m = re.match(r"^\s*[-*]\s*\[([ xX/])\]\s*(.+)", line)
            if not m:
                continue
            mark = m.group(1)
            clean = re.sub(r"[`*]", "", m.group(2)).strip()
            st = "doing" if mark == "/" else ("done" if mark.lower() == "x" else "todo")
            parsed.append({"state": st, "text": clean[:64]})

        if not parsed:
            return []

        doing_idx = next((i for i, t in enumerate(parsed) if t["state"] == "doing"), None)
        if doing_idx is not None:
            start = max(0, doing_idx - 1)
            return parsed[start : start + 4]

        pending = [t for t in parsed if t["state"] != "done"]
        if pending:
            pending[0]["state"] = "doing"
            return pending[:4]
        return parsed[-3:]
    except Exception:
        return []


def get_conversations_state():
    db_map = load_db_summaries()
    rpc_data = call_rpc("GetAllCascadeTrajectories", b"{}")
    summaries = (rpc_data or {}).get("trajectorySummaries", {})

    active_subagents = {}
    top_convs = {}

    for cid, item in summaries.items():
        meta = item.get("trajectoryMetadata") or {}
        db_info = db_map.get(cid, {})
        parent_id = meta.get("rootConversationId") or meta.get("parentConversationId") or ""
        depth = int(meta.get("nestingDepth") or 0)
        nfi = bool(item.get("notFullyIdle") or meta.get("notFullyIdle") or db_info.get("not_fully_idle"))
        base_st = normalize_status(item.get("status"), killed=bool(item.get("killed")))
        st = normalize_status(item.get("status"), killed=bool(item.get("killed")), not_fully_idle=nfi)

        if depth > 0 or (parent_id and parent_id != cid):
            if st == "running" and parent_id:
                spec = meta.get("subagentSpec") or {}
                role = spec.get("role") or spec.get("typeName") or (meta.get("agentScript") or {}).get("name") or "Subagente"
                active_subagents[parent_id] = str(role)[:32]
            continue
        ws = ""
        ws_list = item.get("workspaces") or meta.get("workspaces") or []
        if ws_list and isinstance(ws_list[0], dict):
            ws = decode_workspace(ws_list[0].get("workspaceFolderAbsoluteUri"))
        if not ws:
            ws = db_info.get("workspace", "")

        dt = parse_dt(item.get("lastModifiedTime"))
        ts = int(dt.timestamp()) if dt else db_info.get("updated_ts", 0)
        title = (item.get("summary") or item.get("title") or db_info.get("title") or "Conversa sem título").strip()

        top_convs[cid] = {
            "id": cid,
            "title": title[:62],
            "workspace": ws,
            "state": st,
            "updated_ts": ts,
            "subagent": "Em background" if (nfi and base_st != "running") else "",
        }

    if not top_convs:
        for cid, info in db_map.items():
            if info["depth"] > 0 or info["parent_id"]:
                continue
            top_convs[cid] = {
                "id": cid,
                "title": (info["title"] or "Conversa sem título")[:62],
                "workspace": info["workspace"],
                "state": normalize_status(info["status"], killed=info["killed"], not_fully_idle=info["not_fully_idle"]),
                "updated_ts": info["updated_ts"],
                "subagent": "",
            }

    for parent_id, role in active_subagents.items():
        if parent_id in top_convs:
            top_convs[parent_id]["state"] = "running"
            top_convs[parent_id]["subagent"] = role

    order_weight = {"running": 0, "waiting": 1, "done": 2, "cancelled": 3, "error": 2}
    ordered = sorted(
        top_convs.values(),
        key=lambda c: (order_weight.get(c["state"], 5), -c["updated_ts"]),
    )
    recent = ordered[:5]

    now = time.time()
    running_conv = next((c for c in recent if c["state"] == "running"), None)

    if running_conv:
        tasks = read_tasks_for_conversation(running_conv["id"])
        active_conversation = {**running_conv, "tasks": tasks}
        _HOLD_STATE["until"] = now + 2.5
        _HOLD_STATE["conv"] = active_conversation
    elif now < _HOLD_STATE["until"] and _HOLD_STATE["conv"]:
        active_conversation = _HOLD_STATE["conv"]
        for c in recent:
            if c["id"] == active_conversation["id"]:
                c["state"] = "running"
    else:
        active_conversation = None
        _HOLD_STATE["conv"] = None

    if active_conversation:
        overall_status = "RUNNING"
        tasks = active_conversation.get("tasks") or []
        doing_task = next((t["text"] for t in tasks if t["state"] == "doing"), None)
        tv_footer = (doing_task or active_conversation["subagent"] or active_conversation["title"])[:26]
    elif any(c["state"] == "waiting" for c in recent):
        wait_conv = next(c for c in recent if c["state"] == "waiting")
        overall_status = "WAITING"
        tv_footer = f"AGUARD: {wait_conv['title']}"[:26]
    else:
        overall_status = "IDLE"
        tv_footer = (recent[0]["title"] if recent else "Pronto")[:26]

    return overall_status, active_conversation, recent, tv_footer


def collect_state(prev):
    overall_status, active_conv, recent, tv_footer = get_conversations_state()
    q5, qw, model = get_antigravity_quotas()

    prev_5h = prev.get("quota_5h", {"pct": 100.0, "reset": "--:--"})
    prev_wk = prev.get("quota_weekly", {"pct": 100.0, "reset": "--:--"})

    return {
        "status": overall_status,
        "model": model or prev.get("model", "Gemini Models"),
        "quota_5h": q5 if q5 is not None else prev_5h,
        "quota_weekly": qw if qw is not None else prev_wk,
        "active_conversation": active_conv,
        "conversations": recent,
        "tv_footer": tv_footer,
    }


def push(state):
    body = json.dumps({"antigravity": state}).encode()
    req = urllib.request.Request(
        G8_URL,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=1.5)
    except Exception:
        pass


def main():
    debug = "--debug" in sys.argv
    state = collect_state({})
    push(state)

    if debug:
        print(json.dumps(state, indent=2, ensure_ascii=False))
        return

    if "--daemon" in sys.argv:
        while True:
            time.sleep(1)
            new_state = collect_state(state)
            if new_state != state:
                state = new_state
                push(state)


if __name__ == "__main__":
    main()
