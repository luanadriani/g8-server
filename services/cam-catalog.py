#!/usr/bin/env python3
import importlib.util
import io
import json
import os
import sqlite3
import sys
import time
from PIL import Image

HOME = "/data/data/com.termux/files/home"
TMP_DIR = os.environ.get("TMPDIR", "/data/data/com.termux/files/usr/tmp")
DB_PATH = os.path.join(HOME, "g8-server", "data", "cam_events.db")
THUMBS_DIR = os.path.join(TMP_DIR, "cam_events")
DETECT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cam-detect.py")

_spec = importlib.util.spec_from_file_location("cam_detect_mod", DETECT_PATH)
detector = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(detector)

COOLDOWN_SEC = 12
RETENTION_DAYS = 7
MAX_EVENTS = 500

_LAST_EVENT = {}


def _conn():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    os.makedirs(THUMBS_DIR, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("""
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER NOT NULL,
            camera TEXT NOT NULL,
            event_label TEXT NOT NULL,
            tags_json TEXT NOT NULL,
            scores_json TEXT NOT NULL,
            summary TEXT NOT NULL,
            thumb_name TEXT NOT NULL
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts DESC)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_events_cam_ts ON events(camera, ts DESC)")
    return c


def _save_thumb(img_bytes, ts, camera):
    thumb_name = f"{ts}_{camera}.jpg"
    thumb_path = os.path.join(THUMBS_DIR, thumb_name)
    im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    im.thumbnail((480, 360), Image.Resampling.BILINEAR)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=72, optimize=True)
    with open(thumb_path, "wb") as f:
        f.write(buf.getvalue())
    return thumb_name, thumb_path


def _cleanup(c, now_ts):
    cutoff = now_ts - (RETENTION_DAYS * 86400)
    old_rows = c.execute(
        "SELECT id, thumb_name FROM events WHERE ts < ? OR id NOT IN (SELECT id FROM events ORDER BY ts DESC, id DESC LIMIT ?)",
        (cutoff, MAX_EVENTS),
    ).fetchall()
    if not old_rows:
        return
    ids = [r["id"] for r in old_rows]
    for r in old_rows:
        tp = os.path.join(THUMBS_DIR, r["thumb_name"])
        if os.path.isfile(tp):
            try:
                os.remove(tp)
            except OSError:
                pass
    placeholders = ",".join("?" for _ in ids)
    c.execute(f"DELETE FROM events WHERE id IN ({placeholders})", ids)


def record_event(camera, img_bytes, event_label="Motion", min_score=0.40):
    if not img_bytes:
        return None
    now_ts = int(time.time())
    cam_key = (camera or "cam").strip().lower()

    det = detector.detect_bytes(img_bytes, min_score=min_score)
    sig = (tuple(det["tags"]), now_ts // COOLDOWN_SEC)
    if _LAST_EVENT.get(cam_key) == sig:
        return None
    _LAST_EVENT[cam_key] = sig

    os.makedirs(THUMBS_DIR, exist_ok=True)
    thumb_name, _ = _save_thumb(img_bytes, now_ts, cam_key)

    with _conn() as c:
        cur = c.execute(
            """
            INSERT INTO events (ts, camera, event_label, tags_json, scores_json, summary, thumb_name)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_ts,
                cam_key,
                str(event_label or "Motion"),
                json.dumps(det["tags"], ensure_ascii=False),
                json.dumps(det["scores"], ensure_ascii=False),
                det["summary"],
                thumb_name,
            ),
        )
        _cleanup(c, now_ts)
        c.commit()
        ev_id = cur.lastrowid

    return {
        "id": ev_id,
        "ts": now_ts,
        "camera": cam_key,
        "tags": det["tags"],
        "scores": det["scores"],
        "summary": det["summary"],
        "thumb_name": thumb_name,
    }


def query_events(camera="", tag="", limit=50):
    limit = max(1, min(200, int(limit or 50)))
    sql = "SELECT id, ts, camera, event_label, tags_json, scores_json, summary, thumb_name FROM events WHERE 1=1"
    params = []
    if camera and camera.lower() != "all":
        sql += " AND camera = ?"
        params.append(camera.strip().lower())
    if tag and tag.lower() != "all":
        sql += " AND EXISTS (SELECT 1 FROM json_each(tags_json) WHERE value = ?)"
        params.append(tag.strip().lower())
    sql += " ORDER BY ts DESC, id DESC LIMIT ?"
    params.append(limit)

    with _conn() as c:
        try:
            rows = c.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            base_sql = "SELECT id, ts, camera, event_label, tags_json, scores_json, summary, thumb_name FROM events WHERE 1=1"
            b_params = []
            if camera and camera.lower() != "all":
                base_sql += " AND camera = ?"
                b_params.append(camera.strip().lower())
            base_sql += " ORDER BY ts DESC, id DESC LIMIT ?"
            b_params.append(limit * 3)
            raw_rows = c.execute(base_sql, b_params).fetchall()
            rows = []
            t_low = tag.strip().lower()
            for r in raw_rows:
                tlist = json.loads(r["tags_json"] or "[]")
                if not tag or tag.lower() == "all" or t_low in tlist:
                    rows.append(r)
                    if len(rows) >= limit:
                        break

    out = []
    for r in rows:
        out.append({
            "id": r["id"],
            "ts": r["ts"],
            "camera": r["camera"],
            "event_label": r["event_label"],
            "tags": json.loads(r["tags_json"] or "[]"),
            "scores": json.loads(r["scores_json"] or "{}"),
            "summary": r["summary"],
            "thumb_url": f"/api/events/thumb/{r['id']}",
        })
    return out


def get_thumb_path(ev_id):
    with _conn() as c:
        row = c.execute("SELECT thumb_name FROM events WHERE id = ?", (int(ev_id),)).fetchone()
    if not row:
        return None
    p = os.path.join(THUMBS_DIR, os.path.basename(row["thumb_name"]))
    return p if os.path.isfile(p) else None


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "test":
        cam_name = sys.argv[2]
        img_p = sys.argv[3] if len(sys.argv) >= 4 else os.path.join(TMP_DIR, "cam_live.jpg")
        with open(img_p, "rb") as f:
            res = record_event(cam_name, f.read(), event_label="TesteManual")
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(query_events(limit=10), ensure_ascii=False, indent=2))
